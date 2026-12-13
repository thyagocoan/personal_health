import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from api import apple_full_export
from api.apple_daily_totals import validate_daily_totals
from api.apple_full_export import parse_full_export, projection_counts
from api.apple_metric_rules import family_for_name
from api.sync_store import SyncStore

VITALS_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "apple" / "hae_v2_vitals.json"

START = "2026-01-02 08:00:00 +1100"
END = "2026-01-02 08:30:00 +1100"
ISO_START = "2026-01-02T08:00:00+11:00"
ISO_END = "2026-01-02T08:30:00+11:00"
WORKOUT = {
    "id": "fixture-run",
    "name": "Running",
    "start": START,
    "end": END,
    "duration": 1800,
}


def payload(**sections):
    return json.dumps({"data": sections}).encode()


def metric(name, unit, sample):
    return {"name": name, "units": unit, "data": [sample]}


def test_preserves_complex_records_from_every_documented_section():
    heart_rate = {"date": START, "Min": 61, "Avg": 66.5, "Max": 70}
    blood_pressure = {"date": START, "systolic": 120, "diastolic": 80}
    workout = {
        **WORKOUT,
        "activeEnergy": {"qty": 100, "units": "kcal"},
        "route": [{"latitude": 0.12345, "longitude": -0.12345, "timestamp": START}],
        "metadata": {"fixture": ["synthetic", 1]},
    }
    additional_sections = {
        "stateOfMind": {"startDate": ISO_START, "valence": 0.25},
        "medications": {"name": "Synthetic Medication", "startDate": START, "dose": {"value": 1}},
        "symptoms": {"name": "synthetic_symptom", "start": START, "end": END, "severity": "mild"},
        "cycleTracking": {"name": "menstrual_flow", "data": [{"date": START, "value": "light"}]},
        "ecg": {"startDate": START, "voltageMeasurements": [{"time": 1, "voltage": 0.0005}]},
        "heartRateNotifications": {"startDate": START, "samples": [{"timestamp": 1767225600}]},
    }
    records = parse_full_export(
        payload(
            metrics=[
                metric("heart_rate", "bpm", heart_rate),
                metric("blood_pressure", "mmHg", blood_pressure),
            ],
            workouts=[workout],
            **{section: [record] for section, record in additional_sections.items()},
        )
    )
    regular = [record for record in records if record["kind"] != "apple_detail"]
    assert regular == [
        {
            "kind": "metric",
            "name": "heart_rate",
            "unit": "bpm",
            "start": ISO_START,
            "value": 66.5,
            "minimum": 61,
            "maximum": 70,
        },
        # Blood pressure is projected as two metric records since EXT-04 (design 4.3).
        {
            "kind": "metric",
            "name": "blood_pressure_systolic",
            "unit": "mmHg",
            "value": 120,
            "start": ISO_START,
        },
        {
            "kind": "metric",
            "name": "blood_pressure_diastolic",
            "unit": "mmHg",
            "value": 80,
            "start": ISO_START,
        },
        {
            "kind": "workout",
            "name": "Running",
            "id": "fixture-run",
            "start": ISO_START,
            "end": ISO_END,
            "duration_seconds": 1800,
        },
    ]
    details = {record["section"]: record for record in records if record["kind"] == "apple_detail"}
    assert details["metrics"]["detail"]["sample"] == blood_pressure
    assert details["metrics"]["detail"]["metric"]["units"] == "mmHg"
    assert details["workouts"]["detail"] == workout
    for section, original in additional_sections.items():
        assert details[section]["detail"] == original
    assert details["stateOfMind"]["start"] == ISO_START
    assert "start" not in details["cycleTracking"]


def test_accepts_activity_energy_height_weight_and_temperatures_with_reported_units():
    names_and_units = [
        ("step_count", "count", 2500.0),
        ("resting_heart_rate", "count/min", 65),
        ("active_energy", "kJ", 123.5),
        ("basal_energy_burned", "kcal", 456),
        ("apple_exercise_time", "min", 31),
        ("walking_running_distance", "km", 3.14),
        ("weight_body_mass", "lb", 150),
        ("height", "cm", 173),
        ("underwater_temperature", "°C", -1.5),
    ]
    records = parse_full_export(
        payload(
            metrics=[
                metric(name, unit, {"qty": value, "date": START, "source": "Synthetic Watch"})
                for name, unit, value in names_and_units
            ]
        )
    )
    projected = [row for row in records if row["kind"] == "metric"]
    assert [(row["name"], row["unit"], row["value"]) for row in projected] == names_and_units
    assert all(
        row["source"] == "Synthetic Watch" and row["start"] == ISO_START for row in projected
    )
    assert type(projected[0]["value"]) is int


