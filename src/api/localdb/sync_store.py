"""Apple Health storage over PostgreSQL (ADR-015, LOCAL_STORAGE.md 2.2, 2.6, 4.2-4.4, STORAGE-06).

:class:`SyncStore` has the public methods of :class:`api.sync_store.SyncStore` and returns the
same payloads:

* ``save`` validates the batch, seals the archived originals, then writes everything in one
  ``READ COMMITTED`` transaction under the ``sync`` advisory lock. Each table is loaded with
  ``COPY`` into a temporary table that drops at commit and moved with
  ``INSERT ... SELECT ... ON CONFLICT DO NOTHING``. ``stored`` is the number of new archive
  rows when the batch has originals, otherwise the number of new samples, sleep segments and
  workouts, as with SQLite. ``received``, ``projected`` and ``unprojected`` are computed in
  Python. A changed resend of a workout is a conflict: the saved summary is kept, the later
  original is still archived, and Apple conflicts accumulate in ``workout_conflict``.
* Daily totals: a label on the daily route takes ``max(rank, 0) + 1`` in batch order; a
  backfilled label (``mark_daily_totals``) takes ``min(rank, 0) - 1``. A labelled reading keeps
  its first rank.
* ``status`` reads one ``REPEATABLE READ, READ ONLY`` snapshot. The projection itself is built
  by :mod:`api.localdb.projection` and cached per process under the key and validity window the
  SQLite store uses; the version is the Q0 change token, which also sees other processes' writes.
* ``export_details`` streams one section's originals through a server-side cursor, 500 rows at a
  time, and returns its connection when the generator closes.
* ``initialize`` is the start-up verification of section 1.5. It creates nothing.

Every database CHECK of ``0002_apple_health.sql`` is mirrored by :func:`parse_upload`, which
raises ``ValueError`` (the routes' 422) before anything is written or spooled (9.1 M2). NUL
characters are stripped from text before validation and before the identity digests. Database
errors leave as :mod:`api.localdb.contracts` errors carrying the SQLSTATE and constraint name
only (M1). No exception text here includes a value.

Payload notes (section 10.1 R5): times are returned as ``isoformat()`` of the stored instant at
its stored offset, which is the form the upload parsers produce; an integral value is returned as
an integer. The ECG count is never withheld (2.6).

Workout details (migration ``0007``, STORAGE-10): each Apple workout followed by its original is
derived and sealed before the write lock and stored in the same transaction, with the rules of
the SQLite store (:mod:`api.localdb.training_store`). ``list_workouts``, ``workout_detail`` and
``backfill_workout_details`` have the SQLite store's signatures and payloads, apart from ``ref``
(a different key) and two deliberate differences: a summary that does not open marks only its
own list item ``"unavailable"`` and is not counted in ``unmapped_workout_names``, and nothing is
ever ``pending`` (see that module).
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from hmac import digest
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql

from ..apple_auto_export_payload import _workout as _export_workout
from ..apple_full_export import SECTIONS, projection_counts
from ..health_overview import KIND_FOR_NAME, snapshot_day
from ..workout_detail import DERIVATION_VERSION
from . import projection
from .config import derive_key
from .contracts import LocalStorageError
from .pool import LocalPool
from .training_store import PreparedDetail, WorkoutDetails

PROVIDERS = {"apple": 1, "strava": 2}
SLEEP_STAGES = frozenset({"awake", "asleep", "in_bed", "core", "rem", "deep", "unspecified"})
METRIC_NAME = re.compile(r"[a-z][a-z0-9_]{0,99}")
MAX_LABEL = 200
VALUE_LIMIT = 1e12
OFFSET_LIMIT = 1439
SLEEP_NAME = "sleep_analysis"
EXPORT_FETCH_ROWS = 500
ARCHIVE_ENCRYPTION = "pg archive encryption v1"
ARCHIVE_IDENTITY = "pg archive identity v1"
_NONCE_BYTES = 12
_MAX_CACHED_PROJECTIONS = 16

_FIELDS = {
    "metric": frozenset(
        {"kind", "name", "unit", "start", "end", "source", "value", "minimum", "maximum"}
    ),
    "sleep": frozenset({"kind", "name", "stage", "start", "end", "source"}),
    "workout": frozenset({"kind", "name", "id", "start", "end", "duration_seconds", "source"}),
}
_TEXT_FIELDS = ("name", "unit", "source", "id", "stage")
_INVALID = "Invalid Apple Health record."


def _invalid(message: str = _INVALID) -> ValueError:
    return ValueError(message)


def _encoded(value) -> bytes:
    # The canonical encoding of api.sync_store, so a record has the same identity in both stores.
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise _invalid() from None


# --------------------------------------------------------------------------- validation


def _moment(value: object) -> tuple[datetime, int]:
    """An offset-aware ISO time as (UTC instant, offset in whole minutes)."""
    if not isinstance(value, str) or len(value) > 64:
        raise _invalid()
    try:
        parsed = datetime.fromisoformat(value)
        offset = parsed.utcoffset()
        if offset is None or offset % timedelta(minutes=1):
            raise _invalid()
        minutes = offset // timedelta(minutes=1)
        if not -OFFSET_LIMIT <= minutes <= OFFSET_LIMIT:
            raise _invalid()
        return parsed.astimezone(UTC), minutes
    except (ValueError, OverflowError):
        raise _invalid() from None


def _text(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_LABEL:
        raise _invalid()
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid() from None
    return value


def _quantity(value: object) -> float:
    if type(value) not in (int, float) or not -VALUE_LIMIT <= value <= VALUE_LIMIT:
        raise _invalid()
    return float(value)


def _duration_fits(duration: float, start: datetime, end: datetime) -> bool:
    """``workout_duration_check``: positive, at most the elapsed seconds plus one."""
    return 0 < duration <= (end - start).total_seconds() + 1


def _clean(record: dict) -> dict:
    """The record with NUL characters removed from its text fields (9.1 M2)."""
    cleaned = dict(record)
    for name in _TEXT_FIELDS:
        value = cleaned.get(name)
        if isinstance(value, str) and "\x00" in value:
            cleaned[name] = value.replace("\x00", "")
    return cleaned


def _identity(provider: str, record: dict) -> bytes:
    """``dedupe_key``: SHA-256 of the canonical record with its times normalised to UTC."""
    canonical = {
        name: _moment(value)[0].isoformat() if name in {"start", "end"} else value
        for name, value in record.items()
    }
    return sha256(_encoded([provider, canonical])).digest()


def _content_hash(provider: str, record: dict) -> bytes:
    canonical = {"provider": provider, **record}
    for name in ("start", "end"):
        canonical[name] = _moment(canonical[name])[0].isoformat()
    return sha256(_encoded(canonical)).digest()


@dataclass(slots=True)
class _Sample:
    order: int
    name: str
    unit: str
    source: str | None
    start_at: datetime
    start_offset: int
    end_at: datetime | None
    end_offset: int | None
    value: float
    minimum: float | None
    maximum: float | None
    key: bytes


@dataclass(slots=True)
class _Segment:
    order: int
    stage: str
    source: str | None
    start_at: datetime
    start_offset: int
    end_at: datetime
    end_offset: int
    key: bytes


@dataclass(slots=True)
class _Workout:
    order: int
    external_id: str
    name: str
    source: str | None
    start_at: datetime
    start_offset: int
    end_at: datetime
    end_offset: int
    duration: float
    content_hash: bytes
    archive: int | None = None  # index into Upload.archives of the original that follows it


@dataclass(slots=True)
class _Archive:
    order: int
    section: str
    start_at: datetime | None
    start_offset: int | None
    payload: bytes
    detail: Any = None
    content_key: bytes = b""
    sealed: bytes = b""


@dataclass
class Upload:
    """A validated batch, ready to seal and write."""

    provider: str
    route: str
    received: int
    projected: int
    unprojected: int
    samples: list[_Sample] = field(default_factory=list)
    segments: list[_Segment] = field(default_factory=list)
    workouts: list[_Workout] = field(default_factory=list)
    archives: list[_Archive] = field(default_factory=list)
    #: Daily-route labels: (dedupe key, target), one per metric and start, in batch order.
    labels: list[tuple[bytes, str]] = field(default_factory=list)

    @property
    def provider_id(self) -> int:
        return PROVIDERS[self.provider]


def _metric(order: int, provider: str, record: dict) -> _Sample:
    if set(record) - _FIELDS["metric"]:
        raise _invalid()
    name = record.get("name")
    if not isinstance(name, str) or not METRIC_NAME.fullmatch(name):
        raise _invalid()
    start_at, start_offset = _moment(record.get("start"))
    end_at = end_offset = None
    if "end" in record:
        end_at, end_offset = _moment(record["end"])
        if end_at < start_at:
            raise _invalid()
    value = _quantity(record.get("value"))
    minimum = maximum = None
    if "minimum" in record or "maximum" in record:
        minimum, maximum = _quantity(record.get("minimum")), _quantity(record.get("maximum"))
        if not minimum <= value <= maximum:
            raise _invalid()
    source = _text(record["source"]) if "source" in record else None
    return _Sample(
        order, name, _text(record.get("unit")), source, start_at, start_offset, end_at,
        end_offset, value, minimum, maximum, _identity(provider, record),
    )


def _sleep(order: int, provider: str, record: dict) -> _Segment:
    if set(record) - _FIELDS["sleep"] or record.get("name", SLEEP_NAME) != SLEEP_NAME:
        raise _invalid()
    stage = record.get("stage")
    if stage not in SLEEP_STAGES:
        raise _invalid()
    start_at, start_offset = _moment(record.get("start"))
    end_at, end_offset = _moment(record.get("end"))
    if not end_at > start_at:
        raise _invalid()
    source = _text(record["source"]) if "source" in record else None
    return _Segment(
        order, stage, source, start_at, start_offset, end_at, end_offset,
        _identity(provider, record),
    )


def _workout(order: int, provider: str, record: dict) -> _Workout:
    if set(record) - _FIELDS["workout"]:
        raise _invalid()
    start_at, start_offset = _moment(record.get("start"))
    end_at, end_offset = _moment(record.get("end"))
    duration = _quantity(record.get("duration_seconds"))
    if not end_at > start_at or not _duration_fits(duration, start_at, end_at):
        raise _invalid()
    source = _text(record["source"]) if "source" in record else None
    return _Workout(
        order, _text(record.get("id")), _text(record.get("name")), source, start_at,
        start_offset, end_at, end_offset, duration, _content_hash(provider, record),
    )


def _archive(order: int, record: dict) -> _Archive:
    section = record.get("section")
    if section not in SECTIONS or "name" not in record or "detail" not in record:
        raise _invalid()
    start_at = start_offset = None
    if record.get("start"):
        start_at, start_offset = _moment(record["start"])
    return _Archive(order, section, start_at, start_offset, _encoded(record), record["detail"])


def _records(records: object) -> list[dict]:
    if not isinstance(records, list) or not all(
        isinstance(record, dict) and isinstance(record.get("kind"), str) for record in records
    ):
        raise _invalid()
    return [_clean(record) for record in records]


def _daily_labels(samples: list[_Sample]) -> list[tuple[bytes, str]]:
    """One label per metric and start instant; conflicting totals are refused (4.4)."""
    by_period: dict[tuple[str, datetime], bytes] = {}
    labels: dict[bytes, str] = {}
    for sample in samples:
        target = KIND_FOR_NAME.get(sample.name)
        if target is None:
            continue
        if by_period.setdefault((target, sample.start_at), sample.key) != sample.key:
            raise ValueError("Conflicting Apple daily totals in one batch.")
        labels.setdefault(sample.key, target)
    if not labels:
        raise ValueError("No Apple daily totals in batch.")
    return list(labels.items())


def parse_upload(provider: str, records: list[dict], *, daily_totals: bool = False) -> Upload:
    """Validate a batch against every CHECK of ``0002`` and compute its identities.

    Raises ``ValueError`` with a generic message. Needs no database and no key, so the receiver
    can call it before spooling an upload (9.1 M2).
    """
    if provider not in PROVIDERS:
        raise _invalid("Unsupported provider.")
    if daily_totals and provider != "apple":
        raise ValueError("Daily totals are only supported for Apple Health.")
    cleaned = _records(records)
    upload = Upload(
        provider=provider,
        route="daily" if daily_totals else "detail",
        received=0,
        projected=0,
        unprojected=0,
    )
    pending_workout: _Workout | None = None
    for order, record in enumerate(cleaned):
        kind = record["kind"]
        if kind == "apple_detail":
            archive = _archive(order, record)
            if pending_workout is not None and archive.section == "workouts":
                pending_workout.archive = len(upload.archives)
            upload.archives.append(archive)
            pending_workout = None
            continue
        pending_workout = None
        if kind == "metric":
            upload.samples.append(_metric(order, provider, record))
        elif kind == "sleep":
            upload.segments.append(_sleep(order, provider, record))
        elif kind == "workout":
            workout = _workout(order, provider, record)
            upload.workouts.append(workout)
            if provider == "apple":
                pending_workout = workout
        else:
            raise _invalid()
    upload.received = len(upload.archives) or len(cleaned)
    # Counted once every record is known to have the fields the count reads.
    upload.projected, upload.unprojected = projection_counts(cleaned)
    if daily_totals:
        upload.labels = _daily_labels(upload.samples)
    return upload


def daily_total_labels(records: list[dict]) -> list[tuple[bytes, str]]:
    """The labels ``mark_daily_totals`` would add: Apple daily-total metrics only."""
    cleaned = _records(records)
    samples = [
        _metric(order, "apple", record)
        for order, record in enumerate(cleaned)
        if record["kind"] == "metric" and record.get("name") in KIND_FOR_NAME
    ]
    return _daily_labels(samples)


# --------------------------------------------------------------------------- SQL

_TEMP_TABLES = {
    "upload_sample": (
        "ord integer, metric_id integer, unit_id integer, source_id integer,"
        " start_at timestamptz, start_offset_min smallint, end_at timestamptz,"
        " end_offset_min smallint, value double precision, minimum double precision,"
        " maximum double precision, dedupe_key bytea"
    ),
    "upload_sleep": (
        "ord integer, stage text, source_id integer, start_at timestamptz,"
        " start_offset_min smallint, end_at timestamptz, end_offset_min smallint,"
        " dedupe_key bytea"
    ),
    "upload_archive": (
        "ord integer, section text, start_at timestamptz, start_offset_min smallint,"
        " content_key bytea, payload_enc bytea"
    ),
    "upload_workout": (
        "ord integer, external_id text, name text, source_id integer, start_at timestamptz,"
        " start_offset_min smallint, end_at timestamptz, end_offset_min smallint,"
        " duration_seconds double precision, content_hash bytea, archive_key bytea"
    ),
}

_DIMENSIONS = {"metric": ("metric_id", "name"), "unit": ("unit_id", "label"),
               "source": ("source_id", "label")}

_NEW_BATCH = """
INSERT INTO health.upload_batch
    (provider_id, route, received_at, received, stored, projected, unprojected, spooled)
