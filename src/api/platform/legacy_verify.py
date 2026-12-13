"""Phase E: the legacy import checked in memory (CONT-13d; CONTAINER_PLATFORM.md 9.3).

:func:`verify` reads every store twice, once through the legacy SQLite store over the private
copy in ``migration-scratch`` and once through the PostgreSQL store over the ``phi_app`` pool,
and compares SHA-256 digests of canonical JSON. Nothing is kept but counts: per store
``digest_total`` (units compared) and ``digest_matches`` (units equal), the documented known
differences by name, and the name of each check that differed. No value, title, name, file name
or identifier is logged, raised, printed or written to ``ops.migration_step``.

What is compared, per store:

* **apple**: per-entity counts and the multiset of decrypted original digests
  (:func:`api.platform.legacy_apple.legacy_figures` and ``target_figures``, 9.3 items 1 and 4);
  every sample, sleep segment and workout as a record (provider, kind, every field, times as UTC
  instant plus offset), as a multiset hashed into :data:`BUCKETS` buckets; the daily-total labels
  in rank order; the conflicting workouts; ``status`` for each of the last :data:`STATUS_DAYS`
  days; ``daily_history`` over the same days; ``metric_history`` of every family over the last
  365 days; ``metric_units``; and every Apple workout's list item and detail.
* **clinical, profile, medicines, journal, planning**: the legacy ``export_all()`` section counts
  against the target tables (9.3 item 1), then every read the dashboard makes, driven by the
  identifiers in the export (each document, review, medicine, dose page, journal page, proposal,
  plan lineage, risk text version and so on) on both stores; each document's bytes by digest
  (9.3 item 3).

Known differences (and only these) are normalised before the comparison, each named and counted
in the store's counts (:data:`KNOWN_DIFFERENCES`):

* ``workout_refs``: an Apple workout's public ref is an HMAC of the SQLite record id there and of
  provider and external id here. Each legacy ref is replaced by the ref PostgreSQL must derive.
* ``followup_ids_rekeyed`` and ``calendar_uids_rekeyed``: the derived identifiers of request
  checklist items and checklist calendar entries are keyed under ``pg clinical identity v1``.
  Each legacy identifier is replaced by the one PostgreSQL must derive, and the calendar entries
  are put back in uid order. The unified feed's UIDs (``calendar uid v1``) are not re-keyed.
* ``document_date_source``: the raw metadata of a document names its ``date_source`` in SQLite
  only.
* ``goal_keys_absent``: an everyday goal key a profile saved before that goal existed reads as
  None here and is absent there.
* ``measurement_time_missing``: a weight or height stored without its time carries the import's
  clock here.
* ``followup_orphans`` and ``calendar_orphans``: legacy rows ``import_all`` does not carry
  because no stored document or known exam produces them (no read shows them). Counted, and kept
  out of the row-count comparison only.
* ``drafts_dropped`` and ``drafts_converted``: a document's AI drafts that break a
  ``model_draft`` rule are left out by ``import_all`` and older-shaped ones are converted
  without changing a value (CUTOVER-FIX-2, ``clinical_store._import_drafts``). The legacy reads
  see each such document's drafts as the import keeps them (:func:`_legacy_store`), and both
  are counted.
* ``conflict_floor``: an older SQLite version kept only a count of conflicting workouts (the
  ``workout_conflicts`` metadata), which SQLite's ``status`` still reports as a floor:
  ``max(floor, identities)``. Those conflicts have no identity, so the replay cannot write them
  and PostgreSQL reports its rows. When the floor is above the identities, the legacy
  ``workout_conflicts`` (in ``status`` and the per-entity counts) is replaced by the identity
  count, and the count holds how many conflicts the floor added (``floor - identities``). A
  conflict with an identity that is missing on PostgreSQL is still a difference.

Reads that stamp (the clinical calendar's sequences, a seeded plan revision) run on PostgreSQL in
a savepoint that is always rolled back, so verification never changes ``phi_local``. The legacy
side reads the private copy, which phase F deletes.

Exit codes in :class:`api.platform.legacy_import.Report`: 0 every unit equal, 3 any difference
or a store that could not be read, 4 the database is unavailable.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from .jobs import EXIT_CONFIG, EXIT_OK, EXIT_UNAVAILABLE
from .legacy_import import (
    LEGACY_FILES,
    RECORD_SECTIONS,
    Context,
    MigrationError,
    Report,
    _legacy_home,
    target_rows,
)

PHASE = "e"
#: Days of ``status`` and ``daily_history`` compared, ending today (9.3 item 2).
STATUS_DAYS = 400
#: Consecutive ``status`` days the legacy store answers from one scan (``status_days``): about
#: four scans for :data:`STATUS_DAYS`, with memory bounded by a chunk's days (CONT-17-FIX M1).
STATUS_CHUNK_DAYS = 100
#: The ``metric_history`` window, ending today.
METRIC_DAYS = 365
#: Buckets of the record multiset: a changed record moves between two of them.
BUCKETS = 4096
WORKOUT_PAGE = 100
DOSE_PAGE = 200
JOURNAL_PAGE = 100
MEDICINE_LANE_DAYS = 3650
JOURNAL_WINDOW_DAYS = 3650
PLAN_WINDOW_DAYS = 399
KNOWN_DIFFERENCES = (
    "workout_refs",
    "followup_ids_rekeyed",
    "calendar_uids_rekeyed",
    "document_date_source",
    "goal_keys_absent",
    "measurement_time_missing",
    "followup_orphans",
    "calendar_orphans",
    "conflict_floor",
    "drafts_dropped",
    "drafts_converted",
)
#: Every count :func:`verify` may report for a store; part of every store's ``migration:<store>``
#: scope in ``legacy_import.MIGRATION_COUNT_KEYS``, which ``init`` seeds.
COUNT_KEYS = (
    "digest_total",
    "digest_matches",
    "differences",
    "checks",
    "checks_failed",
    "read_failures",
    "present",
    "status_fallback",
    *KNOWN_DIFFERENCES,
)
#: The target table each legacy ``export_all`` section lands in, one row each (9.3 item 1).
SECTION_TABLES: Mapping[str, Mapping[str, str]] = {
    "clinical": {
        "documents": "clinical_document",
        "results": "lab_result",
        "reminder": "reminder",
        "followup": "followup_item",
        "egress": "egress_log",
        "calendar_events": "calendar_event",
        "exam_plan": "exam_plan",
    },
    "profile": {
        "profile": "owner_profile",
        "training_plan_revision": "training_plan_revision",
        "training_preference": "workout_preference",
    },
    "medicines": {"medicine": "medicine", "medicine_dose": "medicine_dose"},
    "journal": {"journal_entry": "journal_entry"},
    "planning": {section: section for section in RECORD_SECTIONS["planning"]},
}
_HEX_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


# --------------------------------------------------------------------------- canonical digests


def _default(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return {"bytes": bytes(value).hex()}
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, UUID):
        return value.hex
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, set | frozenset):
        return sorted(value, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    return {"type": type(value).__name__, "text": str(value)}


def _text(value: Any, sort_keys: bool) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=sort_keys, separators=(",", ":"), default=_default
    )


def _digest(value: Any, sort_keys: bool) -> bytes:
    return hashlib.sha256(_text(value, sort_keys).encode("utf-8")).digest()


def _outcome(read: Callable[[], Any]) -> Any:
    """A read's payload, or its exception class (never its text) when both sides may raise."""
    from ..localdb.contracts import LocalStorageUnavailable

    try:
        return read()
    except LocalStorageUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - compared by class only; the text may hold values
        return _Failed(type(exc).__name__)


