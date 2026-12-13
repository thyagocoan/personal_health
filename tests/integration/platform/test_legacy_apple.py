"""The Apple Health replay from the legacy SQLite store (CONT-13a; CONTAINER_PLATFORM.md 9.2 D).

Run with ``--postgres``. Every legacy home is a temporary directory filled through the legacy
store's own API (``api.sync_store.SyncStore``) with synthetic readings, segments, daily totals,
the TRAINING-03 workout fixtures (invented coordinates near 10 N 20 E), an ECG original and a
Strava workout; nothing here reads a real profile or contacts a running service. The target is a
disposable ``phi_test_*`` database built by the real migration runner
(``tests/unit/localdb_support.py``).

Covered: every read the dashboard makes (status, daily history, workout list and detail, the
archived originals) answers the same before and after the replay; counts and original digests
match (9.3 items 1 and 4); receipt times and arrival order; daily-total label order including a
legacy sequence 0; conflicts; a non-empty target, a wrong key and a record PostgreSQL refuses are
refused with the target left empty; the replay never reports a value.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api import sync_store as sqlite_module
from api.apple_full_export import parse_full_export
from api.localdb.sync_store import SyncStore
from api.platform import legacy_apple
from api.sync_store import SyncStore as SqliteSyncStore

UNIT_TESTS = Path(__file__).resolve().parents[2] / "unit"
if str(UNIT_TESTS) not in sys.path:
    sys.path.insert(0, str(UNIT_TESTS))

import localdb_support

STORE_KEY = localdb_support.STORE_KEY
# The PostgreSQL fixtures, bound by name so pytest finds them here.
local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template

pytestmark = pytest.mark.postgres

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
ZONE = ZoneInfo("Australia/Sydney")
DAY = date(2026, 10, 4)
NOW = datetime(2026, 10, 4, 2, 0, tzinfo=UTC)
MIGRATED_AT = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)
CANARY = "synthetic_canary_l13a"


# --------------------------------------------------------------------------- inputs


def reading(name, start, value, unit="count/min", **extra) -> dict:
    return {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit, **extra}


def distance(value, start="2026-10-04T00:00:00+10:00", **extra) -> dict:
    return reading("walking_running_distance", start, value, "km", **extra)


def segment(stage, start, end) -> dict:
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start,
        "end": end,
        "source": "Synthetic Watch",
    }


def workout(identifier, name="Synthetic walk", start="2026-10-03T08:00:00+10:00") -> dict:
    begin = datetime.fromisoformat(start)
    return {
        "kind": "workout",
        "id": identifier,
        "name": name,
        "start": start,
        "end": (begin + timedelta(minutes=30)).isoformat(),
        "duration_seconds": 1800,
    }


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))


def originals(*items: dict) -> list[dict]:
    """[workout, original] pairs exactly as an upload parses them."""
    return parse_full_export(json.dumps({"data": {"workouts": list(items)}}).encode())


def shifted(original: dict, identifier: str, day: int) -> dict:
    copied = copy.deepcopy(original)
    copied["id"] = identifier
    for name in ("start", "end"):
        copied[name] = copied[name].replace("2026-03-01", f"2026-03-{day:02d}")
    return copied


class Clock:
    """The legacy store's upload clock (``last_upload``)."""

    def __init__(self) -> None:
        self.current = datetime(2026, 10, 1, 6, 0, 0, 123456, tzinfo=UTC)
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.current.astimezone(tz) if tz is not None else clock.current

        self.datetime = Frozen

    def tick(self) -> None:
        self.current += timedelta(minutes=7, microseconds=11)


class Legacy:
    def __init__(self, home: Path, clock: Clock) -> None:
        self.home = home
        self.clock = clock
        self.store = SqliteSyncStore(home)
        self.store.initialize()

    def save(self, provider: str, records: list[dict], **options) -> dict:
        self.clock.tick()
        return self.store.save(provider, json.loads(json.dumps(records)), **options)

    def mark(self, records: list[dict]) -> int:
        return self.store.mark_daily_totals(json.loads(json.dumps(records)))


@pytest.fixture
def legacy(tmp_path, monkeypatch) -> Legacy:
    home = tmp_path / "legacy-profile"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    clock = Clock()
    monkeypatch.setattr(sqlite_module, "datetime", clock.datetime)
    return Legacy(home, clock)


@pytest.fixture
def target(local_store):
    pool = local_store.pool().open()
    try:
        store = SyncStore(pool, root_key=STORE_KEY, clock=lambda: MIGRATED_AT)
        store.initialize()
        yield store
    finally:
        pool.close()


