"""Receive Apple Health uploads and validate totals sent to the daily upload route.

With PostgreSQL storage the receiver goes through :class:`UploadQueue` (LOCAL_STORAGE.md 1.4):
an upload is stored at once while the database is ready, and otherwise validated, appended to
the encrypted spool and acknowledged with ``202`` and ``"queued": true``. A background drain
replays the spool oldest first once the database is back.
"""

import logging
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .apple_export_http import APPLE_EXPORT_ROUTE, read_limited_body
from .apple_full_export import parse_full_export
from .health_overview import KIND_FOR_NAME, METRIC_TOTALS, unit_scale
from .localdb.contracts import (
    KEY_MISMATCH,
    SCHEMA_BEHIND,
    STARTING,
    WRONG_DATABASE,
    LocalStorageUnavailable,
    StorageRejected,
)
from .localdb.spool import DrainReport, DrainWorker, SpooledUpload, UploadSpool

APPLE_DAILY_EXPORT_ROUTE = APPLE_EXPORT_ROUTE + "/daily"
#: Reasons the receiver spools for (1.4); with any other the upload is refused with 503.
SPOOL_REASONS = frozenset({STARTING, SCHEMA_BEHIND})
#: Reasons the receiver refuses without trying or spooling: the database is not ours.
REFUSE_REASONS = frozenset({KEY_MISMATCH, WRONG_DATABASE})
SPOOLED_ROUTES = frozenset({APPLE_EXPORT_ROUTE, APPLE_DAILY_EXPORT_ROUTE})
LOGGER = logging.getLogger(__name__)
# Above these, a total covers more than one day, such as a weekly or monthly grouping.
DAILY_CEILINGS = {
    "steps": 150_000,
    "active_energy_kcal": 15_000,
    "basal_energy_kcal": 6_000,
    "exercise_minutes": 24 * 60,
    "distance_km": 250,
}
# The longest local day, when clocks go back, lasts 25 hours.
_LONGEST_DAY = timedelta(hours=25)


def _point_day_end(start: datetime, zone: ZoneInfo | None, assume_system_zone: bool) -> datetime:
    """Return when the local day of a point total ends. A point carries only an offset."""
    following = datetime.combine(start.date() + timedelta(days=1), time.min)
    if zone is not None and start.astimezone(zone).utcoffset() == start.utcoffset():
        return following.replace(tzinfo=zone)
    if assume_system_zone:
        # A device on this computer's network normally shares its zone. Rely on that only
        # while the offsets agree.
        with suppress(OSError, OverflowError, ValueError):
            if start.astimezone().utcoffset() == start.utcoffset():
                return following.astimezone()
    return start + _LONGEST_DAY


def validate_daily_totals(
    records: list[dict],
    *,
    completed_at: datetime | None = None,
    zone: ZoneInfo | None = None,
    assume_system_zone: bool = False,
) -> list[dict]:
    """Validate declared daily summaries, optionally requiring reporting windows to have ended.

    Point-format exports attest daily coverage without a timezone name or an end time. Their
    day ends at the next local midnight of `zone`, or of this computer's zone when
    `assume_system_zone` is set, if that zone has the offset encoded at the start. Without
    a matching zone, 25 hours must have passed.
    """
    if completed_at is not None and completed_at.utcoffset() is None:
        raise ValueError("Daily validation requires an offset-aware clock.")
    daily = []
    archived = Counter()
    projected = Counter()
    days = {}
    for record in records:
        name = record.get("name")
        # A metric group may carry any JSON value as its name.
        if not isinstance(name, str) or name not in KIND_FOR_NAME:
            continue
        if record["kind"] == "apple_detail":
            if record["section"] == "metrics" and "sample" in record["detail"]:
                archived[name] += 1
            continue
        if record["kind"] != "metric":
            continue
        metric = KIND_FOR_NAME[name]
        start = datetime.fromisoformat(record["start"])
        if start.utcoffset() is None or start.time() != time.min:
            raise ValueError("Daily totals must start at offset-aware local midnight.")
        end = start
        if end_value := record.get("end"):
            end = datetime.fromisoformat(end_value)
            next_midnight = (
                end.utcoffset() is not None
                and end.time() == time.min
                and end.date() - start.date() == timedelta(days=1)
                and end > start
            )
            if end.isoformat() != start.isoformat() and not next_midnight:
                raise ValueError("Daily totals must cover one local day.")
        if completed_at is not None:
            day_end = end if end > start else _point_day_end(start, zone, assume_system_zone)
            if day_end > completed_at:
                raise ValueError("Daily totals must be from completed local days.")
        value = record.get("value")
        scale = unit_scale(record.get("unit"), METRIC_TOTALS[metric][1])
        if scale is None or type(value) not in (int, float) or not 0 <= value <= 10**12:
            raise ValueError("Daily totals must use a supported unit and quantity.")
        if value * scale > DAILY_CEILINGS[metric]:
            raise ValueError("Daily totals must be plausible for one local day.")
        if days.setdefault((metric, start.date()), record) != record:
            raise ValueError("Conflicting daily totals for one metric and day.")
        projected[name] += 1
        daily.append(record)
    if archived and archived != projected:
        raise ValueError("Every cumulative sample in a daily upload must be valid.")
    return daily


