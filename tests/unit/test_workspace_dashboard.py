from datetime import date

from api.workspace_dashboard import dashboard


def test_dashboard_keeps_missing_values_and_flags_truncated_sources():
    pages = {
        name: {"records": [], "next": None} for name in ("diary", "training", "capture", "rehab")
    }
    pages["diary"]["next"] = "another-page"
    built = dashboard(
        date(2026, 3, 8),
        7,
        "America/New_York",
        [],
        [{"id": "fixture-insole", "started_at": "2026-03-08T12:00:00+00:00"}],
        pages,
    )
    assert len(built["days"]) == 7
    assert built["days"][0]["day_seconds"] == 23 * 3600
    assert built["days"][0]["insole_ids"] == ["fixture-insole"]
    assert built["days"][0]["diaries"] == []
    assert built["incomplete_sources"] == ["diary"]
