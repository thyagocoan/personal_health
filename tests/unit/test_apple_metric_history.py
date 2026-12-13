"""Apple vitals history and Units diagnostics (EXT-05, HEALTH_RECORD_EXTENSIONS.md 4.4).

The pure projection in `apple_metric_history` and `SyncStore.metric_history` / `metric_units` on
SQLite. Synthetic readings only.
"""

from __future__ import annotations

import inspect
import json
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api import apple_metric_history as history
from api.apple_full_export import parse_full_export
from api.localdb.contracts import SyncStoreContract
from api.sync_store import SyncStore

MELBOURNE = ZoneInfo("Australia/Melbourne")
UTC_ZONE = ZoneInfo("UTC")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "apple" / "hae_v2_vitals.json"
WATCH = "Synthetic Watch"
OTHER = "Synthetic Ring"
EXCLUDED_NONE = {
    "unit_not_recognised": 0,
    "outside_plotted_range": 0,
    "pair_reversed": 0,
    "zero": 0,
}


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def metric(name, start, value, unit, source=WATCH, end=None):
    record = {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit}
    if end is not None:
        record["end"] = end
    if source is not None:
        record["source"] = source
    return record


def segment(stage, start, end, source=WATCH):
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start,
        "end": end,
        "source": source,
    }


def rows(*records, provider="apple"):
    return [(order, {"provider": provider, **record}) for order, record in enumerate(records, 1)]


def project(family, records, first, last, zone=MELBOURNE):
    return history.metric_history_payload(rows(*records), family, zone, first, last)


def days(payload):
    return {entry["day"]: entry["point"] for entry in payload["days"]}


# --------------------------------------------------------------------------- contract and window