VALUES (%(provider)s, %(route)s, %(received_at)s, %(received)s, 0, %(projected)s,
        %(unprojected)s, %(spooled)s)
RETURNING batch_id
"""

_FINISH_BATCH = """
UPDATE health.upload_batch
SET stored = %(stored)s, conflicts = %(conflicts)s, samples_new = %(samples)s,
    sleep_new = %(sleep)s, workouts_new = %(workouts)s, archive_new = %(archive)s,
    labels_new = %(labels)s
WHERE batch_id = %(batch)s
"""

_INSERT_ARCHIVE = """
WITH new AS (
    INSERT INTO health.apple_archive_record
        (start_at, batch_id, start_offset_min, section, content_key, payload_enc)
    SELECT t.start_at, %(batch)s, t.start_offset_min, t.section, t.content_key, t.payload_enc
    FROM pg_temp.upload_archive t
    ORDER BY t.ord
    ON CONFLICT (content_key) DO NOTHING
    RETURNING section),
counted AS (
    INSERT INTO health.archive_stat AS st (section, record_count)
    SELECT n.section, count(*) FROM new n GROUP BY n.section
    ON CONFLICT (section) DO UPDATE SET record_count = st.record_count + excluded.record_count)
SELECT count(*) FROM new
"""

_INSERT_SAMPLES = """
WITH new AS (
    INSERT INTO health.health_sample
        (start_at, end_at, value, minimum, maximum, batch_id, source_id, metric_id, unit_id,
         provider_id, start_offset_min, end_offset_min, dedupe_key)
    SELECT t.start_at, t.end_at, t.value, t.minimum, t.maximum, %(batch)s, t.source_id,
           t.metric_id, t.unit_id, %(provider)s, t.start_offset_min, t.end_offset_min,
           t.dedupe_key
    FROM pg_temp.upload_sample t
    ORDER BY t.ord
    ON CONFLICT (dedupe_key) DO NOTHING
    RETURNING metric_id, start_at, end_at),
