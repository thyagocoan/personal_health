"""Daily Apple Health summaries with synthetic source and body measurements."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from api.health_overview import HealthOverview, reporting_zone

SYDNEY = ZoneInfo("Australia/Sydney")


def metric(name, value, unit, start, **options):
    return {"kind": "metric", "name": name, "value": value, "unit": unit, "start": start, **options}


def test_day_and_body_use_original_measurements_and_converted_units():
    project = HealthOverview(date(2026, 10, 4), ZoneInfo("Australia/Sydney"))
    for row in [
        metric("height", 170, "cm", "2026-01-01T12:00:00+11:00"),
        metric("weight_body_mass", 60, "kg", "2026-10-03T08:00:00+10:00"),
        metric("weight_body_mass", 62, "kg", "2026-10-04T08:00:00+11:00"),
        metric("weight_body_mass", -60, "kg", "2026-10-04T08:30:00+11:00"),
        metric("step_count", 400, "count", "2026-10-04T09:00:00+11:00"),
        metric("step_count", 300, "count", "2026-10-04T09:10:00+11:00"),
        metric("active_energy", 418.4, "kJ", "2026-10-04T09:10:00+11:00"),
        metric("basal_energy_burned", 45, "kcal", "2026-10-04T09:10:00+11:00"),
        metric("walking_running_distance", 800, "m", "2026-10-04T09:10:00+11:00"),
        metric("apple_exercise_time", 1200, "s", "2026-10-04T09:10:00+11:00"),
        metric("step_count", 9999, "count", "2026-10-05T00:00:00+11:00"),
    ]:
        project.add(row)
    body, daily = project.values()
    assert body["weight_kg"] == 62 and body["height_m"] == 1.7 and body["bmi"] == 21.45
    assert [point["weight_kg"] for point in body["history"]] == [60, 62]
    assert daily == {
        "day": "2026-10-04",
        "steps": 700,
        "active_energy_kcal": 100,
        "basal_energy_kcal": 45,
        "distance_km": 0.8,
        "exercise_minutes": 20,
        "sleep_hours": None,
    }


def test_steps_avoid_overlapping_sources_and_sleep_intervals_are_unioned_across_dst():
    project = HealthOverview(date(2026, 10, 4), ZoneInfo("Australia/Sydney"))
    project.add(metric("step_count", 1, "count", "2026-10-04T08:00:00+11:00", source="Watch"))
    project.add(metric("step_count", 1, "count", "2026-10-04T08:02:00+11:00", source="Phone"))
    project.add(
        metric(
            "active_energy",
            4,
            "kcal",
            "2026-10-04T08:00:00+11:00",
            end="2026-10-04T08:10:00+11:00",
        )
    )
    project.add(metric("active_energy", 5, "kcal", "2026-10-04T08:02:00+11:00"))
    for stage, start, end in [
        ("asleep", "2026-10-03T23:00:00+10:00", "2026-10-04T04:00:00+11:00"),
        ("core", "2026-10-04T00:30:00+10:00", "2026-10-04T01:15:00+10:00"),
        ("awake", "2026-10-04T04:00:00+11:00", "2026-10-04T04:30:00+11:00"),
    ]:
        project.add(
            {"kind": "sleep", "stage": stage, "start": start, "end": end, "source": "Watch"}
        )
    _, daily = project.values()
    assert daily["steps"] is None and daily["active_energy_kcal"] is None
    # The whole night counts toward the day it ends. It was 3 when sleep was cut at midnight.
    assert daily["sleep_hours"] == 4


def test_partial_day_metric_is_unavailable_if_a_sample_crosses_its_boundaries():
    project = HealthOverview(date(2026, 10, 4), ZoneInfo("Australia/Sydney"))
    project.add(
        metric(
            "step_count",
            10,
            "count",
            "2026-10-03T23:50:00+10:00",
            end="2026-10-04T00:05:00+10:00",
        )
    )
    project.add(metric("step_count", 10, "count", "2026-10-04T08:00:00+11:00"))
    assert project.values()[1]["steps"] is None


def test_week_uses_seven_local_dates_and_preserves_missing_totals_and_zero():
    project = HealthOverview(date(2026, 10, 8), ZoneInfo("Australia/Sydney"), days=7)
    project.add(metric("step_count", 0, "count", "2026-10-02T04:05:00+10:00"))
    project.add(metric("step_count", 42, "count", "2026-10-08T15:00:00+11:00"))
    project.add(metric("step_count", 9, "count", "2026-10-09T00:00:00+11:00"))
    project.add(
        {
            "kind": "sleep",
            "stage": "asleep",
            "source": "Watch",
            "start": "2026-10-03T23:00:00+10:00",
            "end": "2026-10-04T04:00:00+11:00",
        }
    )
    trend = project.daily_values()
    assert [point["day"] for point in trend] == [f"2026-10-0{day}" for day in range(2, 9)]
    assert [point["steps"] for point in trend] == [0, None, None, None, None, None, 42]
    # One night belongs to its wake date. It was split into 1 and 3 hours across two dates.
    assert [point["sleep_hours"] for point in trend] == [None, None, 4, None, None, None, None]
    assert project.values()[1] == trend[-1]


def sleep(stage, start, end, source="Synthetic Watch"):
    return {"kind": "sleep", "stage": stage, "start": start, "end": end, "source": source}


def sleep_by_day(project):
    return {point["day"]: point["sleep_hours"] for point in project.daily_values()}


def test_a_night_of_sleep_counts_toward_its_wake_date_even_before_it_has_ended():
    now = datetime(2026, 6, 10, 18, 0, tzinfo=UTC)
    project = HealthOverview(date(2026, 6, 11), SYDNEY, days=3, now=now)
    for row in [
        sleep("core", "2026-06-09T22:30:00+10:00", "2026-06-10T02:00:00+10:00"),
        sleep("awake", "2026-06-10T02:00:00+10:00", "2026-06-10T02:20:00+10:00"),
        sleep("rem", "2026-06-10T02:20:00+10:00", "2026-06-10T06:30:00+10:00"),
        sleep("in_bed", "2026-06-09T22:00:00+10:00", "2026-06-10T07:00:00+10:00"),
        # A nap more than three hours later is its own session on the same wake date.
        sleep("asleep", "2026-06-10T14:00:00+10:00", "2026-06-10T14:30:00+10:00"),
        # This night ends after the supplied current time.
        sleep("deep", "2026-06-10T23:00:00+10:00", "2026-06-11T05:00:00+10:00"),
    ]:
        project.add(row)
    assert sleep_by_day(project) == {
        "2026-06-09": None,
        "2026-06-10": round(3.5 + 4 + 1 / 6 + 0.5, 3),
        "2026-06-11": 6,
    }


def test_sleep_summaries_fill_days_without_one_unambiguous_source_and_revisions_win():
    project = HealthOverview(date(2026, 6, 11), SYDNEY, days=3)
    summary = {"kind": "metric", "name": "sleep_total", "unit": "hr"}
    for row in [
        sleep("core", "2026-06-08T23:00:00+10:00", "2026-06-09T06:00:00+10:00", "Synthetic Watch"),
        sleep("asleep", "2026-06-08T23:30:00+10:00", "2026-06-09T05:00:00+10:00", "Synthetic Phone"),
        {**summary, "value": 6.5, "start": "2026-06-09T00:00:00+10:00"},
        {**summary, "value": 6.75, "start": "2026-06-09T00:00:00+10:00", "source": "Synthetic"},
        # The summary names its own date, which is already the next day in this zone.
        {**summary, "value": 7.25, "start": "2026-06-10T00:00:00-07:00"},
        sleep("core", "2026-06-10T22:00:00+10:00", "2026-06-11T06:00:00+10:00"),
        {**summary, "value": 2, "start": "2026-06-11T00:00:00+10:00"},
        {**summary, "value": 30, "start": "2026-06-10T00:00:00+10:00"},
    ]:
        project.add(row)
    assert sleep_by_day(project) == {"2026-06-09": 6.75, "2026-06-10": 7.25, "2026-06-11": 8}


@pytest.mark.parametrize(
    ("unit", "kilocalories"),
    [("Cal", 500), ("kcal", 500), ("kCal", 500), ("cal", 0.5), ("CAL", None), ("kJ", 119.503)],
)
def test_dietary_calories_are_kilocalories_and_small_calories_are_not(unit, kilocalories):
    project = HealthOverview(date(2026, 10, 4), SYDNEY)
    project.add(metric("active_energy", 500, unit, "2026-10-04T09:00:00+11:00"))
    assert project.values()[1]["active_energy_kcal"] == kilocalories


@pytest.mark.parametrize(
    ("unit", "minutes"), [("minutes", 30), ("mins", 30), ("hours", 1800), ("hrs", 1800), ("Min", 30)]
)
def test_durations_accept_spelled_out_units(unit, minutes):
    project = HealthOverview(date(2026, 10, 4), SYDNEY)
    project.add(metric("apple_exercise_time", 30, unit, "2026-10-04T09:00:00+11:00"))
    project.add(metric("sleep_total", 30, unit, "2026-10-04T00:00:00+11:00"))
    daily = project.values()[1]
    assert daily["exercise_minutes"] == minutes
    assert daily["sleep_hours"] == (0.5 if minutes == 30 else None)


def test_body_ignores_measurements_dated_more_than_a_day_after_now():
    now = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)
    project = HealthOverview(date(2026, 10, 4), SYDNEY, now=now)
    for row in [
        metric("weight_body_mass", 62, "kg", "2026-10-03T08:00:00+10:00"),
        metric("weight_body_mass", 63, "kg", "2026-10-04T23:00:00+00:00"),
        metric("weight_body_mass", 99, "kg", "2031-01-01T08:00:00+11:00"),
        metric("height", 170, "cm", "2026-01-01T12:00:00+11:00"),
        metric("height", 250, "cm", "2031-01-01T12:00:00+11:00"),
    ]:
        project.add(row)
    body = project.body_values()
    assert body["weight_kg"] == 63 and body["height_m"] == 1.7
    assert [point["weight_kg"] for point in body["history"]] == [62, 63]


def test_labelled_snapshot_uses_its_own_date_and_the_newest_upload_across_sources():
    project = HealthOverview(date(2026, 10, 10), SYDNEY, days=2)
    # A +10:00 midnight is not midnight in this zone on this date.
    start = "2026-10-10T00:00:00+10:00"
    steps = {"kind": "metric", "name": "step_count", "unit": "count", "start": start}
    project.add({**steps, "value": 6200, "source": "iPhone"}, daily_snapshot_order=4)
    project.add({**steps, "value": 9800, "source": "Apple Watch|iPhone"}, daily_snapshot_order=7)
    project.add({**steps, "value": 100, "source": "iPhone", "end": start}, daily_snapshot_order=-1)
    project.add(metric("step_count", 40, "count", "2026-10-10T08:00:00+11:00"))
    # A label on a reading that is not a whole day does not make it a daily total.
    project.add(
        metric("active_energy", 12, "kcal", "2026-10-10T08:00:00+11:00"), daily_snapshot_order=9
    )
    trend = project.daily_values()
    assert [point["steps"] for point in trend] == [None, 9800]
    assert trend[1]["active_energy_kcal"] == 12


@pytest.mark.parametrize("name", ["America", "Invalid/Zone", "", "../UTC", "x" * 81, "UTC\x00"])
def test_reporting_zone_rejects_names_that_are_not_zones(name):
    with pytest.raises(ValueError, match="Unknown reporting timezone"):
        reporting_zone(name)
    assert reporting_zone("Australia/Sydney") is SYDNEY
