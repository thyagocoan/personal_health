from pathlib import Path

import pytest

from api.wearable_tcx import parse
from api.wearables import InvalidWearable, NonSyntheticWearable

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "wearable-workout.tcx"


def test_tcx_preserves_workout_lap_and_available_samples():
    records = parse(FIXTURE.read_bytes())
    by_metric = {}
    for record in records:
        by_metric.setdefault(record["metric"], []).append(record)
    [workout] = by_metric["workout"]
    assert workout["sport"] == "running" and workout["original_value"] == "Running"
    assert workout["start_at"] == "2026-01-03T21:15:00Z"
    assert workout["original_start_offset"] == "+11:00"
    assert "end_at" not in workout
    assert workout["source"]["device"] == "Synthetic running watch"
    assert by_metric["lap_duration"][0]["value"] == 60
    assert by_metric["lap_distance"][0]["value"] == 160
    assert by_metric["lap_average_heart_rate"][0]["value"] == 110
    assert [item["value"] for item in by_metric["heart_rate"]] == [104]
    assert [item["value"] for item in by_metric["distance"]] == [0, 78]
    [latitude] = by_metric["latitude"]
    [longitude] = by_metric["longitude"]
    assert (latitude["value"], longitude["value"], latitude["unit"]) == (0.12, 0.34, "deg")
    assert latitude["source"] == longitude["source"]


def test_tcx_requires_marker_and_rejects_dtd():
    raw = FIXTURE.read_bytes()
    with pytest.raises(NonSyntheticWearable):
        parse(raw.replace(b' synthetic="true"', b"", 1))
    with pytest.raises(InvalidWearable):
        parse(b'<!DOCTYPE TrainingCenterDatabase><TrainingCenterDatabase synthetic="true"/>')


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"+11:00", b"+12:60"),
        (b"<LatitudeDegrees>0.12", b"<LatitudeDegrees>90.001"),
        (b"<DistanceMeters>160", b"<DistanceMeters>-160"),
        (
            b"<DistanceMeters>160</DistanceMeters>",
            b"<DistanceMeters>1</DistanceMeters><DistanceMeters>2</DistanceMeters>",
        ),
    ],
)
def test_tcx_rejects_invalid_supported_fields(before, after):
    with pytest.raises(InvalidWearable):
        parse(FIXTURE.read_bytes().replace(before, after, 1))