@dataclass(frozen=True)
class _Failed:
    kind: str


def _remap(value: Any, mapping: Mapping[str, str]) -> Any:
    """``value`` with every 32-hex identifier in ``mapping`` replaced (legacy side only)."""
    if not mapping or isinstance(value, _Failed):
        return value
    text = _text(value, False)
    replaced = _HEX_ID.sub(lambda found: mapping.get(found.group(0), found.group(0)), text)
    return value if replaced == text else json.loads(replaced)


class _Tally:
    """Units compared and matched for one store; check names only, never values."""

    def __init__(self, sort_keys: bool) -> None:
        self.sort_keys = sort_keys
        self.total = 0
        self.matches = 0
        self.checks = 0
        self.failed: list[str] = []
        self.read_failures = 0
        self.known: Counter = Counter()
        # Legacy ``status`` days read one scan each because their chunk's single scan raised.
        self.status_fallback = 0

    def add(self, check: str, total: int, matches: int) -> None:
        self.checks += 1
        self.total += total
        self.matches += matches
        if matches != total and check not in self.failed:
            self.failed.append(check)

    def same(self, check: str, legacy: Any, target: Any) -> bool:
        if isinstance(legacy, _Failed) or isinstance(target, _Failed):
            self.read_failures += 1
        equal = hmac.compare_digest(
            _digest(legacy, self.sort_keys), _digest(target, self.sort_keys)
        )
        self.add(check, 1, int(equal))
        return equal

    def pair(
        self,
        check: str,
        legacy: Callable[[], Any],
        target: Callable[[], Any],
        normalise: Callable[[Any, Any], tuple[Any, Any]] | None = None,
    ) -> None:
        found = _outcome(legacy), _outcome(target)
        if normalise is not None and not any(isinstance(side, _Failed) for side in found):
            found = normalise(*found)
        self.same(check, *found)

    def counts(self) -> dict[str, int]:
        return {
            "digest_total": self.total,
            "digest_matches": self.matches,
            "differences": self.total - self.matches,
            "checks": self.checks,
            "checks_failed": len(self.failed),
            "read_failures": self.read_failures,
            **({"status_fallback": self.status_fallback} if self.status_fallback else {}),
            **{name: self.known[name] for name in KNOWN_DIFFERENCES if self.known[name]},
        }


class _Multiset:
    """An order-free digest of many records: per bucket a count and a sum of SHA-256 values.

    Uses a fixed few kilobytes however many records there are; a changed, missing or extra
    record makes its bucket(s) differ.
    """

    def __init__(self) -> None:
        self.counts = [0] * BUCKETS
        self.sums = [0] * BUCKETS

    def add(self, digest: bytes) -> None:
        bucket = int.from_bytes(digest[:4], "big") % BUCKETS
        self.counts[bucket] += 1
        self.sums[bucket] = (self.sums[bucket] + int.from_bytes(digest, "big")) % (1 << 256)

    def compare(self, other: _Multiset) -> tuple[int, int]:
        total = max(sum(self.counts), sum(other.counts))
        matches = sum(
            count
            for count, other_count, value, other_value in zip(
                self.counts, other.counts, self.sums, other.sums, strict=True
            )
            if count == other_count and value == other_value
        )
        return total, matches


def _compare_multisets(tally: _Tally, check: str, legacy: _Multiset, target: _Multiset) -> None:
    total, matches = legacy.compare(target)
    tally.add(check, max(total, 1), matches if total else 1)


def _compare_counters(tally: _Tally, check: str, legacy: Counter, target: Counter) -> None:
    total = max(sum(legacy.values()), sum(target.values()))
    matches = sum((legacy & target).values())
    tally.add(check, max(total, 1), matches if total else 1)


def _compare_sequences(tally: _Tally, check: str, legacy: list, target: list) -> None:
    total = max(len(legacy), len(target))
    matches = sum(1 for a, b in zip(legacy, target, strict=False) if a == b)
    tally.add(check, max(total, 1), matches if total else 1)


# --------------------------------------------------------------------------- target reads


