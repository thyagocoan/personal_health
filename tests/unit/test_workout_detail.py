"""Tests for `workout_detail.derive` (TRAINING-03, ADR-017, TRAINING_WORKOUTS.md 2.1-2.6).

Every fixture is SYNTHETIC: generated values, invented coordinates near 10 N 20 E, and
placeholder strings for every enum whose real spelling is unknown. Fixture shapes follow
the key-names-only report of the owner's archive (G1-10, 11 Dec 2026: 69 workout originals,
key paths and JSON types only, no values). Report highlights that the parser relies on:

- top level in all 69: name, id, start, end, duration, location, isIndoor, source.name,
  activities[], metadata; heartRate.{min,avg,max}, avgHeartRate, maxHeartRate,
  heartRateData[] {date, Min, Avg, Max, units, source}, stepCadence, totalEnergy in 68;
- route[] {latitude, longitude, altitude, horizontalAccuracy, timestamp} in 58, with
  course, courseAccuracy, speed and speedAccuracy in 22 and verticalAccuracy in 21;
- splits[] in 62 is nested: {boundaryOrigin, distanceType, targetDistance{qty,units},
  items[] {index, start, end, elapsedDuration, activeDuration, isPartial, boundaryKind,
  boundaryOrigin, metrics.{distance,heartRateAverage,...}{qty,units,origin}}};
- events[] {index, type, typeCode, start, end, boundaryKind, boundaryOrigin} in 25;
- segments[] in 21; no `laps`, `elevationDown`, `cyclingPower` or swim keys were present;
- names: Outdoor Walk 37, Outdoor Run 24, Functional Strength Training 4,
  Core Training 2, Indoor Walk 1, Other 1.

Measured fixture sizes (compact JSON, generated 11 Dec 2026):

| Fixture | Bytes | Derived detail, zlib |
|---|---|---|
| hae-workout-run-route.json (30 min, 1,800 route points at 1 Hz, Minutes series) | 461,819 | 11,465 |
| hae-workout-imperial.json (300 route points) | 78,157 | 2,724 |
| hae-workout-strength.json | 5,387 | 396 |
| hae-workout-malformed.json | 1,699 | 251 |
| hae-workout-pool-swim.json | 826 | 134 |
| hae-workout-indoor-walk.json | 712 | 134 |
| hae-workout-v1.json | 143 | (None) |

The 30-minute original matches the 2.5 estimate (about 0.45 MB). The synthetic route is a
smooth circle, so it simplifies far more than a real route would; the zlib figure is a floor.
"""

import copy
import json
import math
import zlib
from pathlib import Path

import pytest

from api import workout_detail
from api.workout_detail import ACTIVITIES, activity_for, derive, simplify

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))


def test_run_summary_converts_units_and_keeps_basis():
    result = derive(load("run-route"))
    summary = result.summary

    assert summary["activity"] == "running"
    assert summary["location"] == "outdoor"
    assert summary["name"] == "Outdoor Run"
    assert summary["source"] == "Synthetic Watch"
    assert summary["duration_seconds"] == 1800
    assert summary["elapsed_seconds"] == 1800
    assert summary["distance"] == {"value": 5123, "unit": "m", "basis": "recorded"}
    assert summary["avg_speed"] == {"value": 2.847, "unit": "m/s", "basis": "recorded"}
    assert summary["active_energy"] == {"value": 400.5, "unit": "kcal", "basis": "recorded"}
    assert summary["avg_heart_rate"] == {"value": 142.5, "unit": "bpm", "basis": "recorded"}
    assert summary["max_heart_rate"] == {"value": 171, "unit": "bpm", "basis": "recorded"}
    assert summary["temperature"] == {"value": 21.5, "unit": "degC", "basis": "recorded"}
    assert result.version == workout_detail.DERIVATION_VERSION
    assert result.unmapped_name is False


def test_recorded_zero_differs_from_missing():
    summary = derive(load("run-route")).summary

    assert summary["elevation_gain"] == {"value": 0, "unit": "m", "basis": "recorded"}
    assert summary["flights_climbed"]["value"] == 0
    assert summary["elevation_loss"] is None
    assert summary["swolf"] is None
    assert summary["lap_length"] is None

    strength = derive(load("strength")).summary
    assert strength["active_energy"] == {"value": 0, "unit": "kcal", "basis": "recorded"}
    assert strength["distance"] is None


