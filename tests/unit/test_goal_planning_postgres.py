"""Goal planning over PostgreSQL matches SQLite byte for byte (STORAGE-10b). Synthetic data only.

The history test compares ``load_history`` over both stores holding the same uploads. The route
test sends the same requests to the goal-planning routes over each backend and compares the
status and the raw body. Tests marked ``postgres`` need ``pytest --postgres``.
"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import localdb_support
import pytest
from fastapi import FastAPI
from test_goal_planning import PLAN, ROUTINE, metric, recent
from test_personal_clinical import call

from api.goal_planning import (
    create_goal_planning_router,
    load_history,
    next_monday,
)
from api.local_sync import create_profile
from api.localdb.profile_store import ProfileStore as PostgresProfileStore
from api.localdb.sync_store import SyncStore as PostgresSyncStore
from api.personal_profile import GOAL_LIMITS, ProfileStore, create_profile_router
from api.sync_store import SyncStore

local_store_template = localdb_support.local_store_template
local_store = localdb_support.local_store
postgres = pytest.mark.postgres
THROUGH = date(2026, 3, 1)


def segment(stage, start, end, source="Synthetic Watch"):
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start,
        "end": end,
        "source": source,
    }


def workout(identifier, name, start, minutes):
    begin = datetime.fromisoformat(start)
    return {
        "kind": "workout",
        "id": identifier,
        "name": name,
        "start": start,
        "end": (begin + timedelta(minutes=minutes)).isoformat(),
        "duration_seconds": minutes * 60,
    }


def uploads(through: date) -> list[tuple[str, list[dict], bool]]:
    """(provider, records, daily totals) uploads covering every history rule."""
    batches = []
    readings = []
    for offset in range(1, 100):
        day = through - timedelta(days=offset - 1)
        stamp = f"{day}T10:00:00+00:00"
        readings.append(metric("step_count", "count", stamp, 1000 + 37 * offset, stamp))
        readings.append(metric("active_energy", "kcal", stamp, 100.5 + offset, stamp))
        if offset % 3 == 0:
            # An interval reading that crosses midnight in some zones.
            readings.append(
                metric(
                    "step_count",
                    "count",
                    f"{day}T23:30:00+00:00",
                    600,
                    f"{day + timedelta(days=1)}T00:30:00+00:00",
                )
            )
    readings.append(metric("heart_rate", "count/min", f"{through}T10:00:00+00:00", 60))
    batches.append(("apple", readings, False))
    workouts = [
        workout(
            f"synthetic-run-{n}", "Outdoor Run", f"{through - timedelta(days=n)}T07:00:00+00:00", 40
        )
        for n in range(0, 60, 5)
    ]
    workouts.append(
        workout("synthetic-yoga", "Yoga", f"{through - timedelta(days=2)}T23:30:00-03:00", 30)
    )
    workouts.append(
        workout("synthetic-old", "Cycling", f"{through - timedelta(days=200)}T07:00:00+00:00", 50)
    )
    batches.append(("apple", workouts, False))
    batches.append(("strava", [{**workouts[0], "id": "synthetic-strava"}], False))
    night = through - timedelta(days=1)
    week_ago = through - timedelta(days=6)
    sleep = [
        segment("in_bed", f"{night}T22:30:00+00:00", f"{through}T06:00:00+00:00", "Phone"),
        segment("in_bed", f"{through}T05:00:00+00:00", f"{through}T06:30:00+00:00"),
        segment("core", f"{night}T23:00:00+00:00", f"{through}T03:00:00+00:00"),
        segment("awake", f"{through}T03:00:00+00:00", f"{through}T03:30:00+00:00"),
        segment("rem", f"{through}T03:30:00+00:00", f"{through}T06:30:00+00:00"),
        segment(
            "in_bed", f"{week_ago - timedelta(days=1)}T23:00:00+00:00", f"{week_ago}T07:00:00+00:00"
        ),
        segment(
            "deep", f"{week_ago - timedelta(days=1)}T23:30:00+00:00", f"{week_ago}T06:30:00+00:00"
        ),
        metric("sleep_total", "hr", f"{through - timedelta(days=3)}T00:00:00+00:00", 6.5),
        metric("sleep_total", "hr", f"{through - timedelta(days=89)}T23:00:00-05:00", 5.0),
        segment("in_bed", "2025-10-01T22:00:00+00:00", "2025-10-02T06:00:00+00:00"),
    ]
    batches.append(("apple", sleep, False))
    # A later summary for the same night wins; a labelled total replaces the samples.
    batches.append(
        (
            "apple",
            [metric("sleep_total", "hr", f"{through - timedelta(days=3)}T00:00:00+00:00", 7.25)],
            False,
        )
    )
    batches.append(
        (
            "apple",
            [
                metric(
                    "step_count",
                    "count",
                    f"{through}T00:00:00+00:00",
                    12345,
                    f"{through + timedelta(days=1)}T00:00:00+00:00",
                )
            ],
            True,
        )
    )
    return batches


def stores(home, local):
    sqlite = SyncStore(home)
    sqlite.initialize()
    pool = local.pool().open()
    return sqlite, PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY), pool


def save_both(sqlite, postgres_store, through):
    for provider, records, daily in uploads(through):
        left = sqlite.save(provider, json.loads(json.dumps(records)), daily_totals=daily)
        right = postgres_store.save(provider, json.loads(json.dumps(records)), daily_totals=daily)
        assert right == left


@postgres
@pytest.mark.parametrize("zone", ["Europe/Lisbon", "Pacific/Kiritimati", "Pacific/Pago_Pago"])
def test_history_is_the_same_over_both_stores(tmp_path, local_store, zone):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    sqlite, postgres_store, pool = stores(home, local_store)
    try:
        save_both(sqlite, postgres_store, THROUGH)
        for days in (91, 56, 7):
            expected = load_history(sqlite, ZoneInfo(zone), THROUGH, days=days)
            actual = load_history(postgres_store, ZoneInfo(zone), THROUGH, days=days)
            assert actual == expected
        full = load_history(postgres_store, ZoneInfo(zone), THROUGH)
        assert len(full.days) == 91 and full.workouts and full.time_in_bed
        assert any(values["sleep_hours"] for values in full.days.values())
    finally:
        pool.close()


def app_for(home, profile, history) -> FastAPI:
    app = FastAPI()
    app.include_router(create_profile_router(home, store=profile))
    app.include_router(create_goal_planning_router(home, history, store=profile))
    return app


@postgres
def test_goal_planning_routes_answer_the_same_bytes_over_both_stores(tmp_path, local_store):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    sqlite, postgres_store, pool = stores(home, local_store)
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    try:
        save_both(sqlite, postgres_store, yesterday)
        work_days = recent("work", 4, through=yesterday)
        extra = [
            metric("step_count", "count", f"{day}T12:00:00+00:00", 8000, f"{day}T12:00:00+00:00")
            for day in work_days
        ]
        assert postgres_store.save("apple", extra) == sqlite.save("apple", extra)
        apps = {
            "sqlite": app_for(
                home, ProfileStore(home), lambda zone, through: load_history(sqlite, zone, through)
            ),
            "postgres": app_for(
                home,
                PostgresProfileStore(pool),
                lambda zone, through: load_history(postgres_store, zone, through),
            ),
        }
        today = date.today()
        monday = next_monday(today)
        steps = [
            ("GET", "/v1/profile/routine", None, None),
            ("GET", "/v1/profile/goal-suggestions", None, {"timezone": "Europe/Lisbon"}),
            ("PUT", "/v1/profile/routine", {"routine": ROUTINE}, None),
            ("PUT", "/v1/profile/training-plan", {"training_plan": PLAN}, None),
            ("PUT", "/v1/profile/training-plan", {"training_plan": {"mon": "x"}}, None),
            ("PUT", "/v1/profile/routine", {}, None),
            (
                "PUT",
                "/v1/profile",
                {
                    "name": None,
                    "goal_steps": 9000,
                    "goal_sleep_hours": 7.5,
                    "goal_active_energy_kcal": 600,
                    "goal_exercise_minutes": 30,
                },
                None,
            ),
            (
                "PUT",
                "/v1/profile/day-goals",
                {
                    "days": {
                        (monday + timedelta(days=1)).isoformat(): {"steps": 7000, "sleep_hours": 0}
                    }
                },
                None,
            ),
            ("PUT", "/v1/profile/day-goals", {"days": {"1999-01-01": {"steps": 1}}}, None),
            ("GET", "/v1/profile/routine", None, None),
            (
                "GET",
                "/v1/profile/goal-suggestions",
                None,
                {"start": monday.isoformat(), "timezone": "Europe/Lisbon"},
            ),
            ("GET", "/v1/profile/goal-suggestions", None, {"timezone": "Pacific/Kiritimati"}),
            ("GET", "/v1/profile/goal-suggestions", None, {"start": "1999-01-01"}),
            ("GET", "/v1/profile", None, None),
            ("PUT", "/v1/profile/routine", {"routine": None}, None),
            ("PUT", "/v1/profile/training-plan", {"training_plan": None}, None),
        ]
        bodies = []
        for method, path, data, query in steps:
            answers = {}
            for name, app in apps.items():
                status, headers, raw = asyncio.run(
                    call(app, method, path, data=data or b"", query=query)
                )
                answers[name] = (status, headers.get(b"content-type"), raw)
            assert answers["postgres"] == answers["sqlite"], (method, path)
            bodies.append(answers["postgres"])
        statuses = [status for status, _, _ in bodies]
        assert statuses == [
            200, 200, 200, 200, 422, 422, 200, 200, 422, 200, 200, 200, 422, 200, 200, 200,
        ]  # fmt: skip
        planned = json.loads(bodies[10][2])["days"]
        # The plan-based suggestions read the history: steps from the median of work days.
        assert planned[0]["goals"]["steps"]["why"].startswith("Median of your recorded steps")
    finally:
        pool.close()


@postgres
def test_profile_key_order_matches_sqlite_through_every_path(tmp_path, local_store):
    from api.goal_planning import merge_day_goals

    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    pool = local_store.pool().open()
    stores = (ProfileStore(home), PostgresProfileStore(pool))
    today = date.today()
    tomorrow = (today + timedelta(days=1)).isoformat()
    later = (today + timedelta(days=3)).isoformat()

    def both(action):
        left, right = (action(store) for store in stores)
        assert json.dumps(right) == json.dumps(left)
        return right

    def change_goals(changes):
        # As validate_day_goal_changes passes them: floats, None to remove.
        return lambda store: store.update(
            lambda profile: {"day_goals": merge_day_goals(profile["day_goals"], changes, today)}
        )

    # Every field, as personal_profile._profile_fields hands them to save().
    cleared = {
        **{f"goal_{metric}": None for metric in GOAL_LIMITS},
        **dict.fromkeys(("name", "dob", "location", "weight_kg", "height_cm")),
    }
    details = {**cleared, "name": "Synthetic person", "goal_steps": 9000.0}
    try:
        assert both(lambda store: store.get()) is None
        # Created by a plan change, metrics set out of GOAL_LIMITS order.
        both(change_goals({later: {"sleep_hours": 7.5, "steps": 8000.0}, tomorrow: {"steps": 0.0}}))
        both(lambda store: store.get())
        both(change_goals({later: {"exercise_minutes": 30.0, "sleep_hours": None}}))
        both(change_goals({later: {"sleep_hours": 8.0}}))
        both(lambda store: store.get())
        both(lambda store: store.update(lambda _: {"routine": ROUTINE}))
        both(lambda store: store.save(details))
        both(lambda store: store.get())
        both(lambda store: store.update(lambda _: {"training_plan": PLAN}))
        both(lambda store: store.get())
        both(lambda store: store.save(cleared))
        both(lambda store: store.get())
        both(lambda store: store.update(lambda _: {"routine": None, "training_plan": None}))
        both(
            change_goals(
                {
                    later: {"steps": None, "exercise_minutes": None, "sleep_hours": None},
                    tomorrow: {"steps": None},
                }
            )
        )
        assert both(lambda store: store.get()) is None
        # A profile created again by a plan change lists its plan last once more.
        both(lambda store: store.update(lambda _: {"training_plan": PLAN}))
        both(lambda store: store.get())
    finally:
        pool.close()


@postgres
def test_day_goals_written_before_0008_read_in_goal_limits_order(tmp_path, local_store):
    pool = local_store.pool().open()
    try:
        store = PostgresProfileStore(pool)
        day = (date.today() + timedelta(days=2)).isoformat()
        store.update(lambda _: {"day_goals": {day: {"sleep_hours": 7.5, "steps": 8000.0}}})
        assert list(store.get()["day_goals"][day]) == ["sleep_hours", "steps"]
        with local_store.admin() as conn:
            conn.execute("UPDATE health.day_goal SET metric_order = NULL")
        assert list(store.get()["day_goals"][day]) == ["steps", "sleep_hours"]
    finally:
        pool.close()
