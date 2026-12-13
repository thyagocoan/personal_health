"""Exercise onboarding and at-rest profile storage using synthetic records."""

import json
import secrets
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from hmac import digest

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from test_personal_clinical import request

from api.personal_profile import (
    _KEY_PURPOSE,
    _RECORD_PURPOSE,
    GOAL_LIMITS,
    MAX_GOALS,
    ProfileStore,
    _profile_fields,
    create_profile_router,
    daily_goals,
    reference_age_band,
)

PATH = "/v1/profile"
FIXTURE = {
    "name": "Synthetic Profile",
    "dob": "1980-02-29",
    "location": "Synthetic City",
    "weight_kg": 81.5,
    "height_cm": 172,
}


def test_reference_age_band_changes_on_birthday():
    assert reference_age_band(None, date(2026, 5, 1)) is None
    assert reference_age_band("2027-05-01", date(2026, 5, 1)) is None
    assert reference_age_band("invalid", date(2026, 5, 1)) is None
    assert reference_age_band("2008-05-02", date(2026, 5, 1)) == "under_18"
    assert reference_age_band("2008-05-02", date(2026, 5, 2)) == "adult"
    assert reference_age_band("1961-05-02", date(2026, 5, 1)) == "adult"
    assert reference_age_band("1961-05-02", date(2026, 5, 2)) == "older_adult"
    assert reference_age_band("1960-02-29", date(2025, 2, 28)) == "adult"
    assert reference_age_band("1960-02-29", date(2025, 3, 1)) == "older_adult"


def app_for(home):
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    app = FastAPI()
    app.include_router(create_profile_router(home))
    return app


def test_profile_round_trips_encrypted_and_preserves_measurement_dates(tmp_path):
    app = app_for(tmp_path)
    assert json.loads(request(app, "GET", PATH, origin=None)[2]) == {"profile": None}

    status, _, body = request(app, "PUT", PATH, data=FIXTURE)
    assert status == 200
    original = json.loads(body)["profile"]
    assert {key: original[key] for key in FIXTURE} == FIXTURE
    assert original["weight_at"].endswith("+00:00")
    assert original["height_at"].endswith("+00:00")
    assert ProfileStore(tmp_path).get() == original
    assert json.loads(request(app, "PUT", PATH, data=FIXTURE)[2]) == {"profile": original}

    serialized = (tmp_path / "profile.sqlite3").read_bytes()
    for field in ("name", "dob", "location"):
        assert FIXTURE[field].encode() not in serialized
    assert b"weight_kg" not in serialized

    updated = {**FIXTURE, "name": "Updated synthetic profile", "height_cm": None}
    profile = json.loads(request(app, "PUT", PATH, data=updated)[2])["profile"]
    assert profile["name"] == updated["name"]
    assert profile["weight_at"] == original["weight_at"]
    assert profile["height_at"] is None

    assert json.loads(request(app, "PUT", PATH, data={})[2]) == {"profile": None}
    assert ProfileStore(tmp_path).get() is None


def test_daily_goals_round_trip_encrypted_and_allow_at_most_four(tmp_path):
    assert MAX_GOALS == 4
    app = app_for(tmp_path)
    goals = {
        "goal_steps": 9000,
        "goal_sleep_hours": 7.5,
        "goal_exercise_minutes": 30,
        "goal_active_energy_kcal": 600,
    }
    status, _, body = request(app, "PUT", PATH, data=goals)
    assert status == 200
    profile = json.loads(body)["profile"]
    assert {key: profile[key] for key in goals} == goals
    assert {"goal_" + metric for metric in GOAL_LIMITS} <= profile.keys()
    assert daily_goals(ProfileStore(tmp_path).get()) == {
        "steps": 9000,
        "sleep_hours": 7.5,
        "exercise_minutes": 30,
        "active_energy_kcal": 600,
    }
    assert b"goal_steps" not in (tmp_path / "profile.sqlite3").read_bytes()

    for fields in (
        {**goals, "goal_distance_km": 5},
        {"goal_steps": 0},
        {"goal_steps": True},
        {"goal_steps": "9000"},
        {"goal_sleep_hours": 24.5},
        {"goal_exercise_minutes": float("nan")},
        {"goal_cycling_km": 20},
    ):
        assert request(app, "PUT", PATH, data=fields)[0] == 422
    assert json.loads(request(app, "GET", PATH)[2])["profile"] == profile

    swapped = {
        "goal_distance_km": 5,
        "goal_sleep_hours": 7.5,
        "goal_exercise_minutes": 30,
        "goal_steps": 9000,
    }
    assert request(app, "PUT", PATH, data=swapped)[0] == 200
    assert daily_goals(ProfileStore(tmp_path).get()).keys() == {
        "exercise_minutes", "sleep_hours", "distance_km", "steps"
    }


