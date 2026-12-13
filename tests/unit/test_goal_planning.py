"""Weekly routine, training plan, day goals and goal suggestions, with synthetic data only."""

import asyncio
import json
import secrets
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from test_personal_clinical import call, request

from api.goal_planning import (
    DAY_GOAL_RETENTION_DAYS,
    ActivityHistory,
    create_goal_planning_router,
    day_goals_between,
    load_history,
    next_monday,
    suggest_goals,
    workout_type,
)
from api.local_sync import create_app, create_profile
from api.personal_profile import ProfileStore, create_profile_router
from api.sync_store import SyncStore

WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
THROUGH = date(2026, 3, 1)  # a Sunday
START = date(2026, 3, 2)  # the Monday after
ROUTINE = {
    **{day: {"day_type": "work", "wake": "07:00", "bed": "23:00"} for day in WEEK[:5]},
    "sat": {"day_type": "free", "wake": "08:30", "bed": "00:30"},
    "sun": {"day_type": "free", "wake": None, "bed": "23:30"},
}
# As the training-plan route returns it: every day carries start_time (NUT-07), None when unset.
PLAN = {
    "mon": {"type": "run", "minutes": 45, "intensity": "moderate", "start_time": "07:30"},
    "tue": {"type": "cycle", "minutes": 60, "intensity": None, "start_time": None},
    "wed": {"type": "rest", "minutes": None, "intensity": None, "start_time": None},
    "thu": {"type": "strength", "minutes": 30, "intensity": "hard", "start_time": "18:05"},
    "fri": {"type": "rest", "minutes": None, "intensity": None, "start_time": None},
    "sat": {"type": "walk", "minutes": 90, "intensity": "easy", "start_time": None},
    "sun": {"type": "rest", "minutes": None, "intensity": None, "start_time": None},
}
# A plan saved before NUT-07: its days have no start_time key.
PLAN_BEFORE_START_TIMES = {
    day: {key: value for key, value in session.items() if key != "start_time"}
    for day, session in PLAN.items()
}
ALL_GOALS = {
    "goal_steps": 9000.0,
    "goal_active_energy_kcal": 600.0,
    "goal_exercise_minutes": 30.0,
    "goal_sleep_hours": 7.5,
}


def app_for(home, history=None):
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    app = FastAPI()
    app.include_router(create_profile_router(home))
    app.include_router(create_goal_planning_router(home, history))
    return app


def body(response):
    return json.loads(response[2])


def recent(day_type, count, *, through=THROUGH):
    """The most recent `count` dates of a day type, newest first."""
    days = []
    day = through
    while len(days) < count:
        if (day.weekday() < 5) == (day_type == "work"):
            days.append(day)
        day -= timedelta(days=1)
    return days


EMPTY_DAY = {"steps": None, "active_energy_kcal": None, "sleep_hours": None}


def history_with(steps=(), energy=(), workouts=(), nights=(), through=THROUGH):
    """Synthetic history. `nights` holds (wake day, hours asleep, hours in bed)."""
    history = ActivityHistory(through=through)
    for offset in range(91):
        history.days[through - timedelta(days=offset)] = dict(EMPTY_DAY)
    for day, value in steps:
        history.days.setdefault(day, dict(EMPTY_DAY))["steps"] = value
    for day, value in energy:
        history.days[day]["active_energy_kcal"] = value
    for day, asleep, in_bed in nights:
        history.days.setdefault(day, dict(EMPTY_DAY))["sleep_hours"] = asleep
        if in_bed is not None:
            history.time_in_bed[day] = in_bed
    history.workouts.extend(workouts)
    return history


def suggestions(profile, history=None):
    return {day["weekday"]: day for day in suggest_goals(START, profile, history)["days"]}


# Validation and storage


