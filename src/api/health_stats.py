"""Owner-only Health page statistics (HEALTH-04, HEALTH_PAGE_AND_CHAT.md sections 2 and 3).

Three read-only routes: `/v1/health/inventory`, `/v1/health/activity` and
`/v1/health/activity/zones`. They read the local stores through their public methods only, so
the SQLite stores and their PostgreSQL replacements give the same payload, and nothing here
sends data anywhere.

Rules carried from the design:

* `null` means not recorded and `0` a recorded zero; no field is ever left out.
* Days and weeks use the reporting time zone the browser sends; weeks run Monday to Sunday and
  the current week or month is `"complete": false`.
* Test requests are counts only. No due or overdue date is ever returned (section 3).
* Zone time uses only the heart-rate zones the owner saved, applied to past workouts; with none
  saved, `zones` is null. Zones are never derived.
* A rejected query gets a fixed 422 message that never echoes it. Storage failures answer the
  503 bodies of section 3 for the section that asked, so each page section fails on its own.

The inventory's extension blocks (HEALTH_RECORD_EXTENSIONS.md 10, EXT-25) are counts and one
date only, never names, doses or note text. Each is sent only when its store is given, so the
page shows no card for a block a dashboard does not send. A block whose store cannot be read
has every value null, and the rest of the inventory still answers:

* ``medicines``: entries listed, entries whose ``dated`` is ``"current"`` (the Medicines page's
  "Current (by the dates you entered)" group, against today in the reporting zone) and doses
  logged in total.
* ``journal``: notes and the newest note date, from the store's ``summary()``.
* ``vitals``: blood-pressure readings and nights with any sleep-stage hours in the last
  ``VITALS_DAYS`` days (the 365-day window of ``/v1/health/metrics/history``, so its cache is
  shared), and readings with a unit not recognised in all stored data (the Units diagnostics).

The router is not mounted here; HEALTH-07 mounts it on the owner app only.
"""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .apple_metric_rules import UNIT_NOT_RECOGNISED
from .health_overview import instant, reporting_zone
from .localdb.contracts import LocalStorageError, LocalStorageUnavailable
from .owner_request import owner_only
from .sync_store import UnreadableWorkoutDetail
from .training_routes import reading_step, series_grouping, zone_seconds
from .workout_detail import DERIVATION_VERSION

SCHEMA_VERSION = 1
INVENTORY_ROUTE = "/v1/health/inventory"
ACTIVITY_ROUTE = "/v1/health/activity"
ZONES_ROUTE = "/v1/health/activity/zones"

PERIODS = ("week", "month")
DEFAULT_PERIOD = "week"
DEFAULT_COUNT = 12
MAX_COUNT = {"week": 52, "month": 12}
DEFAULT_ZONE_WEEKS = 12
MAX_ZONE_WEEKS = 12
#: The most workout details the zone section decrypts for one answer (HD3, section 2.3).
MAX_ZONE_WORKOUTS = 150
RECENT_DAYS = 30
#: The vitals counts look back this many days, today included (EXT-25).
VITALS_DAYS = 365
MEDICINE_KEYS = ("listed", "current", "doses_logged")
JOURNAL_KEYS = ("entries", "newest_date")
VITALS_KEYS = ("blood_pressure_readings", "nights_with_stages", "units_not_recognised")
#: Cached workout lists also expire, so a detail backfill shows within this many seconds.
CACHE_SECONDS = 60
_WORKOUT_PAGE = 100
_MAX_WORKOUT_PAGES = 10_000
_MAX_ZONE_CACHE = 2_000

CATEGORIES = ("lab", "request", "prescription", "imaging", "other")
DETAIL_STATES = ("ready", "pending", "summary_only", "unavailable")
REQUEST_STATUSES = ("requested", "discuss", "completed")
# A checklist item for a listed test reads "recommended" until the owner marks it; it is still
# requested by the document, so both count as "requested". Nothing about due dates is read.
_STATUS_BUCKET = {
    "recommended": "requested",
    "requested": "requested",
    "discuss": "discuss",
    "completed": "completed",
}

