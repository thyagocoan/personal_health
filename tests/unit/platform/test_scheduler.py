"""Scheduler rules (CONTAINER_PLATFORM.md 4.4; CONT-04): slots, DST, catch-up, pause and retry.

Pure functions: fixed instants, no clock, no database. Time zones are real IANA zones (``tzdata``
on Windows, the system zone files in the containers).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from api.platform import scheduler
from api.platform.scheduler import Decision, Schedule, ScheduleState, SlotRun

LONDON = scheduler.load_zone("Europe/London")
SAO_PAULO = scheduler.load_zone("America/Sao_Paulo")
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def state(local: time = time(14, 30), *, paused: bool = False, updated_at: datetime = LONG_AGO,
          **kwargs) -> ScheduleState:
    return ScheduleState(Schedule(local, **kwargs), paused, 1, updated_at)


def run(trigger: str, state_: str, started: datetime, finished: datetime | None = None,
        slot: datetime | None = None) -> SlotRun:
    return SlotRun(trigger, state_, started, finished, slot)


# --------------------------------------------------------------------------- zones and slots


def test_load_zone_refuses_bad_names():
    assert scheduler.load_zone("Etc/UTC").key == "Etc/UTC"
    for bad in (None, "", "Mars/Olympus", "../etc/passwd", "Europe/London; rm", "x" * 80):
        with pytest.raises(scheduler.ScheduleError) as caught:
            scheduler.load_zone(bad)
        assert caught.value.code == "tz_invalid"


def test_slot_is_placed_in_the_local_zone_and_returned_in_utc():
    # 14:30 in Sao Paulo (UTC-3, no DST since 2019) is 17:30 UTC.
    slot = scheduler.slot_on(date(2026, 12, 12), time(14, 30), SAO_PAULO)
    assert slot == datetime(2026, 12, 12, 17, 30, tzinfo=UTC)
    # London in winter is UTC, in summer UTC+1.
    assert scheduler.slot_on(date(2026, 1, 15), time(13, 0), LONDON) == datetime(
        2026, 1, 15, 13, 0, tzinfo=UTC)
    assert scheduler.slot_on(date(2026, 7, 15), time(13, 0), LONDON) == datetime(
        2026, 7, 15, 12, 0, tzinfo=UTC)


def test_dst_spring_forward_slot_runs_at_the_first_valid_minute_after_it():
    # 29 Mar 2026: London clocks go from 01:00 to 02:00. 01:30 does not exist.
    slot = scheduler.slot_on(date(2026, 3, 29), time(1, 30), LONDON)
    assert slot == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)  # 02:00 BST
    assert slot.astimezone(LONDON).time() == time(2, 0)


def test_dst_fall_back_slot_that_occurs_twice_is_one_instant():
    # 25 Oct 2026: London 01:30 happens at 00:30 UTC (BST) and again at 01:30 UTC (GMT).
    slot = scheduler.slot_on(date(2026, 10, 25), time(1, 30), LONDON)
    assert slot == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    sched = state(time(1, 30))
    # Seen from just after the second 01:30, the newest slot is still the first one, and a run
    # of that slot means nothing more is due.
    now = datetime(2026, 10, 25, 1, 31, tzinfo=UTC)
    assert scheduler.latest_slot(now, sched.schedule, LONDON) == slot
    ran = [run("schedule", "succeeded", slot, slot + timedelta(minutes=1), slot)]
    assert scheduler.decide(now, sched, LONDON, ran).action == "none"


def test_weekday_month_and_first_week_bits():
    monday = date(2026, 12, 7)
    assert scheduler.day_matches(monday, Schedule(time(15, 30), weekdays=1))
    assert not scheduler.day_matches(monday + timedelta(days=1), Schedule(time(15, 30), weekdays=1))
    quarterly = Schedule(time(13, 30), weekdays=64, months=585, first_week_only=True)
    assert scheduler.day_matches(date(2026, 1, 4), quarterly)  # first Sunday of January
    assert not scheduler.day_matches(date(2026, 1, 11), quarterly)  # second Sunday
    assert not scheduler.day_matches(date(2026, 2, 1), quarterly)  # February
    assert scheduler.day_matches(date(2026, 4, 5), quarterly)


def test_next_slot_finds_the_quarterly_first_sunday():
    quarterly = Schedule(time(13, 30), weekdays=64, months=585, first_week_only=True)
    now = datetime(2026, 1, 20, tzinfo=UTC)
    assert scheduler.next_slot(now, quarterly, LONDON) == datetime(2026, 4, 5, 12, 30, tzinfo=UTC)


def test_schedule_values_are_checked():
    for kwargs in ({"weekdays": 0}, {"weekdays": 128}, {"months": 0}, {"months": 4096},
                   {"catch_up_hours": 169}, {"catch_up_hours": -1}, {"enabled": 1}):
        with pytest.raises(scheduler.ScheduleError):
            Schedule(time(1, 0), **kwargs)
    with pytest.raises(scheduler.ScheduleError):
        Schedule(time(1, 0, 30))


# --------------------------------------------------------------------------- StartWhenAvailable

SLOT = datetime(2026, 12, 12, 17, 30, tzinfo=UTC)  # 14:30 Sao Paulo


def test_on_time_slot_runs_as_schedule():
    decision = scheduler.decide(SLOT + timedelta(seconds=40), state(), SAO_PAULO, [])
    assert decision == Decision("run", SLOT, "schedule")


def test_missed_slot_within_catch_up_hours_runs_as_catch_up():
    decision = scheduler.decide(SLOT + timedelta(hours=6), state(), SAO_PAULO, [])
    assert decision == Decision("run", SLOT, "catch_up")


def test_slot_older_than_catch_up_hours_is_missed_not_run():
    # The PC was off from before 14:30 until 11:00 the next day (20.5 h later). The newest slot
    # is still yesterday's, so it is reported missed.
    now = SLOT + timedelta(hours=20, minutes=30)
    assert scheduler.decide(now, state(), SAO_PAULO, []) == Decision("missed", SLOT)


def test_any_run_started_after_the_slot_counts():
    later = [run("run_now", "succeeded", SLOT + timedelta(hours=1), SLOT + timedelta(hours=2))]
    decision = scheduler.decide(SLOT + timedelta(hours=3), state(), SAO_PAULO, later)
    assert decision.action == "none" and decision.reason == "ran_since_slot"


def test_zero_catch_up_hours_runs_only_on_time():
    sched = state(catch_up_hours=0)
    assert scheduler.decide(SLOT + timedelta(minutes=2), sched, SAO_PAULO, []).trigger == "schedule"
    assert scheduler.decide(SLOT + timedelta(minutes=30), sched, SAO_PAULO, []).action == "missed"


# --------------------------------------------------------------------------- pause and changes


def test_paused_or_disabled_schedule_starts_nothing():
    assert scheduler.decide(SLOT, state(paused=True), SAO_PAULO, []).reason == "paused"
    assert scheduler.decide(SLOT, state(enabled=False), SAO_PAULO, []).reason == "disabled"


def test_slot_missed_while_paused_is_not_caught_up_after_resume():
    resumed = SLOT + timedelta(hours=1)  # resume sets updated_at
    decision = scheduler.decide(SLOT + timedelta(hours=2), state(updated_at=resumed), SAO_PAULO,
                                [])
    assert decision.action == "none" and decision.reason == "before_change"
    # The next day's slot applies again.
    tomorrow = SLOT + timedelta(days=1)
    assert scheduler.decide(tomorrow, state(updated_at=resumed), SAO_PAULO, []).trigger == (
        "schedule")


# --------------------------------------------------------------------------- retry


def unavailable(started: datetime, trigger: str = "schedule") -> SlotRun:
    return run(trigger, "unavailable", started, started + timedelta(minutes=1), SLOT)


def test_exit_4_is_retried_after_30_minutes():
    runs = [unavailable(SLOT)]
    early = scheduler.decide(SLOT + timedelta(minutes=20), state(), SAO_PAULO, runs)
    assert early.action == "none" and early.reason == "retry_wait"
    due = scheduler.decide(SLOT + timedelta(minutes=32), state(), SAO_PAULO, runs)
    assert due == Decision("run", SLOT, "retry")


def test_retries_stop_after_three():
    runs = [unavailable(SLOT)] + [
        unavailable(SLOT + timedelta(minutes=31 * n), "retry") for n in (1, 2, 3)]
    decision = scheduler.decide(SLOT + timedelta(hours=5), state(), SAO_PAULO, runs)
    assert decision.reason == "retries_used"


def test_other_failures_are_not_retried():
    for final in ("failed_config", "skipped_locked", "partial", "failed_internal", "succeeded"):
        runs = [run("schedule", final, SLOT, SLOT + timedelta(minutes=1), SLOT)]
        decision = scheduler.decide(SLOT + timedelta(hours=2), state(), SAO_PAULO, runs)
        assert decision.action == "none", final


def test_no_retry_while_a_run_is_active():
    runs = [unavailable(SLOT), run("run_now", "running", SLOT + timedelta(minutes=5))]
    decision = scheduler.decide(SLOT + timedelta(hours=1), state(), SAO_PAULO, runs)
    assert decision.reason == "running"


def test_naive_datetimes_are_refused():
    with pytest.raises(scheduler.ScheduleError):
        scheduler.decide(datetime(2026, 12, 12, 17, 30), state(), SAO_PAULO, [])