class _NoWritePool:
    """The ``phi_app`` pool for verification: every write transaction is rolled back.

    A read that stamps (calendar sequences, a seeded plan revision) runs its statements in a
    savepoint that is always rolled back, so the result is what the dashboard would answer and
    ``phi_local`` is left exactly as the import wrote it.
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)

    @contextlib.contextmanager
    def transaction(self, **options: Any) -> Iterator[Any]:
        with self._pool.transaction(**options) as connection:
            if options.get("write"):
                with connection.transaction(force_rollback=True):
                    yield connection
            else:
                yield connection


def _table_count(pool: Any, table: str) -> int:
    from psycopg import sql

    query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
    with pool.transaction(snapshot=True) as connection:
        return int(connection.execute(query).fetchone()[0])


def _compare_section_counts(
    tally: _Tally, store: str, pool: Any, expected: Mapping[str, int]
) -> None:
    for section, table in SECTION_TABLES[store].items():
        tally.add(f"count:{section}", 1, int(expected[section] == _table_count(pool, table)))


# --------------------------------------------------------------------------- Apple Health


def _moment(value: Any) -> list:
    from ..localdb.sync_store import _moment as parse

    instant, offset = parse(value)
    return [instant.isoformat(), offset]


def _stored_moment(instant: datetime | None, offset: int | None) -> list | None:
    if instant is None:
        return None
    return [instant.astimezone(UTC).isoformat(), offset]


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _legacy_record(provider: str, record: dict) -> list:
    """A legacy record in the shape :func:`_target_records` reads (raises on a malformed one)."""
    kind = record.get("kind")
    end = record.get("end")
    if kind == "metric":
        return [
            "metric", provider, record["name"], record["unit"], record.get("source"),
            _moment(record["start"]), None if end is None else _moment(end),
            float(record["value"]), _float(record.get("minimum")), _float(record.get("maximum")),
        ]  # fmt: skip
    if kind == "sleep":
        return [
            "sleep", provider, record["stage"], record.get("source"), _moment(record["start"]),
            _moment(end),
        ]  # fmt: skip
    if kind == "workout":
        return [
            "workout", provider, record["id"], record["name"], record.get("source"),
            _moment(record["start"]), _moment(end), float(record["duration_seconds"]),
        ]  # fmt: skip
    return ["unknown", provider, kind]


_TARGET_RECORDS = (
    (
        "metric",
        (
            "SELECT p.name, m.name, u.label, src.label, s.start_at, s.start_offset_min, s.end_at,"
            " s.end_offset_min, s.value, s.minimum, s.maximum"
            " FROM health.health_sample s JOIN health.provider p ON p.provider_id = s.provider_id"
            " JOIN health.metric m ON m.metric_id = s.metric_id"
            " JOIN health.unit u ON u.unit_id = s.unit_id"
            " LEFT JOIN health.source src ON src.source_id = s.source_id"
        ),
    ),
    (
        "sleep",
        (
            "SELECT p.name, s.stage, src.label, s.start_at, s.start_offset_min, s.end_at,"
            " s.end_offset_min FROM health.sleep_segment s"
            " JOIN health.provider p ON p.provider_id = s.provider_id"
            " LEFT JOIN health.source src ON src.source_id = s.source_id"
        ),
    ),
    (
        "workout",
        (
            "SELECT p.name, w.external_id, w.name, src.label, w.start_at, w.start_offset_min,"
            " w.end_at, w.end_offset_min, w.duration_seconds FROM health.workout w"
            " JOIN health.provider p ON p.provider_id = w.provider_id"
            " LEFT JOIN health.source src ON src.source_id = w.source_id"
        ),
    ),
)


def _target_record(kind: str, row: tuple) -> list:
    if kind == "metric":
        provider, name, unit, source, start, start_off, end, end_off, value, low, high = row[:11]
        return [
            "metric", provider, name, unit, source, _stored_moment(start, start_off),
            _stored_moment(end, end_off), float(value), _float(low), _float(high),
        ]  # fmt: skip
    if kind == "sleep":
        provider, stage, source, start, start_off, end, end_off = row
        return [
            "sleep", provider, stage, source, _stored_moment(start, start_off),
            _stored_moment(end, end_off),
        ]  # fmt: skip
    provider, external_id, name, source, start, start_off, end, end_off, duration = row
    return [
        "workout", provider, external_id, name, source, _stored_moment(start, start_off),
        _stored_moment(end, end_off), float(duration),
    ]  # fmt: skip


@dataclass
class _AppleLegacy:
    records: _Multiset = field(default_factory=_Multiset)
    labels: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    refs: dict[str, str] = field(default_factory=dict)  # legacy ref -> expected target ref


def _apple_legacy(scratch: Path, root_key: bytes, target: Any) -> _AppleLegacy:
    """One pass over the legacy records: their multiset, label and conflict keys, refs."""
    from ..health_overview import KIND_FOR_NAME
    from . import legacy_apple

    legacy = legacy_apple.LegacyApple(scratch, root_key)
    found = _AppleLegacy()
    labels = legacy.labels()
    wanted = {record_id for _, record_id in labels}
    conflicts = set(legacy_apple._conflict_ids(legacy.metadata()))
    labelled: dict[bytes, tuple[bytes, str | None]] = {}
    conflicting: dict[bytes, str] = {}
    for _, key, provider, record in legacy.records():
        canonical = _legacy_record(provider, record)
        digest = _digest(canonical, False)
        found.records.add(digest)
        if key in wanted:
            labelled[key] = (digest, KIND_FOR_NAME.get(record.get("name")))
        if provider == "apple" and record.get("kind") == "workout":
            legacy_ref = legacy._store.workout_ref(key)
            found.refs[legacy_ref] = target._details.ref("apple", record["id"]).hex()
            if key in conflicts:
                conflicting[key] = record["id"]
    found.labels = [
        (labelled[record_id][0].hex(), labelled[record_id][1]) if record_id in labelled else None
        for _, record_id in labels
    ]
    found.conflicts = sorted(conflicting.get(key, "") for key in conflicts)
    return found


_TARGET_LABELS = (
    "SELECT p.name, m.name, u.label, src.label, s.start_at, s.start_offset_min, s.end_at,"
    " s.end_offset_min, s.value, s.minimum, s.maximum, l.target"
    " FROM health.daily_total_label l JOIN health.health_sample s ON s.sample_id = l.sample_id"
    " JOIN health.provider p ON p.provider_id = s.provider_id"
    " JOIN health.metric m ON m.metric_id = s.metric_id"
    " JOIN health.unit u ON u.unit_id = s.unit_id"
    " LEFT JOIN health.source src ON src.source_id = s.source_id ORDER BY l.rank"
)


def _apple_target(pool: Any) -> tuple[_Multiset, list, list]:
    records = _Multiset()
    with pool.transaction(snapshot=True) as connection:
        for kind, query in _TARGET_RECORDS:
            with connection.cursor(name=f"phi_verify_{kind}") as cursor:
                cursor.itersize = 2000
                cursor.execute(query)
                for row in cursor:
                    records.add(_digest(_target_record(kind, row), False))
        labels = [
            (_digest(_target_record("metric", row[:11]), False).hex(), row[11])
            for row in connection.execute(_TARGET_LABELS)
        ]
        conflicts = sorted(
            external_id
            for (external_id,) in connection.execute(
                "SELECT w.external_id FROM health.workout_conflict c"
                " JOIN health.workout w ON w.workout_id = c.workout_id WHERE w.provider_id = 1"
            )
        )
    return records, labels, conflicts


def _workouts(store: Any, zone: ZoneInfo) -> tuple[dict, dict[str, dict]]:
    """Every list page of a store's Apple workouts: the first page's totals and items by ref."""
    items: dict[str, dict] = {}
    head: dict = {}
    cursor = None
    while True:
        page = store.list_workouts(cursor=cursor, limit=WORKOUT_PAGE, timezone=zone)
        if not head:
            head = {"total": page["total"], "unmapped_names": page["unmapped_names"]}
        for item in page["workouts"]:
            items[item["ref"]] = item
        cursor = page["next_cursor"]
        if cursor is None or len(items) >= page["total"]:
            return head, items


def _legacy_status_reads(
    store: Any, zone: ZoneInfo, days: list[date], options: Mapping[str, Any], tally: _Tally
) -> dict[date, Callable[[], Any]]:
    """A read of the legacy ``status`` for each day, the days answered in chunks of one scan.

    ``status`` decrypts every record, so asking it day by day costs days x records (most of the
    6,133 s verify took in the 2 M-sample rehearsal, CONT-17). ``status_days`` answers
    :data:`STATUS_CHUNK_DAYS` consecutive days from one scan with the same results, its memory
    bounded by the chunk. When a chunk's scan raises, that chunk's days are read with ``status``
    one by one, so each day's outcome (payload or exception class) is exactly what it was; they
    are counted in ``status_fallback``.
    """
    reads: dict[date, Callable[[], Any]] = {}
    for first in range(0, len(days), STATUS_CHUNK_DAYS):
        chunk = days[first : first + STATUS_CHUNK_DAYS]
        try:
            found = store.status_days(zone, chunk, **options)
        except Exception:  # noqa: BLE001 - each day is then read on its own and compared by class
            tally.status_fallback += len(chunk)
            for day in chunk:
                reads[day] = lambda day=day: store.status(zone, day, **options)
            continue
        for day in chunk:
            reads[day] = lambda value=found[day]: value
    return reads


def _verify_apple(
    context: Context, tally: _Tally, pool: Any, zone: ZoneInfo, now: datetime
) -> None:
    from ..localdb.sync_store import SyncStore
    from ..sync_store import SyncStore as SqliteSyncStore
    from . import legacy_apple

    scratch, root_key = Path(context.scratch), context.root_key
    target = SyncStore(pool, root_key=root_key, clock=context.now)
    legacy_store = SqliteSyncStore(scratch, root_key=root_key)

    # The older count-only conflicts (``conflict_floor`` in the module notes).
    metadata = legacy_apple.LegacyApple(scratch, root_key).metadata()
    identities = len(legacy_apple._conflict_ids(metadata))
    floor = legacy_apple._conflict_floor(metadata)
    excused = max(0, floor - identities)
    tally.known["conflict_floor"] += excused

    def floored(value: Any) -> Any:
        return identities if excused and value == floor else value

    # 9.3 items 1 and 4: per-entity counts and the multiset of original digests.
    legacy_figures = legacy_apple.legacy_figures(scratch, root_key)
    target_figures = legacy_apple.target_figures(target)
    for name in sorted(set(legacy_figures.counts) | set(target_figures.counts)):
        old = legacy_figures.counts.get(name, 0)
        if name == "conflicts":
            old = floored(old)
        equal = old == target_figures.counts.get(name, 0)
        tally.add(f"count:{name}", 1, int(equal))
    _compare_counters(tally, "originals", legacy_figures.originals, target_figures.originals)
    del legacy_figures, target_figures

    # Every record, every label in rank order, the conflicting workouts.
    legacy = _apple_legacy(scratch, root_key, target)
    records, labels, conflicts = _apple_target(pool)
    _compare_multisets(tally, "records", legacy.records, records)
    _compare_sequences(tally, "labels", legacy.labels, labels)
    tally.same("conflicts", legacy.conflicts, conflicts)
    tally.known["workout_refs"] += len(legacy.refs)
    refs = legacy.refs

    def remapped(old: Any, new: Any) -> tuple[Any, Any]:
        return _remap(old, refs), new

    def status(old: Any, new: Any) -> tuple[Any, Any]:
        old, new = remapped(old, new)
        if isinstance(old, dict) and "workout_conflicts" in old:
            old = {**old, "workout_conflicts": floored(old["workout_conflicts"])}
        return old, new

    # The dashboard's reads (9.3 item 2).
    today = now.astimezone(zone).date()
    options = {"now": now, "require_interval_consistency": True, "include_metric_trend": True}
    days = [today - timedelta(days=offset) for offset in range(STATUS_DAYS)]
    legacy_reads = _legacy_status_reads(legacy_store, zone, days, options, tally)
    for day in days:
        tally.pair(
            "status",
            legacy_reads[day],
            lambda day=day: target.status(zone, day, **options),
            status,
        )
    first = today - timedelta(days=STATUS_DAYS - 1)
    tally.pair(
        "daily_history",
        lambda: legacy_store.daily_history(zone, first, today),
        lambda: target.daily_history(zone, first, today),
    )
    from ..apple_metric_rules import FAMILIES

    start = today - timedelta(days=METRIC_DAYS - 1)
    for family in FAMILIES:
        tally.pair(
            "metric_history",
            lambda family=family: legacy_store.metric_history(family, zone, start, today),
            lambda family=family: target.metric_history(family, zone, start, today),
        )
    tally.pair("metric_units", legacy_store.metric_units, target.metric_units)

    legacy_head, legacy_items = _workouts(legacy_store, zone)
    target_head, target_items = _workouts(target, zone)
    tally.same("workout_list", legacy_head, target_head)
    expected = set(refs.values())
    unexpected = set(target_items) - expected
    tally.add("workout_list", 1, int(not unexpected and len(legacy_items) == len(target_items)))
    for legacy_ref, target_ref in refs.items():
        if legacy_ref not in legacy_items and target_ref not in target_items:
            continue  # neither store lists it (not an Apple workout the list shows)
        tally.same(
            "workout_item",
            _remap(legacy_items.get(legacy_ref), refs),
            target_items.get(target_ref),
        )
        tally.pair(
            "workout_detail",
            lambda ref=legacy_ref: legacy_store.workout_detail(ref, zone),
            lambda ref=target_ref: target.workout_detail(ref, zone),
            remapped,
        )


# --------------------------------------------------------------------------- record stores


def _legacy_store(store: str, home: Path, context: Context, today: date) -> Any:
    if store == "clinical":
        from ..personal_clinical import ClinicalStore, _encoded

        class DraftsAsImported(ClinicalStore):
            """The legacy store with chosen documents' AI drafts as ``import_all`` keeps them
            (``draft_overrides``: document id -> the kept drafts, or None for no list)."""

            draft_overrides: dict[str, list[dict] | None]

            def _open(self, data: bytes, associated: str) -> bytes:
                plain = super()._open(data, associated)
                identifier = associated.removeprefix("metadata:")
                if identifier == associated or identifier not in self.draft_overrides:
                    return plain
                fields = json.loads(plain)
                kept = self.draft_overrides[identifier]
                if kept is None:
                    fields.pop("_model_drafts", None)
                else:
                    fields["_model_drafts"] = kept
                return _encoded(fields)

        legacy = DraftsAsImported(home)
        legacy.draft_overrides = {}
        return legacy
    if store == "profile":
        from ..personal_profile import ProfileStore
        from ..training_preferences import TrainingPreferenceStore

        return ProfileStore(home), TrainingPreferenceStore(home)
    if store == "medicines":
        from ..medicines import MedicineStore

        return MedicineStore(home, today=lambda: today)
    if store == "journal":
        from ..journal import JournalStore

        return JournalStore(home, today=lambda: today, now=context.now)
    if store == "planning":
        from ..planning_store import PlanningStore

        return PlanningStore(home, now=context.now)
    raise MigrationError("store_unknown")


def _target_store(store: str, pool: Any, context: Context, today: date, scratch: Path) -> Any:
    key = context.root_key
    if store == "clinical":
        from ..localdb.clinical_store import ClinicalStore

        home = scratch / "verify-clinical"
        home.mkdir(mode=0o700, exist_ok=True)
        return ClinicalStore(pool, home=home, root_key=key, clock=context.now)
    if store == "profile":
        from ..localdb.profile_store import ProfileStore
        from ..localdb.training_store import TrainingPreferenceStore

        return (
            ProfileStore(pool, clock=context.now),
            TrainingPreferenceStore(pool, root_key=key, clock=context.now),
        )
    if store == "medicines":
        from ..localdb.medicine_store import MedicineStore

        return MedicineStore(pool, root_key=key, today=lambda: today, clock=context.now)
    if store == "journal":
        from ..localdb.journal_store import JournalStore

        return JournalStore(pool, root_key=key, today=lambda: today, clock=context.now)
    if store == "planning":
        from ..localdb.planning_store import PlanningStore

        return PlanningStore(pool, key, now=context.now)
    raise MigrationError("store_unknown")


def _export(store: str, legacy: Any) -> dict[str, list]:
    if store == "profile":
        export = {**legacy[0].export_all(), **legacy[1].export_all()}
    else:
        export = legacy.export_all()
    if set(export) != set(RECORD_SECTIONS[store]):
        raise MigrationError("export_invalid")
    return export


# ----- clinical


def _clinical_maps(legacy: Any, target: Any, export: dict) -> tuple[dict, dict]:
    """Legacy derived identifier -> the one PostgreSQL derives (followups, calendar uids)."""
    from .. import clinical_exams
    from ..personal_clinical import _encoded

    followups: dict[str, str] = {}
    exam_keys = set(clinical_exams._ALIASES)
    for document in export["documents"]:
        review = document["fields"].get("_review") or {}
        listed = [
            exam["key"]
            for exam in review.get("request_exams") or []
            if isinstance(exam, dict) and isinstance(exam.get("key"), str)
        ]
        exam_keys.update(listed)
        for exam_key in ("review-request", *listed):
            old = legacy._followup_id(document["id"], exam_key)
            followups[old] = target._followup_id(document["id"], exam_key)
    for section in ("results", "exam_plan"):
        exam_keys.update(
            row["fields"]["exam_key"]
            for row in export[section]
            if isinstance(row["fields"].get("exam_key"), str)
        )
    calendar = {
        hmac.digest(legacy._fingerprint_key, _encoded({"calendar": key}), "sha256").hex()[:32]: (
            target._calendar_uid(key)
        )
        for key in exam_keys
    }
    return followups, calendar


def _calendar_text(text: Any, reminder_uid: str | None) -> Any:
    """An ICS file with its checklist events in uid order (the order PostgreSQL writes)."""
    if not isinstance(text, str):
        return text
    lines = text.split("\r\n")
    head: list[str] = []
    events: list[list[str]] = []
    tail: list[str] = []
    current: list[str] | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = [line]
        elif current is not None:
            current.append(line)
            if line == "END:VEVENT":
                events.append(current)
                current = None
        elif events:
            tail.append(line)
        else:
            head.append(line)

    def uid(event: list[str]) -> str:
        return next((line for line in event if line.startswith("UID:")), "")

    reminder = [
        event for event in events if reminder_uid and uid(event).startswith(f"UID:{reminder_uid}")
    ]
    others = sorted((event for event in events if event not in reminder), key=uid)
    return "\r\n".join(head + [line for event in reminder + others for line in event] + tail)


def _draft_overrides(tally: _Tally, export: dict) -> dict[str, list[dict] | None]:
    """The documents whose AI drafts ``import_all`` left out or converted, with the drafts it
    kept (None: no list, as PostgreSQL reads a document without drafts or cross-check)."""
    from ..localdb.clinical_store import _import_drafts

    overrides: dict[str, list[dict] | None] = {}
    for row in export["documents"]:
        fields = row["fields"]
        if not isinstance(fields, dict) or not fields.get("_model_drafts"):
            continue
        drafts = _import_drafts(fields["_model_drafts"])
        if not drafts.changed:
            continue
        tally.known["drafts_dropped"] += sum(drafts.dropped.values())
        tally.known["drafts_converted"] += drafts.converted
        listed = drafts.kept or fields.get("_crosscheck") is not None
        overrides[row["id"]] = drafts.kept if listed else None
    return overrides


def _verify_clinical(tally: _Tally, legacy: Any, target: Any, export: dict, pool: Any) -> None:
    # CUTOVER-FIX-2: every legacy read sees the drafts the import kept (export taken before).
    legacy.draft_overrides = _draft_overrides(tally, export)
    orphans = sum(1 for row in export["followup"] if row.get("origin") is None)
    calendar_orphans = sum(
        1 for row in export["calendar_events"] if not isinstance(row.get("exam_key"), str)
    )
    expected = {section: len(export[section]) for section in SECTION_TABLES["clinical"]}
    expected["followup"] -= orphans
    expected["calendar_events"] -= calendar_orphans
    _compare_section_counts(tally, "clinical", pool, expected)
    tally.known["followup_orphans"] += orphans
    tally.known["calendar_orphans"] += calendar_orphans
    tally.add("count:document_content", 1, int(
        _table_count(pool, "clinical_document_content") == len(export["documents"])
    ))  # fmt: skip

    followups, calendar = _clinical_maps(legacy, target, export)
    carried = [
        row for row in export["followup"] if row.get("origin") in ("request", "review-request")
    ]
    tally.known["followup_ids_rekeyed"] += sum(1 for row in carried if row["id"] in followups)
    tally.known["calendar_uids_rekeyed"] += sum(
        1 for row in export["calendar_events"] if row["id"] in calendar
    )
    mapping = {**followups, **calendar}
    reminder_uid = export["reminder"][0]["fields"].get("uid") if export["reminder"] else None

    def remapped(old: Any, new: Any) -> tuple[Any, Any]:
        return _remap(old, mapping), new

    def events(old: Any, new: Any) -> tuple[Any, Any]:
        old = _remap(old, mapping)
        if isinstance(old, dict) and isinstance(old.get("tests"), list):
            old = {**old, "tests": sorted(old["tests"], key=lambda test: str(test.get("uid")))}
        return old, new

    def ics(old: Any, new: Any) -> tuple[Any, Any]:
        return _calendar_text(_remap(old, mapping), reminder_uid), new

    def document(old: Any, new: Any) -> tuple[Any, Any]:
        if old is None or new is None:
            return old, new
        (old_fields, old_bytes), (new_fields, new_bytes) = old, new
        if (
            isinstance(old_fields, dict)
            and isinstance(new_fields, dict)
            and "date_source" in old_fields
            and "date_source" not in new_fields
        ):
            old_fields = {k: v for k, v in old_fields.items() if k != "date_source"}
            tally.known["document_date_source"] += 1
        # 9.3 item 3: the decrypted bytes by digest.
        tally.add(
            "document_bytes",
            1,
            int(
                hashlib.sha256(bytes(old_bytes)).digest()
                == hashlib.sha256(bytes(new_bytes)).digest()
            ),
        )
        return _remap(old_fields, mapping), new_fields

    tally.pair("status", legacy.status, target.status, remapped)
    for row in export["documents"]:
        identifier = row["id"]
        tally.pair(
            "review",
            lambda i=identifier: legacy.review(i),
            lambda i=identifier: target.review(i),
            remapped,
        )
        tally.pair(
            "document",
            lambda i=identifier: legacy.document(i),
            lambda i=identifier: target.document(i),
            document,
        )
    tally.pair("results", legacy.results, target.results, remapped)
    tally.pair("panels", legacy.panels, target.panels, remapped)
    tally.pair("egress", legacy.egress, target.egress, remapped)
    tally.pair("exam_plans", legacy.exam_plans, target.exam_plans, remapped)
    # The calendar reads stamp first, as on any read (rolled back on PostgreSQL).
    tally.pair("calendar_events", legacy.calendar_events, target.calendar_events, events)
    tally.pair("calendar", legacy.calendar, target.calendar, ics)
    tally.pair(
        "crosscheck_queue",
        lambda: legacy.crosscheck_queue(force=True),
        lambda: target.crosscheck_queue(force=True),
        remapped,
    )


# ----- profile


def _verify_profile(tally: _Tally, legacy: Any, target: Any, export: dict, pool: Any) -> None:
    from ..localdb.profile_store import _GOAL_FIELDS, _MEASUREMENTS

    _compare_section_counts(
        tally, "profile", pool, {s: len(export[s]) for s in SECTION_TABLES["profile"]}
    )

    def profile(old: Any, new: Any) -> tuple[Any, Any]:
        if not isinstance(old, dict) or not isinstance(new, dict):
            return old, new
        new = dict(new)
        for key in _GOAL_FIELDS:
            if key not in old and key in new and new[key] is None:
                del new[key]
                tally.known["goal_keys_absent"] += 1
        for value_key, time_key in _MEASUREMENTS.items():
            if (
                old.get(value_key) is not None
                and time_key in old
                and old[time_key] is None
                and isinstance(new.get(time_key), str)
            ):
                new[time_key] = None
                tally.known["measurement_time_missing"] += 1
        return old, new

    tally.pair("profile", legacy[0].get, target[0].get, profile)
    # A plan saved before revisions existed and never read since is seeded by the first read,
    # "dated now", on each store. The target's read is given the legacy seed's time, so the
    # two reads agree on "now" (the seed itself is rolled back on PostgreSQL).
    revisions = _outcome(legacy[0].plan_revisions)
    reader = target[0]
    if (
        not export["training_plan_revision"]
        and isinstance(revisions, list)
        and len(revisions) == 1
        and revisions[0].get("seeded") is True
        and isinstance(revisions[0].get("saved_at"), str)
    ):
        from ..localdb.profile_store import ProfileStore

        with contextlib.suppress(ValueError):
            seeded_at = datetime.fromisoformat(revisions[0]["saved_at"])
            reader = ProfileStore(pool, clock=lambda: seeded_at)
    tally.same("plan_revisions", revisions, _outcome(reader.plan_revisions))
    tally.pair("training_preference", legacy[1].get, target[1].get)


# ----- medicines


def _dates(values: Iterator[Any]) -> list[date]:
    found = []
    for value in values:
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                found.append(date.fromisoformat(value[:10]))
    return found


def _windows(first: date, last: date, days: int) -> Iterator[tuple[date, date]]:
    while first <= last:
        end = min(last, first + timedelta(days=days - 1))
        yield first, end
        first = end + timedelta(days=1)


def _pages(read: Callable[[str | None], Any], key: str) -> list:
    """Every page of a keyset read (``next_before``), each page's payload as read."""
    pages, before = [], None
    for _ in range(100_000):
        page = read(before)
        pages.append(page)
        if not isinstance(page, dict) or not page.get("next_before"):
            break
        before = page["next_before"]
        if not page.get(key):
            break
    return pages