def test_originals_exist_for_simple_projections_and_empty_metric_groups():
    simple_reading = {"date": START, "qty": 0.0, "source": "Synthetic Watch"}
    empty_group = {"name": "height", "units": "cm", "data": []}
    records = parse_full_export(
        payload(
            metrics=[metric("step_count", "count", simple_reading), empty_group], workouts=[WORKOUT]
        )
    )
    assert [row["kind"] for row in records] == [
        "metric",
        "apple_detail",
        "apple_detail",
        "workout",
        "apple_detail",
    ]
    assert records[1]["detail"] == {
        "metric": {"name": "step_count", "units": "count"},
        "sample": simple_reading,
    }
    assert records[2]["detail"] == empty_group
    assert records[4]["detail"] == WORKOUT


def test_large_metric_descriptors_are_archived_once_and_samples_hold_fixed_descriptors():
    metadata = {"note": "synthetic " * 4000}
    samples = [{"date": START, "qty": index} for index in range(100)]
    group = {"name": "step_count", "units": "count", "data": samples, "metadata": metadata}
    raw = payload(metrics=[group])
    records = parse_full_export(raw)
    details = [record["detail"] for record in records if record["kind"] == "apple_detail"]
    group_detail, *sample_details = details
    assert group_detail["metric_group"] == {
        "name": "step_count",
        "units": "count",
        "metadata": metadata,
    }
    assert [item["sample"] for item in sample_details] == samples
    assert all(
        item["metric"] == {"name": "step_count", "units": "count"} for item in sample_details
    )
    assert all(
        item["metric_group_id"] == group_detail["metric_group_id"] for item in sample_details
    )
    assert len(json.dumps(records)) < len(raw) * 3


def test_unknown_metric_units_are_preserved_once_even_if_not_a_printable_label():
    units = {"customUnits": "synthetic"}
    samples = [{"date": START, "qty": 3}, {"date": END, "qty": 5}]
    records = parse_full_export(
        payload(metrics=[{"name": "example", "units": units, "data": samples}])
    )
    assert all(item["kind"] == "apple_detail" for item in records)
    assert records[0]["detail"]["metric_group"]["units"] == units
    assert [row["detail"]["metric"] for row in records[1:]] == [{"name": "example"}] * 2


def test_sleep_segments_and_summarized_sleep_preserve_originals():
    segment = {
        "date": START,
        "start": START,
        "endDate": END,
        "qty": 0.5,
        "value": "In Bed",
        "source": "Synthetic Watch",
    }
    summary = {
        "date": START,
        "totalSleep": 7.5,
        "asleep": 0.5,
        "rem": 2,
        "core": 3.5,
        "deep": 1.5,
        "source": "Synthetic Watch",
    }
    records = parse_full_export(
        payload(
            metrics=[
                metric("sleep_analysis", "hr", segment),
                metric("sleep_analysis", "hr", summary),
            ]
        )
    )
    assert records[0] == {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": "in_bed",
        "start": ISO_START,
        "end": ISO_END,
        "source": "Synthetic Watch",
    }
    assert records[1]["detail"]["sample"] == segment
    assert records[2] == {
        "kind": "metric",
        "name": "sleep_total",
        "unit": "hr",
        "value": 7.5,
        "start": ISO_START,
        "source": "Synthetic Watch",
    }
    # Summary stage hours are projected beside sleep_total since EXT-04 (design 4.3).
    stage = {"kind": "metric", "unit": "hr", "start": ISO_START, "source": "Synthetic Watch"}
    assert records[3:7] == [
        {**stage, "name": "sleep_stage_core", "value": 3.5},
        {**stage, "name": "sleep_stage_deep", "value": 1.5},
        {**stage, "name": "sleep_stage_rem", "value": 2},
        {**stage, "name": "sleep_stage_asleep", "value": 0.5},
    ]
    assert records[7]["detail"]["sample"] == summary


