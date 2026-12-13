"""Encrypted local storage and conservative activity reconciliation."""

import base64
import json
import re
import secrets
import sqlite3
import threading
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import closing, suppress
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .apple_auto_export_payload import _workout
from .apple_full_export import SECTIONS, projection_counts
from .apple_metric_history import (
    derived_vitals,
    metric_history_payload,
    metric_units_payload,
    validate_window,
)
from .health_overview import (
    _SLEEP_MARGIN,
    ASLEEP,
    FUTURE_TOLERANCE,
    HEIGHT,
    KIND_FOR_NAME,
    WEIGHT,
    HealthOverview,
    instant,
    snapshot_day,
)
from .workout_detail import DERIVATION_VERSION, activity_for, derive

_TREND_METRICS = frozenset(
    {
        "resting_heart_rate",
        "heart_rate_variability",
        "heart_rate_variability_sdnn",
        "hrv",
        "hrv_sdnn",
        "vo2_max",
        "cardio_recovery",
        "heart_rate_recovery_one_minute",
        "heart_rate_recovery",
        "heart_rate",
        "blood_oxygen_saturation",
        "oxygen_saturation",
        "blood_oxygen",
        "respiratory_rate",
    }
)
# Sampled many times a day, so one reading does not describe the day.
_MEAN_TREND_METRICS = frozenset(
    {
        "heart_rate",
        "blood_oxygen_saturation",
        "oxygen_saturation",
        "blood_oxygen",
        "respiratory_rate",
    }
)
_MAX_TREND_ECG_RECORDS = 256
_MAX_TREND_ECG_BYTES = 8 * 1024 * 1024
_READ_TIMEOUT_SECONDS = 5
_WRITE_TIMEOUT_SECONDS = 30
_MAX_CACHED_PROJECTIONS = 16
# The days one `status` projection reports (its 7-day trend ending on the reporting day).
_STATUS_WINDOW_DAYS = 7
_STATUS_METADATA = (
    "last_upload",
    "last_upload_result",
    "workout_conflicts",
    "workout_conflict_ids",
)
# Workout details (TRAINING_WORKOUTS.md 2.3, ADR-017).
MAX_DETAIL_JSON_BYTES = 4 * 1024 * 1024
_WORKOUT_REF = re.compile(r"[0-9a-f]{32}")
_MAX_CURSOR_LENGTH = 200
_WORKOUT_PAGE = (1, 100)
# `records` already holds the name and source, so the sealed summary leaves them out. Other
# free text is placed in the detail by `derive` (L8).
_RECORD_TEXT = ("name", "source")
_DETAIL_KEYS = frozenset(
    {
        "series",
        "route",
        "splits",
        "segments",
        "laps",
        "events",
        "text",
        "unit_labels",
        "truncated",
        "dropped",
    }
)
_IDENTITY_FIELDS = (
    "activity",
    "name",
    "location",
    "start",
    "end",
    "duration_seconds",
    "elapsed_seconds",
    "source",
)
_BACKFILL_MARKER = "workout_detail_backfill"
_DETAIL_FORMAT = "Health Auto Export workout, version 2"
# Daily history (HEALTH_PAGE_AND_CHAT.md 2.3).
MAX_HISTORY_DAYS = 400
_HISTORY_CHUNK_DAYS = 7
_HISTORY_SLEEP_MARGIN = timedelta(days=2)
_MAX_CACHED_HISTORIES = 8
_HISTORY_METRICS = (
    "steps",
    "active_energy_kcal",
    "exercise_minutes",
    "distance_km",
    "basal_energy_kcal",
)
# Apple vitals history and backfill (HEALTH_RECORD_EXTENSIONS.md 4.4 and 4.5).
_MAX_CACHED_METRIC_HISTORIES = 8
VITALS_BACKFILL_BATCH = 500
VITALS_PROGRESS_EVERY = 100_000


def _completeness(detail: dict) -> list[int]:
    """Rank an original: a route first, then any series, then splits, laps and events (2.3)."""
    series = detail.get("series") or {}
    return [
        int(detail.get("route") is not None),
        int(any(entry and entry.get("points") for entry in series.values())),
        int(any(detail.get(name) for name in ("splits", "segments", "laps", "events"))),
    ]


class UnreadableWorkoutDetail(InvalidTag):
    """A sealed workout row that is over the cap, truncated or off contract (L7).

    It is an InvalidTag, so the dashboard answers 503 "Local storage unavailable".
    """


def _inflate(blob: bytes) -> bytes:
    """Decompress a detail, refusing anything that would expand beyond the cap (L7)."""
    inflater = zlib.decompressobj()
    try:
        data = inflater.decompress(blob, MAX_DETAIL_JSON_BYTES)
    except zlib.error:
        raise UnreadableWorkoutDetail from None
    if inflater.unconsumed_tail or not inflater.eof:
        raise UnreadableWorkoutDetail
    return data


