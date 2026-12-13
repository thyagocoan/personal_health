"""Job slots in the owner's time zone: StartWhenAvailable, DST, catch-up, pause and retry.

CONTAINER_PLATFORM.md 4.4 (CONT-04). Pure functions of their arguments: no clock, no database.
The worker reads ``ops.job_schedule`` and the runs of a slot, then asks :func:`decide`.

* **Time zone.** Slots are placed in ``PHI_TZ`` (an IANA name, :func:`load_zone`). Containers run
  in UTC; every datetime here is timezone-aware and every result is in UTC.
* **Days.** Weekday bit n (0..6) is ISO day n + 1 (bit 0 Monday, 127 every day); month bit n
  (0..11) is month n + 1 (4095 every month); ``first_week_only`` keeps days 1 to 7 of the month.
  "Quarterly, first Sunday" is weekdays 64, months 585, first week only.
* **DST.** A local time that does not exist on a spring-forward day runs at the first valid
  minute after it. A local time that occurs twice is placed at its first occurrence, so the slot
  is one instant and runs once (``ops.job_run_slot_once`` is the second line).
* **StartWhenAvailable.** Every 60 s the worker finds the newest slot at or before now. With no
  run of the kind started at or after it, the slot runs: trigger ``schedule`` within
  :data:`ON_TIME` of the slot, else ``catch_up`` while it is younger than ``catch_up_hours``;
  an older slot is ``missed`` (logged once as ``schedule.missed``, never run).
* **Pause.** A paused or disabled schedule starts nothing. A slot before the schedule's last change
  (``updated_at``: a resume, an edit or its creation) is not caught up, so slots missed while
  paused stay missed and an edit to an earlier time does not fire at once.
* **Retry.** A slot whose last run ended ``unavailable`` (exit 4) is retried after
  :data:`RETRY_AFTER`, at most :data:`MAX_RETRIES` times, within :data:`RETRY_WINDOW` of the slot.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ON_TIME = timedelta(minutes=5)
RETRY_AFTER = timedelta(minutes=30)
MAX_RETRIES = 3
RETRY_WINDOW = timedelta(hours=24)
#: How far back the newest slot is looked for; covers the largest ``catch_up_hours`` (168).
LOOKBACK_DAYS = 8
#: How far ahead :func:`next_slot` looks (a quarterly schedule's next slot is within 4 months).
HORIZON_DAYS = 400

ALL_WEEKDAYS = 127
ALL_MONTHS = 4095
ACTIVE_STATES = frozenset({"starting", "running", "cancelling"})
SLOT_TRIGGERS = frozenset({"schedule", "catch_up", "retry"})

_ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{0,30}(/[A-Za-z0-9_+-]{1,30}){0,2}")


class ScheduleError(ValueError):
    """An invalid schedule or time zone. ``code`` is a fixed code; the message is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Schedule:
    """When a kind runs: the in-code default (``JobSpec.schedule``) or a ``job_schedule`` row."""

    local_time: time
    weekdays: int = ALL_WEEKDAYS
    months: int = ALL_MONTHS
    first_week_only: bool = False
    catch_up_hours: int = 20
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.local_time, time) or self.local_time.tzinfo is not None:
            raise ScheduleError("schedule_time")
        if self.local_time.second or self.local_time.microsecond:
            raise ScheduleError("schedule_time")
        if type(self.weekdays) is not int or not 1 <= self.weekdays <= ALL_WEEKDAYS:
            raise ScheduleError("schedule_weekdays")
        if type(self.months) is not int or not 1 <= self.months <= ALL_MONTHS:
            raise ScheduleError("schedule_months")
        if type(self.catch_up_hours) is not int or not 0 <= self.catch_up_hours <= 168:
            raise ScheduleError("schedule_catch_up")
        if type(self.first_week_only) is not bool or type(self.enabled) is not bool:
            raise ScheduleError("schedule_flag")


@dataclass(frozen=True)
class ScheduleState:
    """A ``job_schedule`` row: the schedule plus its pause flag, revision and last change."""

    schedule: Schedule
    paused: bool
    revision: int
    updated_at: datetime


@dataclass(frozen=True)
class SlotRun:
    """A run that matters for a slot: one started at or after it, or one naming it."""

    trigger: str
    state: str
    started_at: datetime
    finished_at: datetime | None
    scheduled_for: datetime | None


@dataclass(frozen=True)
class Decision:
    """``action``: ``none``, ``run`` (trigger ``schedule``, ``catch_up`` or ``retry``), ``missed``."""

    action: str
    slot: datetime | None = None
    trigger: str | None = None
    reason: str = ""


NOTHING = Decision("none")