def test_imperial_units_are_converted():
    summary = derive(load("imperial")).summary

    assert summary["distance"] == {"value": 2414.016, "unit": "m", "basis": "recorded"}
    assert summary["avg_speed"] == {"value": 1.341, "unit": "m/s", "basis": "recorded"}
    assert summary["elevation_gain"] == {"value": 30.48, "unit": "m", "basis": "recorded"}
    assert summary["temperature"] == {"value": 20, "unit": "degC", "basis": "recorded"}
    assert summary["active_energy"] == {"value": 100, "unit": "kcal", "basis": "recorded"}


@pytest.mark.parametrize(
    ("label", "summary", "sample"),
    [
        ("cal", 400.5, 13.5),
        ("Cal", 400500, 13500),
        ("kcal", 400500, 13500),
        ("kCal", 400500, 13500),
        ("kJ", 95721.797, 3226.577),
    ],
)
def test_lower_case_cal_is_the_small_calorie(label, summary, sample):
    """TRAINING-15a: "cal" is x 0.001; "Cal" is the dietary Calorie, a kilocalorie."""
    original = load("run-route")
    original["activeEnergyBurned"] = {"qty": 400500, "units": label}
    original["activeEnergy"] = [
        {"date": "2026-03-01 07:00:00 +0000", "qty": 13500, "units": label}
    ]

    result = derive(original)

    assert result.summary["active_energy"] == {
        "value": summary,
        "unit": "kcal",
        "basis": "recorded",
    }
    assert result.detail["series"]["active_energy"]["points"] == [[0, sample]]


def test_an_ambiguous_calorie_casing_is_not_converted():
    original = load("run-route")
    original["activeEnergyBurned"] = {"qty": 400, "units": "CAL"}

    result = derive(original)

    assert result.summary["active_energy"] == {
        "value": 400,
        "unit": None,
        "basis": "recorded",
        "converted": False,
    }
    assert result.detail["unit_labels"]["active_energy"] == "CAL"


def test_a_zero_heart_rate_is_missing_never_a_recorded_zero():
    """TRAINING-15a: 0 bpm is implausible; it is treated as no reading."""
    original = load("run-route")
    original["avgHeartRate"] = {"qty": 0, "units": "count/min"}
    original["maxHeartRate"] = {"qty": 0, "units": "count/min"}
    original["heartRateData"][0].update(Avg=0, Min=0, Max=0)
    original["heartRateData"][1].update(Min=0, Max=0)
    original["heartRateData"][2].update(Max=0.0)

    result = derive(original)

    assert result.summary["avg_heart_rate"] is None
    assert result.summary["max_heart_rate"] is None
    points = result.detail["series"]["heart_rate"]["points"]
    # The sample whose average is 0 is not charted; a 0 minimum or maximum is missing.
    assert points[0][0] == 60
    assert points[0] == [60, 121, None, None]
    assert points[1][1:] == [122, 112, None]
    assert all(value != 0 for point in points for value in point[1:])
    assert result.dropped.get("heart_rate") == 1


def test_a_zero_heart_rate_in_an_unknown_unit_is_missing_too():
    original = load("run-route")
    original["avgHeartRate"] = {"qty": 0, "units": "synthetic-beats"}

    assert derive(original).summary["avg_heart_rate"] is None


def test_unknown_unit_is_kept_as_received_and_never_charted():
    result = derive(load("imperial"))

    # L8: the unconverted label lives only in the detail; the summary keeps the value.
    assert result.summary["total_energy"] == {
        "value": 12,
        "unit": None,
        "basis": "recorded",
        "converted": False,
    }
    assert result.detail["unit_labels"]["total_energy"] == "synthetic-unknown-unit"
    distance = result.detail["series"]["distance"]
    assert distance["unit"] == "m"
    assert distance["points"] == [[0, 160.934]]
    assert result.dropped == {"distance": 1}