def test_sqlite_signatures_match_the_contract():
    for name in ("metric_history", "metric_units"):
        wanted = inspect.signature(getattr(SyncStoreContract, name)).parameters
        actual = inspect.signature(getattr(SyncStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ]
    wanted = inspect.signature(SyncStoreContract.backfill_derived_metrics).parameters
    actual = inspect.signature(SyncStore.backfill_derived_metrics).parameters
    assert actual["apply"].kind is inspect.Parameter.KEYWORD_ONLY
    assert actual["apply"].default is wanted["apply"].default is False


@pytest.mark.parametrize(
    ("family", "zone", "first", "last"),
    [
        ("heart_rate", MELBOURNE, date(2026, 1, 1), date(2026, 1, 2)),
        ("BODY_MASS", MELBOURNE, date(2026, 1, 1), date(2026, 1, 2)),
        (None, MELBOURNE, date(2026, 1, 1), date(2026, 1, 2)),
        ("body_mass", "Australia/Melbourne", date(2026, 1, 1), date(2026, 1, 2)),
        ("body_mass", MELBOURNE, date(2026, 1, 2), date(2026, 1, 1)),
        ("body_mass", MELBOURNE, "2026-01-01", date(2026, 1, 2)),
        ("body_mass", MELBOURNE, date(2025, 1, 1), date(2026, 1, 2)),
        ("body_mass", MELBOURNE, date(1, 1, 1), date(1, 1, 2)),
        ("body_mass", MELBOURNE, date(9999, 12, 30), date(9999, 12, 31)),
    ],
)
def test_an_unknown_family_or_bad_window_is_a_value_error(store, family, zone, first, last):
    with pytest.raises(ValueError):
        history.metric_history_payload([], family, zone, first, last)
    with pytest.raises(ValueError):
        store.metric_history(family, zone, first, last)


def test_366_days_is_the_longest_window():
    first = date(2024, 1, 1)
    payload = project("vo2_max", [], first, first + timedelta(days=365))
    assert len(payload["days"]) == 366
    with pytest.raises(ValueError):
        project("vo2_max", [], first, first + timedelta(days=366))


def test_payload_head_matches_the_design(store):
    payload = store.metric_history("blood_pressure", MELBOURNE, date(2026, 1, 1), date(2026, 1, 3))
    assert list(payload) == [
        "schema_version",
        "family",
        "zone",
        "first",
        "last",
        "rules_version",
        "canonical_unit",
        "plotting_range",
        "days",
        "readings",
        "latest",
        "excluded",
        "unrecognised_units",
    ]
    assert payload["schema_version"] == 1 and payload["rules_version"] == 1
    assert payload["zone"] == "Australia/Melbourne"
    assert payload["canonical_unit"] == "mmHg"
    assert payload["plotting_range"] == {"systolic": [40, 300], "diastolic": [20, 200]}
    assert payload["days"] == [
        {"day": "2026-01-01", "point": None},
        {"day": "2026-01-02", "point": None},
        {"day": "2026-01-03", "point": None},
    ]
    assert payload["readings"] == [] and payload["latest"] is None
    assert payload["excluded"] == EXCLUDED_NONE and payload["unrecognised_units"] == []
    single = store.metric_history("body_fat", MELBOURNE, date(2026, 1, 1), date(2026, 1, 1))
    assert "readings" not in single
    assert single["plotting_range"] == [1, 75] and single["canonical_unit"] == "%"


# --------------------------------------------------------------------------- single-value families


def test_last_reading_of_the_day_with_state_and_canonical_value():
    payload = project(
        "resting_heart_rate",
        [
            metric("resting_heart_rate", "2026-03-02T07:00:00+11:00", 61, "count/min"),
            metric("resting_heart_rate", "2026-03-02T21:00:00+11:00", 57, "bpm"),
            metric("resting_heart_rate", "2026-03-03T08:00:00+11:00", 0, "count/min"),
            metric("resting_heart_rate", "2026-03-04T08:00:00+11:00", 260, "count/min"),
        ],
        date(2026, 3, 1),
        date(2026, 3, 5),
    )
    points = days(payload)
    assert points["2026-03-01"] is None and points["2026-03-05"] is None  # not recorded
    assert points["2026-03-02"] == {
        "value": 57,
        "state": "ok",
        "readings": 1,
        "excluded": EXCLUDED_NONE,
        "aggregate": "last",
        "converted_by": None,
    }
    # A recorded zero is 0 with its own state, never None; out of range keeps the value.
    assert points["2026-03-03"]["value"] == 0 and points["2026-03-03"]["state"] == "zero"
    assert points["2026-03-04"]["value"] == 260
    assert points["2026-03-04"]["state"] == "outside_plotted_range"
    assert payload["excluded"] == {**EXCLUDED_NONE, "zero": 1, "outside_plotted_range": 1}
    assert payload["latest"] == {
        "at": "2026-03-04T08:00:00+11:00",
        "value": 260,
        "canonical_value": 260,
        "state": "outside_plotted_range",
        "unit": "count/min",
        "converted_by": None,
        "source": WATCH,
    }


def test_equal_starts_take_the_later_arrival():
    start = "2026-03-02T07:00:00+11:00"
    payload = project(
        "vo2_max",
        [metric("vo2_max", start, 40, "ml/kg/min"), metric("vo2_max", start, 41.5, "ml/kg/min")],
        date(2026, 3, 2),
        date(2026, 3, 2),
    )
    assert days(payload)["2026-03-02"]["value"] == 41.5


def test_conversions_are_named_and_unrecognised_units_are_never_converted_or_averaged():
    payload = project(
        "body_mass",
        [
            metric("body_mass", "2026-03-02T07:00:00+11:00", 160, "lb"),
            metric("weight", "2026-03-03T07:00:00+11:00", 72.5, "stone"),
            metric("body_mass", "2026-03-04T07:00:00+11:00", 72400, "g"),
        ],
        date(2026, 3, 2),
        date(2026, 3, 4),
    )
    points = days(payload)
    assert points["2026-03-02"]["value"] == 72.575
    assert points["2026-03-02"]["converted_by"] == "lb_to_kg"
    assert points["2026-03-03"]["value"] is None
    assert points["2026-03-03"]["state"] == "unit_not_recognised"
    assert points["2026-03-04"] == {
        **points["2026-03-04"],
        "value": 72.4,
        "converted_by": "g_to_kg",
    }
    assert payload["unrecognised_units"] == ["stone"]
    assert payload["excluded"]["unit_not_recognised"] == 1


def test_unrecognised_unit_labels_are_listed_once_and_at_most_ten():
    records = [
        metric("hrv", f"2026-03-02T0{index % 10}:00:00+11:00", 40, f"unit{index % 12}")
        for index in range(30)
    ]
    payload = project("hrv_sdnn", records, date(2026, 3, 2), date(2026, 3, 2))
    assert payload["unrecognised_units"] == [f"unit{index}" for index in range(10)]
    assert payload["excluded"]["unit_not_recognised"] == 30


def test_daily_mean_uses_only_ok_readings_and_counts_the_rest():
    payload = project(
        "respiratory_rate",
        [
            metric("respiratory_rate", "2026-03-02T01:00:00+11:00", 14, "count/min"),
            metric("respiratory_rate", "2026-03-02T02:00:00+11:00", 16, "breaths/min"),
            metric("respiratory_rate", "2026-03-02T03:00:00+11:00", 0, "count/min"),
            metric("respiratory_rate", "2026-03-02T04:00:00+11:00", 95, "count/min"),
            metric("respiratory_rate", "2026-03-02T05:00:00+11:00", 15, "count/s"),
            # No ok reading: the day falls back to its newest reading.
            metric("respiratory_rate", "2026-03-03T01:00:00+11:00", 90, "count/min"),
            metric("respiratory_rate", "2026-03-03T02:00:00+11:00", 0, "count/min"),
        ],
        date(2026, 3, 2),
        date(2026, 3, 3),
    )
    points = days(payload)
    assert points["2026-03-02"] == {
        "value": 15,
        "state": "ok",
        "readings": 2,
        "excluded": {
            **EXCLUDED_NONE,
            "zero": 1,
            "outside_plotted_range": 1,
            "unit_not_recognised": 1,
        },
        "aggregate": "mean",
        "converted_by": None,
    }
    assert points["2026-03-03"] == {
        "value": 0,
        "state": "zero",
        "readings": 1,
        "excluded": {**EXCLUDED_NONE, "outside_plotted_range": 1},
        "aggregate": "last",
        "converted_by": None,
    }


def test_body_fat_sent_as_a_fraction_stays_outside_the_plotted_range():
    payload = project(
        "body_fat",
        [metric("body_fat_percentage", "2026-03-02T07:00:00+11:00", 0.184, "%")],
        date(2026, 3, 2),
        date(2026, 3, 2),
    )
    point = days(payload)["2026-03-02"]
    assert point["value"] == 0.184 and point["state"] == "outside_plotted_range"
    assert point["converted_by"] is None


def test_days_follow_the_reporting_zone_and_other_providers_are_ignored():
    records = [metric("vo2_max", "2026-03-01T14:30:00+00:00", 42, "ml/kg/min")]
    # 14:30 UTC is 01:30 the next day in Melbourne.
    assert days(project("vo2_max", records, date(2026, 3, 1), date(2026, 3, 2)))["2026-03-02"]
    in_utc = project("vo2_max", records, date(2026, 3, 1), date(2026, 3, 2), zone=UTC_ZONE)
    assert days(in_utc)["2026-03-01"] and days(in_utc)["2026-03-02"] is None
    assert (
        days(project("vo2_max", records, date(2026, 3, 1), date(2026, 3, 1)))["2026-03-01"] is None
    )
    other = history.metric_history_payload(
        rows(*records, provider="strava"), "vo2_max", UTC_ZONE, date(2026, 3, 1), date(2026, 3, 1)
    )
    assert days(other)["2026-03-01"] is None and other["latest"] is None


# --------------------------------------------------------------------------- blood pressure


def test_blood_pressure_lists_every_reading_with_pair_states(store):
    store.save("apple", parse_full_export(FIXTURE.read_bytes()))
    payload = store.metric_history("blood_pressure", MELBOURNE, date(2026, 1, 1), date(2026, 1, 5))
    assert all(entry["point"] is None for entry in payload["days"])  # no daily aggregate
    assert payload["readings"] == [
        {
            "at": "2026-01-02T07:58:00+11:00",
            "systolic": {"value": 121, "canonical_value": 121, "state": "ok"},
            "diastolic": {"value": 79, "canonical_value": 79, "state": "ok"},
            "unit": "mmHg",
            "converted_by": None,
            "source": "Synthetic Cuff",
        },
        {
            # V-2: kept as received, never swapped, and not drawn.
            "at": "2026-01-02T08:20:00+11:00",
            "systolic": {"value": 70, "canonical_value": 70, "state": "pair_reversed"},
            "diastolic": {"value": 90, "canonical_value": 90, "state": "pair_reversed"},
            "unit": "mmHg",
            "converted_by": None,
            "source": "Synthetic Cuff",
        },
        {
            "at": "2026-01-03T07:58:00+11:00",
            "systolic": {"value": 16, "canonical_value": 120.01, "state": "ok"},
            "diastolic": {"value": 10.5, "canonical_value": 78.756, "state": "ok"},
            "unit": "kPa",
            "converted_by": "kpa_to_mmhg",
            "source": None,
        },
    ]
    assert payload["latest"] == payload["readings"][-1]
    assert payload["excluded"] == {**EXCLUDED_NONE, "pair_reversed": 1}


def test_blood_pressure_parts_pair_by_interval_unit_and_source_in_arrival_order():
    at = "2026-03-02T08:00:00+11:00"
    payload = project(
        "blood_pressure",
        [
            metric("blood_pressure_systolic", at, 118, "mmHg"),
            metric("blood_pressure_diastolic", at, 76, "mmHg"),
            metric("blood_pressure_systolic", at, 124, "mmHg"),
            metric("blood_pressure_diastolic", at, 80, "mmHg"),
            metric("blood_pressure_systolic", at, 130, "mmHg", source=OTHER),
            metric("blood_pressure_diastolic", "2026-03-02T09:00:00+11:00", 210, "mmHg"),
            metric("blood_pressure_systolic", "2026-03-02T10:00:00+11:00", 120, "cmH2O"),
            metric("blood_pressure_diastolic", "2026-03-02T10:00:00+11:00", 80, "cmH2O"),
        ],
        date(2026, 3, 2),
        date(2026, 3, 2),
    )
    pairs = [
        (
            reading["systolic"] and reading["systolic"]["value"],
            reading["diastolic"] and reading["diastolic"]["value"],
            reading["source"],
        )
        for reading in payload["readings"]
    ]
    assert pairs == [
        (118, 76, WATCH),
        (124, 80, WATCH),
        (130, None, OTHER),
        (None, 210, WATCH),
        (120, 80, WATCH),
    ]
    alone = payload["readings"][3]["diastolic"]
    assert alone["state"] == "outside_plotted_range"
    assert payload["readings"][4]["systolic"]["state"] == "unit_not_recognised"
    assert payload["readings"][4]["systolic"]["canonical_value"] is None
    assert payload["unrecognised_units"] == ["cmH2O"]
    assert payload["excluded"] == {
        **EXCLUDED_NONE,
        "outside_plotted_range": 1,
        "unit_not_recognised": 1,
    }


def test_blood_pressure_window_uses_the_local_day():
    records = [
        metric("blood_pressure_systolic", "2026-03-01T13:30:00+00:00", 120, "mmHg"),
        metric("blood_pressure_diastolic", "2026-03-01T13:30:00+00:00", 80, "mmHg"),
    ]
    melbourne = project("blood_pressure", records, date(2026, 3, 2), date(2026, 3, 2))
    assert [reading["at"] for reading in melbourne["readings"]] == ["2026-03-02T00:30:00+11:00"]
    utc = project("blood_pressure", records, date(2026, 3, 2), date(2026, 3, 2), zone=UTC_ZONE)
    assert utc["readings"] == []


# --------------------------------------------------------------------------- sleep stages


def test_sleep_stages_from_segments_are_clipped_to_the_session_window():
    payload = project(
        "sleep_stage",
        [
            segment("in_bed", "2026-03-01T22:00:00+11:00", "2026-03-02T07:00:00+11:00"),
            # Awake before the first asleep start is outside the window.
            segment("awake", "2026-03-01T22:00:00+11:00", "2026-03-01T22:30:00+11:00"),
            segment("core", "2026-03-01T22:30:00+11:00", "2026-03-02T01:00:00+11:00"),
            segment("deep", "2026-03-02T01:00:00+11:00", "2026-03-02T02:00:00+11:00"),
            segment("awake", "2026-03-02T02:00:00+11:00", "2026-03-02T02:15:00+11:00"),
            segment("rem", "2026-03-02T02:15:00+11:00", "2026-03-02T03:45:00+11:00"),
            segment("asleep", "2026-03-02T03:45:00+11:00", "2026-03-02T06:30:00+11:00"),
            # Overlapping core segments count once.
            segment("core", "2026-03-02T00:00:00+11:00", "2026-03-02T00:30:00+11:00"),
            # Awake after waking is outside the window.
            segment("awake", "2026-03-02T06:30:00+11:00", "2026-03-02T07:00:00+11:00"),
        ],
        date(2026, 3, 1),
        date(2026, 3, 2),
    )
    assert days(payload) == {
        "2026-03-01": None,
        "2026-03-02": {
            "basis": "segments",
            "hours": {
                "awake": 0.25,
                "rem": 1.5,
                "core": 2.5,
                "deep": 1,
                "asleep_unspecified": 2.75,
            },
            "in_bed_hours": 9,
            "asleep_hours": 7.75,
        },
    }
    assert payload["latest"] == {"day": "2026-03-02", "point": days(payload)["2026-03-02"]}


def test_sleep_stages_fall_back_to_the_newest_summary_and_stay_null_when_not_recorded():
    def summary(name, value, unit="hr", day="2026-03-02"):
        return metric(name, f"{day}T00:00:00+11:00", value, unit)

    payload = project(
        "sleep_stage",
        [
            summary("sleep_total", 7),
            summary("sleep_stage_core", 3),
            summary("sleep_stage_core", 3.5),  # a revised summary for the same day wins
            summary("sleep_stage_rem", 90, unit="min"),
            summary("sleep_stage_deep", 0),
            summary("sleep_stage_in_bed", 8),
            summary("sleep_stage_awake", 1, unit="fortnights"),
            summary("sleep_total", 6, day="2026-03-03"),
            # Two sources with segments ending on the 4th: the summary decides that day.
            segment("core", "2026-03-03T23:00:00+11:00", "2026-03-04T06:00:00+11:00"),
            segment("core", "2026-03-03T23:30:00+11:00", "2026-03-04T06:30:00+11:00", OTHER),
            summary("sleep_total", 6.5, day="2026-03-04"),
            summary("sleep_stage_deep", 1.25, day="2026-03-04"),
        ],
        date(2026, 3, 1),
        date(2026, 3, 5),
    )
    points = days(payload)
    assert points["2026-03-01"] is None and points["2026-03-05"] is None
    assert points["2026-03-02"] == {
        "basis": "summary",
        "hours": {"awake": None, "rem": 1.5, "core": 3.5, "deep": 0, "asleep_unspecified": None},
        "in_bed_hours": 8,
        "asleep_hours": 7,
    }
    # Total sleep only: the night is there, its stages were not recorded.
    assert points["2026-03-03"] == {
        "basis": "summary",
        "hours": dict.fromkeys(history.SEGMENT_STAGES),
        "in_bed_hours": None,
        "asleep_hours": 6,
    }
    assert points["2026-03-04"]["basis"] == "summary"
    assert points["2026-03-04"]["hours"]["deep"] == 1.25
    assert points["2026-03-04"]["asleep_hours"] == 6.5
    assert payload["unrecognised_units"] == ["fortnights"]
    assert payload["excluded"] == {**EXCLUDED_NONE, "unit_not_recognised": 1, "zero": 1}


def test_asleep_hours_equal_the_existing_sleep_figure_for_every_day(store):
    """4.4: `asleep_hours` equals `daily_history`'s `sleep_hours` (the Sleep card's figure)."""
    records = [
        # A night and a nap from one source on the same wake day.
        segment("core", "2026-03-01T23:00:00+11:00", "2026-03-02T03:00:00+11:00"),
        segment("rem", "2026-03-02T03:00:00+11:00", "2026-03-02T06:10:00+11:00"),
        segment("asleep", "2026-03-02T14:00:00+11:00", "2026-03-02T14:40:00+11:00"),
        # Overlapping sources: the summary decides.
        segment("deep", "2026-03-02T23:00:00+11:00", "2026-03-03T05:00:00+11:00"),
        segment("deep", "2026-03-02T23:10:00+11:00", "2026-03-03T05:20:00+11:00", OTHER),
        metric("sleep_total", "2026-03-03T00:00:00+11:00", 6.25, "hr"),
        # Summary only.
        metric("sleep_total", "2026-03-04T00:00:00+11:00", 390, "min"),
        metric("sleep_stage_core", "2026-03-04T00:00:00+11:00", 4, "hr"),
        # A night crossing a daylight-saving change in Melbourne (5 April 2026).
        segment("core", "2026-04-04T23:00:00+11:00", "2026-04-05T06:00:00+10:00"),
        # Nothing recorded on the other days.
    ]
    store.save("apple", records)
    first, last = date(2026, 3, 1), date(2026, 4, 6)
    sleep = {row["day"]: row["sleep_hours"] for row in store.daily_history(MELBOURNE, first, last)}
    payload = store.metric_history("sleep_stage", MELBOURNE, first, last)
    for entry in payload["days"]:
        expected = sleep[entry["day"]]
        if entry["point"] is None:
            assert expected is None, entry["day"]
        else:
            assert entry["point"]["asleep_hours"] == expected, entry["day"]
    assert days(payload)["2026-03-02"]["hours"]["asleep_unspecified"] == round(40 / 60, 3)
    assert days(payload)["2026-04-05"]["asleep_hours"] == 8
    assert sum(entry["point"] is not None for entry in payload["days"]) == 4


# --------------------------------------------------------------------------- store behaviour


def test_store_reads_once_per_store_version_and_hands_out_copies(store, monkeypatch):
    store.save("apple", [metric("vo2_max", "2026-03-02T07:00:00+11:00", 40, "ml/kg/min")])
    calls = []
    decrypt = store.decrypt
    monkeypatch.setattr(store, "decrypt", lambda *args: calls.append(1) or decrypt(*args))
    window = ("vo2_max", MELBOURNE, date(2026, 3, 1), date(2026, 3, 3))
    first = store.metric_history(*window)
    scanned = len(calls)
    assert scanned >= 1
    first["days"][1]["point"]["value"] = -1
    again = store.metric_history(*window)
    assert len(calls) == scanned  # served from the cache
    assert days(again)["2026-03-02"]["value"] == 40  # the cached payload was not changed
    store.save("apple", [metric("vo2_max", "2026-03-03T07:00:00+11:00", 41, "ml/kg/min")])
    assert days(store.metric_history(*window))["2026-03-03"]["value"] == 41
    assert len(calls) > scanned


def test_metric_units_lists_names_units_rules_and_states_but_no_values(store):
    store.save("apple", parse_full_export(FIXTURE.read_bytes()))
    store.save(
        "apple",
        [
            metric("body_fat_percentage", "2026-01-02T07:00:00+11:00", 0.1875, "%"),
            metric("body_fat", "2026-01-03T07:00:00+11:00", 18.75, "%"),
            metric("hrv", "2026-01-02T07:00:00+11:00", 43.125, "furlongs"),
            metric("step_count", "2026-01-02T07:00:00+11:00", 4321, "count"),
        ],
    )
    store.save("strava", [metric("vo2_max", "2026-01-02T07:00:00+11:00", 44, "ml/kg/min")])
    units = store.metric_units()
    assert list(units) == ["families", "names_outside_families"]
    families = {entry["family"]: entry for entry in units["families"]}
    assert list(families) == [
        "resting_heart_rate",
        "hrv_sdnn",
        "vo2_max",
        "respiratory_rate",
        "body_mass",
        "body_fat",
        "blood_pressure",
        "sleep_stage",
    ]
    assert families["body_fat"] == {
        "family": "body_fat",
        "received_names": {"body_fat": 1, "body_fat_percentage": 1},
        "units": {"%": {"count": 2, "rule": "alias"}},
        "states": {
            "ok": 1,
            "zero": 0,
            "outside_plotted_range": 1,
            "pair_reversed": 0,
            "unit_not_recognised": 0,
        },
    }
    assert families["hrv_sdnn"]["units"] == {"furlongs": {"count": 1, "rule": None}}
    assert families["hrv_sdnn"]["states"]["unit_not_recognised"] == 1
    assert families["blood_pressure"]["units"] == {
        "kPa": {"count": 2, "rule": "kpa_to_mmhg"},
        "mmHg": {"count": 4, "rule": "alias"},
    }
    assert families["blood_pressure"]["states"]["pair_reversed"] == 2
    assert families["vo2_max"]["received_names"] == {}  # another provider's rows are ignored
    assert families["sleep_stage"]["received_names"]["sleep_stage_core"] == 2
    assert units["names_outside_families"] == {"sleep_total": 3, "step_count": 1}
    text = json.dumps(units)
    for value in ("0.1875", "18.75", "43.125", "4321", "121", "Synthetic", "2026-"):
        assert value not in text


def test_derived_vitals_rebuilds_only_blood_pressure_and_sleep_summary_stages():
    parsed = parse_full_export(FIXTURE.read_bytes())
    originals = [record for record in parsed if record["kind"] == "apple_detail"]
    derived = [history.derived_vitals(json.loads(json.dumps(item))) for item in originals]
    projected = [
        record
        for record in parsed
        if record["kind"] == "metric"
        and record["name"].startswith(("blood_pressure_", "sleep_stage_"))
    ]
    assert [record for found in derived if found for record in found] == projected
    names = [item["detail"]["metric"]["name"] for item in originals]
    for name, found in zip(names, derived, strict=True):
        if name == "resting_heart_rate":
            assert found is None
    # The incomplete pair is matched but yields nothing; a segment is not matched.
    assert derived[1] == [] and derived[7] is None and derived[8] is None
    assert history.derived_vitals({"section": "workouts", "detail": {}}) is None
    assert history.derived_vitals("not a record") is None