UNAVAILABLE = "Local storage unavailable"
# Fixed messages: a rejected request is never echoed back.
BAD_TIMEZONE = "Unknown reporting timezone"
BAD_PERIOD = "Choose a period: week or month"
BAD_COUNT = "Choose a whole-number count: 1 to 52 weeks or 1 to 12 months"
BAD_WEEKS = f"Choose a whole-number number of weeks from 1 to {MAX_ZONE_WEEKS}"
_WHOLE = re.compile(r"[1-9][0-9]{0,1}")
_STORAGE_ERRORS = (LocalStorageError, InvalidTag, sqlite3.Error)
_NO_STORE = {"Cache-Control": "no-store"}


class _BadQuery(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _single(request: Request, name: str, message: str) -> str | None:
    values = request.query_params.getlist(name)
    if len(values) > 1:
        raise _BadQuery(message)
    return values[0] if values else None


def _zone(request: Request) -> ZoneInfo:
    try:
        return reporting_zone(_single(request, "timezone", BAD_TIMEZONE) or "UTC")
    except ValueError:
        raise _BadQuery(BAD_TIMEZONE) from None


def _whole(request: Request, name: str, default: int, maximum: int, message: str) -> int:
    raw = _single(request, name, message)
    if raw is None:
        return default
    if _WHOLE.fullmatch(raw) is None or int(raw) > maximum:
        raise _BadQuery(message)
    return int(raw)


def _storage_error(error: Exception) -> JSONResponse:
    """The 503 bodies of section 3: generic text and an allowlisted reason code only."""
    if isinstance(error, LocalStorageUnavailable):
        headers = {**error.headers(), **_NO_STORE}
        return JSONResponse(error.public_body(), status_code=503, headers=headers)
    if isinstance(error, LocalStorageError):
        return JSONResponse(error.public_body(), status_code=error.status_code, headers=_NO_STORE)
    # SQLite: an unreadable row or a storage error, with the same detail and no reason code.
    return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=_NO_STORE)


def _number(value: object) -> float | None:
    return value if type(value) in {int, float} and value >= 0 else None


def _iso_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _mean(values: list, digits: int) -> float | None:
    recorded = [value for value in values if value is not None]
    return round(sum(recorded) / len(recorded), digits) if recorded else None


def _daily(rows: list[dict], name: str, mean_key: str, recorded_key: str, of_key: str, digits):
    values = [row[name] for row in rows]
    return {
        mean_key: _mean(values, digits),
        recorded_key: sum(value is not None for value in values),
        of_key: len(values),
    }


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _month_start(day: date, back: int) -> date:
    index = day.year * 12 + day.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def _buckets(today: date, period: str, count: int) -> list[tuple[date, date]]:
    """(first day, last day) of each bucket, oldest first, ending with the current one."""
    if period == "week":
        current = _week_start(today)
        starts = [current - timedelta(weeks=back) for back in range(count - 1, -1, -1)]
        return [(start, start + timedelta(days=6)) for start in starts]
    buckets = []
    for back in range(count - 1, -1, -1):
        start = _month_start(today, back)
        following = _month_start(start, -1)
        buckets.append((start, following - timedelta(days=1)))
    return buckets


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _block(keys: tuple[str, ...], compute: Callable[[], dict]) -> dict:
    """One extension block; every value null when its store cannot be read."""
    try:
        values = compute()
    except _STORAGE_ERRORS:
        return dict.fromkeys(keys)
    return {key: values[key] for key in keys}


def _has_stages(point: object) -> bool:
    """A night with any stage hours recorded, as the vitals page tells (0 hr counts)."""
    hours = point.get("hours") if isinstance(point, dict) else None
    return isinstance(hours, dict) and any(type(value) in {int, float} for value in hours.values())