def fill(legacy: Legacy) -> None:
    """A store that went through every legacy write path, in a known order."""
    strength = load("strength")
    walk = shifted(load("indoor-walk"), "synthetic-walk-2", 2)
    legacy.save(
        "apple",
        [
            reading("heart_rate", "2026-10-04T08:00:00+11:00", 61, source="Synthetic Watch"),
            reading("heart_rate", "2026-10-04T09:00:00+11:00", 64, source="Synthetic Watch"),
            reading("resting_heart_rate", "2026-10-03T00:00:00+10:00", 52),
            segment("core", "2026-10-03T23:00:00+10:00", "2026-10-04T01:00:00+10:00"),
            segment("deep", "2026-10-04T01:00:00+10:00", "2026-10-04T02:30:00+10:00"),
            segment("awake", "2026-10-04T02:30:00+10:00", "2026-10-04T02:40:00+10:00"),
        ],
    )
    legacy.save("apple", originals(strength, walk))
    legacy.save(
        "apple",
        [
            {
                "kind": "apple_detail",
                "section": "ecg",
                "name": "Synthetic ECG",
                "detail": {"id": "ecg-1"},
                "start": "2026-10-03T16:00:00+00:00",
            }
        ],
    )
    # Daily totals: a raw reading later backfilled as a label, then two snapshots.
    first = distance(10)
    legacy.save("apple", [first])
    legacy.save("apple", [distance(9)], daily_totals=True)
    assert legacy.mark([first]) == 1
    legacy.save("apple", [distance(7)])
    assert legacy.mark([distance(7)]) == 1
    legacy.save("apple", [distance(8)], daily_totals=True)
    legacy.save(
        "apple",
        [reading("step_count", "2026-10-03T00:00:00+10:00", 4321, "count")],
        daily_totals=True,
    )
    # Conflicts: an Apple workout resent with another summary; a Strava one does not count.
    plain = workout("w-plain")
    legacy.save("apple", [plain])
    assert legacy.save("apple", [{**plain, "name": "Changed walk"}])["conflicts"] == 1
    legacy.save("strava", [workout("s-1", "Synthetic ride")])
    legacy.save("strava", [{**workout("s-1", "Synthetic ride"), "name": "Changed ride"}])
    # The newest Apple upload is what status reports as the last upload.
    legacy.save("apple", [reading("heart_rate", "2026-10-04T10:00:00+11:00", 66)])
    # The derived details, as the TRAINING-04 backfill leaves a legacy store.
    legacy.store.backfill_workout_details(apply=True)


def without_refs(value, refs: list[str]):
    """``value`` with each workout ref replaced by its position in the list.

    Known difference: the PostgreSQL store derives a workout's public ref from its provider and
    external id, the SQLite store from its record identity, so refs change with the migration
    (LOCAL_STORAGE.md STORAGE-06); everything else must be equal.
    """
    text = json.dumps(value)
    for index, ref in enumerate(refs):
        text = text.replace(ref, f"ref-{index}")
    return json.loads(text)


def views(store) -> dict:
    """Everything the dashboard reads from the Apple store."""
    options = {"now": NOW, "require_interval_consistency": True, "include_metric_trend": True}
    listing = store.list_workouts(limit=100, timezone=ZONE)
    refs = [item["ref"] for item in listing["workouts"]]
    assert all(len(ref) == 32 for ref in refs)
    return {
        "refs": len(refs),
        "status": store.status(ZONE, DAY, **options),
        "status_utc": store.status(ZoneInfo("UTC"), date(2026, 10, 3), now=NOW),
        "history": store.daily_history(ZONE, date(2026, 9, 1), DAY),
        "workouts": without_refs(listing, refs),
        "details": without_refs([store.workout_detail(ref, ZONE) for ref in refs], refs),
        "units": store.metric_units(),
        **{
            f"export_{section}": sorted(store.export_details(section))
            for section in ("workouts", "ecg", "metrics")
        },
    }


# --------------------------------------------------------------------------- replay


def test_replay_answers_every_read_like_the_legacy_store(legacy, target, local_store):
    fill(legacy)
    before = views(legacy.store)
    progress = []
    counts = legacy_apple.replay(
        legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT, progress=progress.append
    )
    after = views(target)
    for name in before:
        assert after[name] == before[name], name
    assert list(after["status"]) == list(before["status"]), "key order differs"
    assert before["status"]["workout_conflicts"] == 1
    assert before["status"]["daily"]["distance_km"] == 8
    assert len(before["details"]) == 3 and before["export_workouts"]

    figures = legacy_apple.legacy_figures(legacy.home, STORE_KEY)
    assert figures == legacy_apple.target_figures(target)
    assert figures.counts["originals"] == 3 and figures.counts["labels"] == 5
    assert counts["records"] == sum(
        figures.counts.get(f"{provider}_{kind}", 0)
        for provider in ("apple", "strava")
        for kind in ("metric", "sleep", "workout")
    )
    assert counts["labels_new"] == 5 and counts["conflicts_new"] == 1
    assert counts.get("labels_missing", 0) == counts.get("conflicts_missing", 0) == 0
    assert counts["details_written"] == 2 and counts["last_upload"] == 1
    assert progress and progress[-1] == counts
    assert all(type(v) is int for v in counts.values())