def _verify_medicines(
    tally: _Tally, legacy: Any, target: Any, export: dict, pool: Any, today: date
) -> None:
    _compare_section_counts(
        tally, "medicines", pool, {s: len(export[s]) for s in SECTION_TABLES["medicines"]}
    )
    tally.pair("list", lambda: legacy.list(today), lambda: target.list(today))
    for row in export["medicine"]:
        identifier = row["id"]
        tally.pair("get", lambda i=identifier: legacy.get(i), lambda i=identifier: target.get(i))
        tally.pair(
            "doses",
            lambda i=identifier: _pages(lambda b: legacy.doses(i, b, DOSE_PAGE), "doses"),
            lambda i=identifier: _pages(lambda b: target.doses(i, b, DOSE_PAGE), "doses"),
        )
    days = _dates(
        value
        for row in export["medicine"] + export["medicine_dose"]
        for key, value in row["record"].items()
        if key in ("start_date", "stop_date", "taken_on")
    )
    first = min([*days, today - timedelta(days=365)])
    last = max([*days, today])
    for start, end in _windows(first, last, MEDICINE_LANE_DAYS):
        tally.pair(
            "lane",
            lambda s=start, e=end: legacy.lane(s, e),
            lambda s=start, e=end: target.lane(s, e),
        )
    tally.pair("terms", legacy.terms, target.terms)
    tally.pair(
        "listed_summary", lambda: legacy.listed_summary(today), lambda: target.listed_summary(today)
    )