async def receive_apple_export(request: Request, store, *, queue=None):
    """Parse and store one authorized upload. The daily route also requires completed days.

    With a :class:`UploadQueue` (PostgreSQL) an upload may be spooled and answered with 202.
    """
    raw = await read_limited_body(request, "application/json")
    try:
        records = await run_in_threadpool(parse_full_export, raw)
    except ValueError:
        raise HTTPException(422, "Invalid or unsupported Apple Health export") from None
    daily_totals = request.url.path == APPLE_DAILY_EXPORT_ROUTE
    try:
        if daily_totals and not await run_in_threadpool(
            validate_daily_totals,
            records,
            completed_at=datetime.now(UTC),
            assume_system_zone=True,
        ):
            raise ValueError
        if queue is not None:
            status, body = await run_in_threadpool(
                queue.receive, request.url.path, raw, records, daily_totals
            )
            return body if status == 200 else JSONResponse(body, status_code=status)
        return await run_in_threadpool(store.save, "apple", records, daily_totals=daily_totals)
    except (ValueError, OverflowError):
        detail = (
            "Expected complete Apple Health daily totals"
            if daily_totals
            else "Invalid or unsupported Apple Health export"
        )
        raise HTTPException(422, detail) from None


class UploadQueue:
    """The PostgreSQL receiver path: store now, or spool while the database is unavailable.

    * The pool reports ``key_mismatch`` or ``wrong_database``: 503, nothing is spooled.
    * The pool is ready and the spool is empty: the upload is stored as with SQLite (200). If
      the database goes away during the write (``starting``, ``schema_behind``), it is spooled.
    * Otherwise the upload is validated against every CHECK first (422 when it breaks one, so
      nothing poisonous is spooled, 9.1 M2), appended to the spool and answered 202 with the
      usual counts, ``"stored": 0`` and ``"queued": true``. While the spool holds anything,
      every new upload is appended behind it so arrival order is kept. A full spool raises
      :class:`~api.localdb.spool.SpoolFull` (503 with Retry-After).

    The drain replays each file through ``store_upload`` with its receipt time and
    ``spooled=True``, re-validating daily totals against that receipt time. A file that is
    refused (bad route, invalid content) is quarantined; a storage outage stops the pass.
    """

    def __init__(
        self,
        store,
        pool,
        spool: UploadSpool,
        *,
        clock: Callable[[], datetime] | None = None,
        interval: float = 5.0,
        max_interval: float = 30.0,
    ):
        self._store = store
        self._pool = pool
        self._spool = spool
        self._now = clock or (lambda: datetime.now(UTC))
        self._worker = DrainWorker(
            spool, self.replay, interval=interval, max_interval=max_interval,
            on_report=self._report,
        )

    @property
    def spool(self) -> UploadSpool:
        return self._spool

    def start(self) -> None:
        self._worker.start()

    def stop(self) -> None:
        self._worker.stop()

    def wake(self) -> None:
        self._worker.wake()

    def receive(self, route: str, raw: bytes, records: list[dict], daily_totals: bool):
        """Store or spool one validated upload. Returns ``(status code, body)``."""
        from .localdb.sync_store import parse_upload

        reason = self._pool.reason
        if reason in REFUSE_REASONS:
            raise LocalStorageUnavailable(reason)
        if reason is None and not self._spool.depth():
            try:
                return 200, self._store.store_upload("apple", records, daily_totals=daily_totals)
            except LocalStorageUnavailable as error:
                if error.reason not in SPOOL_REASONS:
                    raise
        upload = parse_upload("apple", records, daily_totals=daily_totals)
        self._spool.append(route, raw, received_at=self._now())
        self._worker.wake()
        return 202, {
            "received": upload.received,
            "stored": 0,
            "projected": upload.projected,
            "unprojected": upload.unprojected,
            "queued": True,
        }

    def replay(self, upload: SpooledUpload) -> dict:
        """Store one spooled upload as it was received. Refusals raise StorageRejected."""
        if upload.route not in SPOOLED_ROUTES:
            raise StorageRejected()
        daily_totals = upload.route == APPLE_DAILY_EXPORT_ROUTE
        try:
            records = parse_full_export(upload.body)
            if daily_totals and not validate_daily_totals(
                records, completed_at=upload.received_at, assume_system_zone=True
            ):
                raise ValueError
            return self._store.store_upload(
                "apple",
                records,
                daily_totals=daily_totals,
                received_at=upload.received_at,
                spooled=True,
            )
        except (ValueError, OverflowError, RecursionError):
            raise StorageRejected() from None

    @staticmethod
    def _report(report: DrainReport) -> None:
        # Counts and cause codes only; never a value from an upload.
        if report.replayed:
            LOGGER.info("Upload spool: %d replayed, %d waiting", report.replayed, report.remaining)
        for _, cause in report.quarantined:
            LOGGER.warning("Upload spool: one upload quarantined (%s)", cause)