def test_replay_keeps_receipt_times_order_and_label_ranks(legacy, target, local_store):
    fill(legacy)
    legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    batches = local_store.rows(
        "SELECT route, received_at, received, projected, unprojected FROM health.upload_batch"
        " ORDER BY batch_id"
    )
    *replayed, marker = batches
    assert {route for route, *_ in replayed} == {"backfill"}
    assert {received_at for _, received_at, *_ in replayed} == {MIGRATED_AT}
    # The last upload keeps the legacy receipt time and counts.
    assert marker[0] == "detail"
    assert marker[1] == legacy.clock.current
    assert marker[2:] == (1, 1, 0)
    # Labels keep the legacy order (the backfilled ones below the snapshots).
    with closing(sqlite3.connect(legacy.home / "records.sqlite3")) as connection:
        legacy_ranks = [
            row[0]
            for row in connection.execute(
                "SELECT sequence FROM apple_daily_totals ORDER BY sequence"
            )
        ]
    ranks = [
        row[0]
        for row in local_store.rows("SELECT rank FROM health.daily_total_label ORDER BY rank")
    ]
    assert ranks == legacy_ranks == [-2, -1, 1, 2, 3]
    # Samples keep the legacy arrival order.
    values = [
        row[0]
        for row in local_store.rows(
            "SELECT s.value FROM health.health_sample s JOIN health.metric m USING (metric_id)"
            " WHERE m.name = 'heart_rate' ORDER BY s.sample_id"
        )
    ]
    assert values == [61, 64, 66]


_LOCKS_HELD = """
SELECT coalesce(max(held), 0) FROM (
    SELECT count(*) AS held FROM pg_locks l
    JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE a.datname = current_database() AND l.pid <> pg_backend_pid()
    GROUP BY l.pid) per_backend
"""


def test_a_replay_of_many_batches_holds_a_bounded_number_of_locks(
    legacy, target, local_store, monkeypatch
):
    """CONT-17-FIX: the replay's one transaction must not collect a lock per batch.

    Each batch used to create its temporary tables and drop them again; a dropped relation keeps
    its locks until commit, so a two-million-sample store ran out of lock-table slots
    (``apple:storage-error:53200``). Here a small ``CHUNK`` gives a few hundred batches in one
    transaction, far more than ``max_locks_per_transaction`` would allow at a few locks each,
    and the replaying backend's locks are counted after every batch.
    """
    monkeypatch.setattr(legacy_apple, "CHUNK", 2)
    fill(legacy)
    legacy.save(
        "apple",
        [
            reading("heart_rate", (NOW - timedelta(minutes=minute)).isoformat(), 60 + minute % 9)
            for minute in range(1, 301)
        ],
    )
    before = views(legacy.store)
    budget = int(local_store.rows("SHOW max_locks_per_transaction")[0][0])
    peaks: list[int] = []
    with local_store.admin() as admin:

        def watch(_counts: dict) -> None:
            peaks.append(admin.execute(_LOCKS_HELD).fetchone()[0])

        counts = legacy_apple.replay(
            legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT, progress=watch
        )
    assert counts["batches"] > 2 * budget and counts["batches"] >= 150
    assert len(peaks) >= 150  # a report after (nearly) every batch, while the transaction is open
    # Bounded by the tables and indexes the statements touch (about 130 here, reached within the
    # first batches), not by the number of batches. The old code added about 8 per batch
    # (1,435 after 163 batches); now the record batches add none, and the last steps (details,
    # labels, conflicts) only the few relations they touch.
    batches = peaks[9:-1]
    assert max(batches) - batches[0] <= 8, (batches[0], max(batches), counts["batches"])
    assert max(peaks) - batches[0] < 64, (batches[0], max(peaks))
    after = views(target)
    for name in before:
        assert after[name] == before[name], name


