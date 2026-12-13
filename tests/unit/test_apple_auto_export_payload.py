import json

import pytest

from api import apple_auto_export_payload
from api.apple_auto_export_payload import parse_export

START = "2026-01-02 08:10:00 +1100"
END = "2026-01-02 08:23:05 +1100"
WORKOUT_ID = "ffffffff-ffff-4fff-8fff-ffffffffffff"


def metric(sample, name="step_count", unit="count"):
    return {"name": name, "units": unit, "data": [sample]}


def payload(**categories):
    return json.dumps({"data": categories}).encode()


def test_health_auto_export_normalizes_only_approved_fields():
    records = parse_export(
        payload(
            metrics=[
                metric({"qty": 43.0, "date": START, "endDate": END, "source": "Synthetic Watch"}),
                metric(
                    {"date": START, "Min": 61, "Avg": 63.5, "Max": 69, "ignored": "not stored"},
                    name="heart_rate",
                    unit="count/min",
                ),
                metric({"date": END, "qty": 58}, name="resting_heart_rate", unit="bpm"),
            ],
            workouts=[
                {
                    "id": WORKOUT_ID,
                    "name": "Walking",
                    "start": START,
                    "end": END,
                    "duration": 770.5,
                    "source": {"name": "Synthetic Workouts", "identifier": "invalid.example"},
                    "route": [{"position": "synthetic"}],
                    "metadata": {"comment": "not stored"},
                    "heartRateData": [{"qty": 70, "date": START}],
                }
            ],
        )
    )
    assert records == [
        {
            "kind": "metric",
            "name": "step_count",
            "unit": "count",
            "value": 43,
            "start": "2026-01-02T08:10:00+11:00",
            "end": "2026-01-02T08:23:05+11:00",
            "source": "Synthetic Watch",
        },
        {
            "kind": "metric",
            "name": "heart_rate",
            "unit": "count/min",
            "value": 63.5,
            "minimum": 61,
            "maximum": 69,
            "start": "2026-01-02T08:10:00+11:00",
        },
        {
            "kind": "metric",
            "name": "resting_heart_rate",
            "unit": "bpm",
            "value": 58,
            "start": "2026-01-02T08:23:05+11:00",
        },
        {
            "kind": "workout",
            "name": "Walking",
            "id": WORKOUT_ID,
            "duration_seconds": 770.5,
            "start": "2026-01-02T08:10:00+11:00",
            "end": "2026-01-02T08:23:05+11:00",
            "source": "Synthetic Workouts",
        },
    ]


def test_raw_heart_rate_and_no_samples():
    raw = {"qty": 74, "start": "2026-01-02T00:10:00Z", "source": None}
    assert parse_export(payload(metrics=[metric(raw, "heart_rate", "bpm")])) == [
        {
            "kind": "metric",
            "name": "heart_rate",
            "unit": "bpm",
            "value": 74,
            "start": "2026-01-02T00:10:00+00:00",
        }
    ]
    assert parse_export(payload(metrics=[])) == []


@pytest.mark.parametrize(
    "raw",
    [
        b'{"data":{"metrics":[],"metrics":[]}}',
        b'{"data":null}',
        b'{"data":{"medications":[]}}',
        b'{"data":{"metrics":{}}}',
        b'{"data":{"unused":Infinity}}',
        b'{"data":{"metrics":[],"workouts":[]}, "ignored":NaN}',
        payload(metrics=[metric({"date": START, "qty": 1}, name="sleep_analysis")]),
        payload(metrics=[metric({"date": START, "qty": 1}, unit="kcal")]),
        payload(metrics=[metric({"date": "2026-01-02 08:10:00", "qty": 1})]),
        payload(metrics=[metric({"date": "2026-01-02 08:10:00 +1160", "qty": 1})]),
        payload(metrics=[metric({"date": "2026-02-31 08:10:00 +1100", "qty": 1})]),
        payload(metrics=[metric({"date": END, "end": START, "qty": 1})]),
        payload(metrics=[metric({"date": START, "qty": True})]),
        payload(metrics=[metric({"date": START, "qty": -1})]),
        payload(metrics=[metric({"date": START, "qty": 1, "source": "x" * 201})]),
        payload(
            metrics=[metric({"date": START, "Min": 85, "Avg": 63, "Max": 100}, "heart_rate", "bpm")]
        ),
        payload(metrics=[metric({"date": START, "Avg": 63, "Max": 100}, "heart_rate", "bpm")]),
        payload(workouts=[{"id": WORKOUT_ID, "name": "Walking", "start": START, "duration": 20}]),
        payload(workouts=[{"name": "Walking", "start": START, "end": END, "duration": 20}]),
    ],
)
def test_rejects_invalid_batches(raw):
    with pytest.raises(ValueError, match="^Invalid Apple Health Auto Export payload$"):
        parse_export(raw)


def test_bounds_body_and_combined_samples(monkeypatch):
    workout = {"id": WORKOUT_ID, "name": "Walking", "start": START, "end": END, "duration": 20}
    raw = payload(metrics=[metric({"date": START, "qty": 1})], workouts=[workout])
    monkeypatch.setattr(apple_auto_export_payload, "MAX_RECORDS", 1)
    with pytest.raises(ValueError):
        parse_export(raw)
    monkeypatch.setattr(apple_auto_export_payload, "MAX_BODY_BYTES", len(raw) - 1)
    with pytest.raises(ValueError):
        parse_export(raw)