def test_routine_and_training_plan_round_trip_and_reject_invalid_weeks(tmp_path):
    app = app_for(tmp_path)
    saved = body(request(app, "PUT", "/v1/profile/routine", data={"routine": ROUTINE}))
    assert saved["profile"]["routine"] == ROUTINE
    saved = body(request(app, "PUT", "/v1/profile/training-plan", data={"training_plan": PLAN}))
    assert saved["profile"]["training_plan"] == PLAN
    assert saved["profile"]["routine"] == ROUTINE
    assert b"07:00" not in (tmp_path / "profile.sqlite3").read_bytes()
    profile = body(request(app, "GET", "/v1/profile"))["profile"]
    assert profile["routine"] == ROUTINE and profile["training_plan"] == PLAN
    assert profile["day_goals"] == {} and profile["name"] is None

    def routine_with(**day):
        return {"routine": {**ROUTINE, "mon": {**ROUTINE["mon"], **day}}}

    without_sunday = {day: value for day, value in ROUTINE.items() if day != "sun"}
    for fields in (
        {},
        {"routine": []},
        {"routine": without_sunday},
        {"routine": {**ROUTINE, "someday": ROUTINE["mon"]}},
        {"routine": ROUTINE, "training_plan": PLAN},
        {"routine": {**ROUTINE, "mon": "work"}},
        routine_with(day_type="holiday"),
        routine_with(day_type=["work"]),
        routine_with(wake="24:00"),
        routine_with(wake="7:00"),
        routine_with(bed="23:00:00"),
        routine_with(bed=2300),
        routine_with(bed="07:00"),
        routine_with(nap="13:00"),
    ):
        assert request(app, "PUT", "/v1/profile/routine", data=fields)[0] == 422, fields

    def plan_with(**day):
        return {"training_plan": {**PLAN, "mon": {**PLAN["mon"], **day}}}

    for fields in (
        {"training_plan": {**PLAN, "mon": None}},
        plan_with(type="dance"),
        plan_with(type={"run": 1}),
        plan_with(minutes=None),
        plan_with(minutes=0),
        plan_with(minutes=601),
        plan_with(minutes=45.0),
        plan_with(minutes=True),
        plan_with(minutes="45"),
        plan_with(intensity="maximal"),
        plan_with(type="rest"),
        plan_with(type="rest", minutes=None),
        plan_with(distance_km=5),
    ):
        assert request(app, "PUT", "/v1/profile/training-plan", data=fields)[0] == 422, fields
    assert body(request(app, "GET", "/v1/profile"))["profile"] == profile

    edge = plan_with(minutes=600, intensity=None)
    assert request(app, "PUT", "/v1/profile/training-plan", data=edge)[0] == 200
    cleared = body(request(app, "PUT", "/v1/profile/routine", data={"routine": None}))
    assert cleared["profile"]["routine"] is None
    assert cleared["profile"]["training_plan"] == edge["training_plan"]
    nothing = {"training_plan": None}
    assert body(request(app, "PUT", "/v1/profile/training-plan", data=nothing)) == {
        "profile": None
    }