def encode_workout_cursor(start: datetime, ref: str) -> str:
    raw = json.dumps([start.astimezone(UTC).isoformat(), ref], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_workout_cursor(cursor: str) -> tuple[datetime, str]:
    """Read a list cursor. Anything malformed raises ValueError."""
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= _MAX_CURSOR_LENGTH:
            raise ValueError
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        start, ref = json.loads(raw.decode())
        if not isinstance(start, str) or not isinstance(ref, str) or not _WORKOUT_REF.fullmatch(ref):
            raise ValueError
        moment = datetime.fromisoformat(start)
        if moment.tzinfo is None:
            raise ValueError
        return moment.astimezone(UTC), ref
    except (ValueError, TypeError, UnicodeDecodeError, OverflowError):
        raise ValueError("Invalid workout cursor.") from None


def _encoded(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def _sport(value: str) -> str:
    normalized = value.strip().casefold()
    return {
        "biking": "cycling",
        "bike": "cycling",
        "ride": "cycling",
        "run": "running",
        "walk": "walking",
        "swim": "swimming",
        "hike": "hiking",
    }.get(normalized, normalized)


def workout_counts(records: list[dict]) -> dict:
    apple = sorted(
        (_instant(item["start"]).timestamp(), item["id"], item)
        for item in records
        if item["provider"] == "apple"
    )
    strava = [item for item in records if item["provider"] == "strava"]
    starts = [start for start, _, _ in apple]
    edges: dict[str, list[str]] = {}
    strong: set[tuple[str, str]] = set()
    for other in strava:
        start = _instant(other["start"]).timestamp()
        end = _instant(other["end"]).timestamp()
        lower, upper = bisect_left(starts, start - 120), bisect_right(starts, start + 120)
        for candidate_start, candidate_id, candidate in apple[lower:upper]:
            if _sport(other["name"]) != _sport(candidate["name"]):
                continue
            candidate_end = _instant(candidate["end"]).timestamp()
            end_gap = abs(end - candidate_end)
            if end_gap > 120:
                continue
            overlap = min(end, candidate_end) - max(start, candidate_start)
            if overlap < 0.8 * min(end - start, candidate_end - candidate_start):
                continue
            edges.setdefault(other["id"], []).append(candidate_id)
            duration_gap = abs(other["duration_seconds"] - candidate["duration_seconds"])
            if max(abs(start - candidate_start), end_gap, duration_gap) <= 5:
                strong.add((other["id"], candidate_id))
    apple_edges = Counter(candidate for matches in edges.values() for candidate in matches)
    linked = sum(
        len(matches) == 1 and apple_edges[matches[0]] == 1 and (item_id, matches[0]) in strong
        for item_id, matches in edges.items()
    )
    return {
        "apple": len(apple),
        "strava": len(strava),
        "linked": linked,
        "possible": len(edges) - linked,
        "unique": len(apple) + len(strava) - linked,
    }


def _trend_reading(name: str, readings: dict) -> dict:
    """Describe one metric for one day: the mean of intraday samples, otherwise the last value."""
    latest = readings["latest"]
    reading = {field: latest[field] for field in ("start", "value", "unit")}
    if name in _MEAN_TREND_METRICS:
        # Average only readings that share the latest reading's unit.
        total, count = readings["sums"][latest["unit"]]
        reading["value"] = round(total / count, 1)
        reading["aggregate"] = "mean"
    return reading


_UNREAD = object()


class _RecordScan:
    """What one pass over `records` yields for `status` (see `SyncStore._scan_records`)."""

    def __init__(self, metric_history: dict | None):
        self.counts: Counter = Counter()
        self.sections: dict = {}
        self.latest: dict = {}
        self.workouts: list = []
        self.metric_history = metric_history
        self.workouts_by_day: Counter = Counter()
        self.newest_included: datetime | None = None
        self.earliest_excluded: datetime | None = None
        self.recent: list | None = None
        self.ecgs_by_day = _UNREAD


# `_RangeOverview.add` takes over HealthOverview.add's activity branch only because no
# activity name is also a weight, height or sleep-summary name (the branches before it).
_ACTIVITY_NAMES_DISJOINT = not set(KIND_FOR_NAME) & (WEIGHT | HEIGHT | {"sleep_total"})


class _RangeOverview(HealthOverview):
    """One `HealthOverview` over many days whose `window(day)` answers as the overview of that
    day's own `window` days would, after one pass over the rows (CONT-17-FIX).

    A day's activity state does not depend on the other days of an overview: a reading reaches
    each day whose bounds it overlaps (the same test as `HealthOverview.add`; the candidate days
    are found by bisection instead of a loop over every day), and a snapshot or a sleep summary
    reaches the day it names. Weight and height do not depend on the days at all. Only asleep
    segments do (a window keeps those near it, and sessions are formed from them), so `window`
    keeps exactly the segments that window's own overview would have kept.
    """

    def __init__(
        self,
        first: date,
        last: date,
        zone: ZoneInfo,
        *,
        window: int,
        require_interval_consistency: bool,
        now: datetime,
    ):
        lowest = max(date.min.toordinal() + 1, first.toordinal() - window + 1)
        super().__init__(
            last,
            zone,
            days=last.toordinal() - lowest + 1,
            require_interval_consistency=require_interval_consistency,
            now=now,
        )
        self._window = window
        self._starts = [entry.start for entry in self.days]
        self._indexed = _ACTIVITY_NAMES_DISJOINT and all(
            before.start < before.end == after.start
            for before, after in zip(self.days, self.days[1:], strict=False)
        )
        self._sleep_index: dict | None = None

    def add(self, row: dict, *, daily_snapshot_order: int | None = None, order: int | None = None):
        if not self._indexed or row["kind"] == "sleep" or row.get("name") not in KIND_FOR_NAME:
            self._sleep_index = None
            super().add(row, daily_snapshot_order=daily_snapshot_order, order=order)
            return
        # HealthOverview.add's activity branch, visiting only the days the reading can overlap.
        self._added += 1
        start = instant(row["start"])
        if daily_snapshot_order is not None and (day := snapshot_day(row)) is not None:
            self._add_snapshot(row, day, daily_snapshot_order)
            return
        end = instant(row["end"]) if "end" in row else start
        # Days are contiguous and ordered: the day holding `start` is the first that can end
        # after it, and no day starting after `end` can overlap.
        lowest = max(bisect_right(self._starts, start) - 1, 0)
        for entry in self.days[lowest : bisect_right(self._starts, end)]:
            if start < entry.end and end >= entry.start:
                entry.add(row, start, end)

    def window(self, day: date) -> HealthOverview:
        """The overview `HealthOverview(day, zone, days=window)` fed the same rows would be."""
        view = HealthOverview(day, self.zone, days=self._window)
        view.latest_allowed = self.latest_allowed
        view.days = [self._by_day[entry.day] for entry in view.days]
        view._by_day = {entry.day: entry for entry in view.days}
        view.weight_by_day, view.height = self.weight_by_day, self.height
        view._sleep_summaries = {
            summary_day: summary
            for summary_day, summary in self._sleep_summaries.items()
            if summary_day in view._by_day
        }
        # The test HealthOverview._add_sleep_segment applies with the window's own bounds.
        low, high = view.days[0].start - _SLEEP_MARGIN, view.days[-1].end + _SLEEP_MARGIN
        view._sleep = {}
        for source, (starts, segments, longest) in self._sorted_sleep().items():
            # A segment ending after `low` starts after `low - longest`.
            candidates = segments[bisect_right(starts, low - longest) : bisect_left(starts, high)]
            kept = [(start, end) for start, end in candidates if end > low and start < high]
            if kept:
                view._sleep[source] = kept
        return view

    def _sorted_sleep(self) -> dict:
        # Session grouping sorts the segments, so their order in a window does not matter.
        if self._sleep_index is None:
            self._sleep_index = {}
            for source, segments in self._sleep.items():
                ordered = sorted(segments)
                longest = max(end - start for start, end in ordered)
                self._sleep_index[source] = ([start for start, _ in ordered], ordered, longest)
        return self._sleep_index


class SyncStore:
    def __init__(self, home: Path, *, root_key: bytes | None = None):
        self.path = home / "records.sqlite3"
        if root_key is None:
            root_key = (home / "store-key").read_bytes()
        self.cipher = AESGCM(digest(root_key, b"encryption", "sha256"))
        self.identity_key = digest(root_key, b"record identity", "sha256")
        self.content_key = digest(root_key, b"record content", "sha256")
        # Separate purpose labels, so no key is shared with the record cipher (2.3, L6).
        self.detail_cipher = AESGCM(digest(root_key, b"workout detail", "sha256"))
        self.ref_key = digest(root_key, b"workout ref", "sha256")
        self._cache_lock = threading.Lock()
        self._projections: dict[tuple, tuple] = {}
        self._ecg_starts_cache: tuple | None = None
        self._unmapped_cache: dict[tuple, bool] = {}

    def connect(self, *, timeout: float = _READ_TIMEOUT_SECONDS):
        return sqlite3.connect(self.path, timeout=timeout)

    def initialize(self, *, verify_key: bool = False):
        with suppress(FileExistsError):
            self.path.touch(mode=0o600, exist_ok=False)
        with closing(self.connect()) as connection, connection:
            if verify_key:
                connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS records "
                "(id BLOB PRIMARY KEY, fingerprint BLOB NOT NULL, data BLOB NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, data BLOB NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS apple_archive "
                "(id BLOB PRIMARY KEY, section BLOB NOT NULL, data BLOB NOT NULL)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS apple_section ON apple_archive(section)")
            self._create_daily_totals_table(connection)
            new_detail_table = not self._has_workout_detail_table(connection)
            self._create_workout_detail_table(connection)
            if verify_key:
                self._verify_store_key(connection)
            if new_detail_table and self._is_empty(connection):
                # A new, empty store has nothing to backfill, so a workout saved later without
                # a detail is `summary_only`, not `pending`. Existing stores are not touched.
                connection.execute(
                    "INSERT INTO metadata VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
                    self._sealed_metadata(_BACKFILL_MARKER, str(DERIVATION_VERSION)),
                )
        self._enable_write_ahead_log()

    @staticmethod
    def _is_empty(connection) -> bool:
        return all(
            connection.execute(query).fetchone() is None
            for query in ("SELECT 1 FROM records LIMIT 1", "SELECT 1 FROM apple_archive LIMIT 1")
        )

    def _enable_write_ahead_log(self):
        # With a write-ahead log, dashboard reads and an upload do not block each other. The
        # mode is recorded in the database file, changes no rows, and is a no-op once set.
        # A store that is busy, or on storage that cannot hold the log, keeps its current mode.
        with closing(self.connect()) as connection, suppress(sqlite3.OperationalError):
            connection.execute("PRAGMA journal_mode=WAL").fetchone()

    @staticmethod
    def _create_daily_totals_table(connection):
        connection.execute(
            "CREATE TABLE IF NOT EXISTS apple_daily_totals "
            "(sequence INTEGER PRIMARY KEY, record_id BLOB NOT NULL UNIQUE)"
        )

    @staticmethod
    def _create_workout_detail_table(connection):
        # One derived row per saved workout: `id` is the workout's `records.id`, `ref` its
        # public handle and `version` the derivation version. Summary and detail are sealed.
        connection.execute(
            "CREATE TABLE IF NOT EXISTS workout_detail "
            "(id BLOB PRIMARY KEY, ref BLOB NOT NULL UNIQUE CHECK (length(ref) = 16), "
            "version INTEGER NOT NULL, summary BLOB NOT NULL, detail BLOB NOT NULL)"
        )

    @staticmethod
    def _has_workout_detail_table(connection) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workout_detail'"
            ).fetchone()
            is not None
        )

    _KEY_VERIFIER = "store_key_verifier"
    _KEY_MARKER = b"personal health sync store v1"

    def _check_store_key(self, connection) -> bool:
        """Raise InvalidTag unless the key opens this store. Changes nothing.

        Returns whether the store already holds the key verifier.
        """
        name = self._KEY_VERIFIER
        existing = connection.execute(
            "SELECT data FROM metadata WHERE name = ?", (name,)
        ).fetchone()
        if existing is not None:
            if self.decrypt(existing[0], name.encode()) != self._KEY_MARKER:
                raise InvalidTag
            return True

        # A store from the legacy receiver may predate the verifier.
        for query in (
            "SELECT id, data FROM records LIMIT 1",
            "SELECT id, data FROM apple_archive LIMIT 1",
            "SELECT name, data FROM metadata LIMIT 1",
        ):
            row = connection.execute(query).fetchone()
            if row is not None:
                key, encrypted = row
                self.decrypt(encrypted, key.encode() if isinstance(key, str) else key)
        return False

    def _verify_store_key(self, connection):
        if self._check_store_key(connection):
            return
        name = self._KEY_VERIFIER
        connection.execute(
            "INSERT INTO metadata VALUES (?, ?)",
            (name, self.encrypt(self._KEY_MARKER, name.encode())),
        )

    def encrypt(self, value: bytes, associated: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self.cipher.encrypt(nonce, value, associated)

    def decrypt(self, value: bytes, associated: bytes) -> bytes:
        return self.cipher.decrypt(value[:12], value[12:], associated)

    def _section_key(self, section: str) -> bytes:
        return digest(self.identity_key, b"apple archive section:" + section.encode(), "sha256")

    def _record_key(self, provider: str, record: dict) -> bytes:
        identity = (
            [provider, "workout", record["id"]]
            if record["kind"] == "workout"
            else [
                provider,
                {
                    name: _instant(value).isoformat() if name in {"start", "end"} else value
                    for name, value in record.items()
                },
            ]
        )
        return digest(self.identity_key, _encoded(identity), "sha256")

    def _daily_total_keys(self, records: list[dict]) -> set[bytes]:
        by_metric_and_day = {}
        for record in records:
            if record["kind"] != "metric" or record["name"] not in KIND_FOR_NAME:
                continue
            period = (KIND_FOR_NAME[record["name"]], _instant(record["start"]))
            key = self._record_key("apple", record)
            if period in by_metric_and_day and by_metric_and_day[period] != key:
                raise ValueError("Conflicting Apple daily totals in one batch.")
            by_metric_and_day[period] = key
        if not by_metric_and_day:
            raise ValueError("No Apple daily totals in batch.")
        return set(by_metric_and_day.values())

    @staticmethod
    def _register_daily_totals(connection, keys: set[bytes]) -> int:
        return connection.executemany(
            "INSERT INTO apple_daily_totals (record_id) VALUES (?) ON CONFLICT(record_id) DO NOTHING",
            [(key,) for key in keys],
        ).rowcount

    @staticmethod
    def _register_backfilled_totals(connection, keys: set[bytes]) -> int:
        # A label added afterwards says nothing about when its reading was uploaded. It takes a
        # sequence below every existing label, so a total sent to the daily route still wins.
        (lowest,) = connection.execute("SELECT min(sequence) FROM apple_daily_totals").fetchone()
        sequence = min(lowest or 0, 0)
        added = 0
        for key in sorted(keys):
            if connection.execute(
                "INSERT INTO apple_daily_totals (sequence, record_id) VALUES (?, ?) "
                "ON CONFLICT(record_id) DO NOTHING",
                (sequence - 1, key),
            ).rowcount:
                sequence -= 1
                added += 1
        return added

    def mark_daily_totals(self, records: list[dict], *, dry_run: bool = False) -> int:
        """Register verified daily snapshots from an exact match to existing Apple records.

        A backfilled label ranks below every label already recorded, including a correction
        the daily route received for the same metric and day.
        """
        keys = self._daily_total_keys(records)
        mode = "ro" if dry_run else "rw"
        database = f"{self.path.resolve().as_uri()}?mode={mode}"
        timeout = _READ_TIMEOUT_SECONDS if dry_run else _WRITE_TIMEOUT_SECONDS
        with closing(sqlite3.connect(database, uri=True, timeout=timeout)) as connection, connection:
            connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            for key in keys:
                if connection.execute("SELECT 1 FROM records WHERE id = ?", (key,)).fetchone() is None:
                    raise ValueError("An Apple daily total is missing from the store.")
            if dry_run:
                table_exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'apple_daily_totals'"
                ).fetchone()
                if not table_exists:
                    return len(keys)
                return sum(
                    connection.execute(
                        "SELECT 1 FROM apple_daily_totals WHERE record_id = ?", (key,)
                    ).fetchone()
                    is None
                    for key in keys
                )
            self._create_daily_totals_table(connection)
            return self._register_backfilled_totals(connection, keys)

    def _sealed_metadata(self, name: str, value: str) -> tuple[str, bytes]:
        return name, self.encrypt(value.encode(), name.encode())

    def _add_workout_conflicts(self, connection, keys: set[bytes]) -> None:
        name = "workout_conflict_ids"
        existing = connection.execute(
            "SELECT data FROM metadata WHERE name = ?", (name,)
        ).fetchone()
        known = set(json.loads(self.decrypt(existing[0], name.encode()))) if existing else set()
        combined = known | {key.hex() for key in keys}
        if combined != known:
            connection.execute(
                "INSERT INTO metadata VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET data=excluded.data",
                self._sealed_metadata(name, json.dumps(sorted(combined))),
            )

    def _fingerprint(self, provider: str, record: dict) -> bytes:
        canonical = {"provider": provider, **record}
        for field in ("start", "end"):
            if field in canonical:
                canonical[field] = _instant(canonical[field]).isoformat()
        return digest(self.content_key, _encoded(canonical), "sha256")

    def _ref(self, record_id: bytes) -> bytes:
        return digest(self.ref_key, record_id, "sha256")[:16]

    def workout_ref(self, record_id: bytes) -> str:
        """The public handle of a saved workout, as 32 lowercase hex characters (L6).

        HMAC-SHA256 under its own key, so it reveals nothing about `records.id`.
        """
        return self._ref(record_id).hex()

    @staticmethod
    def _detail_aad(record_id: bytes, part: bytes, version: int) -> bytes:
        # The derivation version is bound in, so a row cannot be replayed under another (L7).
        return record_id + part + version.to_bytes(2, "big")

    def _seal_detail(self, value: bytes, associated: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self.detail_cipher.encrypt(nonce, value, associated)

    def _open_detail(self, value: bytes, associated: bytes) -> bytes:
        return self.detail_cipher.decrypt(value[:12], value[12:], associated)

    def _derived_row(self, record_id: bytes, original: object, *, quiet: bool = True):
        """Derive and seal one workout's detail, or None when it has none (`summary_only`).

        With `quiet`, as on upload, a failure returns None: the original is archived either
        way and the upload never fails because of it. The backfill passes `quiet=False` so
        it can count failures.
        """
        try:
            derived = derive(original)
        except Exception:  # the display derivation must never fail an upload
            if not quiet:
                raise
            return None
        if derived is None:
            return None
        detail = derived.detail
        route = detail["route"]
        heart = detail["series"].get("heart_rate")
        completeness = _completeness(detail)
        summary = {
            "summary": {k: v for k, v in derived.summary.items() if k not in _RECORD_TEXT},
            "has_route": route is not None,
            "route_points": route["point_count"] if route else 0,
            "has_heart_rate_series": bool(heart and heart["points"]),
            "unmapped_name": derived.unmapped_name,
            "completeness": completeness,
        }
        version = derived.version
        row = (
            record_id,
            self._ref(record_id),
            version,
            self._seal_detail(
                _encoded(summary), self._detail_aad(record_id, b"summary", version)
            ),
            self._seal_detail(
                zlib.compress(_encoded(detail)),
                self._detail_aad(record_id, b"detail", version),
            ),
        )
        return row, completeness

    @staticmethod
    def _saved_fingerprint(connection, key: bytes) -> bytes | None:
        row = connection.execute("SELECT fingerprint FROM records WHERE id = ?", (key,)).fetchone()
        return row[0] if row else None

    def _stored_summary(self, record_id: bytes, version: int, sealed: bytes) -> dict:
        associated = self._detail_aad(record_id, b"summary", version)
        try:
            summary = json.loads(self._open_detail(sealed, associated))
        except (InvalidTag, ValueError):
            # A damaged row is unreadable on its own: callers can skip it, or answer 503.
            raise UnreadableWorkoutDetail from None
        if (
            not isinstance(summary, dict)
            or not isinstance(summary.get("summary"), dict)
            or not isinstance(summary.get("completeness"), list)
        ):
            raise UnreadableWorkoutDetail
        return summary

    def _stored_detail(self, record_id: bytes, version: int, sealed: bytes) -> dict:
        associated = self._detail_aad(record_id, b"detail", version)
        try:
            detail = json.loads(_inflate(self._open_detail(sealed, associated)))
        except (InvalidTag, ValueError):
            raise UnreadableWorkoutDetail from None
        if not isinstance(detail, dict) or not _DETAIL_KEYS <= set(detail):
            raise UnreadableWorkoutDetail
        return detail

    @staticmethod
    def _write_detail(connection, row: tuple) -> None:
        connection.execute(
            "INSERT INTO workout_detail VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET version=excluded.version, "
            "summary=excluded.summary, detail=excluded.detail",
            row,
        )

    def _stored_rank(
        self, connection, record_id: bytes, *, verify_detail: bool = False
    ) -> tuple[list[int], int] | None:
        """(completeness, version) of the stored row; None when there is none or it does not open.

        The summary is always opened. With `verify_detail`, as in the backfill, the detail is
        opened too, so a row whose detail is damaged counts as missing and is re-derived.
        """
        query = (
            "SELECT version, summary, detail FROM workout_detail WHERE id = ?"
            if verify_detail
            else "SELECT version, summary FROM workout_detail WHERE id = ?"
        )
        existing = connection.execute(query, (record_id,)).fetchone()
        if existing is None:
            return None
        version = existing[0]
        if version < DERIVATION_VERSION:
            # A row from an older derivation is never ranked against a current one: its
            # completeness was counted under older rules (for example 0 bpm kept as a reading).
            return None
        try:
            stored = self._stored_summary(record_id, version, existing[1])
            if verify_detail:
                self._stored_detail(record_id, version, existing[2])
        except InvalidTag:
            return None
        return stored["completeness"], version

    def _keep_better_detail(
        self, connection, row: tuple, completeness: list[int], *, verify_detail: bool = False
    ) -> bool:
        """Write the row unless the stored one is as complete and as new (2.3 rule).

        The most complete original wins; on a tie the earliest stays, unless the stored row
        comes from an older derivation. A stored row that cannot be read is replaced, so one
        damaged row never blocks an upload or the backfill. Returns whether the row was written.
        """
        record_id, _, version = row[:3]
        stored = self._stored_rank(connection, record_id, verify_detail=verify_detail)
        if stored is not None and (completeness, version) <= stored:
            return False
        self._write_detail(connection, row)
        return True

    def save(self, provider: str, records: list[dict], *, daily_totals: bool = False) -> dict:
        """Store one upload and report what was received, newly stored and usable.

        `projected` counts records the dashboard can use. `unprojected` counts metric samples
        and workouts kept only as archived originals because they could not be normalized.
        """
        if daily_totals and provider != "apple":
            raise ValueError("Daily totals are only supported for Apple Health.")
        daily_keys = self._daily_total_keys(records) if daily_totals else None
        # Seal every row before taking the write lock, so a large upload holds it briefly.
        archive_rows = []
        record_rows = []
        # Each workout's display detail is derived from the original archived right after it.
        detail_rows = []
        workout = None
        for record in records:
            if record["kind"] == "apple_detail":
                payload = _encoded(record)
                key = digest(self.identity_key, b"apple archive record:" + payload, "sha256")
                archive_rows.append(
                    (key, self._section_key(record["section"]), self.encrypt(payload, key))
                )
                if workout is not None and record["section"] == "workouts":
                    sealed = self._derived_row(workout[0], record["detail"])
                    if sealed is not None:
                        detail_rows.append((*workout, *sealed))
                workout = None
                continue
            key = self._record_key(provider, record)
            payload = _encoded({"provider": provider, **record})
            fingerprint = self._fingerprint(provider, record)
            record_rows.append(
                (record["kind"] == "workout", key, fingerprint, self.encrypt(payload, key))
            )
            is_apple_workout = provider == "apple" and record["kind"] == "workout"
            workout = (key, fingerprint) if is_apple_workout else None
        projected, unprojected = projection_counts(records)
        result = {
            "received": len(archive_rows) or len(records),
            "stored": 0,
            "projected": projected,
            "unprojected": unprojected,
        }
        metadata = []
        if provider == "apple":
            summary = {name: result[name] for name in ("received", "projected", "unprojected")}
            metadata = [
                self._sealed_metadata("last_upload", datetime.now(UTC).isoformat()),
                self._sealed_metadata("last_upload_result", json.dumps(summary)),
            ]

        stored = 0
        archived = 0
        conflicts: set[bytes] = set()
        with closing(self.connect(timeout=_WRITE_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            for row in archive_rows:
                archived += connection.execute(
                    "INSERT INTO apple_archive VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING", row
                ).rowcount
            for is_workout, key, fingerprint, sealed in record_rows:
                inserted = connection.execute(
                    "INSERT INTO records VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                    (key, fingerprint, sealed),
                ).rowcount
                if inserted == 0 and is_workout:
                    (existing,) = connection.execute(
                        "SELECT fingerprint FROM records WHERE id=?",
                        (key,),
                    ).fetchone()
                    if existing != fingerprint:
                        conflicts.add(key)
                stored += inserted
            if detail_rows:
                self._create_workout_detail_table(connection)
            for key, fingerprint, row, completeness in detail_rows:
                # A resend whose summary differs is a conflict; its detail is never used.
                if self._saved_fingerprint(connection, key) == fingerprint:
                    self._keep_better_detail(connection, row, completeness)
            if daily_keys is not None:
                self._register_daily_totals(connection, daily_keys)
            if conflicts and provider == "apple":
                self._add_workout_conflicts(connection, conflicts)
            connection.executemany(
                "INSERT INTO metadata VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET data=excluded.data",
                metadata,
            )
        result["stored"] = archived if archive_rows else stored
        if conflicts:
            result["conflicts"] = len(conflicts)
        return result

    def export_details(self, section: str):
        with closing(sqlite3.connect(self.path, timeout=5, check_same_thread=False)) as connection:
            for key, data in connection.execute(
                "SELECT id, data FROM apple_archive WHERE section = ?",
                (self._section_key(section),),
            ):
                row = json.loads(self.decrypt(data, key))
                yield _encoded({"name": row["name"], "detail": row["detail"]}) + b"\n"

    def _ecg_starts(self, connection) -> list[datetime] | None:
        """Return when each archived ECG started, or None if reading them exceeds the budget."""
        # Dated ECGs are archived with their signal data. Omit the series when a complete scan
        # would exceed the report budget instead of counting a subset, and decrypt an unchanged
        # set only once per process.
        section = self._section_key("ecg")
        token = connection.execute(
            "SELECT count(*), SUM(length(data)), max(rowid) FROM apple_archive WHERE section = ?",
            (section,),
        ).fetchone()
        count, size, _ = token
        if count > _MAX_TREND_ECG_RECORDS or (size or 0) > _MAX_TREND_ECG_BYTES:
            return None
        with self._cache_lock:
            cached = self._ecg_starts_cache
        if cached is not None and cached[0] == token:
            return cached[1]
        starts = []
        for key, data in connection.execute(
            "SELECT id, data FROM apple_archive WHERE section = ?", (section,)
        ):
            row = json.loads(self.decrypt(data, key))
            if row.get("start"):
                starts.append(_instant(row["start"]))
        with self._cache_lock:
            self._ecg_starts_cache = (token, starts)
        return starts

    @staticmethod
    def _store_version(connection) -> tuple:
        # Rows in these tables are only ever added, so these values change with every change
        # that can alter a projection.
        return tuple(
            connection.execute(query).fetchone()
            for query in (
                "SELECT max(rowid) FROM records",
                "SELECT count(*) FROM records",
                "SELECT count(*), max(sequence), min(sequence) FROM apple_daily_totals",
                "SELECT max(rowid) FROM apple_archive",
                "SELECT count(*) FROM apple_archive",
            )
        ) + (_MAX_TREND_ECG_RECORDS, _MAX_TREND_ECG_BYTES)

    def _project(
        self,
        connection,
        zone: ZoneInfo,
        day: date,
        moment: datetime,
        *,
        require_interval_consistency: bool,
        include_metric_trend: bool,
    ) -> tuple[dict, datetime | None, datetime | None]:
        """Scan the store once. Also return the first and last instants the result holds for."""
        overview = HealthOverview(
            day,
            zone,
            days=_STATUS_WINDOW_DAYS,
            require_interval_consistency=require_interval_consistency,
            now=moment,
        )
        scan = self._scan_records(connection, overview, zone, moment, include_metric_trend)
        return (
            self._projection_payload(connection, scan, overview, zone),
            scan.newest_included - FUTURE_TOLERANCE if scan.newest_included else None,
            scan.earliest_excluded - FUTURE_TOLERANCE if scan.earliest_excluded else None,
        )

    def _project_days(
        self,
        connection,
        zone: ZoneInfo,
        days: list[date],
        moment: datetime,
        *,
        require_interval_consistency: bool,
        include_metric_trend: bool,
    ) -> dict[date, dict]:
        """`_project`'s projection for each of `days` (ascending, distinct) from one scan.

        One `_RangeOverview` spans every day's 7-day window and answers each window as the
        `HealthOverview` that `_project` builds for that day would (CONT-17-FIX).
        """
        overview = _RangeOverview(
            days[0],
            days[-1],
            zone,
            window=_STATUS_WINDOW_DAYS,
            require_interval_consistency=require_interval_consistency,
            now=moment,
        )
        scan = self._scan_records(connection, overview, zone, moment, include_metric_trend)
        return {
            day: self._projection_payload(connection, scan, overview.window(day), zone)
            for day in days
        }

    def _scan_records(
        self,
        connection,
        overview: HealthOverview,
        zone: ZoneInfo,
        moment: datetime,
        include_metric_trend: bool,
    ) -> "_RecordScan":
        """One decrypting pass over `records`: feeds `overview`, collects what does not depend
        on the reporting day, and the per-day trend readings for `overview`'s days."""
        scan = _RecordScan(
            {entry.day: {} for entry in overview.days} if include_metric_trend else None
        )
        counts, workouts, latest = scan.counts, scan.workouts, scan.latest
        metric_history, workouts_by_day = scan.metric_history, scan.workouts_by_day
        latest_starts = {}
        horizon = moment + FUTURE_TOLERANCE
        newest_included = earliest_excluded = None
        section_names = {self._section_key(section): section for section in SECTIONS}
        scan.sections = {
            section_names[key]: count
            for key, count in connection.execute(
                "SELECT section, count(*) FROM apple_archive GROUP BY section"
            )
            if key in section_names
        }
        # The provider is inside the encrypted row, so other providers cannot be filtered in SQL.
        for order, key, data, daily_order in connection.execute(
            "SELECT records.rowid, records.id, records.data, apple_daily_totals.sequence "
            "FROM records "
            "LEFT JOIN apple_daily_totals ON apple_daily_totals.record_id = records.id"
        ):
            row = json.loads(self.decrypt(data, key))
            if row["provider"] != "apple":
                continue
            if row["kind"] == "workout":
                workouts.append(row)
                if metric_history is not None:
                    reading_day = _instant(row["start"]).astimezone(zone).date()
                    if reading_day in metric_history:
                        workouts_by_day[reading_day] += 1
            elif row["kind"] == "sleep":
                overview.add(row, order=order)
            elif row["kind"] == "metric":
                name = row["name"]
                counts[name] += 1
                overview.add(row, daily_snapshot_order=daily_order, order=order)
                start = _instant(row["start"])
                if start > horizon:
                    # A reading dated well after now is not the latest value.
                    if earliest_excluded is None or start < earliest_excluded:
                        earliest_excluded = start
                    continue
                if newest_included is None or start > newest_included:
                    newest_included = start
                if name not in latest_starts or start > latest_starts[name]:
                    latest_starts[name] = start
                    latest[name] = {
                        field: row[field]
                        for field in ("start", "value", "unit", "source")
                        if field in row
                    }
                if metric_history is not None and name in _TREND_METRICS:
                    readings = metric_history.get(start.astimezone(zone).date())
                    if readings is not None:
                        entry = readings.setdefault(name, {"at": start, "latest": row, "sums": {}})
                        if start > entry["at"]:
                            entry["at"], entry["latest"] = start, row
                        if name in _MEAN_TREND_METRICS:
                            sums = entry["sums"].setdefault(row["unit"], [0.0, 0])
                            sums[0] += row["value"]
                            sums[1] += 1
        scan.newest_included, scan.earliest_excluded = newest_included, earliest_excluded
        return scan

    def _projection_payload(
        self, connection, scan: "_RecordScan", overview: HealthOverview, zone: ZoneInfo
    ) -> dict:
        """The projection of `scan` for `overview`'s days (the reporting day is the last)."""
        if scan.recent is None:
            scan.recent = sorted(
                scan.workouts, key=lambda item: _instant(item["start"]), reverse=True
            )[:7]
        trend = overview.daily_values()
        projection = {
            "counts": dict(scan.counts),
            "sections": dict(scan.sections),
            "latest": scan.latest,
            "body": overview.body_values(),
            "daily": trend[-1],
            "trend": trend,
            "workouts": {"apple": len(scan.workouts)},
            "recent_workouts": [
                {field: item[field] for field in ("name", "start", "end", "duration_seconds")}
                for item in scan.recent
            ],
        }
        if scan.metric_history is not None:
            if scan.ecgs_by_day is _UNREAD:
                ecg_starts = self._ecg_starts(connection)
                scan.ecgs_by_day = (
                    None
                    if ecg_starts is None
                    else Counter(start.astimezone(zone).date() for start in ecg_starts)
                )
            ecgs_by_day = scan.ecgs_by_day
            metric_trend = {}
            for reading_day in (entry.day for entry in overview.days):
                readings = scan.metric_history[reading_day]
                daily_readings = {
                    name: _trend_reading(name, entry) for name, entry in readings.items()
                }
                if reading_day in overview.weight_by_day:
                    _, weight = overview.weight_by_day[reading_day]
                    daily_readings["weight_kg"] = {"value": round(weight, 3), "unit": "kg"}
                daily_readings["workout_count"] = {
                    "value": scan.workouts_by_day[reading_day],
                    "unit": "workouts",
                }
                if ecgs_by_day is not None:
                    daily_readings["ecg_count"] = {
                        "value": ecgs_by_day[reading_day],
                        "unit": "recordings",
                    }
                metric_trend[reading_day.isoformat()] = daily_readings
            projection["metric_trend"] = metric_trend
        return projection

    def _projection(self, connection, moment: datetime, key: tuple, **options) -> dict:
        """Return the projection for this store state, rescanning only after a change."""
        version = self._store_version(connection)
        with self._cache_lock:
            cached = self._projections.get(key)
        if cached is not None:
            cached_version, valid_from, valid_until, projection = cached
            if (
                cached_version == version
                and (valid_from is None or moment >= valid_from)
                and (valid_until is None or moment < valid_until)
            ):
                return projection
        projection, valid_from, valid_until = self._project(connection, moment=moment, **options)
        with self._cache_lock:
            self._projections.pop(key, None)
            self._projections[key] = (version, valid_from, valid_until, projection)
            while len(self._projections) > _MAX_CACHED_PROJECTIONS:
                del self._projections[next(iter(self._projections))]
        return projection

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
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        selected = day or moment.astimezone(zone).date()
        key = (str(zone), selected, require_interval_consistency, include_metric_trend)
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            projection = self._projection(
                connection,
                moment,
                key,
                zone=zone,
                day=selected,
                require_interval_consistency=require_interval_consistency,
                include_metric_trend=include_metric_trend,
            )
            metadata = self._status_metadata(connection)
            unmapped = self._unmapped_count(connection)
        return self._finish_status(projection, metadata, unmapped)

    def status_days(
        self,
        timezone: ZoneInfo | None,
        days,
        *,
        require_interval_consistency: bool = False,
        include_metric_trend: bool = False,
        now: datetime | None = None,
    ) -> dict[date, dict]:
        """``{day: status(timezone, day, ...)}`` for each of `days`, one decrypting scan per run.

        For migration verification (CONT-17-FIX), which compares ``status`` for hundreds of days:
        each ``status`` call decrypts every record, so asking day by day costs days x records.
        The days are grouped in runs whose 7-day windows touch (consecutive days are one run);
        each run is answered from one scan, in one read transaction, and holds only its own days
        in memory. The results are equal to ``status``'s for the same arguments (a test compares
        them). Raises whatever a scan raises; a caller that needs each day's own outcome then
        asks ``status`` day by day. Nothing is cached.
        """
        zone = timezone or ZoneInfo("UTC")
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        runs: list[list[date]] = []
        for day in sorted(set(days)):
            if runs and (day - runs[-1][-1]).days <= _STATUS_WINDOW_DAYS:
                runs[-1].append(day)
            else:
                runs.append([day])
        if not runs:
            return {}
        projections: dict[date, dict] = {}
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            for run in runs:
                projections.update(
                    self._project_days(
                        connection,
                        zone,
                        run,
                        moment,
                        require_interval_consistency=require_interval_consistency,
                        include_metric_trend=include_metric_trend,
                    )
                )
            metadata = self._status_metadata(connection)
            unmapped = self._unmapped_count(connection)
        return {
            day: self._finish_status(projection, metadata, unmapped)
            for day, projection in projections.items()
        }

    def _status_metadata(self, connection) -> dict[str, str]:
        return {
            name: self.decrypt(data, name.encode()).decode()
            for name, data in connection.execute(
                "SELECT name, data FROM metadata WHERE name IN (?, ?, ?, ?)", _STATUS_METADATA
            )
        }

    @staticmethod
    def _finish_status(projection: dict, metadata: dict[str, str], unmapped: int) -> dict:
        # Callers add to the result, so the cached (or shared) projection is never handed out.
        status = deepcopy(projection)
        metric_trend = status.pop("metric_trend", None)
        upload_result = metadata.get("last_upload_result")
        status["last_upload"] = metadata.get("last_upload")
        status["last_upload_result"] = json.loads(upload_result) if upload_result else None
        # Identities accumulate across uploads. The older single count stays as a floor.
        status["workout_conflicts"] = max(
            int(metadata.get("workout_conflicts", "0")),
            len(json.loads(metadata.get("workout_conflict_ids", "[]"))),
        )
        # A count only: the names themselves never leave the encrypted rows.
        status["unmapped_workout_names"] = unmapped
        if metric_trend is not None:
            status["metric_trend"] = metric_trend
        return status

    def daily_history(self, timezone: ZoneInfo, first: date, last: date) -> list[dict]:
        """One row per local day from `first` to `last` inclusive (HEALTH_PAGE_AND_CHAT 2.3).

        Each row is `day` (ISO date), `steps`, `active_energy_kcal`, `exercise_minutes`,
        `distance_km`, `basal_energy_kcal`, `sleep_hours` and `workout_count`. A daily value is
        None when it is not recorded and 0 when a zero was recorded; `workout_count` counts the
        Apple workouts that start on that local day. The `HealthOverview` rules apply, with
        consistent intervals required, as for `goal_planning.load_history`. A bad zone or window,
        or more than `MAX_HISTORY_DAYS` days, raises ValueError. One decrypting scan of
        `records`, cached by (zone, first, last) and the store version.
        """
        # A ValueError for every bad argument, so a route answers 422 (2.3).
        valid = (
            isinstance(timezone, ZoneInfo)
            and type(first) is date
            and type(last) is date
            and first <= last
            and first.year > 1
            and last.year < 9999
        )
        if not valid:
            raise ValueError("Invalid history window.")
        if (last - first).days + 1 > MAX_HISTORY_DAYS:
            raise ValueError(f"The history window is longer than {MAX_HISTORY_DAYS} days.")
        key = (str(timezone), first, last)
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            version = self._store_version(connection)
            with self._cache_lock:
                cache = self.__dict__.setdefault("_history_cache", {})
                cached = cache.get(key)
            if cached is not None and cached[0] == version:
                return deepcopy(cached[1])
            rows = connection.execute(
                "SELECT records.rowid, records.id, records.data, apple_daily_totals.sequence "
                "FROM records "
                "LEFT JOIN apple_daily_totals ON apple_daily_totals.record_id = records.id"
            )
            history = self.build_daily_history(
                (
                    (order, json.loads(self.decrypt(data, record_id)), daily_order)
                    for order, record_id, data, daily_order in rows
                ),
                timezone,
                first,
                last,
            )
        with self._cache_lock:
            cache.pop(key, None)
            cache[key] = (version, history)
            while len(cache) > _MAX_CACHED_HISTORIES:
                del cache[next(iter(cache))]
        # Callers may change the result, so the cached rows are never handed out.
        return deepcopy(history)

    @staticmethod
    def build_daily_history(rows, zone: ZoneInfo, first: date, last: date) -> list[dict]:
        """The `daily_history` rows from stored records, in arrival order.

        Each row is (arrival order, the stored record, its daily-total rank or None), as for
        `goal_planning.build_history`. Pure, so another store can feed it the same rows.
        Weekly `HealthOverview` projections keep each reading's work proportional to a week.
        """
        chunks = []
        chunk_first = first
        while chunk_first <= last:
            chunk_last = min(chunk_first + timedelta(days=_HISTORY_CHUNK_DAYS - 1), last)
            overview = HealthOverview(
                chunk_last,
                zone,
                days=(chunk_last - chunk_first).days + 1,
                require_interval_consistency=True,
            )
            chunks.append(
                (chunk_first, chunk_last, overview.days[0].start, overview.days[-1].end, overview)
            )
            chunk_first = chunk_last + timedelta(days=1)

        def by_day(day: date):
            # The projection whose days include `day`, or None outside the window.
            if not first <= day <= last:
                return None
            return chunks[(day - first).days // _HISTORY_CHUNK_DAYS][4]

        window_start, window_end = chunks[0][2], chunks[-1][3]
        workouts: Counter = Counter()
        for order, row, daily_order in rows:
            if row.get("provider") != "apple":
                continue
            kind = row.get("kind")
            if kind == "workout":
                workouts[_instant(row["start"]).astimezone(zone).date()] += 1
                continue
            if kind == "sleep":
                if row.get("stage") not in ASLEEP or "end" not in row:
                    continue
                start, end = _instant(row["start"]), _instant(row["end"])
                if not start < end:
                    continue
                # A night is attributed to its wake day, so segments a little outside a week
                # still belong to the sessions that end inside it.
                for _, _, chunk_start, chunk_end, overview in chunks:
                    if (
                        start < chunk_end + _HISTORY_SLEEP_MARGIN
                        and end > chunk_start - _HISTORY_SLEEP_MARGIN
                    ):
                        overview.add(row, order=order)
                continue
            if kind != "metric":
                continue
            name = row.get("name")
            if name == "sleep_total":
                # A sleep summary names its own day.
                overview = by_day(datetime.fromisoformat(row["start"]).date())
                if overview is not None:
                    overview.add(row, daily_snapshot_order=daily_order, order=order)
                continue
            if name not in KIND_FOR_NAME:
                continue
            if daily_order is not None and (day := snapshot_day(row)) is not None:
                # A labelled daily total names its own day and wins for it.
                overview = by_day(day)
                if overview is not None:
                    overview.add(row, daily_snapshot_order=daily_order, order=order)
                continue
            start = _instant(row["start"])
            end = _instant(row["end"]) if "end" in row else start
            if end < window_start or start >= window_end:
                continue
            for _, _, chunk_start, chunk_end, overview in chunks:
                # The same overlap test `HealthOverview` applies to each of its days.
                if start < chunk_end and end >= chunk_start:
                    overview.add(row, daily_snapshot_order=daily_order, order=order)
        history = []
        for *_, overview in chunks:
            for values in overview.daily_values():
                day = date.fromisoformat(values["day"])
                history.append(
                    {
                        "day": values["day"],
                        **{metric: values[metric] for metric in _HISTORY_METRICS},
                        "sleep_hours": values["sleep_hours"],
                        "workout_count": workouts[day],
                    }
                )
        return history

    def _apple_rows(self, connection):
        """(arrival order, stored row) for every record, decrypted one at a time."""
        for order, record_id, data in connection.execute("SELECT rowid, id, data FROM records"):
            yield order, json.loads(self.decrypt(data, record_id))

    def metric_history(self, family: str, timezone: ZoneInfo, first: date, last: date) -> dict:
        """One vitals family from `first` to `last` inclusive (HEALTH_RECORD_EXTENSIONS 4.4).

        The payload comes from `apple_metric_history.metric_history_payload`. At most 366 days;
        an unknown family or a bad window raises ValueError. One decrypting scan of `records`,
        cached by (family, zone, first, last) and the store version.
        """
        validate_window(family, timezone, first, last)
        key = (family, str(timezone), first, last)
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            version = self._store_version(connection)
            with self._cache_lock:
                cache = self.__dict__.setdefault("_metric_history_cache", {})
                cached = cache.get(key)
            if cached is not None and cached[0] == version:
                return deepcopy(cached[1])
            payload = metric_history_payload(
                self._apple_rows(connection), family, timezone, first, last
            )
        with self._cache_lock:
            cache.pop(key, None)
            cache[key] = (version, payload)
            while len(cache) > _MAX_CACHED_METRIC_HISTORIES:
                del cache[next(iter(cache))]
        # Callers may change the result, so the cached payload is never handed out.
        return deepcopy(payload)

    def metric_units(self) -> dict:
        """Units diagnostics (4.4): received names, unit labels and counts only, never values.

        One decrypting scan of `records`, cached by the store version.
        """
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            version = self._store_version(connection)
            with self._cache_lock:
                cached = self.__dict__.get("_metric_units_cache")
            if cached is not None and cached[0] == version:
                return deepcopy(cached[1])
            payload = metric_units_payload(row for _, row in self._apple_rows(connection))
        with self._cache_lock:
            self._metric_units_cache = (version, payload)
        return deepcopy(payload)

    def _unmapped_count(self, connection) -> int:
        """Count derived workouts whose activity name is outside the icon table.

        The flag is inside each sealed summary. A summary is opened once per sealing: its
        random nonce identifies it, so an unchanged row is never decrypted again. A summary
        that does not open is left out of the count, so one damaged row never breaks the
        status or the list; the backfill re-derives it.
        """
        if not self._has_workout_detail_table(connection):
            return 0
        with self._cache_lock:
            known = dict(self._unmapped_cache)
        current = {}
        for record_id, version, sealed in connection.execute(
            "SELECT id, version, summary FROM workout_detail"
        ):
            token = (record_id, version, bytes(sealed[:12]))
            if token not in known:
                try:
                    summary = self._stored_summary(record_id, version, sealed)
                except UnreadableWorkoutDetail:
                    summary = {}
                known[token] = summary.get("unmapped_name") is True
            current[token] = known[token]
        with self._cache_lock:
            self._unmapped_cache = current
        return sum(current.values())

    def _metadata_value(self, connection, name: str) -> str | None:
        row = connection.execute("SELECT data FROM metadata WHERE name = ?", (name,)).fetchone()
        return self.decrypt(row[0], name.encode()).decode() if row else None

    def _backfilled(self, connection) -> bool:
        value = self._metadata_value(connection, _BACKFILL_MARKER)
        return value is not None and value.isdigit() and int(value) >= 1

    def _stored_details(self, connection, keys: list[bytes]) -> dict[bytes, tuple]:
        """Return (version, sealed summary) for each key that has a derived row."""
        if not keys or not self._has_workout_detail_table(connection):
            return {}
        found = {}
        for key in keys:
            row = connection.execute(
                "SELECT version, summary FROM workout_detail WHERE id = ?", (key,)
            ).fetchone()
            if row is not None:
                found[key] = row
        return found

    @staticmethod
    def _local_date(start: str, zone: ZoneInfo) -> str:
        return _instant(start).astimezone(zone).date().isoformat()

    def list_workouts(
        self,
        cursor: str | None = None,
        limit: int = 30,
        timezone: ZoneInfo | None = None,
    ) -> dict:
        """List saved Apple workouts newest first, without any route data (3.1).

        Scans the workout records as `_project` does and decrypts only the summaries of the
        requested page; `apple_archive` is never read. A bad cursor or limit raises ValueError.
        """
        if type(limit) is not int or not _WORKOUT_PAGE[0] <= limit <= _WORKOUT_PAGE[1]:
            raise ValueError("The page size must be between 1 and 100.")
        after = decode_workout_cursor(cursor) if cursor is not None else None
        zone = timezone or ZoneInfo("UTC")
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            entries = []
            for key, data in connection.execute("SELECT id, data FROM records"):
                row = json.loads(self.decrypt(data, key))
                if row["provider"] == "apple" and row["kind"] == "workout":
                    entries.append((_instant(row["start"]), self.workout_ref(key), key, row))
            entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
            total = len(entries)
            if after is not None:
                entries = [entry for entry in entries if (entry[0], entry[1]) < after]
            page = entries[:limit]
            stored = self._stored_details(connection, [entry[2] for entry in page])
            pending = not self._backfilled(connection)
            unmapped = self._unmapped_count(connection)
            workouts = []
            for start, ref, key, row in page:
                found = stored.get(key)
                summary, state = None, ("pending" if pending else "summary_only")
                if found:
                    try:
                        summary, state = self._stored_summary(key, *found), "ready"
                    except UnreadableWorkoutDetail:
                        # One damaged row never breaks the list; its detail route answers 503.
                        state = "unavailable"
                workouts.append(self._list_item(ref, row, summary, state, zone))
        more = len(entries) > limit
        return {
            "total": total,
            "next_cursor": encode_workout_cursor(page[-1][0], page[-1][1]) if more else None,
            "unmapped_names": unmapped,
            "workouts": workouts,
        }

    def _list_item(
        self, ref: str, row: dict, stored: dict | None, state: str, zone: ZoneInfo
    ) -> dict:
        """One list entry. Without a readable stored summary (`pending`, `summary_only` or
        `unavailable`) the fields come from the plain workout row and the flags are None."""
        summary = stored["summary"] if stored else {}
        return {
            "ref": ref,
            "activity": summary.get("activity") or activity_for(row["name"]),
            "name": row["name"],
            "location": summary.get("location"),
            "start": row["start"],
            "end": row["end"],
            "local_date": self._local_date(row["start"], zone),
            "duration_seconds": row["duration_seconds"],
            "source": row.get("source"),
            "distance": summary.get("distance"),
            "active_energy": summary.get("active_energy"),
            "avg_heart_rate": summary.get("avg_heart_rate"),
            # Unknown until the detail is prepared.
            "has_route": stored["has_route"] if stored else None,
            "has_heart_rate_series": stored["has_heart_rate_series"] if stored else None,
            "detail": state,
        }

    def _find_workout(
        self, connection, wanted: bytes, *, sealed: bool = False
    ) -> tuple[bytes, tuple | None] | None:
        """(record id, derived row or None) for a ref, or None when no record has it.

        With `sealed` the derived row is (id, version, summary, detail); otherwise (id,).
        """
        found = None
        if self._has_workout_detail_table(connection):
            query = (
                "SELECT id, version, summary, detail FROM workout_detail WHERE ref = ?"
                if sealed
                else "SELECT id FROM workout_detail WHERE ref = ?"
            )
            found = connection.execute(query, (wanted,)).fetchone()
        if found is not None:
            return found[0], found
        # Without a derived row, find the workout by its ref. Ids are not decrypted.
        key = next(
            (
                record_id
                for (record_id,) in connection.execute("SELECT id FROM records")
                if self._ref(record_id) == wanted
            ),
            None,
        )
        return None if key is None else (key, None)

    def _apple_workout(self, connection, key: bytes) -> dict | None:
        """The saved record for an id when it is an Apple workout, else None."""
        data = connection.execute("SELECT data FROM records WHERE id = ?", (key,)).fetchone()
        if data is None:
            return None
        row = json.loads(self.decrypt(data[0], key))
        if row["provider"] != "apple" or row["kind"] != "workout":
            return None
        return row

    def workout_exists(self, ref: object) -> bool:
        """Whether a ref names a saved Apple workout, without opening any workout detail.

        For the page route, which needs only this to choose its policy: the workout's own
        record is the one row decrypted. Raises InvalidTag or sqlite3.Error as reads do.
        """
        if not isinstance(ref, str) or not _WORKOUT_REF.fullmatch(ref):
            return False
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            located = self._find_workout(connection, bytes.fromhex(ref))
            return located is not None and self._apple_workout(connection, located[0]) is not None

    def workout_detail(self, ref: object, timezone: ZoneInfo | None = None) -> dict | None:
        """Return one workout's summary and detail, or None for a malformed or unknown ref.

        Only this workout's rows are decrypted; `apple_archive` is never read.
        """
        if not isinstance(ref, str) or not _WORKOUT_REF.fullmatch(ref):
            return None
        zone = timezone or ZoneInfo("UTC")
        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            located = self._find_workout(connection, bytes.fromhex(ref), sealed=True)
            if located is None:
                return None
            key, found = located
            row = self._apple_workout(connection, key)
            if row is None:
                return None
            conflicts = self._metadata_value(connection, "workout_conflict_ids")
            conflict = key.hex() in set(json.loads(conflicts)) if conflicts else False
            pending = not self._backfilled(connection)
        result = {
            "ref": ref,
            "activity": activity_for(row["name"]),
            "name": row["name"],
            "location": None,
            "start": row["start"],
            "end": row["end"],
            "local_date": self._local_date(row["start"], zone),
            "duration_seconds": row["duration_seconds"],
            "elapsed_seconds": None,
            "source": row.get("source"),
            "detail": "pending" if pending else "summary_only",
            "derivation_version": None,
            "summary": None,
            "series": None,
            "route": None,
            "splits": [],
            "segments": [],
            "laps": [],
            "events": [],
            "truncated": [],
            "dropped": {},
            "provenance": {"format": None, "conflict": conflict},
        }
        if found is None:
            return result
        _, version, sealed_summary, sealed_detail = found
        stored = self._stored_summary(key, version, sealed_summary)["summary"]
        detail = self._stored_detail(key, version, sealed_detail)
        text = detail["text"] if isinstance(detail["text"], dict) else {}
        labels = detail["unit_labels"] if isinstance(detail["unit_labels"], dict) else {}
        summary = {k: v for k, v in stored.items() if k not in _IDENTITY_FIELDS}
        # Free text and unconverted unit labels come back from the detail for the owner (L8).
        for field_name, label in labels.items():
            if isinstance(summary.get(field_name), dict):
                summary[field_name] = {**summary[field_name], "unit": label}
        summary["stroke_style"] = text.get("stroke_style")
        summary["salinity"] = text.get("salinity")
        result.update(
            {
                "activity": stored.get("activity"),
                "location": stored.get("location"),
                "elapsed_seconds": stored.get("elapsed_seconds"),
                "detail": "ready",
                "derivation_version": version,
                "summary": summary,
                **{
                    name: detail[name]
                    for name in (
                        "series",
                        "route",
                        "splits",
                        "segments",
                        "laps",
                        "events",
                        "truncated",
                        "dropped",
                    )
                },
                "provenance": {"format": _DETAIL_FORMAT, "conflict": conflict},
            }
        )
        return result

    def _complete_details(self, connection) -> set[bytes]:
        """Ids whose stored row is current, opens in full and is complete on every count.

        No other original can beat such a row, so the backfill skips it without deriving.
        Each row is opened once here, one at a time.
        """
        if not self._has_workout_detail_table(connection):
            return set()
        complete = set()
        for record_id, version, summary, detail in connection.execute(
            "SELECT id, version, summary, detail FROM workout_detail WHERE version >= ?",
            (DERIVATION_VERSION,),
        ):
            try:
                ranks = self._stored_summary(record_id, version, summary)["completeness"]
                self._stored_detail(record_id, version, detail)
            except UnreadableWorkoutDetail:
                continue
            if ranks and all(rank == 1 for rank in ranks):
                complete.add(record_id)
        return complete

    def _backfill_one(
        self, connection, archive_id: bytes, complete: set, chosen: dict, apply: bool
    ) -> str:
        """Handle one archived original; return the count it belongs to.

        `complete` holds workouts whose stored row is current, opens and cannot be bettered;
        only those are skipped without deriving. Any other original is derived and kept only
        if it beats the stored row by the 2.3 rule (`_keep_better_detail`): a tie keeps the
        stored row, and a row that does not open is replaced.
        """
        found = connection.execute(
            "SELECT data FROM apple_archive WHERE id = ?", (archive_id,)
        ).fetchone()
        if found is None:
            return "summary_only"
        original = json.loads(self.decrypt(found[0], archive_id))["detail"]
        try:
            record = _workout(original)
        except (ValueError, OverflowError):
            return "summary_only"  # a Version 1 or unusable original
        key = self._record_key("apple", record)
        if key in complete:
            return "skipped_current"
        fingerprint = self._fingerprint("apple", record)
        if self._saved_fingerprint(connection, key) != fingerprint:
            # No saved workout, or a resend that conflicts with it: never used (2.3).
            return "summary_only"
        sealed = self._derived_row(key, original, quiet=False)
        if sealed is None:
            return "summary_only"
        row, completeness = sealed
        previous = chosen.get(key)
        if previous is not None and completeness <= previous:
            return "skipped_current"  # the earlier, at least as complete original stays
        if apply:
            # One short transaction per workout; derive ran before the lock was taken. The
            # stored row is compared inside it, so a row an upload wrote meanwhile counts.
            connection.execute("BEGIN IMMEDIATE")
            try:
                if self._saved_fingerprint(connection, key) != fingerprint:
                    written = None  # the saved workout changed after the first check
                else:
                    written = self._keep_better_detail(
                        connection, row, completeness, verify_detail=True
                    )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            if written is None:
                return "summary_only"
            if not written:
                return "skipped_current"
        elif self._has_workout_detail_table(connection):
            # The dry run applies the same comparison without writing.
            stored = self._stored_rank(connection, key, verify_detail=True)
            if stored is not None and (completeness, row[2]) <= stored:
                return "skipped_current"
        chosen[key] = completeness
        return "derived"

    def backfill_workout_details(self, *, apply: bool = False) -> dict:
        """Derive details for archived workouts that lack a current one (2.3 L5, 2.8).

        A dry run opens the store read-only and writes nothing, not even the table. With
        `apply`, each workout is written in its own short `BEGIN IMMEDIATE` transaction, so
        an interruption leaves only complete rows and a rerun resumes. Only a stored row that
        is at the current derivation version, opens, and is already complete (route, series
        and splits or events) is skipped without deriving. Every other original is derived
        and replaces the stored row only when it is more complete, or when the stored row is
        older or does not open (2.3); a tie keeps the stored row, so a second run writes
        nothing. A row repaired this way counts as derived.

        Originals are handled one at a time: only their ids are listed up front. A failure
        on one original is counted by exception class in `failed` and the run continues.
        Raises InvalidTag when the key does not open the store and sqlite3.Error when the
        store cannot be read or written; nothing is half-written in either case.

        Every count is of archived originals: scanned = derived + skipped_current +
        summary_only + failed.
        """
        mode = "rw" if apply else "ro"
        database = f"{self.path.resolve().as_uri()}?mode={mode}"
        timeout = _WRITE_TIMEOUT_SECONDS if apply else _READ_TIMEOUT_SECONDS
        outcomes: Counter = Counter()
        failures: Counter = Counter()
        chosen: dict[bytes, list[int]] = {}
        with closing(
            sqlite3.connect(database, uri=True, timeout=timeout, isolation_level=None)
        ) as connection:
            connection.execute("BEGIN")
            self._check_store_key(connection)
            connection.execute("COMMIT")
            if apply:
                connection.execute("BEGIN IMMEDIATE")
                self._create_workout_detail_table(connection)
                connection.execute("COMMIT")
            complete = self._complete_details(connection)
            archive_ids = [
                archive_id
                for (archive_id,) in connection.execute(
                    "SELECT id FROM apple_archive WHERE section = ? ORDER BY rowid",
                    (self._section_key("workouts"),),
                )
            ]
            for archive_id in archive_ids:
                outcomes["scanned"] += 1
                try:
                    outcome = self._backfill_one(connection, archive_id, complete, chosen, apply)
                except sqlite3.Error:
                    raise
                except Exception as error:  # noqa: BLE001 - counted by class name, never shown
                    outcome = "failed"
                    failures[type(error).__name__] += 1
                outcomes[outcome] += 1
            if apply:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO metadata VALUES (?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET data=excluded.data",
                    self._sealed_metadata(_BACKFILL_MARKER, str(DERIVATION_VERSION)),
                )
                connection.execute("COMMIT")
        return {
            "scanned": outcomes["scanned"],
            "derived": outcomes["derived"],
            "skipped_current": outcomes["skipped_current"],
            "summary_only": outcomes["summary_only"],
            "failed": outcomes["failed"],
            "failed_kinds": dict(sorted(failures.items())),
            "applied": apply,
        }

    def backfill_derived_metrics(self, *, apply: bool = False, progress=None) -> dict:
        """Derive blood-pressure and sleep-stage records from archived originals (4.5).

        Originals received before the parser emitted these records hold them only in
        `apple_archive`. Each archived `metrics` original is decrypted one at a time; a
        `blood_pressure` sample or a `sleep_analysis` daily summary is rebuilt with the parser's
        own code (`apple_metric_history.derived_vitals`), and each derived record goes through
        the normal record identity, so one already stored, or derived twice, is stored once.
        `last_upload` and its result are not changed.

        A dry run opens the store read-only and writes nothing. With `apply`, inserts go in
        short `BEGIN IMMEDIATE` transactions of at most `VITALS_BACKFILL_BATCH` originals, so an
        interruption leaves whole batches and a rerun resumes; a second run derives nothing new.
        `progress`, when given, is called with the counts every `VITALS_PROGRESS_EVERY`
        originals. A failure on one original is counted by exception class and the run goes on.
        Raises InvalidTag when the key does not open the store, and sqlite3.Error when the store
        cannot be read or written.

        Counts only: `scanned` archived metrics originals; `matched` blood-pressure samples and
        sleep summaries; `derived_records` records stored (or, in a dry run, that would be);
        `already_present` derived records the store already holds; `unusable` matched originals
        that yield no record; `failed` and `failed_kinds` by class. No name, date, value or
        source is returned.
        """
        mode = "rw" if apply else "ro"
        database = f"{self.path.resolve().as_uri()}?mode={mode}"
        timeout = _WRITE_TIMEOUT_SECONDS if apply else _READ_TIMEOUT_SECONDS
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

        with closing(
            sqlite3.connect(database, uri=True, timeout=timeout, isolation_level=None)
        ) as connection:
            connection.execute("BEGIN")
            self._check_store_key(connection)
            archive_ids = [
                archive_id
                for (archive_id,) in connection.execute(
                    "SELECT id FROM apple_archive WHERE section = ? ORDER BY rowid",
                    (self._section_key("metrics"),),
                )
            ]
            connection.execute("COMMIT")
            for begin in range(0, len(archive_ids), VITALS_BACKFILL_BATCH):
                pending = []
                for archive_id in archive_ids[begin : begin + VITALS_BACKFILL_BATCH]:
                    counts["scanned"] += 1
                    try:
                        pending.extend(self._vitals_rows(connection, archive_id, counts, seen))
                    except sqlite3.Error:
                        raise
                    except Exception as error:  # noqa: BLE001 - counted by class, never shown
                        counts["failed"] += 1
                        failures[type(error).__name__] += 1
                    if progress is not None and counts["scanned"] % VITALS_PROGRESS_EVERY == 0:
                        progress(report())
                if not pending:
                    continue
                if not apply:
                    counts["derived_records"] += len(pending)
                    continue
                connection.execute("BEGIN IMMEDIATE")
                try:
                    inserted = sum(
                        connection.execute(
                            "INSERT INTO records VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING", row
                        ).rowcount
                        for row in pending
                    )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                # A row an upload stored meanwhile is already present, not derived.
                counts["derived_records"] += inserted
                counts["already_present"] += len(pending) - inserted
        return report()

    def _vitals_rows(self, connection, archive_id: bytes, counts: Counter, seen: set) -> list:
        """Sealed record rows derivable from one archived original and not yet stored."""
        found = connection.execute(
            "SELECT data FROM apple_archive WHERE id = ?", (archive_id,)
        ).fetchone()
        if found is None:
            return []
        records = derived_vitals(json.loads(self.decrypt(found[0], archive_id)))
        if records is None:
            return []
        counts["matched"] += 1
        if not records:
            counts["unusable"] += 1
            return []
        rows = []
        for record in records:
            key = self._record_key("apple", record)
            stored = connection.execute("SELECT 1 FROM records WHERE id = ?", (key,)).fetchone()
            if key in seen or stored is not None:
                counts["already_present"] += 1
                continue
            seen.add(key)
            payload = _encoded({"provider": "apple", **record})
            rows.append((key, self._fingerprint("apple", record), self.encrypt(payload, key)))
        return rows