# ----- journal


def _verify_journal(
    tally: _Tally, legacy: Any, target: Any, export: dict, pool: Any, today: date
) -> None:
    _compare_section_counts(
        tally, "journal", pool, {s: len(export[s]) for s in SECTION_TABLES["journal"]}
    )
    days = _dates(row["record"].get("entry_date") for row in export["journal_entry"])
    first = min([*days, today])
    last = max([*days, today])
    for start, end in _windows(first, last, JOURNAL_WINDOW_DAYS):
        tally.pair(
            "list",
            lambda s=start, e=end: _pages(
                lambda b: legacy.list(s, e, None, b, JOURNAL_PAGE), "entries"
            ),
            lambda s=start, e=end: _pages(
                lambda b: target.list(s, e, None, b, JOURNAL_PAGE), "entries"
            ),
        )
    tally.pair("tags", legacy.tags, target.tags)
    tally.pair("summary", legacy.summary, target.summary)


# ----- planning


def _verify_planning(
    tally: _Tally, legacy: Any, target: Any, export: dict, pool: Any, today: date
) -> None:
    _compare_section_counts(
        tally, "planning", pool, {s: len(export[s]) for s in SECTION_TABLES["planning"]}
    )
    for name in ("profile", "bounds", "targets", "target_history", "calendar_entries"):
        tally.pair(name, getattr(legacy, name), getattr(target, name))
    tally.pair("proposals", lambda: legacy.proposals(100), lambda: target.proposals(100))
    for row in export["target_proposal"]:
        identifier = row["id"]
        tally.pair(
            "proposal",
            lambda i=identifier: legacy.proposal(i),
            lambda i=identifier: target.proposal(i),
        )
    plan_ids = list(dict.fromkeys(row["plan_id"] for row in export["meal_plan"]))
    for plan_id in plan_ids:
        tally.pair(
            "plan_history",
            lambda i=plan_id: legacy.plan_history(i),
            lambda i=plan_id: target.plan_history(i),
        )
        tally.pair(
            "plan", lambda i=plan_id: legacy.plan(i, None), lambda i=plan_id: target.plan(i, None)
        )
    weeks = _dates(row["record"].get("week_start") for row in export["meal_plan"])
    if weeks:
        for start, end in _windows(min(weeks), max(weeks) + timedelta(days=6), PLAN_WINDOW_DAYS):
            tally.pair(
                "plans",
                lambda s=start, e=end: legacy.plans(s, e),
                lambda s=start, e=end: target.plans(s, e),
            )
    versions = sorted(
        {
            row["record"].get("text_version")
            for row in export["risk_acceptance"]
            if isinstance(row["record"].get("text_version"), str)
        }
    )
    for version in versions:
        tally.pair(
            "risk_acceptance",
            lambda v=version: legacy.risk_acceptance(v),
            lambda v=version: target.risk_acceptance(v),
        )
    for created_by in ("owner", "ai"):
        tally.pair(
            "acceptance_count",
            lambda c=created_by: legacy.acceptance_count(c),
            lambda c=created_by: target.acceptance_count(c),
        )