@pytest.mark.parametrize(
    ("original", "stage"),
    [
        ("Awake", "awake"),
        ("Asleep", "asleep"),
        ("In Bed", "in_bed"),
        ("Core", "core"),
        ("REM", "rem"),
        ("Deep", "deep"),
        ("Unspecified", "unspecified"),
        ("in_bed", "in_bed"),
        ("asleepREM", "rem"),
        ("HKCategoryValueSleepAnalysisAsleepCore", "core"),
        ("HKCategoryValueSleepAnalysis.asleepUnspecified", "asleep"),
        ("New Stage", None),
    ],
)
def test_projects_only_documented_raw_sleep_stages(original, stage):
    sample = {"date": START, "end": END, "qty": 0.5, "value": original}
    records = parse_full_export(payload(metrics=[metric("sleep_analysis", "hr", sample)]))
    assert records[-1]["detail"]["sample"] == sample
    assert [row["stage"] for row in records if row["kind"] == "sleep"] == (
        [stage] if stage is not None else []
    )


def test_counts_samples_the_dashboard_can_use_and_those_kept_only_as_originals():
    readable = {"date": START, "qty": 64}
    group = {
        "name": "heart_rate",
        "units": "bpm",
        "metadata": {"fixture": "synthetic"},
        "data": [readable, {"date": "02/01/2026", "qty": 65}, {"date": START, "qty": "66"}],
    }
    records = parse_full_export(
        payload(
            metrics=[
                group,
                metric("blood_pressure", "mmHg", {"date": START, "systolic": 120}),
                metric("sleep_analysis", "hr", {"date": START, "end": END, "value": "Core"}),
                {"name": "height", "units": "cm", "data": []},
            ],
            workouts=[WORKOUT, {**WORKOUT, "id": "fixture-untimed", "end": START}],
            ecg=[{"startDate": START}],
            symptoms=[{"name": "synthetic_symptom", "start": START}],
        )
    )
    # Heart rate, the sleep segment and one workout are usable. Two heart-rate samples, the
    # blood pressure sample and one workout are not. Archive-only categories, the group
    # descriptor and the empty group are in neither count.
    assert projection_counts(records) == (3, 4)
    assert sum(record["kind"] == "apple_detail" for record in records) == 11
    assert projection_counts([{"kind": "metric", "name": "step_count"}]) == (1, 0)
    assert projection_counts([]) == (0, 0)


@pytest.mark.parametrize("workout_fields", [{}, {"duration": 1800}])
def test_unprojectable_and_legacy_records_are_retained_without_fabricated_observations(
    workout_fields,
):
    future = {"qty": 8, "date": "2026-01-02"}
    old_workout = {
        "name": "Swimming",
        "start": START,
        "end": END,
        "totalEnergy": {"qty": 200, "units": "kcal"},
        **workout_fields,
    }
    records = parse_full_export(
        payload(metrics=[metric("unknown_metric", "points", future)], workouts=[old_workout])
    )
    assert all(row["kind"] == "apple_detail" for row in records)
    assert records[0]["detail"]["sample"] == future
    assert "start" not in records[0]
    assert records[1]["detail"] == old_workout
    assert records[1]["start"] == ISO_START


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"data":{"unknown_section":[]}}',
        b'{"data":{"metrics":[],"metrics":[]}}',
        b'{"data":{"ecg":[{"voltage":1e999}]}}',
        b'{"data":{"ecg":[{"voltage":NaN}]}}',
        rb'{"data":{"symptoms":[{"name":"\ud800"}]}}',
        payload(metrics=[{"name": "weight_body_mass", "data": {}}]),
        payload(metrics=[metric("weight_body_mass", "kg", "not a sample")]),
        payload(ecg={"name": "fixture"}),
        payload(medications=["not a record"]),
    ],
)
def test_rejects_invalid_or_unbounded_export_shapes(raw):
    with pytest.raises(ValueError, match="Invalid Apple Health Auto Export payload"):
        parse_full_export(raw)