def load_zone(name: str | None) -> ZoneInfo:
    """``PHI_TZ`` as a ``ZoneInfo``; ``ScheduleError('tz_invalid')`` for a missing or bad name."""
    if not isinstance(name, str) or not _ZONE_NAME.fullmatch(name):
        raise ScheduleError("tz_invalid")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ScheduleError("tz_invalid") from None


def _aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ScheduleError("naive_datetime")
    return value.astimezone(UTC)


def day_matches(day: date, schedule: Schedule) -> bool:
    if not schedule.weekdays & (1 << day.weekday()):
        return False
    if not schedule.months & (1 << (day.month - 1)):
        return False
    return not (schedule.first_week_only and day.day > 7)


def slot_on(day: date, local_time: time, zone: ZoneInfo) -> datetime:
    """The UTC instant of ``local_time`` on ``day`` in ``zone`` (DST rules in the module doc)."""
    wall = datetime.combine(day, local_time)
    for minutes in range(24 * 60):
        candidate = wall + timedelta(minutes=minutes)
        aware = candidate.replace(tzinfo=zone, fold=0)
        if aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == candidate:
            return aware.astimezone(UTC)
    raise ScheduleError("slot_unplaceable")  # pragma: no cover - no zone skips a whole day


def latest_slot(
    now: datetime, schedule: Schedule, zone: ZoneInfo, *, lookback_days: int = LOOKBACK_DAYS
) -> datetime | None:
    """The newest slot at or before ``now`` within ``lookback_days`` local days, else ``None``."""
    now = _aware_utc(now)
    today = now.astimezone(zone).date()
    for back in range(lookback_days + 1):
        day = today - timedelta(days=back)
        if day_matches(day, schedule):
            slot = slot_on(day, schedule.local_time, zone)
            if slot <= now:
                return slot
    return None


def next_slot(
    now: datetime, schedule: Schedule, zone: ZoneInfo, *, horizon_days: int = HORIZON_DAYS
) -> datetime | None:
    """The first slot strictly after ``now`` (for "next run" on the System page)."""
    now = _aware_utc(now)
    today = now.astimezone(zone).date()
    for ahead in range(horizon_days + 1):
        day = today + timedelta(days=ahead)
        if day_matches(day, schedule):
            slot = slot_on(day, schedule.local_time, zone)
            if slot > now:
                return slot
    return None


def decide(
    now: datetime,
    state: ScheduleState,
    zone: ZoneInfo,
    runs: Sequence[SlotRun],
    *,
    slot: datetime | None = None,
) -> Decision:
    """What the scheduler does for one kind now.

    ``runs`` are the kind's runs that started at or after ``slot`` or name it as
    ``scheduled_for`` (oldest first). ``slot`` defaults to :func:`latest_slot`; the worker passes
    the one it used for its query so both agree.
    """
    now = _aware_utc(now)
    schedule = state.schedule
    if not schedule.enabled:
        return Decision("none", reason="disabled")
    if state.paused:
        return Decision("none", reason="paused")
    if slot is None:
        slot = latest_slot(now, schedule, zone)
    if slot is None:
        return NOTHING
    slot = _aware_utc(slot)
    if slot < _aware_utc(state.updated_at):
        return Decision("none", slot=slot, reason="before_change")
    slot_runs = [run for run in runs if run.scheduled_for is not None
                 and _aware_utc(run.scheduled_for) == slot and run.trigger in SLOT_TRIGGERS]
    started_after = [run for run in runs if _aware_utc(run.started_at) >= slot]
    age = now - slot
    if not slot_runs and not started_after:
        if age <= ON_TIME:
            return Decision("run", slot=slot, trigger="schedule")
        if age <= timedelta(hours=schedule.catch_up_hours):
            return Decision("run", slot=slot, trigger="catch_up")
        return Decision("missed", slot=slot)
    if not slot_runs:
        return Decision("none", slot=slot, reason="ran_since_slot")
    if any(run.state in ACTIVE_STATES for run in runs):
        return Decision("none", slot=slot, reason="running")
    last = max(slot_runs, key=lambda run: _aware_utc(run.started_at))
    if last.state != "unavailable" or last.finished_at is None:
        return Decision("none", slot=slot, reason="slot_done")
    if any(_aware_utc(run.started_at) > _aware_utc(last.started_at) for run in started_after):
        return Decision("none", slot=slot, reason="ran_since_slot")
    retries = sum(1 for run in slot_runs if run.trigger == "retry")
    if retries >= MAX_RETRIES:
        return Decision("none", slot=slot, reason="retries_used")
    if age > RETRY_WINDOW:
        return Decision("none", slot=slot, reason="retry_window")
    if now - _aware_utc(last.finished_at) < RETRY_AFTER:
        return Decision("none", slot=slot, reason="retry_wait")
    return Decision("run", slot=slot, trigger="retry")
