from datetime import date

import pytest

from api.timeline import daily_timeline


def _import(identifier, format_name, *records):
    return {"id": identifier, "source_format": format_name, "records": records}


def _workout(start, end):
    return {"metric": "workout", "value": "running", "start_at": start, "end_at": end}


def test_local_day_measures_dst_and_tracks_unrecorded_intervals():
    wake = {
        "metric": "sleep_stage",
        "value": "core",
        "start_at": "2026-03-08T04:00:00Z",
        "end_at": "2026-03-08T12:00:00Z",
    }
    undated = {"metric": "elevation", "value": 12}
    result = daily_timeline(
        [_import("one", "fit", wake, undated)], date(2026, 3, 8), "America/New_York"
    )
    assert result["day_seconds"] == 23 * 3600
    assert result["events"][0]["start_at"] == wake["start_at"]
    assert result["untimed_records_excluded"] == 1
    assert result["gaps_between_recorded_intervals"] == [
        {"start_at": "2026-03-08T12:00:00Z", "end_at": "2026-03-09T04:00:00Z"}
    ]


def test_preferred_source_changes_workout_display_without_discarding_evidence():
    fit = _import("a", "fit", _workout("2026-01-04T12:00:00Z", "2026-01-04T13:00:00Z"))
    apple = _import("b", "apple-health", _workout("2026-01-04T12:05:00Z", "2026-01-04T12:55:00Z"))
    default = daily_timeline([fit, apple], date(2026, 1, 4), "UTC")
    changed = daily_timeline([fit, apple], date(2026, 1, 4), "UTC", "apple-health")
    assert default["events"][1]["overlaps_with"] == "a:0"
    assert changed["events"][0]["overlaps_with"] == "b:0"
    assert len(default["events"]) == len(changed["events"]) == 2


def test_day_boundary_and_invalid_zone():
    pulse = {"metric": "heart_rate", "value": 70, "start_at": "2026-01-05T00:00:00Z"}
    assert not daily_timeline([_import("x", "tcx", pulse)], date(2026, 1, 4), "UTC")["events"]
    with pytest.raises(ValueError, match="timezone"):
        daily_timeline([], date(2026, 1, 4), "Invalid/Zone")


def test_tcx_complete_laps_resolve_cross_format_overlap_without_changing_import():
    start = "2026-01-04T12:00:00Z"
    end = "2026-01-04T13:00:00Z"
    source = {"activity_index": 0, "lap_index": 0}
    workout = {"metric": "workout", "value": "running", "start_at": start, "source": source}
    lap = {"metric": "workout_lap", "value": 1, "start_at": start, "source": source}
    duration = {"metric": "lap_duration", "value": 3600, "start_at": start, "source": source}
    fit = _import("a", "fit", _workout(start, end))
    tcx = _import("b", "tcx", workout, lap, duration)
    result = daily_timeline([fit, tcx], date(2026, 1, 4), "UTC", "tcx")
    first, second = result["events"][:2]
    assert first["overlaps_with"] == "b:0"
    assert second["end_at"] == end
    assert second["end_provenance"] == "tcx-lap-start-and-duration"
    assert "end_at" not in workout
    undated_lap = {"metric": "workout_lap", "value": 2, "source": source | {"lap_index": 1}}
    incomplete = _import("b", "tcx", workout, lap, duration, undated_lap)
    events = daily_timeline([fit, incomplete], date(2026, 1, 4), "UTC", "tcx")["events"]
    assert "overlaps_with" not in events[0]
    assert "end_at" not in events[1]
