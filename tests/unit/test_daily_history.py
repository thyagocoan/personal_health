"""SyncStore.daily_history on SQLite (HEALTH-01, HEALTH_PAGE_AND_CHAT.md 2.3). Synthetic data."""

import inspect
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from api.localdb.contracts import SyncStoreContract
from api.sync_store import MAX_HISTORY_DAYS, SyncStore

SYDNEY = ZoneInfo("Australia/Sydney")
KEYS = [
    "day",
    "steps",
    "active_energy_kcal",
    "exercise_minutes",
    "distance_km",
    "basal_energy_kcal",
    "sleep_hours",
    "workout_count",
]
SOURCE = "Synthetic watch"


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def metric(name, start, end, value, unit="count", source=SOURCE):
    return {
        "kind": "metric",
        "name": name,
        "start": start,
        "end": end,
        "value": value,
        "unit": unit,
        "source": source,
    }


def asleep(start, end, stage="core", source=SOURCE):
    return {"kind": "sleep", "stage": stage, "start": start, "end": end, "source": source}


def workout(identifier, start, minutes=30):
    begin = datetime.fromisoformat(start)
    return {
        "kind": "workout",
        "id": identifier,
        "name": "Synthetic walk",
        "start": start,
        "end": (begin + timedelta(minutes=minutes)).isoformat(),
        "duration_seconds": minutes * 60,
    }


def by_day(rows):
    return {row["day"]: row for row in rows}


def test_contract_names_the_method_with_the_sqlite_signature():
    wanted = inspect.signature(SyncStoreContract.daily_history).parameters
    actual = inspect.signature(SyncStore.daily_history).parameters
    assert [(p.name, p.kind, p.default) for p in actual.values()] == [
        (p.name, p.kind, p.default) for p in wanted.values()
    ]


def test_one_row_per_local_day_with_every_key_null_when_nothing_is_recorded(store):
    rows = store.daily_history(SYDNEY, date(2026, 9, 28), date(2026, 10, 11))
    assert [row["day"] for row in rows] == [
        (date(2026, 9, 28) + timedelta(days=offset)).isoformat() for offset in range(14)
    ]
    for row in rows:
        assert list(row) == KEYS
        assert all(row[key] is None for key in KEYS[1:-1])
        assert row["workout_count"] == 0


def test_window_limits_raise_value_error(store):
    first = date(2025, 1, 1)
    last = first + timedelta(days=MAX_HISTORY_DAYS - 1)
    assert len(store.daily_history(SYDNEY, first, last)) == MAX_HISTORY_DAYS == 400
    assert len(store.daily_history(SYDNEY, first, first)) == 1
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, first, last + timedelta(days=1))
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, last, first)
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, datetime(2026, 1, 1, tzinfo=UTC), date(2026, 1, 2))
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, "2026-01-01", date(2026, 1, 2))
    with pytest.raises(ValueError):
        store.daily_history("Australia/Sydney", first, first)
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, date(9999, 12, 30), date(9999, 12, 31))
    with pytest.raises(ValueError):
        store.daily_history(SYDNEY, date.min, date.min)


def test_recorded_zero_is_zero_and_missing_is_null(store):
    store.save(
        "apple",
        [
            metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:05:00+10:00", 0),
            metric(
                "apple_exercise_time",
                "2026-09-10T09:00:00+10:00",
                "2026-09-10T09:05:00+10:00",
                0,
                "min",
            ),
        ],
    )
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 11)))
    assert days["2026-09-10"]["steps"] == 0
    assert days["2026-09-10"]["exercise_minutes"] == 0
    assert days["2026-09-10"]["active_energy_kcal"] is None
    assert days["2026-09-11"]["steps"] is None


def test_converted_units_and_every_metric(store):
    start, end = "2026-09-10T09:00:00+10:00", "2026-09-10T10:00:00+10:00"
    store.save(
        "apple",
        [
            metric("step_count", start, end, 1200),
            metric("active_energy", start, end, 418.4, "kJ"),
            metric("basal_energy_burned", start, end, 50, "kcal"),
            metric("apple_exercise_time", start, end, 0.5, "hr"),
            metric("walking_running_distance", start, end, 1500, "m"),
        ],
    )
    (row,) = store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 10))
    assert row == {
        "day": "2026-09-10",
        "steps": 1200,
        "active_energy_kcal": 100.0,
        "exercise_minutes": 30.0,
        "distance_km": 1.5,
        "basal_energy_kcal": 50,
        "sleep_hours": None,
        "workout_count": 0,
    }


def test_labelled_daily_total_wins_over_interval_readings(store):
    store.save(
        "apple",
        [
            metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:05:00+10:00", 300),
            metric("step_count", "2026-09-10T10:00:00+10:00", "2026-09-10T10:05:00+10:00", 200),
        ],
    )
    days = store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 10))
    assert days[0]["steps"] == 500
    label = metric("step_count", "2026-09-10T00:00:00+10:00", "2026-09-11T00:00:00+10:00", 6400)
    store.save("apple", [label], daily_totals=True)
    assert store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 10))[0]["steps"] == 6400
    # A later label for the same metric and day replaces the earlier one.
    corrected = {**label, "value": 6500}
    store.save("apple", [corrected], daily_totals=True)
    assert store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 10))[0]["steps"] == 6500


