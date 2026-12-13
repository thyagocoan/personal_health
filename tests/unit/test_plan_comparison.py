"""Planned and recorded training, by week (EXT-14, HEALTH_RECORD_EXTENSIONS.md 7.2).

The pure comparison (`api.plan_comparison`) and `GET /v1/training/plan-comparison`. Synthetic
plans and workouts only; requests go straight to the ASGI app, never to a socket.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import localdb_support
import pytest
from fastapi import FastAPI
from test_training_routes import call
from test_workout_store import load, shifted, upload

from api import plan_comparison, training_routes
from api.local_sync import create_app, create_profile
from api.personal_profile import ProfileStore, UnreadablePlanRevision
from api.sync_store import SyncStore
from api.training_preferences import TrainingPreferenceStore

MELBOURNE = ZoneInfo("Australia/Melbourne")
ROUTE = "/v1/training/plan-comparison"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# HEALTH_RECORD_EXTENSIONS.md 12: banned in payload text (whole words or phrases).
BANNED = (
    "normal", "abnormal", "healthy", "unhealthy", "elevated", "optimal", "good", "bad", "poor",
    "excellent", "improve", "improving", "worsening", "risk", "safe", "unsafe", "dangerous",
    "recommended", "should", "missed", "overdue", "due", "adherence", "compliance", "on track",
    "behind", "ahead", "achieved", "failed", "goal met", "well done", "too high", "too low",
    "days since", "interval",
)  # fmt: skip
# P-1: nothing that scores, ticks, crosses, fills a bar, rates, counts a streak or colours a day.
SCORING_KEYS = re.compile(
    r"tick|cross|check|progress|bar|ratio|percent|score|streak|colou?r|match|difference|delta|"
    r"diff|met|complete_share|adherence|status"
)

local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template


def day(kind: str = "rest", minutes: int | None = None) -> dict:
    return {"type": kind, "minutes": minutes, "intensity": None, "start_time": None}


def plan(**days: dict) -> dict:
    return {weekday: days.get(weekday, day()) for weekday in WEEKDAYS}


PLAN_A = plan(mon=day("run", 50), wed=day("strength", 45), fri=day("run", 40), sat=day("run", 60))
PLAN_B = plan(tue=day("cycle", 90), thu=day("swim", 30))


def revision(saved_at: str, value: dict | None, seeded: bool = False) -> dict:
    return {"saved_at": saved_at, "plan": value, "seeded": seeded}


def workout(local_date: str, name: str, seconds: float | None, ref: str = "a" * 32) -> dict:
    return {"ref": ref, "name": name, "local_date": local_date, "duration_seconds": seconds}


def daily(day_: str, steps=None, sleep=None) -> dict:
    return {"day": day_, "steps": steps, "sleep_hours": sleep}


def compare(revisions=(), workouts=(), rows=(), today=date(2026, 12, 9), weeks=3, zone=MELBOURNE):
    return plan_comparison.compare(
        list(revisions), list(workouts), list(rows), zone=zone, today=today, weeks=weeks
    )


# --------------------------------------------------------------------------- pure


def test_weeks_run_monday_to_sunday_newest_first_and_the_current_one_is_so_far():
    payload = compare(weeks=3)
    assert payload["schema_version"] == 1 and payload["zone"] == "Australia/Melbourne"
    weeks = payload["weeks"]
    assert [(w["start"], w["end"], w["complete"]) for w in weeks] == [
        ("2026-12-07", "2026-12-13", False),
        ("2026-11-30", "2026-12-06", True),
        ("2026-11-23", "2026-11-29", True),
    ]
    assert all(len(w["days"]) == 7 for w in weeks)
    assert [d["date"] for d in weeks[0]["days"]][0::6] == ["2026-12-07", "2026-12-13"]
    # A Sunday is the last day of its own week.
    assert compare(today=date(2026, 12, 13), weeks=1)["weeks"][0]["start"] == "2026-12-07"


@pytest.mark.parametrize("weeks", [0, 27, -1, True, 2.0])
def test_the_window_refuses_a_bad_week_count(weeks):
    with pytest.raises(ValueError):
        plan_comparison.window(date(2026, 12, 9), weeks)


def test_without_a_revision_there_is_no_plan():
    payload = compare(weeks=2)
    for week in payload["weeks"]:
        assert week["plan"] is None
        assert all(d["planned"] is None for d in week["days"])


def test_the_plan_in_force_at_monday_midnight_is_used_and_earlier_weeks_are_labelled():
    revisions = [
        revision("2026-11-25T09:00:00+11:00", PLAN_A),  # a Wednesday: from the next week on
        revision("2026-12-07T00:00:00+11:00", PLAN_B),  # exactly Monday 00:00 local
    ]
    current, previous, first = compare(revisions, weeks=3)["weeks"]
    assert current["plan"]["basis"] == "in_force"
    assert current["plan"]["saved_at"] == "2026-12-07T00:00:00+11:00"
    assert current["plan"]["sessions"] == {
        "cycle": {"count": 1, "minutes": 90},
        "swim": {"count": 1, "minutes": 30},
    }
    assert current["plan"]["rest_days"] == 5
    assert previous["plan"]["basis"] == "in_force"
    assert previous["plan"]["saved_at"] == "2026-11-25T09:00:00+11:00"
    # The week of 23 Nov began before the first revision: compared with it, and labelled.
    assert first["plan"]["basis"] == "earliest_saved"
    assert first["plan"]["sessions"] == {
        "run": {"count": 3, "minutes": 150},
        "strength": {"count": 1, "minutes": 45},
    }
    assert first["plan"]["rest_days"] == 3
    days = {d["date"]: d["planned"] for d in previous["days"]}
    assert days["2026-11-30"] == {"type": "run", "minutes": 50}
    assert days["2026-12-01"] == {"type": "rest", "minutes": None}


def test_a_cleared_plan_shows_no_plan_from_then_on():
    revisions = [
        revision("2026-11-20T08:00:00+11:00", PLAN_A, seeded=True),
        revision("2026-12-01T08:00:00+11:00", None),
    ]
    current, previous, first = compare(revisions, weeks=3)["weeks"]
    assert current["plan"] is None and all(d["planned"] is None for d in current["days"])
    assert previous["plan"]["basis"] == "in_force"  # cleared on a Tuesday, after Monday 00:00
    assert first["plan"]["basis"] == "in_force"


def test_monday_midnight_is_local_time_across_daylight_saving():
    # Melbourne leaves daylight saving on Sunday 5 April 2026: Monday 6 April 00:00 is +10:00,
    # 2026-04-05T14:00:00Z. A rule that kept +11:00 would put the edge at 13:00Z.
    today = date(2026, 4, 8)
    for saved_at, basis in (
        ("2026-04-05T13:30:00+00:00", "in_force"),
        ("2026-04-05T14:00:00+00:00", "in_force"),
        ("2026-04-05T14:00:01+00:00", "earliest_saved"),
    ):
        week = compare([revision(saved_at, PLAN_A)], today=today, weeks=1)["weeks"][0]
        assert week["start"] == "2026-04-06"
        assert week["plan"]["basis"] == basis, saved_at
    # Melbourne enters daylight saving on Sunday 4 October 2026: Monday 5 October is +11:00.
    week = compare(
        [revision("2026-10-04T13:00:00+00:00", PLAN_A)], today=date(2026, 10, 6), weeks=1
    )["weeks"][0]
    assert week["plan"]["basis"] == "in_force"
    week = compare(
        [revision("2026-10-04T13:00:01+00:00", PLAN_A)], today=date(2026, 10, 6), weeks=1
    )["weeks"][0]
    assert week["plan"]["basis"] == "earliest_saved"


def test_recorded_workouts_are_typed_and_summed_without_rounding():
    workouts = [
        workout("2026-12-08", "Outdoor Run", 2550, "1" * 32),
        workout("2026-12-08", "Indoor Walk", 1800, "2" * 32),
        workout("2026-12-10", "Traditional Strength Training", 2700, "3" * 32),
        workout("2026-12-11", "Synthetic Unknown Activity", None, "4" * 32),
        workout("2026-12-06", "Pool Swim", 600, "5" * 32),  # the week before
        workout("2026-11-29", "Pool Swim", 600, "7" * 32),  # before the window
        workout("2026-12-14", "Outdoor Run", 600, "6" * 32),  # after the window
    ]
    current, previous = compare(workouts=workouts, weeks=2)["weeks"]
    recorded = current["recorded"]
    assert recorded["state"] == "recorded"
    assert recorded["by_type"] == {
        "run": {"count": 1, "minutes": 42.5},
        "walk": {"count": 1, "minutes": 30},
        "strength": {"count": 1, "minutes": 45},
        # CR-FIX-1 (L1): a type whose minutes are all unknown has no minutes, not 0.
        "other": {"count": 1, "minutes": None},
    }
    assert recorded["total"] == {"count": 4, "minutes": 117.5}
    days = {d["date"]: d["recorded"] for d in current["days"]}
    assert days["2026-12-08"] == [
        {"type": "run", "minutes": 42.5, "ref": "1" * 32},
        {"type": "walk", "minutes": 30, "ref": "2" * 32},
    ]
    assert days["2026-12-11"] == [{"type": "other", "minutes": None, "ref": "4" * 32}]
    assert days["2026-12-07"] == []
    assert previous["recorded"]["by_type"] == {"swim": {"count": 1, "minutes": 10}}
    assert "6" * 32 not in json.dumps(current) and "7" * 32 not in json.dumps(previous)


def test_minutes_are_null_when_no_workout_of_a_type_has_a_duration():
    # CR-FIX-1 (L1): unknown is not zero. Mixed known and unknown sums the known ones.
    workouts = [
        workout("2026-12-08", "Synthetic Unknown Activity", None, "1" * 32),
        workout("2026-12-09", "Synthetic Unknown Activity", None, "2" * 32),
        workout("2026-12-10", "Outdoor Run", None, "3" * 32),
        workout("2026-12-11", "Outdoor Run", 1200, "4" * 32),
        workout("2026-12-01", "Pool Swim", None, "5" * 32),
    ]
    current, previous = compare(workouts=workouts, weeks=2)["weeks"]
    assert current["recorded"]["by_type"] == {
        "run": {"count": 2, "minutes": 20},
        "other": {"count": 2, "minutes": None},
    }
    assert current["recorded"]["total"] == {"count": 4, "minutes": 20}
    # Every workout of the week lacks a duration: the total minutes are unknown too.
    assert previous["recorded"]["by_type"] == {"swim": {"count": 1, "minutes": None}}
    assert previous["recorded"]["total"] == {"count": 1, "minutes": None}
    # A planned session without minutes is unknown as well, never 0.
    week = compare(
        [revision("2026-11-01T08:00:00+11:00", plan(mon=day("run"), tue=day("run", 30)))],
        weeks=1,
    )["weeks"][0]
    assert week["plan"]["sessions"] == {"run": {"count": 2, "minutes": 30}}
    only = plan(mon=day("run"))
    week = compare([revision("2026-11-01T08:00:00+11:00", only)], weeks=1)["weeks"][0]
    assert week["plan"]["sessions"] == {"run": {"count": 1, "minutes": None}}


def test_no_data_and_none_recorded_follow_the_health_page_rule():
    rows = [
        daily("2026-12-08", steps=0),  # a recorded zero is data
        daily("2026-12-01", sleep=6.5),
        daily("2026-11-24"),  # a day with nothing recorded
    ]
    workouts = [workout("2026-11-17", "Outdoor Run", 1200)]
    current, previous, older, oldest = compare(workouts=workouts, rows=rows, weeks=4)["weeks"]
    assert current["recorded"] == {
        "state": "none_recorded",
        "by_type": {},
        "total": {"count": 0, "minutes": 0},
    }
    assert previous["recorded"]["state"] == "none_recorded"
    # Missing is not zero: a week without data has no total.
    assert older["recorded"] == {"state": "no_data", "by_type": {}, "total": None}
    # A workout is data, whatever the daily totals say.
    assert oldest["recorded"]["state"] == "recorded"


def test_the_payload_has_no_judgement_words_and_no_scoring_fields():
    revisions = [revision("2026-11-01T08:00:00+11:00", PLAN_A)]
    workouts = [workout("2026-12-08", "Outdoor Run", 2550), workout("2026-12-09", "Yoga", 900)]
    payload = compare(revisions, workouts, [daily("2026-12-08", steps=8000)], weeks=26)
    text = json.dumps(payload).lower()
    for word in BANNED:
        assert re.search(rf"\b{re.escape(word)}\b", text) is None, word

    def keys(value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield key
                yield from keys(item)
        elif isinstance(value, list):
            for item in value:
                yield from keys(item)

    allowed = {"complete"}  # the "so far" marker of the current week (7.2)
    found = {key for key in keys(payload) if SCORING_KEYS.search(key) and key not in allowed}
    assert found == set()
    assert len(payload["weeks"]) == 26


def test_the_module_text_has_no_judgement_words():
    source = Path(plan_comparison.__file__).read_text(encoding="utf-8")
    strings = re.findall(r'"([^"\n]*)"', source)
    for word in BANNED:
        for value in strings:
            assert re.search(rf"\b{re.escape(word)}\b", value.lower()) is None, (word, value)


# --------------------------------------------------------------------------- route


class FixedProfile:
    def __init__(self, revisions=None, error: BaseException | None = None):
        self.revisions, self.error, self.calls = revisions or [], error, 0

    def plan_revisions(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.revisions


@pytest.fixture
def profile(tmp_path):
    home = tmp_path / "sync"
    return home, create_profile(home, "127.0.0.1/32", 8743)


@pytest.fixture
def home(profile):
    home, _ = profile
    store = SyncStore(home)
    store.save(
        "apple",
        upload(
            load("indoor-walk"),  # Sunday 1 March 2026, 18:00 in Melbourne
            shifted(load("strength"), "synthetic-strength-tuesday", 3),
        ),
    )
    return home


NOW = datetime(2026, 3, 4, 1, 0, tzinfo=UTC)  # Wednesday 4 March 2026 in Melbourne


def app_for(home, profile, *, clock=lambda: NOW, sync=None):
    app = FastAPI()
    app.include_router(
        training_routes.create_training_router(
            sync or SyncStore(home),
            TrainingPreferenceStore(home),
            tile_csp="default-src 'none'",
            profile=profile,
            clock=clock,
        )
    )
    return app


def get(app, query="timezone=Australia/Melbourne&weeks=3", **options):
    status, _, body = call(app, "GET", ROUTE, query=query, **options)
    return status, json.loads(body)


def test_the_route_compares_the_store_workouts_with_the_plan(home):
    profile = FixedProfile([revision("2026-02-20T10:00:00+11:00", PLAN_A)])
    status, payload = get(app_for(home, profile))
    assert status == 200
    current, previous, oldest = payload["weeks"]
    assert (current["start"], current["complete"]) == ("2026-03-02", False)
    assert current["recorded"]["by_type"] == {
        "strength": {"count": 1, "minutes": current["recorded"]["by_type"]["strength"]["minutes"]}
    }
    assert [d["date"] for d in current["days"] if d["recorded"]] == ["2026-03-03"]
    assert previous["start"] == "2026-02-23"
    assert previous["recorded"]["state"] == "recorded"
    assert [d["date"] for d in previous["days"] if d["recorded"]] == ["2026-03-01"]
    assert previous["plan"]["basis"] == "in_force"
    assert oldest["recorded"] == {"state": "no_data", "by_type": {}, "total": None}
    assert oldest["plan"]["basis"] == "earliest_saved"
    # The refs are the list's refs, so the page can link each workout to its detail.
    listed = {item["ref"] for item in SyncStore(home).list_workouts(None, 10)["workouts"]}
    refs = {r["ref"] for w in payload["weeks"] for d in w["days"] for r in d["recorded"]}
    assert refs == listed


def test_the_route_defaults_to_eight_weeks_and_reads_the_zone(home):
    status, payload = get(app_for(home, FixedProfile()), query="")
    assert status == 200 and payload["zone"] == "UTC" and len(payload["weeks"]) == 8
    # In Los Angeles the walk of 1 March 07:00 UTC is on Saturday 28 February.
    status, payload = get(
        app_for(home, FixedProfile()), query="timezone=America/Los_Angeles&weeks=2"
    )
    walk_days = [d["date"] for w in payload["weeks"] for d in w["days"] if d["recorded"]]
    assert "2026-02-28" in walk_days


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("weeks=0", training_routes.BAD_WEEKS),
        ("weeks=27", training_routes.BAD_WEEKS),
        ("weeks=08", training_routes.BAD_WEEKS),
        ("weeks=1e1", training_routes.BAD_WEEKS),
        ("weeks=%EF%BC%93", training_routes.BAD_WEEKS),
        ("weeks=", training_routes.BAD_WEEKS),
        ("weeks=2&weeks=3", training_routes.BAD_WEEKS),
        ("timezone=Mars/Olympus", training_routes.BAD_TIMEZONE),
    ],
)
def test_bad_queries_get_a_fixed_422(home, query, message):
    profile = FixedProfile()
    status, body = get(app_for(home, profile), query=query)
    assert (status, body) == (422, {"detail": message})
    assert "Olympus" not in json.dumps(body) and "1e1" not in json.dumps(body)
    assert profile.calls == 0


@pytest.mark.parametrize(
    "error", [UnreadablePlanRevision(), sqlite3.OperationalError("synthetic"), ValueError("x")]
)
def test_an_unreadable_revision_fails_closed(home, error):
    status, body = get(app_for(home, FixedProfile(error=error)))
    assert (status, body) == (503, {"detail": training_routes.UNAVAILABLE})


def test_the_route_is_owner_only(home):
    app = app_for(home, FixedProfile())
    status, _, _ = call(app, "GET", ROUTE, peer="192.0.2.10")
    assert status == 403
    status, _, _ = call(app, "GET", ROUTE, origin="http://example.org")
    assert status == 403


def test_without_a_profile_store_the_route_is_not_mounted(home):
    app = FastAPI()
    app.include_router(
        training_routes.create_training_router(
            SyncStore(home), TrainingPreferenceStore(home), tile_csp="default-src 'none'"
        )
    )
    assert call(app, "GET", ROUTE)[0] == 404


def test_the_owner_app_mounts_it_with_the_profile_store_and_its_revisions(home, profile):
    store = ProfileStore(home)
    store.update(lambda _profile: {"training_plan": PLAN_A})
    app = create_app(home, profile[1], owner=True)
    status, raw, body = call(app, "GET", ROUTE, query="timezone=Australia/Melbourne&weeks=1")
    assert status == 200
    payload = json.loads(body)
    week = payload["weeks"][0]
    # Saved now, after this Monday 00:00: compared with it and labelled.
    assert week["plan"]["basis"] in {"earliest_saved", "in_force"}
    assert week["plan"]["sessions"]["run"] == {"count": 3, "minutes": 150}
    headers = dict(raw)
    assert headers["cache-control"] == "no-store"
    assert headers["content-security-policy"].startswith("default-src 'none'")


def refs_of(payload: dict) -> set[str]:
    return {r["ref"] for w in payload["weeks"] for d in w["days"] for r in d["recorded"]}


def listed_refs(store) -> set[str]:
    return {item["ref"] for item in store.list_workouts(None, 100)["workouts"]}


def without_refs(response: tuple) -> tuple:
    status, payload = response
    copied = json.loads(json.dumps(payload))
    for week in copied["weeks"]:
        for entry in week["days"]:
            for item in entry["recorded"]:
                item.pop("ref")
    return status, copied


@pytest.mark.postgres
def test_postgres_gives_the_sqlite_payload(tmp_path, local_store):
    from api.localdb.profile_store import ProfileStore as PostgresProfileStore
    from api.localdb.sync_store import SyncStore as PostgresSyncStore

    # Both stores under the same store key, so the workout refs agree too.
    home = tmp_path / "parity"
    create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    (home / "records.sqlite3").unlink()
    SyncStore(home).initialize()
    originals = upload(
        load("indoor-walk"), shifted(load("strength"), "synthetic-strength-tuesday", 3)
    )
    SyncStore(home).save("apple", json.loads(json.dumps(originals)))
    pool = local_store.pool().open()
    try:
        postgres = PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY)
        postgres.save("apple", json.loads(json.dumps(originals)))
        fixed = FixedProfile([revision("2026-02-20T10:00:00+11:00", PLAN_A)])
        for query in ("timezone=Australia/Melbourne&weeks=3", "timezone=UTC&weeks=26", ""):
            sqlite_payload = get(app_for(home, fixed), query=query)
            postgres_payload = get(app_for(home, fixed, sync=postgres), query=query)
            # Workout refs are keyed per store; each one is that store's own list ref.
            assert without_refs(postgres_payload) == without_refs(sqlite_payload)
            assert refs_of(postgres_payload[1]) == listed_refs(postgres)
            assert refs_of(sqlite_payload[1]) == listed_refs(SyncStore(home))
            assert sqlite_payload[0] == 200

        # The PostgreSQL profile store's own revisions, dated by its clock.
        saved = datetime(2026, 2, 25, 3, 0, tzinfo=UTC)  # Wednesday 25 February, Melbourne
        profile = PostgresProfileStore(pool, clock=lambda: saved)
        profile.update(lambda _profile: {"training_plan": PLAN_A})
        status, payload = get(app_for(home, profile, sync=postgres))
        assert status == 200
        current, previous, _ = payload["weeks"]
        assert current["plan"]["basis"] == "in_force"
        assert previous["plan"]["basis"] == "earliest_saved"
        assert current["plan"]["sessions"]["run"] == {"count": 3, "minutes": 150}
    finally:
        pool.close()