@pytest.mark.parametrize(
    "changes",
    [
        {"start": "0001-01-01 00:00:00 +1100"},
        {"end": START},
    ],
)
def test_archives_workout_without_using_invalid_duration_or_timestamp(changes):
    workout = {**WORKOUT, **changes}
    records = parse_full_export(payload(workouts=[workout]))
    assert len(records) == 1 and records[0]["kind"] == "apple_detail"
    assert records[0]["detail"] == workout


def test_bounds_combined_source_item_count_depth_nodes_and_bytes(monkeypatch):
    raw = payload(
        metrics=[metric("step_count", "count", {"date": START, "qty": 1})], workouts=[WORKOUT]
    )
    limits = [
        ("MAX_RECORDS", 1),
        ("MAX_TREE_DEPTH", 3),
        ("MAX_TREE_NODES", 10),
        ("MAX_BODY_BYTES", len(raw) - 1),
    ]
    for name, limit in limits:
        with monkeypatch.context() as overrides:
            overrides.setattr(apple_full_export, name, limit)
            with pytest.raises(ValueError, match="Invalid Apple Health Auto Export payload"):
                parse_full_export(raw)


# EXT-04: blood pressure and summary sleep stages (HEALTH_RECORD_EXTENSIONS.md 4.3).


def vitals_records():
    return parse_full_export(VITALS_FIXTURE.read_bytes())


def projected_of(records):
    return [row for row in records if row["kind"] != "apple_detail"]


def test_blood_pressure_pairs_become_two_metric_records_with_shared_interval_unit_and_source():
    rows = [row for row in projected_of(vitals_records()) if row["name"].startswith("blood_")]
    source = {"source": "Synthetic Cuff"}
    assert rows == [
        {
            "kind": "metric",
            "name": "blood_pressure_systolic",
            "unit": "mmHg",
            "value": 121,
            "start": "2026-01-02T07:58:00+11:00",
            **source,
        },
        {
            "kind": "metric",
            "name": "blood_pressure_diastolic",
            "unit": "mmHg",
            "value": 79,
            "start": "2026-01-02T07:58:00+11:00",
            **source,
        },
        # V-2: a reversed pair is stored as received; its display state is decided on read.
        {
            "kind": "metric",
            "name": "blood_pressure_systolic",
            "unit": "mmHg",
            "value": 70,
            "start": "2026-01-02T08:20:00+11:00",
            **source,
        },
        {
            "kind": "metric",
            "name": "blood_pressure_diastolic",
            "unit": "mmHg",
            "value": 90,
            "start": "2026-01-02T08:20:00+11:00",
            **source,
        },
        # A unit outside mmHg is stored as received, never converted by the parser.
        {
            "kind": "metric",
            "name": "blood_pressure_systolic",
            "unit": "kPa",
            "value": 16,
            "start": "2026-01-03T07:58:00+11:00",
        },
        {
            "kind": "metric",
            "name": "blood_pressure_diastolic",
            "unit": "kPa",
            "value": 10.5,
            "start": "2026-01-03T07:58:00+11:00",
        },
    ]
    assert {family_for_name(row["name"]) for row in rows} == {"blood_pressure"}


@pytest.mark.parametrize(
    "sample",
    [
        {"date": START, "systolic": 120},
        {"date": START, "diastolic": 80},
        {"date": START, "systolic": "120", "diastolic": 80},
        {"date": START, "systolic": True, "diastolic": 80},
        {"date": "02/01/2026", "systolic": 120, "diastolic": 80},
        {"date": START, "qty": 120},
    ],
)
def test_incomplete_blood_pressure_is_archived_and_counted_unprojected(sample):
    records = parse_full_export(payload(metrics=[metric("blood_pressure", "mmHg", sample)]))
    assert [row["kind"] for row in records] == ["apple_detail"]
    assert records[0]["detail"]["sample"] == sample
    assert projection_counts(records) == (0, 1)


def test_blood_pressure_without_a_unit_label_is_not_projected():
    sample = {"date": START, "systolic": 120, "diastolic": 80}
    records = parse_full_export(payload(metrics=[{"name": "blood_pressure", "data": [sample]}]))
    assert projection_counts(records) == (0, 1)