def test_daily_goals_ignore_profiles_saved_before_goals_existed():
    assert daily_goals(None) == {}
    assert daily_goals({"name": "Synthetic Profile", "weight_kg": 80.0}) == {}
    assert daily_goals({"goal_steps": None, "goal_sleep_hours": "8", "goal_distance_km": -1}) == {}


ROUTINE = {
    day: {"day_type": "work", "wake": "07:00", "bed": "23:00"}
    for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
}


def test_profile_form_save_keeps_the_weekly_plan_and_day_goals(tmp_path):
    app = app_for(tmp_path)
    store = ProfileStore(tmp_path)
    # 0 is a "no goal" day goal; the form save keeps it like any other.
    plan = {
        "routine": ROUTINE,
        "day_goals": {"2026-12-14": {"steps": 9000.0}, "2026-12-15": {"exercise_minutes": 0.0}},
    }
    saved = store.update(lambda _: plan)
    assert {key: saved[key] for key in FIXTURE} == dict.fromkeys(FIXTURE)
    assert saved["training_plan"] is None

    profile = json.loads(request(app, "PUT", PATH, data=FIXTURE)[2])["profile"]
    assert profile["name"] == FIXTURE["name"]
    assert profile["routine"] == ROUTINE
    assert profile["day_goals"] == plan["day_goals"]

    # Clearing every profile field keeps the stored plan rather than deleting the record.
    cleared = json.loads(request(app, "PUT", PATH, data={})[2])["profile"]
    assert cleared["name"] is None and cleared["weight_at"] is None
    assert cleared["routine"] == ROUTINE
    assert store.get() == cleared

    # With nothing left at all, the record is removed as before.
    assert store.update(lambda _: {"routine": None, "day_goals": {}}) is None
    assert store.get() is None