def _distance_metres(distance: object) -> float | None:
    """A workout's converted distance in metres; None when missing or not converted."""
    if not isinstance(distance, dict) or distance.get("converted") is False:
        return None
    if distance.get("unit") != "m":
        return None
    return _number(distance.get("value"))


class HealthStats:
    """The computations behind the routes. Every method reads the stores; call it from the
    thread pool. Store errors propagate to the route, which answers 503."""

    def __init__(
        self,
        sync,
        clinical,
        preferences,
        *,
        medicines=None,
        journal=None,
        vitals=None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.sync = sync
        self.clinical = clinical
        self.preferences = preferences
        # EXT-25 sources; None leaves the block out. `vitals` is a sync store (its
        # metric_history and metric_units), usually the same object as `sync`.
        self.medicines = medicines
        self.journal = journal
        self.vitals = vitals
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._lock = threading.Lock()
        # Single flight: one listing at a time, so concurrent sections wait for one scan.
        self._listing_lock = threading.Lock()
        self._workouts: tuple[tuple, float, list[dict]] | None = None
        self._zone_seconds: dict[tuple, list[int] | None] = {}

    def now(self) -> datetime:
        return self._clock().astimezone(UTC)

    # ----------------------------------------------------------------- Apple Health

    def _status(self, zone: ZoneInfo, now: datetime) -> dict:
        return self.sync.status(zone, now=now)

    @staticmethod
    def _change_token(status: dict) -> tuple:
        """What changes with every upload, label or workout conflict, from the public status.

        The SQLite store's version and PostgreSQL's change token are not in the contract, so
        this is the proxy; cached lists also expire after CACHE_SECONDS (a detail backfill
        changes no status field).
        """
        fields = (
            "last_upload",
            "last_upload_result",
            "counts",
            "sections",
            "workouts",
            "workout_conflicts",
            "unmapped_workout_names",
        )
        return tuple(json.dumps(status.get(name), sort_keys=True, default=str) for name in fields)

    def _listed_workouts(self, token: tuple) -> list[dict]:
        """Every saved Apple workout, newest first, from `list_workouts` pages; cached."""
        with self._listing_lock:
            with self._lock:
                cached = self._workouts
            if (
                cached is not None
                and cached[0] == token
                and self._monotonic() - cached[1] < CACHE_SECONDS
            ):
                return cached[2]
            workouts, cursor, seen = [], None, set()
            for _ in range(_MAX_WORKOUT_PAGES):
                page = self.sync.list_workouts(cursor, _WORKOUT_PAGE, ZoneInfo("UTC"))
                for item in page["workouts"]:
                    workouts.append(
                        {
                            "ref": item["ref"],
                            "start": instant(item["start"]),
                            "duration_seconds": _number(item.get("duration_seconds")),
                            "distance_m": _distance_metres(item.get("distance")),
                            "detail": item.get("detail"),
                            "has_heart_rate_series": item.get("has_heart_rate_series"),
                        }
                    )
                cursor = page.get("next_cursor")
                if not cursor or cursor in seen:
                    break
                seen.add(cursor)
            with self._lock:
                self._workouts = (token, self._monotonic(), workouts)
            return workouts

    # ----------------------------------------------------------------- inventory

    def inventory(self, zone: ZoneInfo) -> dict:
        now = self.now()
        status = self._status(zone, now)
        workouts = self._listed_workouts(self._change_token(status))
        clinical = self.clinical.status()
        panels = self.clinical.panels()
        documents = clinical["documents"]
        results = clinical["results"]

        by_type = dict.fromkeys(CATEGORIES, 0)
        years: dict[int | None, dict] = {}
        for document in documents:
            category = document.get("category")
            if category in by_type:
                by_type[category] += 1
            day = _iso_date(document.get("date"))
            year = years.setdefault(day.year if day else None, dict.fromkeys(CATEGORIES, 0))
            if category in year:
                year[category] += 1
        dated = sorted(year for year in years if year is not None)
        by_year = [{"year": year, **years[year]} for year in reversed(dated)]
        if None in years:
            by_year.append({"year": None, **years[None]})
        document_days = [day for document in documents if (day := _iso_date(document.get("date")))]

        result_days = [day for result in results if (day := _iso_date(result.get("date")))]
        verification = [result.get("verification") for result in results]

        checklist = [
            item for item in clinical.get("followup") or [] if item.get("exam_key") is not None
        ]
        by_status = dict.fromkeys(REQUEST_STATUSES, 0)
        for item in checklist:
            bucket = _STATUS_BUCKET.get(item.get("status"))
            if bucket:
                by_status[bucket] += 1

        counts = status.get("counts") or {}
        recent = now - timedelta(days=RECENT_DAYS)
        details = dict.fromkeys(DETAIL_STATES, 0)
        for workout in workouts:
            if workout["detail"] in details:
                details[workout["detail"]] += 1
        inventory = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now.isoformat(),
            "documents": {
                "total": len(documents),
                "by_type": by_type,
                "by_year": by_year,
                "newest_date": max(document_days).isoformat() if document_days else None,
                # Not recorded: no store keeps when a document was added (HEALTH-04 finding).
                "last_added_at": None,
            },
            "results": {
                "total": len(results),
                "tests": sum(len(group["tests"]) for group in panels["groups"]),
                "owner_verified": sum(value == "owner" for value in verification),
                "machine_checked": sum(value == "machine-checked" for value in verification),
                "newest_date": max(result_days).isoformat() if result_days else None,
                "oldest_date": min(result_days).isoformat() if result_days else None,
            },
            "review": {
                "documents_waiting": sum(
                    (document.get("pending_count") or 0) > 0 for document in documents
                ),
                "rows_waiting": sum(document.get("pending_count") or 0 for document in documents),
                "ai_drafts_waiting": sum(
                    document.get("pending_model_count") or 0 for document in documents
                ),
            },
            "requests": {
                "documents": by_type["request"],
                "tests_listed": len(checklist),
                "by_status": by_status,
            },
            "apple_health": {
                "last_upload": status.get("last_upload"),
                "readings": sum(value for value in counts.values() if type(value) is int),
                "metrics": sum(type(value) is int and value > 0 for value in counts.values()),
                "archived": dict(sorted((status.get("sections") or {}).items())),
            },
            "workouts": {
                "total": len(workouts),
                "last_30_days": sum(recent <= workout["start"] <= now for workout in workouts),
                "newest_start": workouts[0]["start"].isoformat() if workouts else None,
                "details": details,
            },
        }
        today = now.astimezone(zone).date()
        if self.medicines is not None:
            inventory["medicines"] = _block(MEDICINE_KEYS, lambda: self._medicine_counts(today))
        if self.journal is not None:
            inventory["journal"] = _block(JOURNAL_KEYS, self._journal_counts)
        if self.vitals is not None:
            inventory["vitals"] = _block(VITALS_KEYS, lambda: self._vitals_counts(zone, today))
        return inventory

    # ----------------------------------------------------------------- extension blocks

    def _medicine_counts(self, today: date) -> dict:
        entries = self.medicines.list(today)
        return {
            "listed": len(entries),
            "current": sum(entry.get("dated") == "current" for entry in entries),
            "doses_logged": sum(_count(entry.get("dose_count")) or 0 for entry in entries),
        }

    def _journal_counts(self) -> dict:
        summary = self.journal.summary()
        newest = _iso_date(summary.get("newest_date"))
        return {
            "entries": _count(summary.get("entries")),
            "newest_date": newest.isoformat() if newest else None,
        }

    def _vitals_counts(self, zone: ZoneInfo, today: date) -> dict:
        first = today - timedelta(days=VITALS_DAYS - 1)
        pressure = self.vitals.metric_history("blood_pressure", zone, first, today)
        sleep = self.vitals.metric_history("sleep_stage", zone, first, today)
        units = self.vitals.metric_units()
        return {
            "blood_pressure_readings": len(pressure["readings"]),
            "nights_with_stages": sum(_has_stages(day.get("point")) for day in sleep["days"]),
            "units_not_recognised": sum(
                _count(family["states"].get(UNIT_NOT_RECOGNISED)) or 0
                for family in units["families"]
            ),
        }

    # ----------------------------------------------------------------- activity

    def activity(self, zone: ZoneInfo, period: str, count: int) -> dict:
        now = self.now()
        today = now.astimezone(zone).date()
        buckets = _buckets(today, period, count)
        status = self._status(zone, now)
        workouts = self._listed_workouts(self._change_token(status))
        history = {row["day"]: row for row in self.sync.daily_history(zone, buckets[0][0], today)}
        by_day: dict[date, list[dict]] = {}
        for workout in workouts:
            by_day.setdefault(workout["start"].astimezone(zone).date(), []).append(workout)
        listed = []
        for first, last in buckets:
            through = min(last, today)
            days = [first + timedelta(days=offset) for offset in range((through - first).days + 1)]
            rows = [history[day.isoformat()] for day in days]
            days_with_data = sum(
                row["steps"] is not None or row["sleep_hours"] is not None for row in rows
            )
            started = [
                workout
                for offset in range((last - first).days + 1)
                for workout in by_day.get(first + timedelta(days=offset), [])
            ]
            listed.append(
                {
                    "start": first.isoformat(),
                    "end": last.isoformat(),
                    "complete": last < today,
                    "days_with_data": days_with_data,
                    "workouts": self._workout_sums(started) if started or days_with_data else None,
                    "steps": _daily(rows, "steps", "daily_mean", "days_recorded", "days", 1),
                    "sleep": _daily(
                        rows, "sleep_hours", "nightly_mean_hours", "nights_recorded", "nights", 2
                    ),
                    "exercise_minutes": _daily(
                        rows, "exercise_minutes", "daily_mean", "days_recorded", "days", 1
                    ),
                }
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "period": period,
            "zone": str(zone),
            "buckets": listed,
        }

    @staticmethod
    def _workout_sums(workouts: list[dict]) -> dict:
        distances = [workout["distance_m"] for workout in workouts]
        recorded = [value for value in distances if value is not None]
        durations = [workout["duration_seconds"] for workout in workouts]
        return {
            "count": len(workouts),
            "duration_seconds": round(sum(value for value in durations if value is not None)),
            "distance_m": {
                "value": round(sum(recorded), 1) if recorded else None,
                "with_value": len(recorded),
                "of": len(workouts),
            },
        }

    # ----------------------------------------------------------------- zones

    def zones(self, zone: ZoneInfo, weeks: int) -> dict:
        preference = self.preferences.get()
        upper = (preference or {}).get("hr_zone_upper")
        if not upper:
            # Never derived: with no zones saved there is nothing to place time in.
            return {"zones": None, "weeks": [], "limited": False}
        upper = list(upper)
        now = self.now()
        today = now.astimezone(zone).date()
        buckets = _buckets(today, "week", weeks)
        first, last = buckets[0][0], buckets[-1][1]
        status = self._status(zone, now)
        workouts = [
            workout
            for workout in self._listed_workouts(self._change_token(status))
            if first <= workout["start"].astimezone(zone).date() <= last
        ]
        totals = {
            start: {"seconds": [0] * (len(upper) + 1), "counted": 0, "without": 0}
            for start, _ in buckets
        }
        decrypted, limited = 0, False
        # Newest first: when the cap applies, the oldest workouts are the ones left out.
        for workout in workouts:
            week = totals[_week_start(workout["start"].astimezone(zone).date())]
            if workout["has_heart_rate_series"] is not True:
                week["without"] += 1
                continue
            if decrypted >= MAX_ZONE_WORKOUTS:
                limited = True
                continue
            decrypted += 1
            seconds = self._workout_zone_seconds(workout, upper, zone)
            if seconds is None:
                week["without"] += 1
                continue
            week["counted"] += 1
            week["seconds"] = [total + part for total, part in zip(week["seconds"], seconds)]
        return {
            "zones": {
                "upper_bpm": upper,
                "updated_at": preference.get("updated_at"),
                "source": "profile",
            },
            "weeks": [
                {
                    "start": start.isoformat(),
                    # None when no workout was counted, so "nothing counted" is not "0 s".
                    "seconds": totals[start]["seconds"] if totals[start]["counted"] else None,
                    "workouts_counted": totals[start]["counted"],
                    "workouts_without_series": totals[start]["without"],
                }
                for start, _ in buckets
            ],
            "limited": limited,
        }

    def _workout_zone_seconds(
        self, workout: dict, upper: list[int], zone: ZoneInfo
    ) -> list[int] | None:
        """Seconds in each zone for one workout, or None without a readable series. Cached by
        (ref, derivation version, zones, detail state)."""
        key = (workout["ref"], DERIVATION_VERSION, tuple(upper), workout["detail"])
        with self._lock:
            if key in self._zone_seconds:
                return self._zone_seconds[key]
        try:
            found = self.sync.workout_detail(workout["ref"], zone)
        except UnreadableWorkoutDetail:
            # This one workout's sealed rows do not open: counted as without a readable series.
            found = None
        seconds = None
        series = (found or {}).get("series")
        heart = series.get("heart_rate") if isinstance(series, dict) else None
        points = heart.get("points") if isinstance(heart, dict) else None
        if isinstance(points, list) and points:
            step = reading_step(points, series_grouping(series))
            elapsed = found.get("elapsed_seconds") or found.get("duration_seconds")
            limit = elapsed if type(elapsed) in {int, float} and elapsed > 0 else None
            seconds = zone_seconds(points, upper, step, limit)
        with self._lock:
            self._zone_seconds[key] = seconds
            while len(self._zone_seconds) > _MAX_ZONE_CACHE:
                del self._zone_seconds[next(iter(self._zone_seconds))]
        return seconds


