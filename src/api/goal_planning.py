"""Weekly routine, training plan and per-day goals suggested from them.

Suggestions are arithmetic on the owner's own plan and Apple Health history. Nothing here
uses population norms, and nothing changes a goal until the owner accepts it.
"""

import json
import re
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .health_overview import (
    ASLEEP,
    KIND_FOR_NAME,
    HealthOverview,
    _sleep_sessions,
    instant,
    reporting_zone,
)
from .owner_request import (
    calendar_date,
    media_type,
    owner_only,
    parse_fields,
    read_body,
    read_fields,
)
from .personal_profile import GOAL_LIMITS, MAX_GOALS, ProfileStore, daily_goals

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_NAMES = dict(
    zip(WEEKDAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))
)
DAY_TYPES = ("work", "free")
SESSION_TYPES = (
    "rest", "run", "walk", "cycle", "swim", "strength", "hiit", "yoga", "sport", "other"
)
INTENSITIES = ("easy", "moderate", "hard")
# The keys of a training-plan day, in payload order. start_time is NUT-07's optional "HH:MM".
SESSION_KEYS = ("type", "minutes", "intensity", "start_time")
MAX_SESSION_MINUTES = 600
# Goals that follow the weekly plan, in the order the suggestions list them.
PLAN_METRICS = ("exercise_minutes", "active_energy_kcal", "sleep_hours", "steps")
SUGGESTION_DAYS = 7
STEPS_WINDOW_DAYS = 56  # 8 weeks
ENERGY_WINDOW_DAYS = 91  # 13 weeks
SLEEP_WINDOW_DAYS = 56
MIN_STEP_DAYS = 4
MIN_REST_DAYS = 3
MIN_WORKOUTS = 3
MIN_SLEEP_NIGHTS = 7
# A stored day goal of 0 means "no goal for this metric on this date".
NO_GOAL = 0.0
# Sleep segments this far outside a projection window cannot end a night inside it.
_SLEEP_MARGIN = timedelta(days=2)
_NO_HISTORY = "Activity history is not available on this server"
# Earliest suggestion start, so a week that began recently can still be shown.
DAY_GOAL_PAST_DAYS = 7
DAY_GOAL_FUTURE_DAYS = 60
DAY_GOAL_RETENTION_DAYS = 120
MAX_DAY_GOALS_BYTES = 16 * 1024
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_PLURAL = {
    "run": "runs",
    "walk": "walks",
    "cycle": "rides",
    "swim": "swims",
    "strength": "strength sessions",
    "hiit": "HIIT sessions",
    "yoga": "yoga sessions",
    "sport": "sport sessions",
    "other": "other workouts",
}
_SINGULAR = {
    "run": "run",
    "walk": "walk",
    "cycle": "ride",
    "swim": "swim",
    "strength": "strength session",
    "hiit": "HIIT session",
    "yoga": "yoga session",
    "sport": "sport session",
    "other": "workout",
}
# Apple Health workout names, matched by fragment in this order. Anything else is "other".
_WORKOUT_FRAGMENTS = (
    ("hiit", ("hiit", "high intensity")),
    ("run", ("run",)),
    ("walk", ("walk", "hik")),
    ("cycle", ("cycl", "bik", "ride", "spin")),
    ("swim", ("swim",)),
    ("strength", ("strength", "weight", "core training")),
    ("yoga", ("yoga",)),
    (
        "sport",
        (
            "soccer", "football", "tennis", "basketball", "volleyball", "badminton", "squash",
            "rugby", "hockey", "golf", "padel", "cricket", "baseball", "handball", "pickleball",
        ),
    ),
)
# Daily totals the suggestions read from the Apple Health store.
_HISTORY_METRICS = frozenset({"steps", "active_energy_kcal", "sleep_hours"})


def _invalid(message: str):
    raise HTTPException(422, message)


def _choice(value: object, options: tuple[str, ...]) -> bool:
    return isinstance(value, str) and value in options


def _week(value: object, what: str) -> dict:
    if not isinstance(value, dict) or set(value) != set(WEEKDAYS):
        _invalid(f"Enter all seven days of your {what}")
    return value