def test_a_legacy_label_with_sequence_zero_keeps_its_place(legacy, target, local_store):
    legacy.save("apple", [distance(10)])
    assert legacy.mark([distance(10)]) == 1  # sequence -1
    legacy.save("apple", [distance(9)], daily_totals=True)  # max(rowid) + 1 = 0
    legacy.save("apple", [distance(8, "2026-10-05T00:00:00+11:00")], daily_totals=True)
    with closing(sqlite3.connect(legacy.home / "records.sqlite3")) as connection:
        assert [
            row[0]
            for row in connection.execute(
                "SELECT sequence FROM apple_daily_totals ORDER BY sequence"
            )
        ] == [-1, 0, 1]
    before = views(legacy.store)
    legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    assert views(target)["status"] == before["status"]
    assert before["status"]["daily"]["distance_km"] == 9
    assert [
        row[0]
        for row in local_store.rows("SELECT rank FROM health.daily_total_label ORDER BY rank")
    ] == [-2, -1, 1]


def test_an_empty_legacy_store_replays_to_an_empty_target(legacy, target, local_store):
    before = views(legacy.store)
    counts = legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    assert views(target) == before
    assert counts.get("last_upload", 0) == 0
    assert local_store.rows("SELECT count(*) FROM health.health_sample") == [(0,)]


def test_a_non_empty_target_is_refused_and_left_alone(legacy, target, local_store):
    fill(legacy)
    legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    tables = ("upload_batch", "health_sample", "workout", "daily_total_label", "workout_detail")
    query = " UNION ALL ".join(f"SELECT count(*) FROM health.{t}" for t in tables)  # noqa: S608, RUF100
    before = local_store.rows(query)
    with pytest.raises(legacy_apple.LegacyAppleError) as caught:
        legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    assert caught.value.code == "target_not_empty"
    assert local_store.rows(query) == before


def test_a_wrong_key_is_refused_before_anything_is_read(legacy, target, local_store):
    fill(legacy)
    with pytest.raises(legacy_apple.LegacyAppleError) as caught:
        legacy_apple.replay(legacy.home, bytes(32), target)
    assert caught.value.code == "key_mismatch"
    with pytest.raises(legacy_apple.LegacyAppleError):
        legacy_apple.scan(legacy.home, bytes(32))
    assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]


def test_a_record_postgresql_refuses_fails_the_whole_store(legacy, target, local_store):
    legacy.save("apple", [reading("heart_rate", "2026-10-04T08:00:00+11:00", 61)])
    # A zero-length workout: the legacy store kept it, workout_duration_check refuses it.
    legacy.save(
        "apple",
        [{**workout("w-zero", CANARY), "end": "2026-10-03T08:00:00+10:00", "duration_seconds": 0}],
    )
    counts = legacy_apple.scan(legacy.home, STORE_KEY)
    assert counts["refused"] == 1 and counts["records"] == 2
    with pytest.raises(legacy_apple.LegacyAppleError) as caught:
        legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    assert caught.value.code == "refused"
    assert CANARY not in str(caught.value) and caught.value.__cause__ is None
    assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]


def test_scan_counts_rows_and_never_writes(legacy):
    fill(legacy)
    path = legacy.home / "records.sqlite3"
    before = path.read_bytes()
    counts = legacy_apple.scan(legacy.home, STORE_KEY)
    assert path.read_bytes() == before
    assert counts["originals"] == 3 and counts["labels"] == 5
    assert counts["conflicts"] == 1 and counts["decrypt_failures"] == counts["refused"] == 0
    assert counts["apple_workout"] == 3 and counts["strava_workout"] == 1
    assert counts["apple_sleep"] == 3 and counts["last_upload"] == 1
    assert set(counts) <= set(legacy_apple.COUNT_KEYS)


def test_a_damaged_row_is_counted_as_a_decrypt_failure(legacy, target, local_store):
    fill(legacy)
    with closing(sqlite3.connect(legacy.home / "records.sqlite3")) as connection, connection:
        connection.execute(
            "UPDATE records SET data = zeroblob(64) WHERE rowid = (SELECT max(rowid) FROM records)"
        )
    assert legacy_apple.scan(legacy.home, STORE_KEY)["decrypt_failures"] == 1
    with pytest.raises(legacy_apple.LegacyAppleError) as caught:
        legacy_apple.replay(legacy.home, STORE_KEY, target, now=lambda: MIGRATED_AT)
    assert caught.value.code == "decrypt_failures"
    assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]


def test_a_missing_legacy_file_is_reported_by_code(tmp_path, target):
    with pytest.raises(legacy_apple.LegacyAppleError) as caught:
        legacy_apple.replay(tmp_path, STORE_KEY, target)
    assert caught.value.code == "legacy_missing"
    assert legacy_apple.scan(tmp_path, STORE_KEY)["records"] == 0