def create_health_stats_router(
    sync,
    clinical,
    preferences,
    *,
    medicines=None,
    journal=None,
    vitals=None,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    """The three Health page data routes, owner-only. `clock` is for tests.

    `medicines`, `journal` and `vitals` (a sync store) add the inventory's EXT-25 blocks.
    """
    stats = HealthStats(
        sync,
        clinical,
        preferences,
        medicines=medicines,
        journal=journal,
        vitals=vitals,
        clock=clock,
    )
    router = APIRouter(dependencies=[Depends(owner_only)])

    async def answer(compute: Callable[[], dict]) -> JSONResponse:
        try:
            payload = await run_in_threadpool(compute)
        except _STORAGE_ERRORS as error:
            return _storage_error(error)
        return JSONResponse(payload, headers=_NO_STORE)

    def rejected(error: _BadQuery) -> JSONResponse:
        return JSONResponse({"detail": error.message}, status_code=422, headers=_NO_STORE)

    @router.get(INVENTORY_ROUTE)
    async def inventory(request: Request):
        try:
            zone = _zone(request)
        except _BadQuery as error:
            return rejected(error)
        return await answer(lambda: stats.inventory(zone))

    @router.get(ACTIVITY_ROUTE)
    async def activity(request: Request):
        try:
            zone = _zone(request)
            period = _single(request, "period", BAD_PERIOD) or DEFAULT_PERIOD
            if period not in PERIODS:
                raise _BadQuery(BAD_PERIOD)
            count = _whole(request, "count", DEFAULT_COUNT, MAX_COUNT[period], BAD_COUNT)
        except _BadQuery as error:
            return rejected(error)
        return await answer(lambda: stats.activity(zone, period, count))

    @router.get(ZONES_ROUTE)
    async def zones(request: Request):
        try:
            zone = _zone(request)
            weeks = _whole(request, "weeks", DEFAULT_ZONE_WEEKS, MAX_ZONE_WEEKS, BAD_WEEKS)
        except _BadQuery as error:
            return rejected(error)
        return await answer(lambda: stats.zones(zone, weeks))

    return router