def test_training_plan_start_time_is_optional_whole_minute_and_never_on_a_rest_day(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/profile/training-plan"
    # Left out, it reads None.
    saved = body(request(app, "PUT", path, data={"training_plan": PLAN_BEFORE_START_TIMES}))
    assert all(day["start_time"] is None for day in saved["profile"]["training_plan"].values())
    assert list(saved["profile"]["training_plan"]["mon"]) == [
        "type", "minutes", "intensity", "start_time"
    ]
    for clock in ("00:00", "23:59", "07:30"):
        plan = {**PLAN, "mon": {**PLAN["mon"], "start_time": clock}}
        saved = body(request(app, "PUT", path, data={"training_plan": plan}))
        assert saved["profile"]["training_plan"]["mon"]["start_time"] == clock
    saved = body(request(app, "PUT", path, data={"training_plan": PLAN}))
    assert saved["profile"]["training_plan"] == PLAN
    assert body(request(app, "GET", "/v1/profile"))["profile"]["training_plan"] == PLAN
    assert b"18:05" not in (tmp_path / "profile.sqlite3").read_bytes()

    before = ProfileStore(tmp_path).get()
    for clock in ("24:00", "7:30", "07:30:00", "07:60", "07:30 ", "", "0730", 730, True, ["07:30"]):
        plan = {**PLAN, "mon": {**PLAN["mon"], "start_time": clock}}
        status, _, raw = request(app, "PUT", path, data={"training_plan": plan})
        assert status == 422, clock
        assert json.loads(raw)["detail"] == "Enter the session start time for Monday as HH:MM"
    for clock in ("07:00", "bad"):
        plan = {**PLAN, "wed": {**PLAN["wed"], "start_time": clock}}
        status, _, raw = request(app, "PUT", path, data={"training_plan": plan})
        assert status == 422, clock
        assert json.loads(raw)["detail"] == "A rest day on Wednesday has no start time"
    assert ProfileStore(tmp_path).get() == before


def test_a_plan_saved_before_start_times_reads_none_on_the_plan_routes(tmp_path):
    app = app_for(tmp_path)
    store = ProfileStore(tmp_path)
    store.update(lambda _: {"training_plan": PLAN_BEFORE_START_TIMES})
    without = {
        day: {**session, "start_time": None} for day, session in PLAN_BEFORE_START_TIMES.items()
    }
    saved = body(request(app, "PUT", "/v1/profile/routine", data={"routine": ROUTINE}))
    assert saved["profile"]["training_plan"] == without
    assert list(saved["profile"]["training_plan"]["mon"])[-1] == "start_time"
    change = {"days": {date.today().isoformat(): {"steps": 8000}}}
    saved = body(request(app, "PUT", "/v1/profile/day-goals", data=change))
    assert saved["profile"]["training_plan"] == without
    days = suggestions({**ALL_GOALS, "routine": ROUTINE, "training_plan": PLAN_BEFORE_START_TIMES})
    assert days["mon"]["session"] == without["mon"]
    # The stored plan itself is not rewritten by a read.
    assert store.get()["training_plan"] == PLAN_BEFORE_START_TIMES


def test_plan_revisions_record_sessions_without_their_start_times(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/profile/training-plan"
    store = ProfileStore(tmp_path)
    assert request(app, "PUT", path, data={"training_plan": PLAN})[0] == 200
    # A start-time-only change is a plan change: it appends a revision with the same sessions.
    later = {**PLAN, "mon": {**PLAN["mon"], "start_time": "06:00"}}
    assert request(app, "PUT", path, data={"training_plan": later})[0] == 200
    assert request(app, "PUT", path, data={"training_plan": later})[0] == 200  # unchanged
    assert [item["plan"] for item in store.plan_revisions()] == [PLAN_BEFORE_START_TIMES] * 2
    assert store.get()["training_plan"]["mon"]["start_time"] == "06:00"


def test_plan_routes_are_owner_only(tmp_path):
    app = app_for(tmp_path)
    routes = (
        ("PUT", "/v1/profile/routine", {"routine": ROUTINE}),
        ("PUT", "/v1/profile/training-plan", {"training_plan": PLAN}),
        ("PUT", "/v1/profile/day-goals", {"days": {}}),
        ("GET", "/v1/profile/goal-suggestions", b""),
    )
    for method, path, data in routes:
        for overrides in (
            {"peer": "192.0.2.10"},
            {"origin": "https://foreign.example.invalid"},
            {"headers": {"host": "foreign.example.invalid"}},
            {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
        ):
            assert request(app, method, path, data=data, **overrides)[0] == 403
        if method == "PUT":
            assert request(app, method, path, data=data, origin=None)[0] == 403
            assert request(
                app, method, path, data=data, headers={"content-type": "text/plain"}
            )[0] == 415
    assert request(app, "GET", "/v1/profile/goal-suggestions", origin=None)[0] == 200
    assert ProfileStore(tmp_path).get() is None


def test_day_goals_accept_clear_prune_and_validate(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/profile/day-goals"
    today = date.today()
    first, last = today, today + timedelta(days=60)
    store = ProfileStore(tmp_path)
    kept_old = (today - timedelta(days=DAY_GOAL_RETENTION_DAYS)).isoformat()
    expired = (today - timedelta(days=DAY_GOAL_RETENTION_DAYS + 1)).isoformat()
    store.update(lambda _: {"day_goals": {expired: {"steps": 1.0}, kept_old: {"steps": 2.0}}})

    accepted = {
        first.isoformat(): {"steps": 8000, "sleep_hours": 7.75},
        last.isoformat(): {
            "steps": 9500,
            "exercise_minutes": 45,
            "active_energy_kcal": 950,
            "sleep_hours": 8,
        },
    }
    profile = body(request(app, "PUT", path, data={"days": accepted}))["profile"]
    assert profile["day_goals"] == {
        kept_old: {"steps": 2.0},
        first.isoformat(): {"steps": 8000.0, "sleep_hours": 7.75},
        last.isoformat(): {
            "steps": 9500.0,
            "exercise_minutes": 45.0,
            "active_energy_kcal": 950.0,
            "sleep_hours": 8.0,
        },
    }
    assert store.get()["day_goals"] == profile["day_goals"]

    change = {"days": {first.isoformat(): {"steps": None}, last.isoformat(): {"steps": 10000}}}
    profile = body(request(app, "PUT", path, data=change))["profile"]
    assert profile["day_goals"][first.isoformat()] == {"sleep_hours": 7.75}
    assert profile["day_goals"][last.isoformat()]["steps"] == 10000.0
    removed = {"days": {first.isoformat(): {"sleep_hours": None, "steps": None}}}
    profile = body(request(app, "PUT", path, data=removed))["profile"]
    assert first.isoformat() not in profile["day_goals"]

    before = store.get()
    day = today.isoformat()
    for days in (
        None,
        [],
        {(last + timedelta(days=1)).isoformat(): {"steps": 9000}},
        {"2026-02-30": {"steps": 9000}},
        {"tomorrow": {"steps": 9000}},
        {day: {"cycling_km": 10}},
        {day: {"steps": -1}},
        {day: {"steps": 0.5}},
        {day: {"steps": False}},
        {day: {"steps": True}},
        {day: {"steps": "9000"}},
        {day: {"sleep_hours": 24.5}},
        {day: {"sleep_hours": float("nan")}},
        {day: [9000]},
        {last.isoformat(): {"distance_km": 5}},
    ):
        assert request(app, "PUT", path, data={"days": days})[0] == 422, days
    assert request(app, "PUT", path, data={"days": {}, "extra": 1})[0] == 422
    assert store.get() == before

    # Regression (N5): past dates are history, so they can be neither set nor cleared.
    for past in (today - timedelta(days=1), today - timedelta(days=7)):
        for goals in ({"steps": 9000}, {"steps": None}, {"steps": 0}):
            status, _, raw = request(app, "PUT", path, data={"days": {past.isoformat(): goals}})
            assert status == 422
            assert json.loads(raw)["detail"] == "Day goals can only be set for today or later"
    assert store.get() == before

    # Regression (S1): 0 stores "no goal for this metric on this date"; null still removes.
    rest = {"days": {day: {"exercise_minutes": 0, "steps": 0.0, "sleep_hours": -0.0}}}
    profile = body(request(app, "PUT", path, data=rest))["profile"]
    assert profile["day_goals"][day] == {
        "exercise_minutes": 0.0, "steps": 0.0, "sleep_hours": 0.0
    }
    assert json.dumps(profile["day_goals"][day]["sleep_hours"]) == "0.0"
    assert store.get()["day_goals"][day] == profile["day_goals"][day]
    # "No goal" entries do not count towards the four goals a date may have.
    four = {"steps": 9000, "active_energy_kcal": 600, "distance_km": 5, "basal_energy_kcal": 1600}
    profile = body(request(app, "PUT", path, data={"days": {day: four}}))["profile"]
    assert len(profile["day_goals"][day]) == 6
    assert profile["day_goals"][day]["exercise_minutes"] == 0.0
    assert request(app, "PUT", path, data={"days": {day: {"sleep_hours": 8}}})[0] == 422
    cleared = {"days": {day: dict.fromkeys(profile["day_goals"][day])}}
    profile = body(request(app, "PUT", path, data=cleared))["profile"]
    assert day not in profile["day_goals"]

    # A full window of four goals per day is larger than the profile form's limit.
    full = {
        (first + timedelta(days=offset)).isoformat(): {
            "steps": 9000,
            "exercise_minutes": 30,
            "active_energy_kcal": 600,
            "sleep_hours": 7.5,
        }
        for offset in range(61)
    }
    raw = json.dumps({"days": full}).encode()
    assert len(raw) > 4096
    assert request(app, "PUT", path, data=raw)[0] == 200
    assert request(app, "PUT", path, data=b'{"days":{"' + b"x" * 17000 + b'":{}}}')[0] == 413


# Suggestions


def test_suggestions_only_cover_plan_goals_the_owner_has(tmp_path):
    profile = {"goal_steps": 9000.0, "goal_distance_km": 5.0, "routine": ROUTINE}
    result = suggest_goals(START, profile, None)
    assert [day["date"] for day in result["days"]] == [
        (START + timedelta(days=offset)).isoformat() for offset in range(7)
    ]
    assert [day["weekday"] for day in result["days"]] == list(WEEK)
    assert all(day["goals"].keys() == {"steps"} for day in result["days"])
    assert result["basis"]["default_goals"] == {"steps": 9000.0}
    assert suggest_goals(START, None, None)["days"][0]["goals"] == {}
    old_profile = {"goal_sleep_hours": 7.5, "name": "Synthetic"}
    monday = suggest_goals(START, old_profile, None)["days"][0]
    assert monday["day_type"] is None and monday["session"] is None
    assert monday["goals"]["sleep_hours"]["value"] is None


def test_exercise_follows_the_plan_and_rest_days_suggest_no_goal():
    days = suggestions({**ALL_GOALS, "routine": ROUTINE, "training_plan": PLAN})
    assert days["mon"]["session"] == PLAN["mon"]
    assert days["mon"]["goals"]["exercise_minutes"] == {
        "value": 45,
        "why": (
            "Planned run of 45 min. The ring counts Apple exercise minutes, "
            "which can differ from session length"
        ),
        "estimate": False,
    }
    # Regression (S1): a rest day suggests "no goal" (0) rather than nothing.
    assert days["wed"]["session"] == PLAN["wed"]
    assert days["wed"]["goals"]["exercise_minutes"] == {
        "value": 0,
        "why": "Rest day in your plan, so no exercise goal for this day. Enter minutes to set one",
        "estimate": False,
        "rest_day": True,
    }
    assert "rest_day" not in days["mon"]["goals"]["exercise_minutes"]
    unplanned = suggestions({**ALL_GOALS, "routine": ROUTINE})["mon"]
    assert unplanned["session"] is None
    assert unplanned["goals"]["exercise_minutes"]["value"] is None
    assert "training plan" in unplanned["goals"]["exercise_minutes"]["why"]


def nights_with(shares, *, through=THROUGH, in_bed=8.0):
    """One night per share of time in bed recorded as asleep, newest first."""
    return [
        (through - timedelta(days=offset), round(share * in_bed, 3), in_bed)
        for offset, share in enumerate(shares)
    ]


def test_sleep_scales_planned_time_in_bed_by_the_owners_own_asleep_share():
    def sleep(bed, wake, history):
        routine = {**ROUTINE, "mon": {"day_type": "work", "wake": wake, "bed": bed}}
        result = suggestions({"goal_sleep_hours": 8.0, "routine": routine}, history)["mon"]
        return result["goals"]["sleep_hours"], result["time_in_bed_hours"]

    # Regression (B1): the goal is time asleep, not the planned time in bed.
    history = history_with(nights=nights_with([0.85] * 7))
    assert sleep("23:00", "07:00", history) == (
        {
            "value": 6.75,  # 8 h x 85% = 6.8 h, to the nearest quarter hour
            "why": (
                "Estimate: planned time in bed 8 h (23:00 to 07:00) × 85%, the share of time "
                "in bed recorded as asleep on 7 of your recent nights"
            ),
            "estimate": True,
        },
        8.0,
    )
    assert sleep("00:30", "08:30", history)[0]["value"] == 6.75  # bedtime after midnight
    goal, hours = sleep("23:10", "06:15", history)
    assert hours == 7.08 and goal["value"] == 6.0  # 7 h 05 min x 85% = 6.02 h
    assert "planned time in bed 7 h 5 min (23:10 to 06:15)" in goal["why"]
    assert sleep("07:00", "07:30", history)[0]["why"].startswith(
        "Estimate: planned time in bed 30 min (07:00 to 07:30)"
    )
    tiny = sleep("07:00", "07:05", history)[0]
    assert tiny["value"] == 0.1 and "limited" in tiny["why"]

    # The median share counts; asleep time beyond the recorded time in bed counts as 100%.
    varied = [0.5, 0.8, 0.9, 0.9, 0.95, 1.2, 1.5, 0.6]
    goal = sleep("23:00", "07:00", history_with(nights=nights_with(varied)))[0]
    assert goal["value"] == 7.25 and "× 90%" in goal["why"] and "on 8 of" in goal["why"]

    # Nights without time in bed, without asleep time or older than 8 weeks do not count.
    nights = [
        *nights_with([0.9] * 6),
        (THROUGH - timedelta(days=6), 7.0, None),
        (THROUGH - timedelta(days=7), None, 8.0),
        (THROUGH - timedelta(days=56), 7.0, 8.0),
    ]
    goal = sleep("23:00", "07:00", history_with(nights=nights))[0]
    assert goal == {
        "value": None,
        "why": (
            "Planned time in bed is 8 h (23:00 to 07:00). Not suggested as a sleep goal: the "
            "Sleep ring counts only recorded time asleep, and there are too few nights with "
            "time-in-bed data to estimate it (6 of 7 needed)"
        ),
        "estimate": False,
    }
    nights[-1] = (THROUGH - timedelta(days=55), 7.0, 8.0)
    assert sleep("23:00", "07:00", history_with(nights=nights))[0]["value"] == 7.25

    # Regression (N6): no history reader says so rather than reporting too little data.
    assert sleep("23:00", "07:00", None) == (
        {"value": None, "why": "Activity history is not available on this server",
         "estimate": False},
        8.0,
    )
    for bed, wake in ((None, "07:00"), ("23:00", None), (None, None)):
        missing, hours = sleep(bed, wake, history)
        assert missing["value"] is None and hours is None
        assert missing["why"] == "Add a bedtime and wake time for Monday to get a sleep suggestion"


def test_every_suggested_day_carries_its_planned_time_in_bed():
    days = suggestions({"goal_steps": 9000.0, "routine": ROUTINE})
    assert {key: day["time_in_bed_hours"] for key, day in days.items()} == {
        **dict.fromkeys(WEEK[:5], 8.0), "sat": 8.0, "sun": None
    }
    assert suggestions({"goal_steps": 9000.0})["mon"]["time_in_bed_hours"] is None


def test_steps_use_the_median_of_the_same_day_type_over_eight_weeks():
    work = recent("work", 5)
    free = recent("free", 3)
    history = history_with(
        steps=[
            *zip(work[:4], (8000, 9000, 10000, 11000), strict=True),
            *zip(free, (15000, 16000, 17000), strict=True),
            (THROUGH - timedelta(days=58), 100_000),  # a Friday outside the 56-day window
        ]
    )
    days = suggestions({"goal_steps": 9000.0, "routine": ROUTINE}, history)
    assert days["mon"]["goals"]["steps"] == {
        "value": 9500,
        "why": (
            "Median of your recorded steps on 4 days in the last 8 weeks that fall on your "
            "current work days, rounded to the nearest 500"
        ),
        "estimate": False,
    }
    assert days["sat"]["goals"]["steps"] == {
        "value": None,
        "why": "Too few recent free days with step data (3 of 4 needed)",
        "estimate": False,
    }
    no_routine = suggestions({"goal_steps": 9000.0}, history)["mon"]["goals"]["steps"]
    assert no_routine["value"] is None and "routine" in no_routine["why"]
    # Regression (N6): without a history reader the reason is the server, not the owner's data.
    unavailable = suggestions({"goal_steps": 9000.0, "routine": ROUTINE})["mon"]["goals"]
    assert unavailable["steps"] == {
        "value": None,
        "why": "Activity history is not available on this server",
        "estimate": False,
    }

    def median_of(values):
        days = list(zip(recent("work", len(values)), values, strict=True))
        result = suggestions({"goal_steps": 9000.0, "routine": ROUTINE}, history_with(days))
        return result["mon"]["goals"]["steps"]

    assert median_of((9740, 9740, 9740, 9740))["value"] == 9500
    assert median_of((9760, 9760, 9760, 9760))["value"] == 10000
    assert median_of((100, 100, 100, 100))["value"] == 500
    clamped = median_of((300_000,) * 4)
    assert clamped["value"] == 200_000 and "limited" in clamped["why"]


def energy_history(run_days=3):
    work = recent("work", 10)
    rest = [(work[0], 400), (work[1], 500), (work[2], 600)]
    runs = [(day, 800) for day in work[3 : 3 + run_days]]
    mixed = work[6]
    return history_with(
        energy=[*rest, *runs, (mixed, 800)],
        workouts=[
            *((day, "run", 30.0) for day, _ in runs),
            (mixed, "run", 20.0),
            (mixed, "strength", 10.0),
            # No energy total that day, so it is not part of any basis.
            (work[7], "run", 30.0),
        ],
    )


def test_active_energy_estimates_from_own_rest_days_and_workouts():
    profile = {"goal_active_energy_kcal": 600.0, "routine": ROUTINE, "training_plan": PLAN}
    days = suggestions(profile, energy_history())
    # 500 kcal on a usual work day plus 45 min at (800 - 500) / 30 = 10 kcal/min.
    assert days["mon"]["goals"]["active_energy_kcal"] == {
        "value": 950,
        "why": (
            "Estimate from 3 of your runs and 3 work days without a workout in the last "
            "13 weeks. Intensity is not taken into account"
        ),
        "estimate": True,
    }
    # No rides: every workout day counts, including the mixed one.
    assert days["tue"]["goals"]["active_energy_kcal"] == {
        "value": 1100,
        "why": (
            "Estimate from 5 of your workouts of any type and 3 work days without a workout "
            "in the last 13 weeks. Intensity is not taken into account"
        ),
        "estimate": True,
    }
    assert days["wed"]["goals"]["active_energy_kcal"] == {
        "value": 500,
        "why": "Estimate from 3 work days without a workout in the last 13 weeks",
        "estimate": True,
    }
    assert days["sat"]["goals"]["active_energy_kcal"] == {
        "value": None,
        "why": "Too few recent free days without a workout have active energy data (0 of 3 needed)",
        "estimate": False,
    }

    sparse = suggestions(profile, energy_history(run_days=0))["mon"]["goals"]
    assert sparse["active_energy_kcal"] == {
        "value": None,
        "why": "Too few recent workouts on days with active energy data (2 of 3 needed)",
        "estimate": False,
    }
    unplanned = suggestions({**profile, "training_plan": None}, energy_history())["mon"]
    assert unplanned["goals"]["active_energy_kcal"]["value"] is None
    no_routine = suggestions({**profile, "routine": None}, energy_history())["mon"]
    assert no_routine["goals"]["active_energy_kcal"]["value"] is None
    nothing = suggestions(profile, None)["mon"]["goals"]["active_energy_kcal"]
    assert nothing == {
        "value": None,
        "why": "Activity history is not available on this server",
        "estimate": False,
    }
    empty = suggestions(profile, history_with())["mon"]["goals"]["active_energy_kcal"]
    assert empty["value"] is None and "(0 of 3 needed)" in empty["why"]


def test_active_energy_ignores_history_older_than_thirteen_weeks():
    def baseline(*days_ago):
        history = history_with()
        for ago in days_ago:
            day = THROUGH - timedelta(days=ago)
            assert day.weekday() < 5
            history.days[day] = {**EMPTY_DAY, "active_energy_kcal": 500}
        profile = {"goal_active_energy_kcal": 600.0, "routine": ROUTINE, "training_plan": PLAN}
        return suggestions(profile, history)["wed"]["goals"]["active_energy_kcal"]["value"]

    # 91 days ending yesterday: the oldest counted day is 90 days before it.
    assert baseline(88, 89, 90) == 500
    assert baseline(88, 89, 93) is None


def test_workout_names_map_to_plan_types():
    assert workout_type("Outdoor Run") == "run"
    assert workout_type("Indoor Walk") == "walk"
    assert workout_type("Hiking") == "walk"
    assert workout_type("Outdoor Cycling") == "cycle"
    assert workout_type("Pool Swim") == "swim"
    assert workout_type("Traditional Strength Training") == "strength"
    assert workout_type("High Intensity Interval Training") == "hiit"
    assert workout_type("Yoga") == "yoga"
    assert workout_type("Tennis") == "sport"
    assert workout_type("Elliptical") == "other"
    assert workout_type(None) == "other"


def test_accepted_day_goals_are_listed_with_suggestions_and_for_the_overview():
    profile = {
        "goal_steps": 9000.0,
        "routine": ROUTINE,
        "day_goals": {"2026-03-03": {"steps": 7000.0}, "2026-04-01": {"steps": 1.0}},
    }
    days = suggest_goals(START, profile, None)["days"]
    assert days[1]["accepted"] == {"steps": 7000.0}
    assert days[0]["accepted"] == {}
    assert day_goals_between(profile, date(2026, 2, 25), date(2026, 3, 10)) == {
        "2026-03-03": {"steps": 7000.0}
    }
    assert day_goals_between(None, START, START) == {}
    assert day_goals_between({"name": "Synthetic"}, START, START) == {}


def test_suggestion_route_defaults_to_next_monday_and_validates_input(tmp_path):
    calls = []

    def history(zone, through):
        calls.append((str(zone), through))
        return history_with(through=through)

    app = app_for(tmp_path, history)
    store = ProfileStore(tmp_path)
    store.save({"weight_kg": None, "height_cm": None, **ALL_GOALS})
    store.update(lambda _: {"routine": ROUTINE, "training_plan": PLAN})
    path = "/v1/profile/goal-suggestions"

    status, _, raw = request(app, "GET", path, query={"timezone": "Pacific/Auckland"})
    assert status == 200
    result = json.loads(raw)
    today = date.today()
    monday = next_monday(today)
    assert monday.weekday() == 0 and 1 <= (monday - today).days <= 7
    assert result["start"] == monday.isoformat()
    assert len(result["days"]) == 7
    assert set(result["days"][0]["goals"]) == {
        "exercise_minutes", "active_energy_kcal", "sleep_hours", "steps"
    }
    zone_today = datetime.now(UTC).astimezone(ZoneInfo("Pacific/Auckland")).date()
    assert calls == [("Pacific/Auckland", zone_today - timedelta(days=1))]
    assert result["basis"]["timezone"] == "Pacific/Auckland"
    assert result["basis"]["history_through"] == (zone_today - timedelta(days=1)).isoformat()
    assert result["basis"]["has_routine"] and result["basis"]["has_training_plan"]

    first = (today - timedelta(days=7)).isoformat()
    latest = (today + timedelta(days=54)).isoformat()
    for start in (first, latest):
        assert request(app, "GET", path, query={"start": start})[0] == 200
    for query in (
        {"start": (today - timedelta(days=8)).isoformat()},
        {"start": (today + timedelta(days=55)).isoformat()},
        {"start": "2026-02-30"},
        {"start": "next monday"},
        {"timezone": "Not/AZone"},
        {"timezone": "America"},
    ):
        assert request(app, "GET", path, query=query)[0] == 422, query

    (tmp_path / "other").mkdir()
    without_history = app_for(tmp_path / "other")
    result = body(request(without_history, "GET", path))
    assert result["basis"]["history_through"] is None
    assert result["basis"]["energy_window_days"] == 91


# Apple Health history and the dashboard status


def metric(name, unit, start, value, end=None):
    record = {"kind": "metric", "name": name, "unit": unit, "start": start, "value": value}
    if end is not None:
        record["end"] = end
    return record


def test_history_matches_the_dashboard_daily_totals(tmp_path):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    store = SyncStore(home)
    zone = ZoneInfo("Europe/Lisbon")
    records = []
    for offset in range(1, 21):
        day = THROUGH - timedelta(days=offset - 1)
        stamp = f"{day.isoformat()}T10:00:00+00:00"
        records.append(metric("step_count", "count", stamp, 1000 * offset, stamp))
        records.append(metric("active_energy", "kcal", stamp, 100 + offset, stamp))
    records.append(metric("heart_rate", "count/min", f"{THROUGH}T10:00:00+00:00", 60))
    records.append(
        {
            "kind": "workout",
            "id": "fixture-run",
            "name": "Outdoor Run",
            "start": f"{THROUGH}T07:00:00+00:00",
            "end": f"{THROUGH}T07:40:00+00:00",
            "duration_seconds": 2400,
        }
    )
    store.save("apple", records)
    store.save("strava", [{**records[-1], "id": "fixture-strava"}])
    # A labelled daily total replaces that day's samples, as on the dashboard.
    snapshot = metric(
        "step_count",
        "count",
        f"{THROUGH}T00:00:00+00:00",
        12345,
        f"{(THROUGH + timedelta(days=1)).isoformat()}T00:00:00+00:00",
    )
    store.save("apple", [snapshot], daily_totals=True)

    def segment(stage, start, end, source="Synthetic Watch"):
        return {
            "kind": "sleep",
            "name": "sleep_analysis",
            "stage": stage,
            "start": start,
            "end": end,
            "source": source,
        }

    night = THROUGH - timedelta(days=1)
    # The weekly projections run Monday to Sunday, so this night starts in the previous one.
    week_ago = THROUGH - timedelta(days=6)
    assert week_ago.weekday() == 0
    store.save(
        "apple",
        [
            # The night ending on THROUGH: 8 h in bed from two sources, 7 h asleep.
            segment("in_bed", f"{night}T22:30:00+00:00", f"{THROUGH}T06:00:00+00:00", "Phone"),
            segment("in_bed", f"{THROUGH}T05:00:00+00:00", f"{THROUGH}T06:30:00+00:00"),
            segment("core", f"{night}T23:00:00+00:00", f"{THROUGH}T03:00:00+00:00"),
            segment("awake", f"{THROUGH}T03:00:00+00:00", f"{THROUGH}T03:30:00+00:00"),
            segment("rem", f"{THROUGH}T03:30:00+00:00", f"{THROUGH}T06:30:00+00:00"),
            # A night across a weekly chunk edge, and a summary-only night without bed time.
            segment(
                "in_bed", f"{week_ago - timedelta(days=1)}T23:00:00+00:00",
                f"{week_ago}T07:00:00+00:00",
            ),
            segment(
                "deep", f"{week_ago - timedelta(days=1)}T23:30:00+00:00",
                f"{week_ago}T06:30:00+00:00",
            ),
            metric(
                "sleep_total", "hr", f"{THROUGH - timedelta(days=3)}T00:00:00+00:00", 6.5,
            ),
            # Outside the window.
            segment("in_bed", "2025-10-01T22:00:00+00:00", "2025-10-02T06:00:00+00:00"),
        ],
    )

    history = load_history(store, zone, THROUGH)
    assert len(history.days) == 91
    assert min(history.days) == THROUGH - timedelta(days=90)
    assert history.workouts == [(THROUGH, "run", 40.0)]
    status = store.status(zone, THROUGH, require_interval_consistency=True)
    for entry in status["trend"]:
        day = date.fromisoformat(entry["day"])
        assert history.days[day] == {
            "steps": entry["steps"],
            "active_energy_kcal": entry["active_energy_kcal"],
            "sleep_hours": entry["sleep_hours"],
        }
    assert history.days[THROUGH]["steps"] == 12345
    assert history.days[THROUGH]["sleep_hours"] == 7.0
    assert history.days[THROUGH - timedelta(days=3)]["sleep_hours"] == 6.5
    assert history.days[week_ago]["sleep_hours"] == 7.0
    assert history.time_in_bed == {THROUGH: 8.0, week_ago: 8.0}
    assert history.days[THROUGH - timedelta(days=19)] == {
        "steps": 20000,
        "active_energy_kcal": 120,
        "sleep_hours": None,
    }
    assert history.days[THROUGH - timedelta(days=20)] == EMPTY_DAY


def test_owner_status_adds_day_goals_and_the_suggestions_read_the_store(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(home, config, owner=True)

    def get(path, **query):
        status, _, raw = asyncio.run(call(app, "GET", path, query=query))
        return status, json.loads(raw)

    status_path = "/v1/sync/status"
    shown = date(2026, 3, 4)
    status, result = get(status_path, day=shown.isoformat())
    assert status == 200 and result["goals"] == {} and result["day_goals"] == {}

    store = ProfileStore(home)
    store.save({"weight_kg": None, "height_cm": None, "goal_steps": 9000.0})
    day_goals = {
        (shown - timedelta(days=7)).isoformat(): {"steps": 1000.0},
        (shown - timedelta(days=6)).isoformat(): {"steps": 2000.0},
        shown.isoformat(): {"steps": 3000.0},
        (shown + timedelta(days=1)).isoformat(): {"steps": 0.0, "exercise_minutes": 0.0},
        (shown + timedelta(days=7)).isoformat(): {"steps": 4000.0},
        (shown + timedelta(days=8)).isoformat(): {"steps": 5000.0},
    }
    store.update(lambda _: {"day_goals": day_goals, "routine": ROUTINE})
    status, result = get(status_path, day=shown.isoformat())
    assert status == 200
    assert result["goals"] == {"steps": 9000.0}
    # "No goal" (0) passes through unchanged for the dashboard to show no ring.
    assert result["day_goals"] == {
        (shown - timedelta(days=6)).isoformat(): {"steps": 2000.0},
        shown.isoformat(): {"steps": 3000.0},
        (shown + timedelta(days=1)).isoformat(): {"steps": 0.0, "exercise_minutes": 0.0},
        (shown + timedelta(days=7)).isoformat(): {"steps": 4000.0},
    }
    assert get(status_path, day="0001-01-01")[0] == 422

    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    work_days = recent("work", 4, through=yesterday)
    SyncStore(home).save(
        "apple",
        [
            metric("step_count", "count", f"{day}T12:00:00+00:00", 8000, f"{day}T12:00:00+00:00")
            for day in work_days
        ],
    )
    status, result = get("/v1/profile/goal-suggestions", start=next_monday(date.today()))
    assert status == 200
    assert result["days"][0]["goals"]["steps"]["value"] == 8000
    assert result["days"][0]["goals"]["steps"]["why"].startswith(
        "Median of your recorded steps on 4 days in the last 8 weeks"
    )


@pytest.mark.parametrize("weekday", range(7))
def test_next_monday_is_always_ahead(weekday):
    today = date(2026, 3, 2) + timedelta(days=weekday)
    monday = next_monday(today)
    assert monday.weekday() == 0 and 1 <= (monday - today).days <= 7