_RECORD_CHECKS = {
    "profile": _verify_profile,
    "clinical": _verify_clinical,
}


def _verify_records(store: str, context: Context, tally: _Tally, pool: Any, today: date) -> None:
    scratch = Path(context.scratch)
    with _legacy_home(scratch, context.root_key) as home:
        legacy = _legacy_store(store, home, context, today)
        target = _target_store(store, pool, context, today, scratch)
        export = _export(store, legacy)
        if store in _RECORD_CHECKS:
            _RECORD_CHECKS[store](tally, legacy, target, export, pool)
        elif store == "medicines":
            _verify_medicines(tally, legacy, target, export, pool, today)
        elif store == "journal":
            _verify_journal(tally, legacy, target, export, pool, today)
        else:
            _verify_planning(tally, legacy, target, export, pool, today)


# --------------------------------------------------------------------------- phase E


def _present(scratch: Path, store: str) -> bool:
    path = Path(scratch) / LEGACY_FILES[store][0]
    return path.is_file() and not path.is_symlink()


def verify(context: Context, *, zone: ZoneInfo | None = None) -> Report:
    """Phase E over the private copy in ``context.scratch`` (phase B has run). Counts only.

    Records one ``ops.migration_step`` row per store (phase ``e``) with ``digest_matches`` and
    ``digest_total``; state ``done`` when they are equal, ``failed`` otherwise, ``skipped`` for
    a store with neither legacy file nor target rows. ``zone`` is the reporting zone of the
    day-based reads (UTC by default).
    """
    from cryptography.exceptions import InvalidTag

    from ..localdb.contracts import LocalStorageUnavailable
    from .legacy_import import _error_code

    zone = zone or ZoneInfo("UTC")
    now = context.now()
    today = now.astimezone(zone).date()
    pool = _NoWritePool(context.pool)
    report = Report()
    tally_failed = 0
    digests = {"digest_total": 0, "digest_matches": 0}  # running sums for the run's progress
    for index, store in enumerate(context.stores, start=1):
        tally = _Tally(sort_keys=store in ("apple", "clinical"))
        present = _present(context.scratch, store)
        context.steps.record(store, PHASE, "running", {"present": int(present)})
        state = "done"
        try:
            if not present:
                empty = target_rows(context.pool, store) == 0
                tally.add("target_rows", 1, int(empty))
                state = "skipped" if empty else "failed"
            elif store == "apple":
                _verify_apple(context, tally, pool, zone, now)
            else:
                _verify_records(store, context, tally, pool, today)
        except LocalStorageUnavailable:
            report.refuse("database_unavailable", store)
            context.steps.record(store, PHASE, "failed", {"present": int(present)})
            report.stores[store] = {"present": int(present)}
            report.exit_code = EXIT_UNAVAILABLE
            break
        except MigrationError as exc:
            report.refuse(exc.code, store)
            state = "failed"
        except InvalidTag:
            report.refuse("decrypt_failures", store)
            state = "failed"
        except Exception as exc:  # noqa: BLE001 - reported by code only; the text may hold values
            report.refuse(_error_code(exc), store)
            state = "failed"
        if tally.failed:
            state = "failed"
            report.refuse("digest_mismatch", store)
            for check in tally.failed:
                report.refuse(f"differs:{check}", store)
        counts = {"present": int(present), **tally.counts()}
        if state == "failed" and tally.total == tally.matches:
            # A store that stopped part-way has no complete total: never report it as equal.
            counts["digest_total"] = tally.total + 1
            counts["differences"] = counts["digest_total"] - tally.matches
        tally_failed += state == "failed"
        context.steps.record(
            store,
            PHASE,
            state,
            counts,
            digest_matches=counts["digest_matches"],
            digest_total=counts["digest_total"],
        )
        report.stores[store] = counts
        digests["digest_total"] += counts["digest_total"]
        digests["digest_matches"] += counts["digest_matches"]
        context.progress(
            "migration.verify",
            index,
            len(context.stores),
            {
                "stores": len(context.stores),
                "stores_done": index,
                "stores_failed": tally_failed,
                **digests,
            },
        )
    if report.exit_code == EXIT_OK and report.error_codes:
        report.exit_code = EXIT_CONFIG
    return report