def test_overlapping_or_mixed_sources_are_not_recorded(store):
    store.save(
        "apple",
        [
            metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:10:00+10:00", 300),
            metric("step_count", "2026-09-10T09:05:00+10:00", "2026-09-10T09:15:00+10:00", 200),
            metric("step_count", "2026-09-11T09:00:00+10:00", "2026-09-11T09:10:00+10:00", 300),
            metric(
                "step_count",
                "2026-09-11T10:00:00+10:00",
                "2026-09-11T10:10:00+10:00",
                200,
                source="Synthetic phone",
            ),
        ],
    )
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 11)))
    assert days["2026-09-10"]["steps"] is None
    assert days["2026-09-11"]["steps"] is None


def test_daylight_saving_days_of_23_and_25_hours(store):
    store.save(
        "apple",
        [
            # 4 Oct 2026 has 23 hours in Sydney (clocks go forward at 02:00).
            metric("step_count", "2026-10-04T00:30:00+10:00", "2026-10-04T00:40:00+10:00", 10),
            metric("step_count", "2026-10-04T23:30:00+11:00", "2026-10-04T23:40:00+11:00", 20),
            metric("step_count", "2026-10-05T00:10:00+11:00", "2026-10-05T00:20:00+11:00", 40),
            # 5 Apr 2026 has 25 hours (02:00 to 03:00 happens twice).
            metric("step_count", "2026-04-05T02:30:00+11:00", "2026-04-05T02:40:00+11:00", 100),
            metric("step_count", "2026-04-05T02:30:00+10:00", "2026-04-05T02:40:00+10:00", 200),
            metric("step_count", "2026-04-05T23:50:00+10:00", "2026-04-05T23:55:00+10:00", 400),
        ],
    )
    october = by_day(store.daily_history(SYDNEY, date(2026, 10, 3), date(2026, 10, 5)))
    assert october["2026-10-03"]["steps"] is None
    assert october["2026-10-04"]["steps"] == 30
    assert october["2026-10-05"]["steps"] == 40
    april = by_day(store.daily_history(SYDNEY, date(2026, 4, 4), date(2026, 4, 6)))
    assert april["2026-04-05"]["steps"] == 700
    assert april["2026-04-04"]["steps"] is None
    assert april["2026-04-06"]["steps"] is None


def test_labelled_total_on_a_daylight_saving_day(store):
    label = metric("step_count", "2026-10-04T00:00:00+10:00", "2026-10-05T00:00:00+11:00", 900)
    store.save("apple", [label], daily_totals=True)
    days = by_day(store.daily_history(SYDNEY, date(2026, 10, 3), date(2026, 10, 5)))
    assert days["2026-10-04"]["steps"] == 900
    assert days["2026-10-03"]["steps"] is None and days["2026-10-05"]["steps"] is None


def test_asleep_hours_belong_to_the_wake_day(store):
    store.save(
        "apple",
        [
            asleep("2026-09-09T23:00:00+10:00", "2026-09-10T03:00:00+10:00", "core"),
            asleep("2026-09-10T03:00:00+10:00", "2026-09-10T04:30:00+10:00", "deep"),
            asleep("2026-09-10T04:30:00+10:00", "2026-09-10T07:00:00+10:00", "rem"),
            # Time in bed and awake time are not asleep time.
            asleep("2026-09-09T22:30:00+10:00", "2026-09-10T07:15:00+10:00", "in_bed"),
            asleep("2026-09-10T07:00:00+10:00", "2026-09-10T07:10:00+10:00", "awake"),
        ],
    )
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 9), date(2026, 9, 10)))
    assert days["2026-09-09"]["sleep_hours"] is None
    assert days["2026-09-10"]["sleep_hours"] == 8.0


def test_sleep_crossing_a_week_edge_counts_once_on_its_wake_day(store):
    # The window starts on 1 Sep, so 7 Sep is the last day of the first weekly chunk.
    store.save("apple", [asleep("2026-09-07T22:00:00+10:00", "2026-09-08T06:00:00+10:00")])
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 1), date(2026, 9, 14)))
    assert days["2026-09-07"]["sleep_hours"] is None
    assert days["2026-09-08"]["sleep_hours"] == 8.0


def test_sleep_summary_is_used_when_segments_are_missing(store):
    summary = metric(
        "sleep_total", "2026-09-10T00:00:00+10:00", "2026-09-10T00:00:00+10:00", 7.5, "hr"
    )
    store.save("apple", [summary])
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 9), date(2026, 9, 11)))
    assert days["2026-09-10"]["sleep_hours"] == 7.5
    assert days["2026-09-09"]["sleep_hours"] is None