def test_sleep_summary_emits_every_recorded_stage_with_in_bed_renamed():
    rows = [row for row in projected_of(vitals_records()) if row["kind"] == "metric"]
    summary = [row for row in rows if row["start"] == "2026-01-02T00:00:00+11:00"]
    base = {"kind": "metric", "start": "2026-01-02T00:00:00+11:00", "source": "Synthetic Watch"}
    assert summary == [
        {**base, "name": "sleep_total", "unit": "hr", "value": 7.25},
        {**base, "name": "sleep_stage_core", "unit": "hr", "value": 3.5},
        {**base, "name": "sleep_stage_deep", "unit": "hr", "value": 1.25},
        {**base, "name": "sleep_stage_rem", "unit": "hr", "value": 1.75},
        {**base, "name": "sleep_stage_awake", "unit": "hr", "value": 0.5},
        {**base, "name": "sleep_stage_asleep", "unit": "hr", "value": 0.75},
        {**base, "name": "sleep_stage_in_bed", "unit": "hr", "value": 8},
    ]
    assert {family_for_name(row["name"]) for row in summary[1:]} == {"sleep_stage"}


def test_sleep_summary_without_stages_and_stage_values_outside_0_to_24_or_not_numbers():
    rows = [row for row in projected_of(vitals_records()) if row["kind"] == "metric"]
    no_stages = [row["name"] for row in rows if row["start"] == "2026-01-03T00:00:00+11:00"]
    assert no_stages == ["sleep_total"]
    partial = [row for row in rows if row["start"] == "2026-01-04T00:00:00+11:00"]
    assert [(row["name"], row["value"]) for row in partial] == [
        ("sleep_total", 6),
        ("sleep_stage_core", 3),
    ]


def test_summary_stage_units_follow_the_summary_and_segments_are_unchanged():
    summary = {"date": START, "totalSleep": 420, "core": 20, "rem": 25}
    records = parse_full_export(payload(metrics=[metric("sleep_analysis", "min", summary)]))
    # sleep_total keeps its hours-only rule; stages carry the received unit for the read rules.
    assert [(row["name"], row["unit"], row["value"]) for row in projected_of(records)] == [
        ("sleep_stage_core", "min", 20)
    ]
    segments = [row for row in projected_of(vitals_records()) if row["kind"] == "sleep"]
    assert [row["stage"] for row in segments] == ["core", "rem"]
    assert all(set(row) == {"kind", "name", "stage", "start", "end", "source"} for row in segments)


def test_stage_keys_are_ignored_on_samples_without_a_total_sleep():
    sample = {"date": START, "core": 3, "deep": 1}
    records = parse_full_export(payload(metrics=[metric("sleep_analysis", "hr", sample)]))
    assert projected_of(records) == []
    assert projection_counts(records) == (0, 1)


def test_vitals_fixture_counts_and_at_most_eight_records_per_sample():
    records = vitals_records()
    # Projected: BP 2 + 2 + 2, sleep 7 + 1 + 2, two segments, one resting heart rate.
    # Unprojected: the blood pressure sample missing its diastolic.
    assert projection_counts(records) == (19, 1)
    per_sample = []
    run = 0
    for row in records:
        if row["kind"] == "apple_detail":
            per_sample.append(run + 1)
            run = 0
        else:
            run += 1
    assert max(per_sample) <= 8


def test_new_vitals_records_leave_the_daily_totals_route_unaffected():
    daily = {
        "name": "step_count",
        "units": "count",
        "data": [{"date": "2026-01-02 00:00:00 +1100", "qty": 5000}],
    }
    fixture = json.loads(VITALS_FIXTURE.read_text(encoding="utf-8"))
    fixture["data"]["metrics"].append(daily)
    records = parse_full_export(json.dumps(fixture).encode())
    assert [row["name"] for row in validate_daily_totals(records)] == ["step_count"]
    assert validate_daily_totals(vitals_records()) == []


def test_replaying_the_vitals_upload_stores_each_derived_record_once(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()

    def saved_records():
        with closing(sqlite3.connect(store.path)) as connection:
            return connection.execute("SELECT count(*) FROM records").fetchone()[0]

    records = vitals_records()
    first = store.save("apple", records)
    assert (first["projected"], first["unprojected"]) == (19, 1)
    assert saved_records() == len(projected_of(records)) == 19
    # The same upload again, and the same samples re-parsed, add no record and no original.
    assert store.save("apple", vitals_records())["stored"] == 0
    assert saved_records() == 19