counted AS (
    INSERT INTO health.sample_stat AS st (provider_id, metric_id, sample_count, max_span)
    SELECT %(provider)s, n.metric_id, count(*),
           coalesce(max(n.end_at - n.start_at), interval '0')
    FROM new n GROUP BY n.metric_id
    ON CONFLICT (provider_id, metric_id) DO UPDATE
    SET sample_count = st.sample_count + excluded.sample_count,
        max_span = greatest(st.max_span, excluded.max_span))
SELECT count(*) FROM new
"""

_INSERT_SLEEP = """
WITH new AS (
    INSERT INTO health.sleep_segment
        (start_at, end_at, batch_id, source_id, provider_id, start_offset_min, end_offset_min,
         stage, dedupe_key)
    SELECT t.start_at, t.end_at, %(batch)s, t.source_id, %(provider)s, t.start_offset_min,
           t.end_offset_min, t.stage, t.dedupe_key
    FROM pg_temp.upload_sleep t
    ORDER BY t.ord
    ON CONFLICT (dedupe_key) DO NOTHING
    RETURNING 1)
SELECT count(*) FROM new
"""

_INSERT_WORKOUTS = """
INSERT INTO health.workout
    (start_at, end_at, duration_seconds, archive_id, batch_id, source_id, provider_id,
     start_offset_min, end_offset_min, external_id, name, content_hash)
SELECT t.start_at, t.end_at, t.duration_seconds, a.archive_id, %(batch)s, t.source_id,
       %(provider)s, t.start_offset_min, t.end_offset_min, t.external_id, t.name,
       t.content_hash
