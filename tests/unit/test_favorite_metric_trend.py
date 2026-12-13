"""Favorites use recorded Apple observations within seven reporting days."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest

from api import sync_store
from api.sync_store import SyncStore

ZONE = ZoneInfo("Australia/Sydney")
DAY = date(2026, 10, 4)


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def reading(name, start, value, unit="count/min"):
    return {
        "kind": "metric",
        "name": name,
        "start": start,
        "value": value,
        "unit": unit,
        "source": "Synthetic Watch",
    }


def workout(identifier, start):
    return {
        "kind": "workout",
        "id": identifier,
        "name": "Synthetic walk",
        "start": start,
        "end": start,
        "duration_seconds": 0,
    }


def ecg(identifier, start=None):
    record = {
        "kind": "apple_detail",
        "section": "ecg",
        "name": "Synthetic ECG",
        "detail": {"id": identifier},
    }
    if start:
        record["start"] = start
    return record


ZERO_COUNTS = {
    "workout_count": {"value": 0, "unit": "workouts"},
    "ecg_count": {"value": 0, "unit": "recordings"},
}


def test_metric_history_is_opt_in_and_averages_intraday_metrics_per_reporting_day(store):
    store.save(
        "apple",
        [
            reading("heart_rate", "2026-10-03T17:10:00+00:00", 73),
            reading("heart_rate", "2026-10-03T15:55:00+00:00", 70),
            reading("heart_rate", "2026-10-02T23:59:00+10:00", 68),
            reading("heart_rate", "2026-10-05T07:30:00+11:00", 77),
            reading("heart_rate", "2026-10-04T03:00:00+11:00", 1.2, "count/s"),
            reading("oxygen_saturation", "2026-10-04T05:00:00+11:00", 99, "%"),
            reading("oxygen_saturation", "2026-10-04T04:00:00+11:00", 96, "%"),
            reading("oxygen_saturation", "2026-10-04T03:00:00+11:00", 95, "%"),
            reading("respiratory_rate", "2026-10-04T05:00:00+11:00", 14.5),
            reading("hrv_sdnn", "2026-10-04T05:00:00+11:00", 42, "ms"),
            reading("hrv_sdnn", "2026-10-04T04:00:00+11:00", 60, "ms"),
            reading("resting_heart_rate", "2026-10-04T06:00:00+11:00", 52),
            reading("resting_heart_rate", "2026-10-04T05:00:00+11:00", 58),
            reading("step_count", "2026-10-04T06:00:00+11:00", 500, "count"),
        ],
    )
    store.save("strava", [reading("heart_rate", "2026-10-04T06:00:00+11:00", 85)])

    regular = store.status(ZONE, DAY)
    expanded = store.status(ZONE, DAY, include_metric_trend=True)
    history = expanded.pop("metric_trend")
    assert expanded == regular
    assert list(history) == [row["day"] for row in regular["trend"]]
    mean = {"aggregate": "mean"}
    assert history["2026-10-02"] == {
        "heart_rate": {
            "value": 68,
            "unit": "count/min",
            "start": "2026-10-02T23:59:00+10:00",
            **mean,
        },
        **ZERO_COUNTS,
    }
    # Days without workouts or ECGs report zero. They used to be left out.
    assert history["2026-10-03"] == ZERO_COUNTS
    # Heart rate, blood oxygen and respiratory rate are sampled all day, so the trend shows
    # the mean of readings in the latest reading's unit, at the latest reading's time. It
    # used to show only the last sample, here 73 and 99. Other metrics keep the last value.
    assert history["2026-10-04"] == {
        "heart_rate": {
            "value": 71.5,
            "unit": "count/min",
            "start": "2026-10-03T17:10:00+00:00",
            **mean,
        },
        "oxygen_saturation": {
            "value": 96.7,
            "unit": "%",
            "start": "2026-10-04T05:00:00+11:00",
            **mean,
        },
        "respiratory_rate": {
            "value": 14.5,
            "unit": "count/min",
            "start": "2026-10-04T05:00:00+11:00",
            **mean,
        },
        "hrv_sdnn": {"value": 42, "unit": "ms", "start": "2026-10-04T05:00:00+11:00"},
        "resting_heart_rate": {
            "value": 52,
            "unit": "count/min",
            "start": "2026-10-04T06:00:00+11:00",
        },
        **ZERO_COUNTS,
    }
    assert regular["latest"]["heart_rate"]["value"] == 77


def test_counts_require_records_dated_inside_the_window(store):
    walk = workout("walk-synthetic", "2026-10-03T16:00:00+00:00")
    dated_ecg = ecg("ecg-synthetic", "2026-10-03T16:00:00+00:00")
    store.save(
        "apple",
        [
            walk,
            walk,
            workout("out-of-range", "2026-09-27T09:00:00+10:00"),
            dated_ecg,
            dated_ecg,
            ecg("undated"),
            ecg("out-of-range", "2026-09-27T09:00:00+10:00"),
        ],
    )

    history = store.status(ZONE, DAY, include_metric_trend=True)["metric_trend"]
    assert history["2026-10-03"] == ZERO_COUNTS
    assert history["2026-10-04"] == {
        "workout_count": {"value": 1, "unit": "workouts"},
        "ecg_count": {"value": 1, "unit": "recordings"},
    }


def test_ecg_over_budget_keeps_the_count_absent(store, monkeypatch):
    store.save("apple", [ecg("ecg-synthetic", "2026-10-04T09:00:00+11:00")])
    monkeypatch.setattr(sync_store, "_MAX_TREND_ECG_BYTES", 1)
    status = store.status(ZONE, DAY, include_metric_trend=True)
    assert status["sections"]["ecg"] == 1
    # Only the ECG count is withheld. The day used to be empty.
    workouts_only = {"workout_count": ZERO_COUNTS["workout_count"]}
    assert status["metric_trend"]["2026-10-04"] == workouts_only
    monkeypatch.setattr(sync_store, "_MAX_TREND_ECG_BYTES", 8 * 1024 * 1024)
    monkeypatch.setattr(sync_store, "_MAX_TREND_ECG_RECORDS", 0)
    status = store.status(ZONE, DAY, include_metric_trend=True)
    assert status["metric_trend"]["2026-10-04"] == workouts_only


def test_weight_window_does_not_depend_on_recent_body_history(store):
    first = date(2026, 8, 1)
    store.save(
        "apple",
        [
            reading("weight_body_mass", f"{first + timedelta(days=i)}T08:00:00+10:00", 70 + i, "kg")
            for i in range(40)
        ],
    )
    status = store.status(ZONE, first + timedelta(days=6), include_metric_trend=True)
    assert all(point["start"][:10] != first.isoformat() for point in status["body"]["history"])
    assert status["metric_trend"][first.isoformat()]["weight_kg"] == {"value": 70, "unit": "kg"}


def test_trend_weight_is_rounded_like_the_body_summary(store):
    store.save("apple", [reading("weight_body_mass", "2026-10-04T08:00:00+11:00", 154.3, "lb")])
    status = store.status(ZONE, DAY, include_metric_trend=True)
    assert status["body"]["weight_kg"] == 69.989
    assert status["metric_trend"]["2026-10-04"]["weight_kg"] == {"value": 69.989, "unit": "kg"}
