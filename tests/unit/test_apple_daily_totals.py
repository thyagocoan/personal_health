"""Exercise the daily export contract with synthetic readings."""

import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from api.apple_daily_totals import DAILY_CEILINGS, validate_daily_totals
from api.apple_full_export import parse_full_export


def _reading(**overrides):
    return {
        "kind": "metric",
        "name": "walking_running_distance",
        "unit": "km",
        "value": 6,
        "start": "2026-10-04T00:00:00+10:00",
        **overrides,
    }


def test_daily_totals_accept_points_full_local_days_and_exact_repeats():
    point = _reading()
    interval = _reading(name="step_count", unit="count", end="2026-10-05T00:00:00+11:00")
    vital = _reading(name="resting_heart_rate", unit="count/min")
    assert validate_daily_totals([point, point.copy(), interval, vital]) == [point, point, interval]


def test_daily_totals_reject_unfinished_and_future_days():
    clock = datetime.fromisoformat("2026-10-04T09:00:00+00:00")
    starts = ("2026-10-04T00:00:00+00:00", "2026-10-05T00:00:00+00:00")
    for start in starts:
        with pytest.raises(ValueError, match="completed local days"):
            validate_daily_totals([_reading(start=start)], completed_at=clock)


def test_daily_totals_accept_points_and_dst_intervals_at_their_end_boundaries():
    point = _reading(start="2026-10-04T00:00:00+00:00")
    interval = _reading(end="2026-10-05T00:00:00+11:00")
    point_end = datetime.fromisoformat("2026-10-05T00:00:00+00:00")
    interval_end = datetime.fromisoformat("2026-10-04T13:00:00+00:00")
    # A point names no zone. It was accepted 24 hours after its start, which is too early
    # on a 25-hour day, so the zone must be known or 25 hours must have passed.
    assert validate_daily_totals([point], completed_at=point_end, zone=ZoneInfo("UTC")) == [point]
    with pytest.raises(ValueError, match="completed local days"):
        validate_daily_totals([point], completed_at=point_end)
    assert validate_daily_totals([point], completed_at=point_end + timedelta(hours=1)) == [point]
    assert validate_daily_totals([interval], completed_at=interval_end) == [interval]


def test_point_totals_wait_for_the_next_local_midnight_when_clocks_change():
    sydney = ZoneInfo("Australia/Sydney")
    # Clocks go back on 2026-04-05, a 25-hour day, and forward on 2026-10-04, a 23-hour day.
    long_day = _reading(start="2026-04-05T00:00:00+11:00")
    short_day = _reading(start="2026-10-04T00:00:00+10:00")
    for point, hours in ((long_day, 25), (short_day, 23)):
        midnight = datetime.fromisoformat(point["start"]) + timedelta(hours=hours)
        assert midnight.astimezone(sydney).time() == time.min
        with pytest.raises(ValueError, match="completed local days"):
            validate_daily_totals(
                [point], completed_at=midnight - timedelta(seconds=1), zone=sydney
            )
        assert validate_daily_totals([point], completed_at=midnight, zone=sydney) == [point]

    # A zone with another offset says nothing about this device, so 25 hours are required.
    elsewhere = ZoneInfo("America/New_York")
    after_23_hours = datetime.fromisoformat(short_day["start"]) + timedelta(hours=23)
    with pytest.raises(ValueError, match="completed local days"):
        validate_daily_totals([short_day], completed_at=after_23_hours, zone=elsewhere)
    assert validate_daily_totals(
        [short_day], completed_at=after_23_hours + timedelta(hours=2), zone=elsewhere
    ) == [short_day]


def test_point_totals_can_use_this_computers_zone_while_its_offset_matches():
    midnight = datetime.combine(datetime(2026, 1, 15), time.min).astimezone()
    following = datetime.combine(datetime(2026, 1, 16), time.min).astimezone()
    point = _reading(start=midnight.isoformat())
    assert validate_daily_totals(
        [point], completed_at=following, assume_system_zone=True
    ) == [point]
    with pytest.raises(ValueError, match="completed local days"):
        validate_daily_totals(
            [point], completed_at=following - timedelta(seconds=1), assume_system_zone=True
        )
    # An offset this computer does not use on that date falls back to 25 hours.
    started = datetime(2026, 1, 15, tzinfo=timezone(midnight.utcoffset() + timedelta(hours=3)))
    other = _reading(start=started.isoformat())
    with pytest.raises(ValueError, match="completed local days"):
        validate_daily_totals(
            [other], completed_at=started + timedelta(hours=24), assume_system_zone=True
        )
    assert validate_daily_totals(
        [other], completed_at=started + timedelta(hours=25), assume_system_zone=True
    ) == [other]


@pytest.mark.parametrize(
    ("name", "unit", "plausible", "implausible"),
    [
        ("step_count", "count", 150_000, 150_001),
        ("active_energy", "kJ", 15_000 * 4.184 - 1, 15_000 * 4.184 + 1),
        ("basal_energy_burned", "kcal", 6_000, 12_600),
        ("basal_energy_burned", "Cal", 1_800, 12_600),
        ("apple_exercise_time", "hr", 24, 24.1),
        ("walking_running_distance", "m", 250_000, 250_001),
    ],
)
def test_daily_totals_reject_quantities_that_cover_more_than_one_day(
    name, unit, plausible, implausible
):
    accepted = _reading(name=name, unit=unit, value=plausible)
    assert validate_daily_totals([accepted]) == [accepted]
    with pytest.raises(ValueError, match="plausible for one local day"):
        validate_daily_totals([_reading(name=name, unit=unit, value=implausible)])
    assert set(DAILY_CEILINGS) == {
        "steps", "active_energy_kcal", "basal_energy_kcal", "exercise_minutes", "distance_km"
    }


def test_daily_totals_skip_groups_whose_name_is_not_text():
    assert validate_daily_totals([{"kind": "metric", "name": ["step_count"]}]) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"start": "2026-10-04T00:00:00"},
        {"start": "2026-10-04T04:00:00+10:00"},
        {"end": "2026-10-04T01:00:00+10:00"},
        {"end": "2026-10-05T00:00:00"},
        {"end": "2026-10-06T00:00:00+11:00"},
        {"unit": "count"},
        {"unit": "CAL", "name": "active_energy"},
        {"value": -1},
        {"value": float("inf")},
    ],
)
def test_daily_totals_reject_incompatible_rows(overrides):
    with pytest.raises(ValueError):
        validate_daily_totals([_reading(**overrides)])


@pytest.mark.parametrize("overrides", [{"value": 7}, {"source": "Fixture Watch"}])
def test_daily_totals_reject_conflicts_within_a_batch(overrides):
    with pytest.raises(ValueError, match="Conflicting"):
        validate_daily_totals([_reading(), _reading(**overrides)])


def test_daily_totals_reject_archived_cumulative_samples_without_projections():
    data = [
        {"date": "2026-10-04 00:00:00 +1000", "qty": 6},
        {"date": "2026-10-05 00:00:00 +1100"},
    ]
    payload = {"data": {"metrics": [{"name": "walking_running_distance", "units": "km", "data": data}]}}
    with pytest.raises(ValueError, match="Every cumulative"):
        validate_daily_totals(parse_full_export(json.dumps(payload).encode()))