FROM pg_temp.upload_workout t
LEFT JOIN health.apple_archive_record a ON a.content_key = t.archive_key
ORDER BY t.ord
ON CONFLICT (provider_id, external_id) DO NOTHING
RETURNING external_id
"""

_SAVED_WORKOUTS = (
    "SELECT external_id, workout_id, content_hash FROM health.workout"
    " WHERE provider_id = %s AND external_id = ANY(%s::text[])"
)

_ADD_CONFLICTS = """
INSERT INTO health.workout_conflict AS c (workout_id, first_batch_id, last_batch_id)
SELECT w, %(batch)s, %(batch)s FROM unnest(%(workouts)s::bigint[]) AS w
ON CONFLICT (workout_id) DO UPDATE SET last_batch_id = excluded.last_batch_id
"""

_LABELLED = """
SELECT s.dedupe_key, s.sample_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       l.rank
FROM health.health_sample s
LEFT JOIN health.daily_total_label l ON l.sample_id = s.sample_id
WHERE s.provider_id = 1 AND s.dedupe_key = ANY(%s::bytea[])
"""

_HIGHEST_RANK = "SELECT greatest(coalesce(max(rank), 0), 0) FROM health.daily_total_label"
_LOWEST_RANK = "SELECT least(coalesce(min(rank), 0), 0) FROM health.daily_total_label"

_INSERT_LABEL = """
INSERT INTO health.daily_total_label (rank, sample_id, batch_id, local_day, target)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (sample_id) DO NOTHING
"""

_EXPORT = (
    "SELECT content_key, payload_enc FROM health.apple_archive_record"
    " WHERE section = %s ORDER BY archive_id"
)

# Vitals backfill (EXT-06): archived metrics originals in keyset pages (apple_archive_section),
# and which derived identities are stored already (health_sample_dedupe).
_METRIC_ORIGINALS = (
    "SELECT archive_id, content_key, payload_enc FROM health.apple_archive_record"
    " WHERE section = 'metrics' AND archive_id > %s ORDER BY archive_id LIMIT %s"
)
_STORED_KEYS = "SELECT dedupe_key FROM health.health_sample WHERE dedupe_key = ANY(%s::bytea[])"


def _copy(connection, table: str, rows: list[tuple]) -> None:
    """Load ``rows`` into the transaction's temporary ``table``, replacing what it held.

    The table is created once per transaction and emptied for each later batch, never dropped
    and created again: a dropped relation keeps its locks until commit, so a transaction that
    writes many batches (the legacy replay, CONT-17) would run out of lock-table slots
    (SQLSTATE 53200) after a few hundred batches. ``TRUNCATE`` of a table created in the same
    transaction reuses the locks already held and is done in place.
    """
    name = sql.Identifier(table)
    connection.execute(
        sql.SQL("CREATE TEMP TABLE IF NOT EXISTS {} ({}) ON COMMIT DROP").format(
            name, sql.SQL(_TEMP_TABLES[table])
        )
    )
    connection.execute(sql.SQL("TRUNCATE pg_temp.{}").format(name))
    with connection.cursor() as cursor, cursor.copy(
        sql.SQL("COPY pg_temp.{} FROM STDIN").format(name)
    ) as copy:
        for row in rows:
            copy.write_row(row)


def _dimension(connection, table: str, values: set[str]) -> dict[str, int]:
    """Add missing labels to a dimension table and return label -> id for ``values``."""
    if not values:
        return {}
    key, column = _DIMENSIONS[table]
    names = sorted(values)
    target, label, identifier = (
        sql.Identifier("health", table), sql.Identifier(column), sql.Identifier(key)
    )
    # Only labels that are missing are offered: ON CONFLICT DO NOTHING would still consume an
    # identity value for each existing one.
    connection.execute(
        sql.SQL(
            "INSERT INTO {target} ({label}) SELECT v FROM unnest(%s::text[]) AS v"
            " WHERE NOT EXISTS (SELECT 1 FROM {target} d WHERE d.{label} = v)"
            " ON CONFLICT ({label}) DO NOTHING"
        ).format(target=target, label=label),
        (names,),
    )
    return dict(
        connection.execute(
            sql.SQL("SELECT {label}, {identifier} FROM {target} WHERE {label} = ANY(%s::text[])")
            .format(target=target, label=label, identifier=identifier),
            (names,),
        ).fetchall()
    )


def _local_day(start_at, start_offset, end_at, end_offset) -> date | None:
    row = {"start": projection.local_iso(start_at, start_offset)}
    if end_at is not None:
        row["end"] = projection.local_iso(end_at, end_offset)
    return snapshot_day(row)


# --------------------------------------------------------------------------- store


class SyncStore:
    """The Apple Health store of :class:`api.sync_store.SyncStore`, over PostgreSQL."""

    def __init__(
        self,
        pool: LocalPool,
        *,
        root_key: bytes,
        clock: Callable[[], datetime] | None = None,
    ):
        self._pool = pool
        self._cipher = AESGCM(derive_key(root_key, ARCHIVE_ENCRYPTION))
        self._archive_key = derive_key(root_key, ARCHIVE_IDENTITY)
        self._details = WorkoutDetails(root_key, self._archive_key)
        self._now = clock or (lambda: datetime.now(UTC))
        self._cache_lock = threading.Lock()
        self._projections: dict[tuple, tuple] = {}

    # ----------------------------------------------------------------- start-up

    def initialize(self, *, verify_key: bool = False) -> None:
        """Start-up verification (1.5): borrow one verified connection. Creates nothing.

        Every new pool connection is checked against the schema, the identity row and the
        ``store-key`` before use, so ``verify_key`` needs no extra work. Raises
        :class:`~api.localdb.contracts.LocalStorageUnavailable` with the reason code.
        """
        with self._pool.connection() as connection:
            connection.execute("SELECT 1")

    # ----------------------------------------------------------------- sealing

    def _seal(self, archive: _Archive) -> None:
        archive.content_key = digest(self._archive_key, archive.payload, "sha256")
        nonce = secrets.token_bytes(_NONCE_BYTES)
        archive.sealed = nonce + self._cipher.encrypt(nonce, archive.payload, archive.content_key)

    def _open(self, sealed: bytes, content_key: bytes) -> bytes:
        sealed, content_key = bytes(sealed), bytes(content_key)
        return self._cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], content_key)

    # ----------------------------------------------------------------- writes

    def save(self, provider: str, records: list[dict], *, daily_totals: bool = False) -> dict:
        """Store one upload and report what was received, newly stored and usable."""
        return self.store_upload(provider, records, daily_totals=daily_totals)

    def store_upload(
        self,
        provider: str,
        records: list[dict],
        *,
        daily_totals: bool = False,
        received_at: datetime | None = None,
        spooled: bool = False,
    ) -> dict:
        """``save`` with the receipt time and spool flag a replayed upload carries (1.4)."""
        upload = parse_upload(provider, records, daily_totals=daily_totals)
        received_at = received_at or self._now()
        if received_at.utcoffset() is None:
            raise ValueError("The receipt time must be offset-aware.")
        # Seal every original before taking the write lock, so a large upload holds it briefly.
        for archive in upload.archives:
            self._seal(archive)
        # Derived and sealed outside the lock too (TRAINING_WORKOUTS.md M5).
        details = self._details.prepare(
            (w.external_id, w.content_hash, upload.archives[w.archive].content_key,
             upload.archives[w.archive].detail)
            for w in upload.workouts
            if upload.provider == "apple" and w.archive is not None
        )
        result = {
            "received": upload.received,
            "stored": 0,
            "projected": upload.projected,
            "unprojected": upload.unprojected,
        }
        with self._pool.transaction(write=True, lock="sync") as connection:
            batch_id = connection.execute(
                _NEW_BATCH,
                {
                    "provider": upload.provider_id,
                    "route": upload.route,
                    "received_at": received_at,
                    "received": upload.received,
                    "projected": upload.projected,
                    "unprojected": upload.unprojected,
                    "spooled": spooled,
                },
            ).fetchone()[0]
            archived = self._write_archive(connection, batch_id, upload)
            samples = self._write_samples(connection, batch_id, upload)
            sleep = self._write_sleep(connection, batch_id, upload)
            workouts, conflicts, _ = self._write_workouts(connection, batch_id, upload)
            self._store_workout_details(connection, details)
            labels = self._write_labels(connection, batch_id, upload.labels, positive=True)
            stored = archived if upload.archives else samples + sleep + workouts
            connection.execute(
                _FINISH_BATCH,
                {
                    "batch": batch_id,
                    "stored": stored,
                    "conflicts": len(conflicts),
                    "samples": samples,
                    "sleep": sleep,
                    "workouts": workouts,
                    "archive": archived,
                    "labels": labels,
                },
            )
        result["stored"] = stored
        if conflicts:
            result["conflicts"] = len(conflicts)
        return result

    def _write_archive(self, connection, batch_id: int, upload: Upload) -> int:
        if not upload.archives:
            return 0
        _copy(
            connection,
            "upload_archive",
            [
                (a.order, a.section, a.start_at, a.start_offset, a.content_key, a.sealed)
                for a in upload.archives
            ],
        )
        return connection.execute(_INSERT_ARCHIVE, {"batch": batch_id}).fetchone()[0]

    def _write_samples(self, connection, batch_id: int, upload: Upload) -> int:
        samples = upload.samples
        if not samples:
            return 0
        metrics = _dimension(connection, "metric", {s.name for s in samples})
        units = _dimension(connection, "unit", {s.unit for s in samples})
        sources = _dimension(connection, "source", {s.source for s in samples if s.source})
        _copy(
            connection,
            "upload_sample",
            [
                (
                    s.order, metrics[s.name], units[s.unit], sources.get(s.source), s.start_at,
                    s.start_offset, s.end_at, s.end_offset, s.value, s.minimum, s.maximum, s.key,
                )
                for s in samples
            ],
        )
        return connection.execute(
            _INSERT_SAMPLES, {"batch": batch_id, "provider": upload.provider_id}
        ).fetchone()[0]

    def _write_sleep(self, connection, batch_id: int, upload: Upload) -> int:
        segments = upload.segments
        if not segments:
            return 0
        sources = _dimension(connection, "source", {s.source for s in segments if s.source})
        _copy(
            connection,
            "upload_sleep",
            [
                (
                    s.order, s.stage, sources.get(s.source), s.start_at, s.start_offset,
                    s.end_at, s.end_offset, s.key,
                )
                for s in segments
            ],
        )
        return connection.execute(
            _INSERT_SLEEP, {"batch": batch_id, "provider": upload.provider_id}
        ).fetchone()[0]

    def _write_workouts(
        self, connection, batch_id: int, upload: Upload
    ) -> tuple[int, set[str], dict[str, int]]:
        """Insert new workouts; return (new count, conflicting IDs, external ID -> workout_id).

        Occurrences are judged in batch order, as the SQLite store does one by one: the first
        occurrence of an unknown ID is saved, and every other occurrence whose content differs
        from the saved summary is a conflict.
        """
        workouts = upload.workouts
        if not workouts:
            return 0, set(), {}
        first: dict[str, _Workout] = {}
        for workout in workouts:
            first.setdefault(workout.external_id, workout)
        sources = _dimension(connection, "source", {w.source for w in workouts if w.source})
        _copy(
            connection,
            "upload_workout",
            [
                (
                    w.order, w.external_id, w.name, sources.get(w.source), w.start_at,
                    w.start_offset, w.end_at, w.end_offset, w.duration, w.content_hash,
                    upload.archives[w.archive].content_key if w.archive is not None else None,
                )
                for w in first.values()
            ],
        )
        provider = upload.provider_id
        inserted = {
            external_id
            for (external_id,) in connection.execute(
                _INSERT_WORKOUTS, {"batch": batch_id, "provider": provider}
            )
        }
        saved: dict[str, tuple[int, bytes]] = {
            external_id: (workout_id, bytes(content_hash))
            for external_id, workout_id, content_hash in connection.execute(
                _SAVED_WORKOUTS, (provider, sorted(first))
            )
        }
        conflicts = {
            w.external_id
            for w in workouts
            if not (w.external_id in inserted and first[w.external_id] is w)
            and w.content_hash != saved[w.external_id][1]
        }
        if conflicts and upload.provider == "apple":
            connection.execute(
                _ADD_CONFLICTS,
                {"batch": batch_id, "workouts": sorted(saved[key][0] for key in conflicts)},
            )
        return len(inserted), conflicts, {key: value[0] for key, value in saved.items()}

    def _store_workout_details(self, connection, details: list[PreparedDetail]) -> None:
        """Store the batch's derived details (TRAINING_WORKOUTS.md 2.3, migration ``0007``).

        A detail is kept only for a workout saved with the same content; the most complete
        original wins, and on a tie the earlier one stays unless it is of an older derivation.
        """
        self._details.store(connection, details)

    def _labelled(self, connection, keys: list[bytes]) -> dict[bytes, tuple]:
        return {
            bytes(row[0]): row[1:]
            for row in connection.execute(_LABELLED, (keys,)).fetchall()
        }

    def _write_labels(
        self, connection, batch_id: int, labels: list[tuple[bytes, str]], *, positive: bool
    ) -> int:
        """Label stored samples as daily totals. Each keeps the first rank it was given."""
        if not labels:
            return 0
        stored = self._labelled(connection, [key for key, _ in labels])
        if len(stored) != len({key for key, _ in labels}):
            raise ValueError("An Apple daily total is missing from the store.")
        new = [(key, target) for key, target in labels if stored[key][5] is None]
        if not new:
            return 0
        (edge,) = connection.execute(_HIGHEST_RANK if positive else _LOWEST_RANK).fetchone()
        step = 1 if positive else -1
        rows = []
        for index, (key, target) in enumerate(new, start=1):
            sample_id, start_at, start_offset, end_at, end_offset, _ = stored[key]
            day = _local_day(start_at, start_offset, end_at, end_offset)
            rows.append((edge + step * index, sample_id, batch_id, day, target))
        with connection.cursor() as cursor:
            cursor.executemany(_INSERT_LABEL, rows)
        return len(rows)

    def mark_daily_totals(self, records: list[dict], *, dry_run: bool = False) -> int:
        """Label stored Apple readings as daily totals, below every existing label.

        Every reading must already be stored. Returns how many labels are (or would be) new.
        """
        labels = daily_total_labels(records)
        keys = [key for key, _ in labels]
        if dry_run:
            with self._pool.transaction(snapshot=True) as connection:
                stored = self._labelled(connection, keys)
            if len(stored) != len(keys):
                raise ValueError("An Apple daily total is missing from the store.")
            return sum(stored[key][5] is None for key in keys)
        with self._pool.transaction(write=True, lock="sync") as connection:
            stored = self._labelled(connection, keys)
            if len(stored) != len(keys):
                raise ValueError("An Apple daily total is missing from the store.")
            # As the SQLite store: new labels in key order, each one below the last.
            new = sorted((key, target) for key, target in labels if stored[key][5] is None)
            if not new:
                return 0
            batch_id = connection.execute(
                _NEW_BATCH,
                {
                    "provider": PROVIDERS["apple"],
                    "route": "backfill",
                    "received_at": self._now(),
                    "received": len(keys),
                    "projected": 0,
                    "unprojected": 0,
                    "spooled": False,
                },
            ).fetchone()[0]
            added = self._write_labels(connection, batch_id, new, positive=False)
            connection.execute(
                _FINISH_BATCH,
                {
                    "batch": batch_id, "stored": added, "conflicts": 0, "samples": 0,
                    "sleep": 0, "workouts": 0, "archive": 0, "labels": added,
                },
            )
        return added

    # ----------------------------------------------------------------- reads

    def export_details(self, section: str) -> Iterator[bytes]:
        """Yield one section's originals as JSON lines, oldest first (4.3 streaming)."""
        if section not in SECTIONS:
            return
        with self._pool.transaction(snapshot=True) as connection, connection.cursor(
            name="phi_export_details"
        ) as cursor:
            cursor.itersize = EXPORT_FETCH_ROWS
            cursor.execute(_EXPORT, (section,))
            for content_key, sealed in cursor:
                row = json.loads(self._open(sealed, content_key))
                yield _encoded({"name": row["name"], "detail": row["detail"]}) + b"\n"

    def status(
        self,
        timezone: ZoneInfo | None = None,
        day: date | None = None,
        *,
        require_interval_consistency: bool = False,
        include_metric_trend: bool = False,
        now: datetime | None = None,
    ) -> dict:
        zone = timezone or ZoneInfo("UTC")
        moment = (now or self._now()).astimezone(UTC)
        selected = day or moment.astimezone(zone).date()
        key = (str(zone), selected, require_interval_consistency, include_metric_trend)
        with self._pool.transaction(snapshot=True) as connection:
            cached = self._projection(
                connection,
                moment,
                key,
                zone=zone,
                day=selected,
                require_interval_consistency=require_interval_consistency,
                include_metric_trend=include_metric_trend,
            )
            metadata = projection.upload_metadata(connection)
            unmapped = self._unmapped_count(connection)
        # Callers add to the result, so the cached projection is never handed out.
        status = deepcopy(cached)
        metric_trend = status.pop("metric_trend", None)
        status.update(metadata)
        # A count only, as with SQLite; the names stay inside the sealed workout details.
        status["unmapped_workout_names"] = unmapped
        if metric_trend is not None:
            status["metric_trend"] = metric_trend
        return status

    def _projection(self, connection, moment: datetime, key: tuple, **options) -> dict:
        """The projection for this database state, rebuilt only after a change (Q0)."""
        version = projection.change_token(connection)
        with self._cache_lock:
            cached = self._projections.get(key)
        if cached is not None:
            cached_version, valid_from, valid_until, result = cached
            if (
                cached_version == version
                and (valid_from is None or moment >= valid_from)
                and (valid_until is None or moment < valid_until)
            ):
                return result
        result, valid_from, valid_until = projection.project(connection, moment=moment, **options)
        with self._cache_lock:
            self._projections.pop(key, None)
            self._projections[key] = (version, valid_from, valid_until, result)
            while len(self._projections) > _MAX_CACHED_PROJECTIONS:
                del self._projections[next(iter(self._projections))]
        return result

    def _unmapped_count(self, connection) -> int:
        """Derived workouts whose activity name is outside the icon table (a count only)."""
        return self._details.unmapped_count(connection)

    # ----------------------------------------------------------------- workouts (0007)

    def list_workouts(
        self,
        cursor: str | None = None,
        limit: int = 30,
        timezone: ZoneInfo | None = None,
    ) -> dict:
        """List saved Apple workouts newest first, without any route data (3.1).

        Decrypts only the summaries of the requested page; archived originals are never read.
        A bad cursor or limit raises ValueError.
        """
        with self._pool.transaction(snapshot=True) as connection:
            return self._details.list_workouts(connection, cursor, limit, timezone)

    def workout_detail(self, ref: object, timezone: ZoneInfo | None = None) -> dict | None:
        """One workout's summary and detail, or None for a malformed or unknown ref.

        Raises :class:`api.sync_store.UnreadableWorkoutDetail` when its sealed row does not open.
        """
        with self._pool.transaction(snapshot=True) as connection:
            return self._details.workout_detail(connection, ref, timezone)

    def activity_history(self, timezone: ZoneInfo, through: date, *, days: int | None = None):
        """Goal-planning history (``api.goal_planning.ActivityHistory``) for ``days`` days.

        The same result as ``goal_planning.load_history`` over the SQLite store (STORAGE-10b).
        """
        from ..goal_planning import ENERGY_WINDOW_DAYS
        from .history import load_history

        return load_history(
            self._pool, timezone, through, days=ENERGY_WINDOW_DAYS if days is None else days
        )

    def daily_history(self, timezone: ZoneInfo, first: date, last: date) -> list[dict]:
        """One row per local day from ``first`` to ``last`` (HEALTH_PAGE_AND_CHAT.md 2.3).

        The rows of ``api.sync_store.SyncStore.daily_history`` from one read-only snapshot
        (HEALTH-02, :func:`api.localdb.history.daily_history`); ValueError for a bad window.
        """
        from .history import daily_history

        cache = self.__dict__.setdefault("_daily_history_cache", {})
        return daily_history(self._pool, timezone, first, last, cache=cache, lock=self._cache_lock)

    def metric_history(self, family: str, timezone: ZoneInfo, first: date, last: date) -> dict:
        """One vitals family from ``first`` to ``last`` (HEALTH_RECORD_EXTENSIONS.md 4.4).

        The payload of ``api.sync_store.SyncStore.metric_history``, built by the unchanged
        ``apple_metric_history`` module from rows narrowed in SQL (EXT-06,
        :func:`api.localdb.metric_history.metric_history`). At most 366 days; ValueError for an
        unknown family or a bad window.
        """
        from .metric_history import metric_history

        cache = self.__dict__.setdefault("_metric_history_cache", {})
        return metric_history(
            self._pool, family, timezone, first, last, cache=cache, lock=self._cache_lock
        )

    def metric_units(self) -> dict:
        """Units diagnostics (4.4): received names, unit labels and counts only, never values."""
        from .metric_history import metric_units

        cache = self.__dict__.setdefault("_metric_units_cache", {})
        return metric_units(self._pool, cache=cache, lock=self._cache_lock)

    def source_labels(self) -> frozenset[str]:
        """Every device and source name of ``health.source`` (ASK_ME.md 4.4, ASKME-04).

        For the Ask me identifier scan only; never sent anywhere. Empty when none is recorded.
        A database that cannot be read raises a storage error instead of returning an empty
        set, so "none recorded" and "could not read" stay apart (M2).
        """
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute("SELECT label FROM health.source").fetchall()
        return frozenset(label for (label,) in rows)

    def workout_exists(self, ref: object) -> bool:
        """Whether a ref names a saved Apple workout, without opening any workout detail.

        For the page route, which needs only this to choose its policy.
        """
        with self._pool.transaction(snapshot=True) as connection:
            return self._details.workout_exists(connection, ref)

    def backfill_workout_details(self, *, apply: bool = False) -> dict:
        """Derive details for archived workouts that lack a current one (2.3 L5, 2.8).

        The counts of the SQLite backfill: scanned = derived + skipped_current + summary_only +
        failed. A dry run writes nothing. With ``apply`` each workout is written in its own
        short transaction under the ``sync`` lock, after deriving outside it, so an
        interruption leaves only complete rows and a rerun resumes. A failure on one original
        is counted by exception class and the run continues; storage errors stop the run.
        """
        outcomes: Counter = Counter()
        failures: Counter = Counter()
        chosen: dict[int, list[int]] = {}
        with self._pool.transaction(snapshot=True) as connection:
            complete = self._details.complete_ids(connection, DERIVATION_VERSION)
            archive_ids = [
                archive_id
                for (archive_id,) in connection.execute(
                    "SELECT archive_id FROM health.apple_archive_record"
                    " WHERE section = 'workouts' ORDER BY archive_id"
                )
            ]
        for archive_id in archive_ids:
            outcomes["scanned"] += 1
            try:
                outcome = self._backfill_one(archive_id, complete, chosen, apply)
            except LocalStorageError:
                raise
            except Exception as error:  # noqa: BLE001 - counted by class name, never shown
                outcome = "failed"
                failures[type(error).__name__] += 1
            outcomes[outcome] += 1
        return {
            "scanned": outcomes["scanned"],
            "derived": outcomes["derived"],
            "skipped_current": outcomes["skipped_current"],
            "summary_only": outcomes["summary_only"],
            "failed": outcomes["failed"],
            "failed_kinds": dict(sorted(failures.items())),
            "applied": apply,
        }

    def _backfill_one(self, archive_id: int, complete: set, chosen: dict, apply: bool) -> str:
        """Handle one archived original; return the count it belongs to.

        As the SQLite backfill: ``complete`` holds workouts whose stored row is current, opens
        and cannot be bettered; only those are skipped without deriving. Any other original is
        derived and kept only if it beats the stored row by the 2.3 rule, so a tie keeps the
        stored row and a row whose summary or detail does not open is replaced.
        """
        with self._pool.transaction(snapshot=True) as connection:
            found = connection.execute(
                "SELECT content_key, payload_enc FROM health.apple_archive_record"
                " WHERE archive_id = %s",
                (archive_id,),
            ).fetchone()
            if found is None:
                return "summary_only"
            original = json.loads(self._open(found[1], found[0]))["detail"]
            try:
                record = _clean(_export_workout(original))
                content_hash = _content_hash("apple", record)
            except (ValueError, OverflowError):
                return "summary_only"  # a Version 1 or unusable original
            saved = connection.execute(_SAVED_WORKOUTS, (PROVIDERS["apple"], [record["id"]]))
            saved = saved.fetchone()
        if saved is None:
            return "summary_only"
        _, workout_id, stored_hash = saved
        if workout_id in complete:
            return "skipped_current"
        if bytes(stored_hash) != content_hash:
            # A resend that conflicts with the saved workout: never used (2.3).
            return "summary_only"
        ref = self._details.ref("apple", record["id"])
        sealed = self._details.seal(original, ref, quiet=False)
        if sealed is None:
            return "summary_only"
        detail = PreparedDetail(record["id"], content_hash, b"", ref, *sealed)
        previous = chosen.get(workout_id)
        if previous is not None and detail.completeness <= previous:
            return "skipped_current"  # the earlier, at least as complete original stays
        if apply:
            # Derived before the lock; the saved workout and the stored row are compared
            # inside it, so a row an upload wrote meanwhile counts.
            with self._pool.transaction(write=True, lock="sync") as connection:
                row = connection.execute(
                    "SELECT content_hash FROM health.workout WHERE workout_id = %s",
                    (workout_id,),
                ).fetchone()
                if row is None or bytes(row[0]) != content_hash:
                    return "summary_only"  # the saved workout changed after the first check
                written = self._details.keep_better(
                    connection, workout_id, archive_id, detail, verify_detail=True
                )
            if not written:
                return "skipped_current"
        else:
            with self._pool.transaction(snapshot=True) as connection:
                stored = self._details.stored_rank(connection, workout_id, verify_detail=True)
            if stored is not None and (detail.completeness, detail.version) <= stored:
                return "skipped_current"
        chosen[workout_id] = detail.completeness
        return "derived"

    # ----------------------------------------------------------------- vitals backfill (EXT-06)

    def backfill_derived_metrics(self, *, apply: bool = False, progress=None) -> dict:
        """Derive blood-pressure and sleep-stage records from archived originals (4.5).

        The counts and rules of ``api.sync_store.SyncStore.backfill_derived_metrics``: each
        archived ``metrics`` original is opened, a ``blood_pressure`` sample or a
        ``sleep_analysis`` daily summary is rebuilt with the parser's own code
        (``apple_metric_history.derived_vitals``), and each derived record gets the normal
        identity (``dedupe_key``), so one already stored, or derived twice, is stored once.

        Originals are read ``VITALS_BACKFILL_BATCH`` at a time in ``archive_id`` order
        (``apple_archive_section``). A dry run writes nothing. With ``apply``, each batch's new
        records are written in one short transaction under the ``sync`` lock as an
        ``upload_batch`` with route ``backfill``, through the upload's own insert (so
        ``sample_stat`` and the change token follow); ``last_upload`` ignores that route. A
        failure on one original is counted by exception class and the run goes on; storage
        errors stop it. Counts only.
        """
        from .. import sync_store as sqlite_store
        from ..apple_metric_history import derived_vitals

        counts: Counter = Counter()
        failures: Counter = Counter()
        seen: set[bytes] = set()

        def report() -> dict:
            return {
                "scanned": counts["scanned"],
                "matched": counts["matched"],
                "derived_records": counts["derived_records"],
                "already_present": counts["already_present"],
                "unusable": counts["unusable"],
                "failed": counts["failed"],
                "failed_kinds": dict(sorted(failures.items())),
                "applied": apply,
            }

        after = 0
        while True:
            pending: list[_Sample] = []
            with self._pool.transaction(snapshot=True) as connection:
                originals = connection.execute(
                    _METRIC_ORIGINALS, (after, sqlite_store.VITALS_BACKFILL_BATCH)
                ).fetchall()
                for _, content_key, sealed in originals:
                    counts["scanned"] += 1
                    try:
                        pending.extend(
                            self._vitals_samples(
                                connection, derived_vitals, content_key, sealed, counts, seen
                            )
                        )
                    except (LocalStorageError, psycopg.Error):
                        raise
                    except Exception as error:  # noqa: BLE001 - counted by class, never shown
                        counts["failed"] += 1
                        failures[type(error).__name__] += 1
                    if (
                        progress is not None
                        and counts["scanned"] % sqlite_store.VITALS_PROGRESS_EVERY == 0
                    ):
                        progress(report())
            if not originals:
                break
            after = originals[-1][0]
            if not pending:
                continue
            if not apply:
                counts["derived_records"] += len(pending)
                continue
            inserted = self._write_vitals(pending)
            # A record an upload stored meanwhile is already present, not derived.
            counts["derived_records"] += inserted
            counts["already_present"] += len(pending) - inserted
        return report()

    def _vitals_samples(
        self, connection, derived_vitals, content_key, sealed, counts: Counter, seen: set
    ) -> list[_Sample]:
        """The derivable samples of one archived original that are not stored or seen yet."""
        records = derived_vitals(json.loads(self._open(sealed, content_key)))
        if records is None:
            return []
        counts["matched"] += 1
        if not records:
            counts["unusable"] += 1
            return []
        samples = [_metric(0, "apple", _clean(record)) for record in records]
        stored = {
            bytes(key)
            for (key,) in connection.execute(_STORED_KEYS, ([sample.key for sample in samples],))
        }
        new = []
        for sample in samples:
            if sample.key in seen or sample.key in stored:
                counts["already_present"] += 1
                continue
            seen.add(sample.key)
            new.append(sample)
        return new

    def _write_vitals(self, pending: list[_Sample]) -> int:
        """Insert derived samples as one ``backfill`` batch; returns how many were new."""
        for order, sample in enumerate(pending):
            sample.order = order  # insertion order is arrival order, as SQLite's rowid
        upload = Upload(
            provider="apple",
            route="backfill",
            received=len(pending),
            projected=len(pending),
            unprojected=0,
            samples=pending,
        )
        with self._pool.transaction(write=True, lock="sync") as connection:
            batch_id = connection.execute(
                _NEW_BATCH,
                {
                    "provider": PROVIDERS["apple"],
                    "route": "backfill",
                    "received_at": self._now(),
                    "received": len(pending),
                    "projected": len(pending),
                    "unprojected": 0,
                    "spooled": False,
                },
            ).fetchone()[0]
            inserted = self._write_samples(connection, batch_id, upload)
            connection.execute(
                _FINISH_BATCH,
                {
                    "batch": batch_id, "stored": inserted, "conflicts": 0, "samples": inserted,
                    "sleep": 0, "workouts": 0, "archive": 0, "labels": 0,
                },
            )
        return inserted