def test_free_text_and_unit_labels_stay_out_of_the_summary():
    original = load("pool-swim")
    original["strokeStyle"] = "synthetic-stroke"
    original["salinity"] = "synthetic-salinity"
    original["humidity"] = {"qty": 40, "units": "synthetic-percent"}

    result = derive(original)

    assert "stroke_style" not in result.summary and "salinity" not in result.summary
    assert result.detail["text"] == {
        "stroke_style": "synthetic-stroke",
        "salinity": "synthetic-salinity",
    }
    assert result.summary["humidity"] == {
        "value": 40,
        "unit": None,
        "basis": "recorded",
        "converted": False,
    }
    assert result.detail["unit_labels"]["humidity"] == "synthetic-percent"
    text = json.dumps(result.summary)
    assert "synthetic-stroke" not in text and "synthetic-percent" not in text


def test_speed_is_calculated_when_not_recorded():
    original = load("run-route")
    del original["avgSpeed"], original["speed"]

    assert derive(original).summary["avg_speed"] == {
        "value": 2.846,
        "unit": "m/s",
        "basis": "calculated",
    }


def test_version_one_or_unusable_workout_returns_none():
    assert derive(load("v1")) is None
    assert derive({}) is None
    assert derive([]) is None
    original = load("run-route")
    original["end"] = original["start"]
    assert derive(original) is None


def test_malformed_points_are_dropped_and_counted():
    result = derive(load("malformed"))

    assert result.dropped == {"route": 5, "heart_rate": 3, "events": 2}
    route = result.detail["route"]
    assert route["point_count"] == 2
    assert route["points"] == [[10.0, 20.0, 300.0, 0], [10.0005, 20.0005, None, None]]
    assert result.detail["series"]["heart_rate"]["points"] == [
        [0, 110, 100, 120],
        [300, 112, None, None],
    ]
    assert result.summary["avg_heart_rate"] is None
    assert result.summary["distance"] is None
    assert result.detail["events"] == []
    assert result.detail["truncated"] == []


def test_heart_series_keeps_gaps_without_inventing_zeros():
    original = load("strength")
    del original["heartRateData"][3:10]

    points = derive(original).detail["series"]["heart_rate"]["points"]

    assert [point[0] for point in points[:4]] == [0, 60, 120, 600]
    assert all(point[1] > 0 for point in points)


def test_missing_series_and_route_are_none():
    detail = derive(load("indoor-walk")).detail

    assert detail["route"] is None
    assert all(value is None for value in detail["series"].values())
    assert detail["splits"] == []
    assert detail["laps"] == []


def test_route_is_none_for_indoor_pool_and_strength_even_with_points():
    for name in ("indoor-walk", "pool-swim", "strength"):
        original = load(name)
        original["route"] = load("malformed")["route"][:1]
        assert derive(original).detail["route"] is None


def test_route_simplified_rounded_and_keeps_pause_boundaries():
    result = derive(load("run-route"))
    route = result.detail["route"]

    assert route["point_count"] == 1800
    assert route["shown"] == len(route["points"]) <= workout_detail.MAX_SHOWN_ROUTE_POINTS
    assert route["pauses"] == [[600, 720]]
    offsets = [point[3] for point in route["points"]]
    assert offsets[0] == 0 and offsets[-1] == 1799
    assert {600, 720} <= set(offsets)
    for latitude, longitude, altitude, _ in route["points"]:
        assert round(latitude, 5) == latitude and round(longitude, 5) == longitude
        assert altitude is not None


def test_simplify_caps_points_and_keeps_ends():
    points = [[10.0 + 0.001 * math.sin(i), 20.0 + 0.00001 * i, None, i] for i in range(10_000)]

    shown = simplify(points, [[2500, 2600]], limit=500)

    assert len(shown) <= 500
    assert shown[0][3] == 0 and shown[-1][3] == 9999
    assert {2500, 2600} <= {point[3] for point in shown}


def test_simplify_keeps_tiny_routes():
    assert simplify([], []) == []
    assert simplify([[10.123456, 20.123456, 5.55, 0]], []) == [[10.12346, 20.12346, 5.5, 0]]


