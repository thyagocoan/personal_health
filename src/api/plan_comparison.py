"""Planned and recorded training, by week (HEALTH_RECORD_EXTENSIONS.md 7.2, EXT-14).

Pure: the route in `training_routes.py` reads the stores and passes their payloads here.

- Weeks run Monday to Sunday in the reporting zone, newest first. The current week is marked
  `"complete": false` ("so far").
- Planned: the plan revision in force at the week's Monday 00:00 local time (`in_force`). A week
  that starts before the first revision uses the earliest revision (`earliest_saved`). Without
  any revision, or when the revision in force cleared the plan, `plan` is null.
- Recorded: Apple workouts by local start date, typed by `goal_planning.workout_type`. Minutes
  are `duration_seconds / 60`, not rounded here; the page rounds them for display. Strava is
  not counted (the workout list holds Apple workouts only).
- `no_data` versus `none_recorded`: the Health page Activity rule (`health_stats.activity`). A
  week with no workout and no daily step or sleep total on any day is `no_data`.

There is no matching, score, percentage, ratio, streak or difference figure (P-1). Planned and
recorded are listed side by side; the payload carries no text but closed-set type names.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .goal_planning import SESSION_TYPES, WEEKDAYS, workout_type

SCHEMA_VERSION = 1
DEFAULT_WEEKS = 8
MAX_WEEKS = 26
REST = "rest"
_ORDER = {kind: index for index, kind in enumerate(SESSION_TYPES)}


def week_start(day: date) -> date:
    """The Monday of `day`'s week."""
    return day - timedelta(days=day.weekday())


def window(today: date, weeks: int) -> tuple[date, date]:
    """(first Monday, last Sunday) of the `weeks` newest weeks, the current one included."""
    if type(weeks) is not int or not 1 <= weeks <= MAX_WEEKS:
        raise ValueError("weeks out of range")
    current = week_start(today)
    return current - timedelta(weeks=weeks - 1), current + timedelta(days=6)


def _saved_at(revision: Mapping) -> datetime:
    value = datetime.fromisoformat(revision["saved_at"])
    if value.tzinfo is None:
        raise ValueError("revision time without an offset")
    return value


def plan_in_force(revisions: Sequence[Mapping], start: datetime) -> tuple[str, Mapping] | None:
    """(basis, revision) for a week starting at the aware instant `start`, or None.

    `revisions` are oldest first, as `plan_revisions()` returns them.
    """
    if not revisions:
        return None
    chosen = None
    for revision in revisions:
        if _saved_at(revision) <= start:
            chosen = revision
    if chosen is not None:
        return "in_force", chosen
    return "earliest_saved", revisions[0]


def _sums(items: Iterable[tuple[str, float | None]]) -> dict[str, dict]:
    """{type: {"count", "minutes"}} in SESSION_TYPES order. Unknown minutes are not added;
    a type whose minutes are all unknown has minutes None, never 0 (CR-FIX-1, L1)."""
    totals: dict[str, dict] = {}
    for kind, minutes in items:
        entry = totals.setdefault(kind, {"count": 0, "minutes": None})
        entry["count"] += 1
        if minutes is not None:
            entry["minutes"] = (entry["minutes"] or 0) + minutes
    return {
        kind: {"count": entry["count"], "minutes": _minutes(entry["minutes"])}
        for kind, entry in sorted(totals.items(), key=lambda item: _ORDER.get(item[0], len(_ORDER)))
    }


def _known_total(exact: Sequence[float | None]) -> int | float | None:
    """The week's recorded minutes: 0 with no workouts, None when every workout lacks a
    duration, otherwise the sum of the known ones (CR-FIX-1, L1)."""
    known = [value for value in exact if value is not None]
    if exact and not known:
        return None
    return _minutes(sum(known))


def _minutes(value: float | None) -> int | float | None:
    if value is None:
        return None
    rounded = round(value, 2)
    return int(rounded) if rounded == int(rounded) else rounded