def _clock(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _CLOCK.fullmatch(value) is None:
        _invalid(f"Enter the {what} as HH:MM")
    return value


def validate_routine(value: object) -> dict | None:
    """Validate a weekly routine. None clears it."""
    if value is None:
        return None
    routine = {}
    for key, day in _week(value, "weekly routine").items():
        name = _WEEKDAY_NAMES[key]
        if not isinstance(day, dict) or day.keys() - {"day_type", "wake", "bed"}:
            _invalid(f"Invalid routine for {name}")
        if not _choice(day.get("day_type"), DAY_TYPES):
            _invalid(f"Choose a work or free day for {name}")
        wake = _clock(day.get("wake"), f"wake time for {name}")
        bed = _clock(day.get("bed"), f"bedtime before {name}")
        if wake is not None and wake == bed:
            _invalid(f"Choose a bedtime before {name} that differs from the wake time")
        routine[key] = {"day_type": day["day_type"], "wake": wake, "bed": bed}
    return {key: routine[key] for key in WEEKDAYS}


def validate_training_plan(value: object) -> dict | None:
    """Validate a weekly training plan. None clears it.

    Each day is {"type", "minutes", "intensity", "start_time"}. `start_time` (NUT-07) is an
    optional whole-minute "HH:MM" for a training day; it may be left out, reads None when there
    is none, and a rest day never has one.
    """
    if value is None:
        return None
    plan = {}
    for key, day in _week(value, "training plan").items():
        name = _WEEKDAY_NAMES[key]
        if not isinstance(day, dict) or day.keys() - set(SESSION_KEYS):
            _invalid(f"Invalid training plan for {name}")
        kind, minutes, intensity = day.get("type"), day.get("minutes"), day.get("intensity")
        if not _choice(kind, SESSION_TYPES):
            _invalid(f"Choose a session type for {name}")
        if kind == "rest":
            if minutes is not None or intensity is not None:
                _invalid(f"A rest day on {name} has no minutes or intensity")
            if day.get("start_time") is not None:
                _invalid(f"A rest day on {name} has no start time")
        else:
            if type(minutes) is not int or not 1 <= minutes <= MAX_SESSION_MINUTES:
                _invalid(f"Enter between 1 and {MAX_SESSION_MINUTES} planned minutes for {name}")
            if intensity is not None and not _choice(intensity, INTENSITIES):
                _invalid(f"Choose an easy, moderate or hard session for {name}")
        start_time = _clock(day.get("start_time"), f"session start time for {name}")
        plan[key] = {
            "type": kind, "minutes": minutes, "intensity": intensity, "start_time": start_time
        }
    return {key: plan[key] for key in WEEKDAYS}


def plan_session(day: dict) -> dict:
    """A stored plan day with every session key; a day saved before NUT-07 has no start time."""
    return {key: day.get(key) for key in SESSION_KEYS}


def with_plan_sessions(profile: dict | None) -> dict | None:
    """`profile` with each training-plan day read through :func:`plan_session`.

    The SQLite store keeps a plan as saved, so a plan saved before NUT-07 reads "start_time":
    None here, as the PostgreSQL store reads its NULL column.
    """
    plan = (profile or {}).get("training_plan")
    if not plan:
        return profile
    return {**profile, "training_plan": {key: plan_session(day) for key, day in plan.items()}}


def day_goal_window(today: date) -> tuple[date, date]:
    return today - timedelta(days=DAY_GOAL_PAST_DAYS), today + timedelta(days=DAY_GOAL_FUTURE_DAYS)


def validate_day_goal_changes(value: object, today: date) -> dict[str, dict]:
    """Validate {date: {metric: number | None}} for today up to DAY_GOAL_FUTURE_DAYS ahead.

    None removes that metric's day goal, so the everyday goal applies again. 0 stores
    "no goal for this metric on this date" (NO_GOAL), which hides the everyday goal.
    """
    if not isinstance(value, dict):
        _invalid("Send the day goals as {\"days\": {date: {goal: value}}}")
    last = today + timedelta(days=DAY_GOAL_FUTURE_DAYS)
    changes = {}
    for key, goals in value.items():
        day = calendar_date(key, allow_future=True)
        if date.fromisoformat(day) < today:
            _invalid("Day goals can only be set for today or later")
        if date.fromisoformat(day) > last:
            _invalid(f"Choose dates up to {DAY_GOAL_FUTURE_DAYS} days ahead")
        if not isinstance(goals, dict) or goals.keys() - GOAL_LIMITS.keys():
            _invalid(f"Invalid goals for {day}")
        checked = {}
        for metric, goal in goals.items():
            low, high, name = GOAL_LIMITS[metric]
            if goal is not None and (
                type(goal) not in {int, float} or not (goal == 0 or low <= goal <= high)
            ):
                _invalid(f"Enter a valid {name} for {day}")
            # -0.0 is stored as 0.0.
            checked[metric] = None if goal is None else float(goal) or NO_GOAL
        changes[day] = checked
    return changes


def merge_day_goals(current: dict, changes: dict, today: date) -> dict:
    """Apply changes, drop dates past retention and keep at most MAX_GOALS goals per date.

    A "no goal" entry (0) does not count towards MAX_GOALS: it shows no ring.
    """
    oldest = today - timedelta(days=DAY_GOAL_RETENTION_DAYS)
    merged = {
        day: dict(goals)
        for day, goals in (current or {}).items()
        if date.fromisoformat(day) >= oldest
    }
    for day, metrics in changes.items():
        goals = merged.get(day, {})
        for metric, goal in metrics.items():
            if goal is None:
                goals.pop(metric, None)
            else:
                goals[metric] = goal
        if sum(goal != NO_GOAL for goal in goals.values()) > MAX_GOALS:
            _invalid(f"Choose up to {MAX_GOALS} goals for {day}")
        if goals:
            merged[day] = goals
        else:
            merged.pop(day, None)
    return dict(sorted(merged.items()))


def day_goals_between(profile: dict | None, first: date, last: date) -> dict[str, dict]:
    """Return the accepted day goals for the dates from `first` to `last` inclusive.

    Values pass through unchanged, including 0 ("no goal for this metric on this date").
    """
    saved = (profile or {}).get("day_goals") or {}
    result = {}
    for offset in range((last - first).days + 1):
        key = (first + timedelta(days=offset)).isoformat()
        if saved.get(key):
            result[key] = dict(saved[key])
    return result


def workout_type(name: object) -> str:
    """Map an Apple Health workout name to a training-plan session type."""
    text = name.casefold() if isinstance(name, str) else ""
    for kind, fragments in _WORKOUT_FRAGMENTS:
        if any(fragment in text for fragment in fragments):
            return kind
    return "other"


@dataclass
class ActivityHistory:
    """The owner's daily totals and Apple workouts for complete past days."""

    through: date
    # Daily steps, active energy and recorded hours asleep (the Sleep ring's value).
    days: dict[date, dict] = field(default_factory=dict)
    # (local date, session type, minutes)
    workouts: list[tuple[date, str, float]] = field(default_factory=list)
    # Hours recorded as in bed, by the local date on which that time in bed ended.
    time_in_bed: dict[date, float] = field(default_factory=dict)


def _history_chunks(zone: ZoneInfo, through: date, days: int) -> tuple[date, list]:
    """The first day and the weekly projections that cover `days` days ending `through`."""
    first = through - timedelta(days=days - 1)
    # Weekly projections keep each reading's work proportional to seven days, not ninety.
    chunks = []
    for offset in range(0, days, 7):
        chunk_first = first + timedelta(days=offset)
        chunk_last = min(chunk_first + timedelta(days=6), through)
        overview = HealthOverview(
            chunk_last,
            zone,
            days=(chunk_last - chunk_first).days + 1,
            require_interval_consistency=True,
        )
        chunks.append(
            (chunk_first, chunk_last, overview.days[0].start, overview.days[-1].end, overview)
        )
    return first, chunks


@dataclass(frozen=True)
class HistoryWindow:
    """What a history source must return rows for (STORAGE-10b).

    Every Apple row whose instants fall in this window, widened by `sleep_margin` for sleep
    segments, and every sleep summary whose own date is between `first` and `through`. More
    rows are harmless: :func:`build_history` applies the exact rules.
    """

    first: date
    through: date
    start: datetime
    end: datetime
    sleep_margin: timedelta = _SLEEP_MARGIN


def history_window(
    zone: ZoneInfo, through: date, *, days: int = ENERGY_WINDOW_DAYS
) -> HistoryWindow:
    first, chunks = _history_chunks(zone, through, days)
    margin = timedelta(days=1)
    return HistoryWindow(first, through, chunks[0][2] - margin, chunks[-1][3] + margin)


def build_history(
    rows: Iterable[tuple[int, dict, int | None]],
    zone: ZoneInfo,
    through: date,
    *,
    days: int = ENERGY_WINDOW_DAYS,
) -> ActivityHistory:
    """Daily totals, Apple workouts and time in bed from stored rows, in arrival order.

    Each row is (arrival order, the stored record, its daily-total rank or None). Both stores
    feed this one function, so SQLite and PostgreSQL apply the same rules.
    """
    first, chunks = _history_chunks(zone, through, days)
    margin = timedelta(days=1)
    window_start, window_end = chunks[0][2] - margin, chunks[-1][3] + margin
    in_bed: list[tuple[datetime, datetime]] = []
    history = ActivityHistory(through=through)
    for order, row, daily_order in rows:
        if row.get("provider") != "apple":
            continue
        start = instant(row["start"])
        if row["kind"] == "workout":
            day = start.astimezone(zone).date()
            seconds = row.get("duration_seconds")
            if first <= day <= through and type(seconds) in {int, float} and seconds > 0:
                history.workouts.append((day, workout_type(row.get("name")), seconds / 60))
            continue
        if row["kind"] == "sleep":
            stage = row.get("stage")
            if (stage not in ASLEEP and stage != "in_bed") or "end" not in row:
                continue
            end = instant(row["end"])
            if not start < end or end < window_start - _SLEEP_MARGIN:
                continue
            if start > window_end + _SLEEP_MARGIN:
                continue
            if stage == "in_bed":
                in_bed.append((start, end))
                continue
            for _, _, chunk_start, chunk_end, overview in chunks:
                if start < chunk_end + _SLEEP_MARGIN and end > chunk_start - _SLEEP_MARGIN:
                    overview.add(row, order=order)
            continue
        if row["kind"] != "metric":
            continue
        if row.get("name") == "sleep_total":
            # A sleep summary names its own day.
            day = datetime.fromisoformat(row["start"]).date()
            for chunk_first, chunk_last, _, _, overview in chunks:
                if chunk_first <= day <= chunk_last:
                    overview.add(row, daily_snapshot_order=daily_order, order=order)
            continue
        if KIND_FOR_NAME.get(row.get("name")) not in _HISTORY_METRICS:
            continue
        end = instant(row["end"]) if "end" in row else start
        if end < window_start or start > window_end:
            continue
        for _, _, chunk_start, chunk_end, overview in chunks:
            # A margin keeps daily snapshots dated in another offset and readings that
            # straddle a chunk edge.
            if start < chunk_end + margin and end >= chunk_start - margin:
                overview.add(row, daily_snapshot_order=daily_order, order=order)
    for *_, overview in chunks:
        for values in overview.daily_values():
            history.days[date.fromisoformat(values["day"])] = {
                metric: values[metric] for metric in _HISTORY_METRICS
            }
    # Time in bed from every source counts once; a night ends on its local wake day.
    for wake, seconds in _sleep_sessions(in_bed):
        day = wake.astimezone(zone).date()
        if first <= day <= through and seconds > 0:
            history.time_in_bed[day] = round(history.time_in_bed.get(day, 0.0) + seconds / 3600, 3)
    return history


def load_history(
    store, zone: ZoneInfo, through: date, *, days: int = ENERGY_WINDOW_DAYS
) -> ActivityHistory:
    """Read daily totals, Apple workouts and time in bed for `days` days ending `through`.

    Uses the same daily-total rules as the dashboard projection: labelled daily snapshots
    win, interval readings must be consistent, and asleep time belongs to the wake day.
    A store with its own `activity_history` (PostgreSQL) answers itself; the SQLite store
    is read here by decrypting its records.
    """
    if hasattr(store, "activity_history"):
        return store.activity_history(zone, through, days=days)
    with closing(store.connect()) as connection:
        connection.execute("BEGIN")
        rows = connection.execute(
            "SELECT records.rowid, records.id, records.data, apple_daily_totals.sequence "
            "FROM records "
            "LEFT JOIN apple_daily_totals ON apple_daily_totals.record_id = records.id"
        )
        return build_history(
            (
                (order, json.loads(store.decrypt(data, key)), daily_order)
                for order, key, data, daily_order in rows
            ),
            zone,
            through,
            days=days,
        )


def _clamp(metric: str, value: float) -> tuple[float, bool]:
    low, high, _ = GOAL_LIMITS[metric]
    clamped = min(max(value, low), high)
    return clamped, clamped != value


def _goal(metric: str, value: float | None, why: str, *, estimate: bool = False) -> dict:
    if value is not None:
        value, clamped = _clamp(metric, value)
        if clamped:
            why += " (limited to the allowed goal range)"
    return {"value": value, "why": why, "estimate": estimate}


def _days_label(day_type: str, count: int) -> str:
    return f"{count} {day_type} day" + ("" if count == 1 else "s")


def _duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h" + (f" {rest} min" if rest else "")


class _Basis:
    """Summaries of the owner's own history that the suggestion rules use."""

    def __init__(self, history: ActivityHistory | None, routine: dict | None):
        self.available = history is not None
        self.routine = routine
        self.steps: dict[str, list[float]] = {kind: [] for kind in DAY_TYPES}
        self.rest_energy: dict[str, list[float]] = {kind: [] for kind in DAY_TYPES}
        # session type -> list of (kcal per minute, workouts that day) for single-type days
        self.rates: dict[str, list[tuple[float, int]]] = {}
        self.all_rates: list[tuple[float, int]] = []
        # Share of each recent night's time in bed that was recorded as asleep.
        self.sleep_shares: list[float] = []
        if history is None:
            return
        sleep_from = history.through - timedelta(days=SLEEP_WINDOW_DAYS - 1)
        for day, hours_in_bed in history.time_in_bed.items():
            asleep = history.days.get(day, {}).get("sleep_hours")
            if sleep_from <= day <= history.through and hours_in_bed > 0 and asleep is not None:
                # Asleep time beyond the recorded time in bed means the bed record is partial.
                self.sleep_shares.append(min(asleep / hours_in_bed, 1.0))
        if routine is None:
            return
        steps_from = history.through - timedelta(days=STEPS_WINDOW_DAYS - 1)
        energy_from = history.through - timedelta(days=ENERGY_WINDOW_DAYS - 1)
        workouts_by_day: dict[date, list[tuple[str, float]]] = {}
        for day, kind, minutes in history.workouts:
            workouts_by_day.setdefault(day, []).append((kind, minutes))
        for day, values in history.days.items():
            if day > history.through:
                continue
            day_type = self.day_type(day)
            if values["steps"] is not None and day >= steps_from:
                self.steps[day_type].append(values["steps"])
            energy = values["active_energy_kcal"]
            if energy is not None and day >= energy_from and day not in workouts_by_day:
                self.rest_energy[day_type].append(energy)
        for day, sessions in workouts_by_day.items():
            energy = history.days.get(day, {}).get("active_energy_kcal")
            baseline = self.baseline(self.day_type(day))
            if energy is None or baseline is None or not energy_from <= day <= history.through:
                continue
            minutes = sum(minutes for _, minutes in sessions)
            # Energy above this day type's usual workout-free total, per workout minute.
            rate = (max(0.0, energy - baseline) / minutes, len(sessions))
            self.all_rates.append(rate)
            kinds = {kind for kind, _ in sessions}
            if len(kinds) == 1:
                self.rates.setdefault(kinds.pop(), []).append(rate)

    def day_type(self, day: date) -> str | None:
        if self.routine is None:
            return None
        return self.routine[WEEKDAYS[day.weekday()]]["day_type"]

    def baseline(self, day_type: str | None) -> float | None:
        values = self.rest_energy.get(day_type, [])
        return median(values) if len(values) >= MIN_REST_DAYS else None


def _steps(basis: _Basis, day_type: str | None) -> dict:
    if day_type is None:
        return _goal("steps", None, "Set your weekly routine to get a step suggestion")
    if not basis.available:
        return _goal("steps", None, _NO_HISTORY)
    values = basis.steps[day_type]
    if len(values) < MIN_STEP_DAYS:
        return _goal(
            "steps",
            None,
            f"Too few recent {day_type} days with step data "
            f"({len(values)} of {MIN_STEP_DAYS} needed)",
        )
    value = max(500, round(median(values) / 500) * 500)
    return _goal(
        "steps",
        value,
        f"Median of your recorded steps on {len(values)} days in the last 8 weeks that fall "
        f"on your current {day_type} days, rounded to the nearest 500",
    )


def _time_in_bed(routine_day: dict | None) -> int | None:
    """Planned minutes from the previous evening's bedtime to this day's wake time."""
    wake = (routine_day or {}).get("wake")
    bed = (routine_day or {}).get("bed")
    if wake is None or bed is None:
        return None
    return (_minutes(wake) - _minutes(bed)) % (24 * 60)


def _sleep(basis: _Basis, routine_day: dict | None, name: str) -> dict:
    minutes = _time_in_bed(routine_day)
    if minutes is None:
        return _goal(
            "sleep_hours",
            None,
            f"Add a bedtime and wake time for {name} to get a sleep suggestion",
        )
    if not basis.available:
        return _goal("sleep_hours", None, _NO_HISTORY)
    planned = f"{_duration(minutes)} ({routine_day['bed']} to {routine_day['wake']})"
    nights = len(basis.sleep_shares)
    if nights < MIN_SLEEP_NIGHTS:
        # Time in bed is not offered as a goal: the Sleep ring counts only time asleep.
        return _goal(
            "sleep_hours",
            None,
            f"Planned time in bed is {planned}. Not suggested as a sleep goal: the Sleep ring "
            "counts only recorded time asleep, and there are too few nights with time-in-bed "
            f"data to estimate it ({nights} of {MIN_SLEEP_NIGHTS} needed)",
        )
    percent = round(median(basis.sleep_shares) * 100)
    value = round(minutes / 60 * percent / 100 * 4) / 4
    return _goal(
        "sleep_hours",
        value,
        f"Estimate: planned time in bed {planned} × {percent}%, the share of time in bed "
        f"recorded as asleep on {nights} of your recent nights",
        estimate=True,
    )


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def _exercise(session: dict | None) -> dict:
    if session is None:
        return _goal(
            "exercise_minutes", None, "Set your weekly training plan to get an exercise suggestion"
        )
    if session["type"] == "rest":
        # NO_GOAL is below the goal range on purpose, so it bypasses the clamp.
        return {
            "value": NO_GOAL,
            "why": (
                "Rest day in your plan, so no exercise goal for this day. "
                "Enter minutes to set one"
            ),
            "estimate": False,
            "rest_day": True,
        }
    noun = _SINGULAR[session["type"]]
    return _goal(
        "exercise_minutes",
        session["minutes"],
        f"Planned {noun} of {session['minutes']} min. The ring counts Apple exercise minutes, "
        "which can differ from session length",
    )


def _active_energy(basis: _Basis, day_type: str | None, session: dict | None) -> dict:
    metric = "active_energy_kcal"
    if day_type is None:
        return _goal(metric, None, "Set your weekly routine to get an active energy estimate")
    if session is None:
        return _goal(metric, None, "Set your weekly training plan to get an active energy estimate")
    if not basis.available:
        return _goal(metric, None, _NO_HISTORY)
    rest_days = len(basis.rest_energy[day_type])
    baseline = basis.baseline(day_type)
    if baseline is None:
        return _goal(
            metric,
            None,
            f"Too few recent {day_type} days without a workout have active energy data "
            f"({rest_days} of {MIN_REST_DAYS} needed)",
        )
    rest_label = f"{_days_label(day_type, rest_days)} without a workout in the last 13 weeks"
    if session["type"] == "rest":
        return _goal(
            metric, round(baseline / 10) * 10, f"Estimate from {rest_label}", estimate=True
        )
    rates = basis.rates.get(session["type"], [])
    described = _PLURAL[session["type"]]
    if sum(count for _, count in rates) < MIN_WORKOUTS:
        rates = basis.all_rates
        described = "workouts of any type"
    workouts = sum(count for _, count in rates)
    if workouts < MIN_WORKOUTS:
        return _goal(
            metric,
            None,
            f"Too few recent workouts on days with active energy data "
            f"({workouts} of {MIN_WORKOUTS} needed)",
        )
    rate = median(value for value, _ in rates)
    value = round((baseline + session["minutes"] * rate) / 10) * 10
    return _goal(
        metric,
        value,
        f"Estimate from {workouts} of your {described} and {rest_label}. "
        "Intensity is not taken into account",
        estimate=True,
    )


def next_monday(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def suggest_goals(
    start: date, profile: dict | None, history: ActivityHistory | None, *, timezone: str = "UTC"
) -> dict:
    """Suggest goals for seven days from `start` for each plan metric with a default goal."""
    profile = profile or {}
    defaults = daily_goals(profile)
    metrics = [metric for metric in PLAN_METRICS if metric in defaults]
    routine = profile.get("routine")
    plan = profile.get("training_plan")
    accepted = profile.get("day_goals") or {}
    basis = _Basis(history, routine)
    days = []
    for offset in range(SUGGESTION_DAYS):
        day = start + timedelta(days=offset)
        key = WEEKDAYS[day.weekday()]
        routine_day = routine[key] if routine else None
        session = plan_session(plan[key]) if plan else None
        day_type = routine_day["day_type"] if routine_day else None
        goals = {}
        for metric in metrics:
            if metric == "exercise_minutes":
                goals[metric] = _exercise(session)
            elif metric == "active_energy_kcal":
                goals[metric] = _active_energy(basis, day_type, session)
            elif metric == "sleep_hours":
                goals[metric] = _sleep(basis, routine_day, _WEEKDAY_NAMES[key])
            else:
                goals[metric] = _steps(basis, day_type)
        in_bed = _time_in_bed(routine_day)
        days.append(
            {
                "date": day.isoformat(),
                "weekday": key,
                "day_type": day_type,
                # Planned hours from the previous evening's bedtime to this day's wake time.
                "time_in_bed_hours": None if in_bed is None else round(in_bed / 60, 2),
                "session": session,
                "goals": goals,
                "accepted": dict(accepted.get(day.isoformat(), {})),
            }
        )
    return {
        "start": start.isoformat(),
        "days": days,
        "basis": {
            "timezone": timezone,
            "history_through": history.through.isoformat() if history else None,
            "steps_window_days": STEPS_WINDOW_DAYS,
            "energy_window_days": ENERGY_WINDOW_DAYS,
            "default_goals": {metric: defaults[metric] for metric in metrics},
            "has_routine": routine is not None,
            "has_training_plan": plan is not None,
        },
    }


HistoryReader = Callable[[ZoneInfo, date], ActivityHistory]


def create_goal_planning_router(
    home: Path, history: HistoryReader | None = None, *, store=None
) -> APIRouter:
    """Routes for the routine, the training plan, day goals and goal suggestions.

    `history` reads the owner's activity history. Without it, suggestions that need
    history say that activity history is not available. `store` is the profile store
    (`get` and `update`); by default the SQLite store in `home`.
    """
    if store is None:
        store = ProfileStore(home)
    router = APIRouter(prefix="/v1/profile", dependencies=[Depends(owner_only)])

    async def replace(request: Request, name: str, validate) -> dict:
        fields = await read_fields(request, {name})
        if name not in fields:
            _invalid(f"Send the {name.replace('_', ' ')} or null to clear it")
        value = validate(fields[name])
        profile = await run_in_threadpool(store.update, lambda _: {name: value})
        return {"profile": with_plan_sessions(profile)}

    @router.get("/routine")
    async def read_routine():
        # Also lets the Profile page see that this server has the plan routes, with a 200
        # rather than a 405 the browser would log as an error.
        profile = await run_in_threadpool(store.get)
        return {"routine": (profile or {}).get("routine")}

    @router.put("/routine")
    async def save_routine(request: Request):
        return await replace(request, "routine", validate_routine)

    @router.put("/training-plan")
    async def save_training_plan(request: Request):
        return await replace(request, "training_plan", validate_training_plan)

    @router.put("/day-goals")
    async def save_day_goals(request: Request):
        if media_type(request) != "application/json":
            raise HTTPException(415, "Use an application/json request")
        fields = parse_fields(await read_body(request, MAX_DAY_GOALS_BYTES), {"days"})
        today = date.today()
        changes = validate_day_goal_changes(fields.get("days"), today)

        def change(profile: dict) -> dict:
            return {"day_goals": merge_day_goals(profile["day_goals"], changes, today)}

        profile = await run_in_threadpool(store.update, change)
        return {"profile": with_plan_sessions(profile)}

    @router.get("/goal-suggestions")
    async def goal_suggestions(start: str | None = None, timezone: str = "UTC"):
        try:
            zone = reporting_zone(timezone)
        except ValueError:
            raise HTTPException(422, "Unknown reporting timezone") from None
        today = date.today()
        first = (
            date.fromisoformat(calendar_date(start, allow_future=True))
            if start is not None
            else next_monday(today)
        )
        earliest, latest = day_goal_window(today)
        if not earliest <= first <= latest - timedelta(days=SUGGESTION_DAYS - 1):
            _invalid("Choose a start date whose week can still be accepted")
        profile = await run_in_threadpool(store.get)
        activity = None
        if history is not None:
            through = datetime.now(UTC).astimezone(zone).date() - timedelta(days=1)
            activity = await run_in_threadpool(history, zone, through)
        return suggest_goals(first, profile, activity, timezone=str(zone))

    return router
