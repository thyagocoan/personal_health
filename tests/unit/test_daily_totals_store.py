"""Separate approved Apple daily snapshots from overlapping detail."""

from contextlib import closing
from datetime import date
from zoneinfo import ZoneInfo

import pytest

from api.sync_store import SyncStore

SYDNEY = ZoneInfo("Australia/Sydney")
LOCAL_DAY = date(2026, 10, 4)


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def reading(qty, start="2026-10-04T00:00:00+10:00", *, name="walking_running_distance", **attrs):
    return {"kind": "metric", "name": name, "value": qty, "unit": "km", "start": start, **attrs}


def totals(store, zone=SYDNEY, day=LOCAL_DAY):
    return store.status(zone, day, require_interval_consistency=True)["daily"]


def test_daily_total_overrides_raw_rows_and_converges_after_exact_replay(store):
    daily = reading(10, end="2026-10-05T00:00:00+11:00")
    correction = {**daily, "value": 9}
    point = reading(0.4, "2026-10-04T08:00:00+11:00")
    archived = {
        "kind": "apple_detail",
        "section": "metrics",
        "name": daily["name"],
        "detail": {"metric": {"name": daily["name"]}, "sample": {"qty": 10}},
    }
    counted = {"projected": 1, "unprojected": 0}
    store.save("apple", [point])
    assert store.save("apple", [daily, archived], daily_totals=True) == {
        "received": 1,
        "stored": 1,
        **counted,
    }
    assert totals(store)["distance_km"] == 10
    store.save("apple", [correction], daily_totals=True)
    assert store.save("apple", [daily, archived], daily_totals=True) == {
        "received": 1,
        "stored": 0,
        **counted,
    }
    assert totals(store)["distance_km"] == 9
    assert store.status(SYDNEY, LOCAL_DAY)["counts"] == {daily["name"]: 3}
    assert len(list(store.export_details("metrics"))) == 1
    # In another zone the snapshot stays on the date it names. The individual reading falls
    # on the day before, which has no snapshot.
    assert totals(store, ZoneInfo("UTC"), LOCAL_DAY)["distance_km"] == 9
    assert totals(store, ZoneInfo("UTC"), date(2026, 10, 3))["distance_km"] == 0.4


def test_snapshot_with_another_offset_keeps_its_date_and_replaces_individual_readings(store):
    # Midnight at +10:00 is 01:00 in Sydney on this date.
    day = date(2026, 10, 10)
    store.save("apple", [reading(10, "2026-10-10T00:00:00+10:00")], daily_totals=True)
    assert totals(store, day=day)["distance_km"] == 10
    store.save("apple", [reading(0.4, "2026-10-10T08:00:00+11:00")])
    assert totals(store, day=day)["distance_km"] == 10
    assert totals(store, day=date(2026, 10, 9))["distance_km"] is None


def test_backfilled_label_ranks_below_a_correction_already_received(store):
    first = reading(10)
    store.save("apple", [first])
    store.save("apple", [reading(9)], daily_totals=True)
    assert totals(store)["distance_km"] == 9
    assert store.mark_daily_totals([first]) == 1
    assert totals(store)["distance_km"] == 9
    # A later backfill also stays below the earlier one, and a new upload outranks both.
    store.save("apple", [reading(7)])
    assert store.mark_daily_totals([reading(7)]) == 1
    assert totals(store)["distance_km"] == 9
    store.save("apple", [reading(8)], daily_totals=True)
    assert totals(store)["distance_km"] == 8
    with closing(store.connect()) as connection:
        assert [row[0] for row in connection.execute(
            "SELECT sequence FROM apple_daily_totals ORDER BY sequence"
        )] == [-2, -1, 1, 2]


def test_archive_marks_only_matching_records_and_handles_a_legacy_schema(store):
    daily = reading(10)
    raw = reading(1, "2026-10-04T08:00:00+11:00")
    store.save("apple", [daily, raw])
    before = store.status(SYDNEY, LOCAL_DAY)
    assert totals(store)["distance_km"] is None
    with closing(store.connect()) as connection, connection:
        connection.execute("DROP TABLE apple_daily_totals")

    assert store.mark_daily_totals([daily], dry_run=True) == 1
    missing = reading(6, "2026-10-05T00:00:00+11:00")
    with pytest.raises(ValueError, match="missing from the store"):
        store.mark_daily_totals([daily, missing])
    with closing(store.connect()) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'apple_daily_totals'"
        ).fetchone() is None

    assert store.mark_daily_totals([daily]) == 1
    assert store.mark_daily_totals([daily]) == store.mark_daily_totals([daily], dry_run=True) == 0
    after = store.status(SYDNEY, LOCAL_DAY)
    assert after["daily"]["distance_km"] == 10
    for key in ("last_upload", "latest", "counts", "sections"):
        assert after[key] == before[key]


def test_newest_daily_total_wins_across_source_names(store):
    first = reading(10, source="A")
    second = reading(8, source="B")
    with pytest.raises(ValueError, match="Conflicting Apple daily totals"):
        store.save("apple", [first, second], daily_totals=True)
    assert store.status(SYDNEY, LOCAL_DAY)["counts"] == {}
    store.save("apple", [first], daily_totals=True)
    store.save("apple", [second], daily_totals=True)
    # Two source names used to leave the day without a total.
    assert totals(store)["distance_km"] == 8
    store.save("apple", [first], daily_totals=True)
    assert totals(store)["distance_km"] == 8


def test_strict_raw_projection_keeps_only_proven_non_overlapping_samples(store):
    first = reading(0.5, "2026-10-04T08:00:00+11:00", end="2026-10-04T09:00:00+11:00")
    second = reading(0.5, "2026-10-04T09:00:00+11:00", end="2026-10-04T10:00:00+11:00")
    store.save("apple", [first, second])
    assert totals(store)["distance_km"] == 1
    store.save("apple", [reading(10)])
    assert totals(store)["distance_km"] is None