def test_profiles_saved_before_the_weekly_plan_read_as_having_none(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = ProfileStore(tmp_path)
    old = {**FIXTURE, "weight_at": "2026-01-01T00:00:00+00:00", "height_at": None}
    cipher = AESGCM(digest((tmp_path / "store-key").read_bytes(), _KEY_PURPOSE, "sha256"))
    nonce = secrets.token_bytes(12)
    sealed = nonce + cipher.encrypt(nonce, json.dumps(old).encode(), _RECORD_PURPOSE)
    with closing(sqlite3.connect(tmp_path / "profile.sqlite3")) as connection, connection:
        connection.execute("INSERT INTO profile VALUES (1, ?)", (sealed,))

    assert store.get() == {**old, "routine": None, "training_plan": None, "day_goals": {}}
    updated = store.update(lambda _: {"routine": ROUTINE})
    assert {key: updated[key] for key in old} == old
    assert updated["routine"] == ROUTINE
    with pytest.raises(ValueError):
        store.update(lambda _: {"name": "Not a plan field"})
    assert store.get() == updated


def test_profile_reads_are_local_and_writes_require_matching_origin(tmp_path):
    app = app_for(tmp_path)
    forbidden = (
        {"peer": "192.0.2.10"},
        {"origin": "https://foreign.example.invalid"},
        {"headers": {"host": "foreign.example.invalid"}},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    )
    for overrides in forbidden:
        assert request(app, "GET", PATH, **overrides)[0] == 403
        assert request(app, "PUT", PATH, data=FIXTURE, **overrides)[0] == 403
    assert request(app, "PUT", PATH, data=FIXTURE, origin=None)[0] == 403


def test_invalid_profile_fields_are_rejected_without_saving(tmp_path):
    app = app_for(tmp_path)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for fields in (
        {"dob": tomorrow},
        {"dob": "1981-02-29"},
        {"dob": "1899-12-31"},
        {"dob": "0001-01-01"},
        {"name": "\ud800"},
        {"location": "s" * 161},
        {"weight_kg": True},
        {"weight_kg": -1},
        {"weight_kg": float("inf")},
        {"height_cm": 0},
        {"height_cm": "172"},
        {"weight_at": "2026-01-01"},
    ):
        assert request(app, "PUT", PATH, data=fields)[0] == 422
    assert request(app, "PUT", PATH, data=b'{"name":"' + b"x" * 4096 + b'"}')[0] == 413
    assert request(app, "PUT", PATH, data=FIXTURE, headers={"content-type": "text/plain"})[0] == 415
    assert json.loads(request(app, "GET", PATH)[2]) == {"profile": None}


def test_date_of_birth_is_accepted_from_1900_up_to_today(tmp_path):
    app = app_for(tmp_path)
    for dob in ("1900-01-01", date.today().isoformat()):
        status, _, body = request(app, "PUT", PATH, data={"dob": dob})
        assert status == 200 and json.loads(body)["profile"]["dob"] == dob


# --------------------------------------------------------------------------- plan revisions (EXT-14)

PLAN = {
    day: {"type": "run", "minutes": 30, "intensity": "easy"} if day in {"mon", "thu"}
    else {"type": "rest", "minutes": None, "intensity": None}
    for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
}
OTHER_PLAN = {**PLAN, "sat": {"type": "strength", "minutes": 45, "intensity": None}}


@pytest.fixture
def plan_store(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return ProfileStore(tmp_path)


def revision_rows(home) -> list[tuple]:
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection:
        return connection.execute("SELECT seq, data FROM training_plan_revision").fetchall()


def test_each_plan_save_or_clear_appends_a_revision(plan_store, tmp_path):
    assert plan_store.plan_revisions() == []
    plan_store.update(lambda _: {"training_plan": PLAN})
    plan_store.update(lambda _: {"training_plan": PLAN})  # unchanged: nothing new
    plan_store.update(lambda _: {"routine": ROUTINE})  # another plan field: nothing new
    plan_store.save(_profile_fields({"name": "Synthetic Profile"}))  # the form: nothing new
    plan_store.update(lambda _: {"training_plan": OTHER_PLAN})
    plan_store.update(lambda _: {"training_plan": None})
    revisions = plan_store.plan_revisions()
    assert [(item["plan"], item["seeded"]) for item in revisions] == [
        (PLAN, False),
        (OTHER_PLAN, False),
        (None, False),
    ]
    assert all(set(item) == {"saved_at", "plan", "seeded"} for item in revisions)
    stamps = [item["saved_at"] for item in revisions]
    assert stamps == sorted(stamps) and all(stamp.endswith("+00:00") for stamp in stamps)
    # Sealed: no plan text is readable in the file.
    raw = (tmp_path / "profile.sqlite3").read_bytes()
    assert b"strength" not in raw and b"saved_at" not in raw


def test_a_plan_saved_before_revisions_is_seeded_once(plan_store, tmp_path):
    plan_store.update(lambda _: {"training_plan": PLAN})
    with closing(sqlite3.connect(tmp_path / "profile.sqlite3")) as connection, connection:
        connection.execute("DELETE FROM training_plan_revision")  # as before EXT-14
    first = plan_store.plan_revisions()
    assert [(item["plan"], item["seeded"]) for item in first] == [(PLAN, True)]
    assert plan_store.plan_revisions() == first
    assert len(revision_rows(tmp_path)) == 1


def test_a_change_before_any_read_seeds_the_earlier_plan_first(plan_store, tmp_path):
    plan_store.update(lambda _: {"training_plan": PLAN})
    with closing(sqlite3.connect(tmp_path / "profile.sqlite3")) as connection, connection:
        connection.execute("DELETE FROM training_plan_revision")
    plan_store.update(lambda _: {"training_plan": OTHER_PLAN})
    revisions = plan_store.plan_revisions()
    assert [(item["plan"], item["seeded"]) for item in revisions] == [
        (PLAN, True),
        (OTHER_PLAN, False),
    ]
    assert revisions[0]["saved_at"] == revisions[1]["saved_at"]


def test_revisions_go_with_the_profile_and_with_a_failed_update(plan_store, tmp_path):
    plan_store.update(lambda _: {"training_plan": PLAN})

    def refuse(_profile):
        raise ValueError("synthetic refusal")

    with pytest.raises(ValueError):
        plan_store.update(refuse)
    assert len(revision_rows(tmp_path)) == 1
    # Clearing the last plan field deletes the profile, and its revisions with it.
    assert plan_store.update(lambda _: {"training_plan": None}) is None
    assert revision_rows(tmp_path) == [] and plan_store.plan_revisions() == []
    plan_store.update(lambda _: {"training_plan": PLAN})
    assert plan_store.save(_profile_fields({})) is not None  # the plan keeps the profile
    assert len(revision_rows(tmp_path)) == 1
    plan_store.update(lambda _: {"training_plan": None, "routine": None})
    assert revision_rows(tmp_path) == []


def test_an_unreadable_revision_fails_closed(plan_store, tmp_path):
    from cryptography.exceptions import InvalidTag

    from api.personal_profile import UnreadablePlanRevision

    plan_store.update(lambda _: {"training_plan": PLAN})
    plan_store.update(lambda _: {"training_plan": OTHER_PLAN})
    with closing(sqlite3.connect(tmp_path / "profile.sqlite3")) as connection, connection:
        (data,) = connection.execute(
            "SELECT data FROM training_plan_revision WHERE seq = 1"
        ).fetchone()
        connection.execute("UPDATE training_plan_revision SET data = ? WHERE seq = 2", (data,))
    with pytest.raises(UnreadablePlanRevision) as caught:
        plan_store.plan_revisions()
    assert isinstance(caught.value, InvalidTag)