def test_bounds_truncate_and_flag(monkeypatch):
    monkeypatch.setattr(workout_detail, "MAX_ROUTE_POINTS", 100)
    monkeypatch.setattr(workout_detail, "MAX_SERIES_POINTS", 10)
    monkeypatch.setattr(workout_detail, "MAX_ITEMS", 2)

    result = derive(load("run-route"))

    assert result.detail["route"]["point_count"] == 100
    assert len(result.detail["series"]["heart_rate"]["points"]) == 10
    assert len(result.detail["splits"]) == 2
    assert {"route", "heart_rate", "splits"} <= set(result.truncated)
    assert result.detail["truncated"] == result.truncated


def test_splits_flatten_items_with_partial_and_estimated_basis():
    splits = derive(load("run-route")).detail["splits"]

    assert len(splits) == 5
    assert splits[0] == {
        "index": 1,
        "offset_s": 0,
        "target_distance_m": 1000,
        "distance_m": 1000,
        "duration_s": 395.5,
        "elapsed_s": 400.0,
        "partial": False,
        "avg_heart_rate": 140.5,
        "basis": "estimated",
    }
    assert splits[-1]["partial"] is True
    assert splits[-1]["distance_m"] == 500


def test_events_use_healthkit_type_codes():
    events = derive(load("run-route")).detail["events"]

    assert events == [
        {"type": "pause", "offset_s": 600, "duration_s": 0},
        {"type": "resume", "offset_s": 720, "duration_s": 0},
    ]


def test_segments_are_kept_with_recorded_basis():
    (segment,) = derive(load("run-route")).detail["segments"]

    assert segment["distance_m"] == 1500
    assert segment["basis"] == "recorded"


@pytest.mark.parametrize(
    ("name", "location", "indoor", "expected"),
    [
        ("Outdoor Run", "Outdoor", False, "running"),
        ("Indoor Run", "Indoor", True, "running"),
        ("Track Running", None, None, "running"),
        ("Outdoor Walk", "Outdoor", False, "walking"),
        ("Indoor Walk", "Indoor", True, "walking"),
        ("Hiking", None, None, "hiking"),
        ("Outdoor Cycle", None, None, "cycling"),
        ("Cycling", "Indoor", True, "indoor_cycling"),
        ("Indoor Cycle", None, None, "indoor_cycling"),
        ("Pool Swim", None, None, "swim_pool"),
        ("Swimming", "Pool", True, "swim_pool"),
        ("Swimming", "Open Water", False, "swim_open_water"),
        ("Open-Water Swim", None, None, "swim_open_water"),
        ("Swimming", None, None, "other"),
        ("Functional Strength Training", "Indoor", True, "strength"),
        ("Traditional_Strength_Training", None, None, "strength"),
        ("Core Training", "Indoor", True, "strength"),
        ("High Intensity Interval Training", None, None, "hiit"),
        ("Yoga", None, None, "yoga"),
        ("Indoor Row", None, None, "rowing"),
        ("Elliptical", None, None, "elliptical"),
        ("Other", None, None, "other"),
        ("Synthetic Unknown Sport", None, None, "other"),
        (None, None, None, "other"),
    ],
)
def test_activity_mapping(name, location, indoor, expected):
    assert activity_for(name, location, indoor) == expected


def test_every_activity_key_is_reachable():
    reached = {activity_for(name) for name in workout_detail._NAMES} | {
        activity_for("Swimming", "Pool"),
        activity_for("Swimming", "Open Water"),
        activity_for("unknown"),
    }
    assert reached == set(ACTIVITIES)


def test_unmapped_name_flag_ignores_the_literal_other():
    original = load("indoor-walk")
    original["name"] = "Synthetic Unknown Sport"
    assert derive(original).unmapped_name is True

    original["name"] = "Other"
    assert derive(original).unmapped_name is False


def test_input_is_not_modified():
    original = load("run-route")
    before = copy.deepcopy(original)

    derive(original)

    assert original == before


def test_detail_is_json_serialisable_and_compact():
    detail = derive(load("run-route")).detail
    encoded = json.dumps(detail, separators=(",", ":"), allow_nan=False).encode()

    assert len(zlib.compress(encoded)) < 120 * 1024
