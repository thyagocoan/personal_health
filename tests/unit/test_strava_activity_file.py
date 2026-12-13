from hashlib import sha256
from pathlib import Path

import pytest

from api.strava_activity_file import parse_activity_file
from api.wearable_xml import MAX_INPUT_BYTES
from api.wearables import NonSyntheticWearable, parse_wearable

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _tcx() -> bytes:
    return (FIXTURES / "wearable-workout.tcx").read_bytes().replace(b' synthetic="true"', b"")


def _fit() -> bytes:
    return (FIXTURES / "wearable-garmin.fit").read_bytes()


def test_unmarked_tcx_is_accepted_here_and_rejected_by_synthetic_parser():
    raw = _tcx()
    summary = {
        "kind": "workout",
        "id": sha256(raw).hexdigest() + ":0",
        "name": "running",
        "start": "2026-01-03T21:15:00+00:00",
        "end": "2026-01-03T21:16:00+00:00",
        "duration_seconds": 60.0,
    }
    assert parse_activity_file(raw, "tcx") == [summary]
    assert parse_activity_file(raw, "tcx") == [summary]
    with pytest.raises(NonSyntheticWearable):
        parse_wearable(raw, "tcx")


def test_tcx_preserves_timer_duration_when_a_trackpoint_extends_elapsed_time():
    raw = _tcx().replace(b"08:15:30+11:00", b"08:17:30+11:00")
    (summary,) = parse_activity_file(raw, "tcx")
    assert summary["duration_seconds"] == 60
    assert summary["end"] == "2026-01-03T21:17:30+00:00"


def test_tcx_assigns_distinct_deterministic_ids_by_activity_ordinal():
    raw = _tcx()
    start = raw.index(b"<Activity Sport=")
    end = raw.index(b"</Activity>") + len(b"</Activity>")
    raw = raw[:end] + raw[start:end].replace(b"Running", b"Biking") + raw[end:]
    summaries = parse_activity_file(raw, "tcx")
    assert [item["name"] for item in summaries] == ["running", "cycling"]
    assert [item["id"] for item in summaries] == [sha256(raw).hexdigest() + f":{i}" for i in range(2)]


def test_fit_keeps_session_summary_and_uses_timer_duration():
    raw = _fit()
    assert parse_activity_file(raw, "fit") == [
        {
            "id": sha256(raw).hexdigest() + ":0",
            "kind": "workout",
            "name": "running",
            "start": "2026-01-03T21:10:00+00:00",
            "end": "2026-01-03T21:11:00+00:00",
            "duration_seconds": 55.0,
        }
    ]


@pytest.mark.parametrize(
    ("raw", "source_format"),
    [
        (b"<TrainingCenterDatabase/>", "tcx"),
        (b"<!DOCTYPE TrainingCenterDatabase><TrainingCenterDatabase/>", "tcx"),
        (_tcx().replace(b"08:15:00+11:00", b"08:15:00"), "tcx"),
        (_tcx().replace(b">60<", b">NaN<"), "tcx"),
        (_fit()[:-1], "fit"),
        (_fit()[:-2] + bytes((0, 0)), "fit"),
        (_tcx(), "gpx"),
        (b"x" * (MAX_INPUT_BYTES + 1), "tcx"),
    ],
)
def test_rejects_unsupported_or_invalid_activity_files(raw, source_format):
    with pytest.raises(ValueError, match="^Invalid Strava activity file$"):
        parse_activity_file(raw, source_format)