def _plan_block(basis: str, revision: Mapping) -> dict | None:
    plan = revision.get("plan")
    if not plan:
        return None  # cleared: "No weekly training plan saved"
    sessions = []
    rest_days = 0
    for weekday in WEEKDAYS:
        day = plan.get(weekday) or {}
        if day.get("type") == REST:
            rest_days += 1
        elif day.get("type"):
            sessions.append((day["type"], day.get("minutes")))
    return {
        "basis": basis,
        "saved_at": revision["saved_at"],
        "sessions": _sums(sessions),
        "rest_days": rest_days,
    }


def _planned_day(revision: Mapping | None, weekday: str) -> dict | None:
    plan = revision.get("plan") if revision is not None else None
    day = (plan or {}).get(weekday)
    if not day or not day.get("type"):
        return None
    if day["type"] == REST:
        return {"type": REST, "minutes": None}
    return {"type": day["type"], "minutes": day.get("minutes")}


def _workout_minutes(workout: Mapping) -> float | None:
    seconds = workout.get("duration_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds < 0:
        return None
    return seconds / 60


def compare(
    revisions: Sequence[Mapping],
    workouts: Iterable[Mapping],
    daily: Iterable[Mapping],
    *,
    zone: ZoneInfo,
    today: date,
    weeks: int = DEFAULT_WEEKS,
) -> dict:
    """The 7.2 payload.

    `revisions` from `ProfileStoreContract.plan_revisions()`; `workouts` are `list_workouts`
    items listed in `zone` (their `local_date`, `name`, `duration_seconds` and `ref` are read);
    `daily` are `SyncStore.daily_history` rows (`day`, `steps`, `sleep_hours`) for the window.
    """
    first, last = window(today, weeks)
    by_day: dict[str, list[dict]] = {}
    for workout in workouts:
        local = workout.get("local_date")
        if isinstance(local, str) and first.isoformat() <= local <= last.isoformat():
            by_day.setdefault(local, []).append(
                {
                    "type": workout_type(workout.get("name")),
                    "minutes": _minutes(_workout_minutes(workout)),
                    "ref": workout.get("ref"),
                    "_exact": _workout_minutes(workout),
                }
            )
    with_data = {
        row["day"]
        for row in daily
        if row.get("steps") is not None or row.get("sleep_hours") is not None
    }
    listed = []
    for back in range(weeks):
        start = week_start(today) - timedelta(weeks=back)
        end = start + timedelta(days=6)
        found = plan_in_force(revisions, datetime.combine(start, time(0), tzinfo=zone))
        basis, revision = found if found is not None else (None, None)
        days = []
        recorded = []
        has_data = False
        for offset, weekday in enumerate(WEEKDAYS):
            key = (start + timedelta(days=offset)).isoformat()
            entries = by_day.get(key, [])
            recorded.extend(entries)
            has_data = has_data or key in with_data
            days.append(
                {
                    "date": key,
                    "planned": _planned_day(revision, weekday),
                    "recorded": [
                        {"type": item["type"], "minutes": item["minutes"], "ref": item["ref"]}
                        for item in entries
                    ],
                }
            )
        if recorded:
            state = "recorded"
        elif has_data:
            state = "none_recorded"
        else:
            state = "no_data"
        exact = [item["_exact"] for item in recorded]
        # A week without data has no total: missing is not shown as zero.
        total = (
            None
            if state == "no_data"
            else {
                "count": len(recorded),
                "minutes": _known_total(exact),
            }
        )
        listed.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "complete": end < today,
                "plan": _plan_block(basis, revision) if revision is not None else None,
                "recorded": {
                    "state": state,
                    "by_type": _sums((item["type"], item["_exact"]) for item in recorded),
                    "total": total,
                },
                "days": days,
            }
        )
    return {"schema_version": SCHEMA_VERSION, "zone": str(zone), "weeks": listed}