def test_reading_across_local_midnight_leaves_both_days_unrecorded(store):
    # 7 Sep to 8 Sep is also the edge between two weekly chunks.
    store.save(
        "apple",
        [
            metric("step_count", "2026-09-07T10:00:00+10:00", "2026-09-07T10:05:00+10:00", 50),
            metric("step_count", "2026-09-07T23:55:00+10:00", "2026-09-08T00:05:00+10:00", 100),
            metric("step_count", "2026-09-08T10:00:00+10:00", "2026-09-08T10:05:00+10:00", 70),
        ],
    )
    days = by_day(store.daily_history(SYDNEY, date(2026, 9, 1), date(2026, 9, 14)))
    assert days["2026-09-07"]["steps"] is None
    assert days["2026-09-08"]["steps"] is None


def test_workout_count_by_local_start_day(store):
    store.save(
        "apple",
        [
            # 00:30 on 10 Sep in Sydney, still 9 Sep in UTC.
            workout("synthetic-1", "2026-09-09T14:30:00+00:00"),
            workout("synthetic-2", "2026-09-10T18:00:00+10:00"),
            workout("synthetic-3", "2026-09-12T07:00:00+10:00"),
        ],
    )
    store.save("strava", [{**workout("synthetic-s", "2026-09-10T18:00:00+10:00")}])
    sydney = by_day(store.daily_history(SYDNEY, date(2026, 9, 9), date(2026, 9, 12)))
    assert [sydney[day]["workout_count"] for day in sorted(sydney)] == [0, 2, 0, 1]
    utc = by_day(store.daily_history(ZoneInfo("UTC"), date(2026, 9, 9), date(2026, 9, 12)))
    # 07:00 on 12 Sep in Sydney is 21:00 on 11 Sep in UTC.
    assert [utc[day]["workout_count"] for day in sorted(utc)] == [1, 1, 1, 0]


def test_other_providers_are_left_out(store):
    store.save(
        "strava",
        [metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:05:00+10:00", 99)],
    )
    (row,) = store.daily_history(SYDNEY, date(2026, 9, 10), date(2026, 9, 10))
    assert row["steps"] is None


def test_matches_the_status_trend_for_the_same_week(store):
    readings = [
        metric("step_count", "2026-10-02T09:00:00+10:00", "2026-10-02T09:05:00+10:00", 321),
        metric("active_energy", "2026-10-02T09:00:00+10:00", "2026-10-02T09:05:00+10:00", 12),
        metric("step_count", "2026-10-04T09:00:00+11:00", "2026-10-04T09:05:00+11:00", 0),
        asleep("2026-10-02T23:00:00+10:00", "2026-10-03T06:30:00+10:00"),
    ]
    store.save("apple", readings)
    store.save(
        "apple",
        [metric("step_count", "2026-10-03T00:00:00+10:00", "2026-10-04T00:00:00+10:00", 4321)],
        daily_totals=True,
    )
    day = date(2026, 10, 5)
    trend = store.status(SYDNEY, day, require_interval_consistency=True)["trend"]
    history = store.daily_history(SYDNEY, day - timedelta(days=6), day)
    assert [row["day"] for row in history] == [row["day"] for row in trend]
    for ours, theirs in zip(history, trend, strict=True):
        assert {key: ours[key] for key in theirs} == theirs


def test_result_is_cached_until_the_store_changes(store, monkeypatch):
    first, last = date(2026, 9, 1), date(2026, 9, 30)
    store.save(
        "apple",
        [metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:05:00+10:00", 10)],
    )
    calls = []
    decrypt = store.decrypt

    def counted(value, associated):
        calls.append(associated)
        return decrypt(value, associated)

    monkeypatch.setattr(store, "decrypt", counted)
    rows = store.daily_history(SYDNEY, first, last)
    assert len(calls) == 1
    rows[9]["steps"] = "changed by the caller"
    again = store.daily_history(SYDNEY, first, last)
    assert len(calls) == 1
    assert again[9]["steps"] == 10
    # Another zone is another entry.
    store.daily_history(ZoneInfo("UTC"), first, last)
    assert len(calls) == 2
    store.save(
        "apple",
        [metric("step_count", "2026-09-11T09:00:00+10:00", "2026-09-11T09:05:00+10:00", 20)],
    )
    calls.clear()
    changed = by_day(store.daily_history(SYDNEY, first, last))
    assert len(calls) == 2
    assert changed["2026-09-11"]["steps"] == 20


def test_build_daily_history_is_pure_and_matches_the_store(store):
    records = [
        metric("step_count", "2026-09-10T09:00:00+10:00", "2026-09-10T09:05:00+10:00", 10),
        asleep("2026-09-10T22:00:00+10:00", "2026-09-11T05:00:00+10:00"),
    ]
    store.save("apple", records)
    rows = [(index + 1, {"provider": "apple", **row}, None) for index, row in enumerate(records)]
    first, last = date(2026, 9, 9), date(2026, 9, 12)
    assert SyncStore.build_daily_history(rows, SYDNEY, first, last) == store.daily_history(
        SYDNEY, first, last
    )
