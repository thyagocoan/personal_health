"""NUT-08: owner-only nutrition routes (NUTRITION_AND_CALENDAR.md 3, 4.1, 4.2, 5.1, 5.2).

Synthetic data only: a fake food library (or the tiny synthetic library built by the NUT-02
tests), the real SQLite planning store in a temporary profile, and fakes for the sync, medicines
and profile stores. No network, no owner data and no model.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from test_food_library import built, setup, tool  # noqa: F401 - fixtures for the real library
from test_nutrition_plan import WORK_WEEK, Library, food, profile, register, training
from test_personal_clinical import request

from api import food_library as library_module
from api import nutrition_plan as rules
from api import nutrition_routes as routes
from api.food_library import FoodLibraryError, FoodQueryError
from api.localdb.contracts import (
    SCHEMA_BEHIND,
    STARTING,
    LocalStorageUnavailable,
    StorageFailure,
)
from api.planning_store import PlanningStore, UnreadablePlanning

CHECKOUT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)  # a Friday
TODAY = NOW.date()
WEEK = date(2026, 12, 14)  # the next Monday
ORIGIN = "http://127.0.0.1:3110"
CANARY = "synthetic-canary-41c9"

GRAIN = food(
    "afcd:2025-12:F001",
    name="Example grain dish",
    group="Cereal products",
    basis="rule:grains",
    kcal=200.0,
    protein=10.0,
    carb=25.0,
    fat=6.0,
)
MILKY = food(
    "afcd:2025-12:F002",
    name="Example milk drink",
    group="Milk products",
    basis="rule:dairy",
    contains=("milk",),
    kcal=60.0,
)
SUPPLEMENT = food(
    "afcd:2025-12:F003", name="Example supplement", group="Dietary supplements", supplement=True
)
MIXED = food("afcd:2025-12:F004", name="Example mixed dish", group="Mixed dishes", unclassified=True)
FRUIT = food(
    "afcd:2025-12:F005", name="Example fruit", group="Fruit products", basis="rule:fruit", kcal=50.0
)
UNKNOWN_REF = "afcd:2025-12:F999"


class FakeLibrary(Library):
    """`Library` from the NUT-06 tests plus the search, group and attribution methods."""

    def __init__(self, *records, fail_conflicts: Exception | None = None):
        super().__init__(*records)
        self.meta = {"build_id": "20261211T000000Z"}
        self.fail_conflicts = fail_conflicts

    def conflicts(self, food_ref, allergens):
        if self.fail_conflicts is not None:
            raise self.fail_conflicts
        return super().conflicts(food_ref, allergens)

    def search(self, query, *, limit=20, include_supplements=False):
        tokens = query.lower().split() if isinstance(query, str) else []
        if not tokens or len(query) > 80:
            raise FoodQueryError("query is empty")
        found = [
            record
            for record in self.records.values()
            if all(token in record["name"].lower() for token in tokens)
            and (include_supplements or not record["is_supplement"])
        ]
        return [
            {
                "food_ref": record["food_ref"],
                "name": record["name"],
                "source": "afcd",
                "food_group": record["food_group"],
                "is_supplement": record["is_supplement"],
                "allergen_status": record["allergens"]["status"],
                "allergen_notices": library_module.allergen_notices(),
            }
            for record in found[:limit]
        ]

    def groups(self):
        return sorted({record["food_group"] for record in self.records.values()})

    def sources(self):
        return [{"source": "afcd", "version": "2025-12", "attribution": "Synthetic attribution"}]

    def info(self):
        return {"build_id": self.meta["build_id"], "foods": {"afcd": len(self.records)}}


class FakeHistory:
    def __init__(self, days=28, active=500, basal=1600):
        self.days, self.active, self.basal = days, active, basal
        self.fail = None
        self.calls = []

    def daily_history(self, zone, first, last):
        self.calls.append((str(zone), first, last))
        if self.fail is not None:
            raise self.fail
        rows = []
        for offset in range((last - first).days + 1):
            day = last - timedelta(days=offset)
            recorded = offset < self.days
            rows.append(
                {
                    "day": day.isoformat(),
                    "active_energy_kcal": self.active if recorded else None,
                    "basal_energy_kcal": self.basal if recorded else None,
                }
            )
        return sorted(rows, key=lambda row: row["day"])


class FakeMedicines:
    def __init__(self, any_current=False):
        self.any_current = any_current
        self.fail = None
        self.calls = []

    def listed_summary(self, today):
        self.calls.append(today)
        if self.fail is not None:
            raise self.fail
        return {"current": int(self.any_current), "any_current": self.any_current}


class FakeProfile:
    def __init__(self, routine=WORK_WEEK, training_plan=None):
        self.value = {"routine": routine, "training_plan": training_plan}

    def get(self):
        return self.value


class Failing:
    """A store whose every method raises `error`."""

    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def fail(*_args, **_kwargs):
            raise self.error

        return fail


class Env:
    def __init__(self, home, *, library="default", medicines=None, history=None, sources=None):
        (home / "store-key").write_bytes(bytes(range(32)))
        self.store = PlanningStore(home, now=lambda: NOW)
        self.library = (
            FakeLibrary(GRAIN, MILKY, SUPPLEMENT, MIXED, FRUIT) if library == "default" else library
        )
        self.history = history or FakeHistory()
        self.medicines = medicines if medicines is not None else FakeMedicines()
        self.profile_store = FakeProfile()
        self.sources = sources or (lambda: register(False))
        self.app = None

    def build(self, planning=None, library=...):
        provider = (lambda: self.library) if library is ... else library
        app = FastAPI()
        app.include_router(
            routes.create_nutrition_router(
                planning or self.store,
                provider,
                self.history,
                self.medicines,
                self.profile_store,
                clock=lambda: NOW,
                sources=self.sources,
            )
        )
        self.app = app
        return app

    def call(self, method, path, body=None, *, query=None, origin=ORIGIN, **options):
        app = self.app or self.build()
        data = b"" if body is None else json.dumps(body).encode()
        status, headers, raw = request(
            app, method, path, query=query, data=data, origin=origin, **options
        )
        headers = {key.decode(): value.decode() for key, value in headers.items()}
        # Every answer, success or refusal, is no-store.
        assert headers.get("cache-control") == "no-store", (method, path, status)
        return status, headers, json.loads(raw) if raw else None

    def get(self, path, **options):
        return self.call("GET", path, **options)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def meal(day, slot, *items, start=None, label=None):
    entry = {
        "day": day.isoformat(),
        "slot": slot,
        "items": [{"food_ref": ref, "grams": grams} for ref, grams in items],
    }
    if start is not None:
        entry["start_local"] = start
    if label is not None:
        entry["label"] = label
    return entry


def save_profile(env, revision=0, **extra):
    return env.call("PUT", routes.PROFILE_ROUTE, {"profile": profile(**extra), "revision": revision})


def save_targets(env, current=0, energy=2000, **extra):
    body = {"energy_kcal": energy, "current_version": current, **extra}
    return env.call("POST", routes.TARGETS_ROUTE, body)


def plan_path(plan_id, suffix=""):
    return f"{routes.PREFIX}/plans/{plan_id}{suffix}"


def draft(env, meals=None):
    meals = meals or [
        meal(WEEK, "lunch", (GRAIN["food_ref"], 500)),
        meal(WEEK, "dinner", (GRAIN["food_ref"], 500)),
    ]
    status, _, body = env.call(
        "POST", routes.PLANS_ROUTE, {"week_start": WEEK.isoformat(), "meals": meals}
    )
    assert status == 200, body
    return body["plan"]


def solved(env, plan):
    status, _, body = env.call(
        "POST", plan_path(plan["plan_id"], "/solve"), {"version": plan["version"]}
    )
    assert status == 200, body
    return body


def ready_plan(env, **profile_extra):
    """A saved profile, targets of 2,000 kcal and a solved, acceptable draft."""
    assert save_profile(env, **profile_extra)[0] == 200
    assert save_targets(env, clinician_confirmed=True)[0] == 200
    return solved(env, draft(env))["plan"]


# --------------------------------------------------------------------------- profile


def test_profile_starts_empty_with_options_notices_and_library_state(env):
    status, _, body = env.get(routes.PROFILE_ROUTE)
    assert status == 200
    assert body["profile"] is None and body["revision"] == 0
    assert body["options"]["allergens"][0] == "peanut"
    assert body["options"]["slot_keys"] == ["breakfast", "snack_1", "lunch", "snack_2", "dinner",
                                            "snack_3"]
    assert set(body["notices"]) == {
        "scope", "cross_contact", "generic_name", "plan_filter", "pattern", "intolerance"
    }
    assert set(body["labels"]) == {"contains", "none_known", "uncertain"}
    assert body["food_library"] == "ready"


def test_profile_save_round_trips_and_names_excluded_foods(env):
    status, _, body = save_profile(
        env, excluded_food_refs=[FRUIT["food_ref"]], excluded_groups=["cereal PRODUCTS"]
    )
    assert status == 200, body
    assert body["profile"]["revision"] == 1 and body["needs_review"] == []
    # The group is stored with the library's own spelling.
    assert body["profile"]["excluded_groups"] == ["Cereal products"]
    status, _, read = env.get(routes.PROFILE_ROUTE)
    assert read["revision"] == 1
    assert read["excluded_foods"] == [{"food_ref": FRUIT["food_ref"], "name": "Example fruit"}]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"excluded_groups": [CANARY]}, routes.BAD_EXCLUDED_GROUP),
        ({"excluded_food_refs": [UNKNOWN_REF]}, routes.BAD_EXCLUDED_FOOD),
        (
            {"excluded_food_refs": [CANARY]},
            "Exclude up to 500 foods from the food library, each listed once",
        ),
        ({"allergens": [CANARY]}, "Choose allergens from the list, each once"),
        (
            {"pattern": CANARY},
            "Choose an eating pattern: omnivore, pescatarian, vegetarian or vegan",
        ),
    ],
)
def test_profile_fields_come_only_from_closed_sets_and_the_library(env, extra, message):
    status, _, body = save_profile(env, **extra)
    assert (status, body) == (422, {"detail": message})
    assert CANARY not in json.dumps(body)
    assert env.store.profile() is None


@pytest.mark.parametrize(
    "body",
    [
        {"profile": profile()},
        {"revision": 0},
        {"profile": profile(), "revision": -1},
        {"profile": profile(), "revision": True},
        {"profile": profile(), "revision": 0, "extra": CANARY},
        [1, 2],
    ],
)
def test_profile_body_shape_is_a_fixed_422(env, body):
    status, _, answer = env.call("PUT", routes.PROFILE_ROUTE, body)
    assert status == 422
    assert answer["detail"] in {routes.BAD_PROFILE_BODY, routes.BAD_REVISION, routes.BAD_JSON}


def test_profile_revision_conflict_is_409(env):
    assert save_profile(env)[0] == 200
    status, _, body = save_profile(env, revision=0)
    assert (status, body) == (409, routes.CONFLICT_BODY)


def test_profile_save_moves_a_failing_accepted_plan_to_needs_review(env):
    plan = ready_plan(env)
    status, _, body = env.call(
        "POST", plan_path(plan["plan_id"], "/accept"), {"version": plan["version"]}
    )
    assert status == 200, body
    # A new exclusion of the planned food: the accepted plan is re-checked in the same request.
    status, _, body = save_profile(env, revision=1, excluded_food_refs=[GRAIN["food_ref"]])
    assert status == 200, body
    assert body["needs_review"] == [
        {"plan_id": plan["plan_id"], "version": plan["version"], "review_codes": ["excluded_food"]}
    ]
    status, _, read = env.get(plan_path(plan["plan_id"]))
    assert read["plan"]["state"] == "needs_review"
    assert read["needs_review"]["codes"] == ["excluded_food"]
    assert read["needs_review"]["text"] == rules.needs_review_text(
        [{"food_name": "Example grain dish"}]
    )
    assert read["acceptance"]["acceptable"] is False
    assert "needs_review" in read["acceptance"]["codes"]


def test_a_needs_review_plan_cannot_be_accepted(env):
    plan = ready_plan(env)
    assert save_profile(env, revision=1, allergens=[], excluded_food_refs=[GRAIN["food_ref"]])[
        0
    ] == 200
    status, _, body = env.call(
        "POST",
        plan_path(plan["plan_id"], "/accept"),
        {"version": plan["version"], "clinician_confirmed": True},
    )
    assert status == 422
    assert body["code"] == "not_acceptable" and "needs_review" in body["codes"]
    assert env.store.plan(plan["plan_id"], None)["state"] == "needs_review"


def test_a_recheck_that_cannot_complete_refuses_the_save_and_changes_nothing(tmp_path):
    env = Env(tmp_path)
    plan = ready_plan(env)
    env.library.fail_conflicts = sqlite3.OperationalError(CANARY)
    status, _, body = save_profile(env, revision=1, allergens=["milk"])
    assert (status, body) == (503, {"detail": routes.RECHECK_FAILED, "code": "recheck_failed"})
    assert env.store.profile()["revision"] == 1 and env.store.profile()["allergens"] == []
    assert env.store.plan(plan["plan_id"], None)["state"] == "draft"


def test_without_a_library_a_filter_change_with_open_plans_is_refused(tmp_path):
    env = Env(tmp_path)
    plan = ready_plan(env)
    env.library = None
    env.build()
    status, _, body = save_profile(env, revision=1, allergens=["milk"])
    assert status == 409 and body["code"] == "food_library_not_built"
    assert env.store.profile()["allergens"] == []
    # Unchanged filters need no re-check, so other fields can still be saved.
    status, _, body = save_profile(env, revision=1, calendar_privacy="standard")
    assert status == 200, body
    assert env.store.plan(plan["plan_id"], None)["state"] == "draft"
    # Excluded entries stored earlier can be kept, new ones cannot be checked.
    status, _, body = save_profile(env, revision=2, excluded_groups=["Fruit products"])
    assert status == 422 and body["detail"] == routes.BAD_EXCLUDED_GROUP


# --------------------------------------------------------------------------- bounds


def test_bounds_show_sources_baseline_and_estimate_note(env):
    status, _, body = env.get(routes.BOUNDS_ROUTE, query={"timezone": "Australia/Melbourne"})
    assert status == 200
    assert body["baseline"]["app_limit"]["low"] == 1890
    assert body["baseline"]["floor"]["value"] == 1600
    assert body["bounds"]["ranges"]["energy_kcal"]["owner"] == {"low": 1890, "high": 2310}
    assert body["estimate_note"] == routes.ESTIMATE_NOTE
    assert body["clinician_records"] == []
    # The 28 complete days before today in the reporting zone.
    assert env.history.calls[-1] == (
        "Australia/Melbourne", date(2026, 11, 13), date(2026, 12, 10)
    )


def test_amdr_is_a_bound_only_while_the_register_says_usable(tmp_path):
    flag = {"usable": False}
    env = Env(tmp_path, sources=lambda: register(flag["usable"]))
    assert env.get(routes.BOUNDS_ROUTE)[2]["bounds"]["reference"] == {}
    flag["usable"] = True
    reference = env.get(routes.BOUNDS_ROUTE)[2]["bounds"]["reference"]
    assert reference["protein_pct"]["label"] == "NHMRC population range for adults (AMDR)"


def test_clinician_bound_set_and_delete(env):
    path = f"{routes.PREFIX}/bounds/energy_kcal"
    status, _, body = env.call("PUT", path, {"low": 1700, "source_label": "Example clinic",
                                             "revision": 0})
    assert status == 200, body
    assert body["bound"]["source"] == "clinician" and body["bound"]["revision"] == 1
    bounds = env.get(routes.BOUNDS_ROUTE)[2]
    assert bounds["bounds"]["clinician"]["energy_kcal"]["label"] == (
        "Entered by you from your clinician on 11 Dec 2026"
    )
    assert env.call("PUT", path, {"low": 1700, "revision": 0})[:3:2] == (
        409,
        routes.CONFLICT_BODY,
    )
    assert env.call("DELETE", path, query={"revision": "2"})[0] == 409
    assert env.call("DELETE", path, query={"revision": "1"})[0] == 204
    assert env.call("DELETE", path, query={"revision": "1"})[0] == 404


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        (f"{routes.PREFIX}/bounds/{CANARY}", {"low": 1, "revision": 0}, 404),
        (f"{routes.PREFIX}/bounds/energy_kcal", {"low": 1}, 422),
        (f"{routes.PREFIX}/bounds/energy_kcal", {"low": 5, "high": 1, "revision": 0}, 422),
        (f"{routes.PREFIX}/bounds/energy_kcal", {"low": 1, "x": CANARY, "revision": 0}, 422),
    ],
)
def test_bad_bounds_are_fixed_refusals(env, path, body, status):
    answer = env.call("PUT", path, body)
    assert answer[0] == status
    assert CANARY not in json.dumps(answer[2])


# --------------------------------------------------------------------------- targets (N-1)


def test_owner_targets_inside_the_bounds_are_saved_with_history(env):
    status, _, body = save_targets(env, energy=2000, protein_g=100)
    assert status == 200, body
    assert body["targets"]["version"] == 1 and body["targets"]["origin"] == "owner"
    assert body["banner"]["kind"] == "not_adjusted"
    assert save_targets(env, current=1, energy=2100)[0] == 200
    status, _, current = env.get(routes.TARGETS_ROUTE)
    assert current["current"]["version"] == 2
    assert current["banner"]["text"] == routes.BANNER_TEXTS["not_adjusted"]
    history = env.get(routes.TARGET_HISTORY_ROUTE)[2]["versions"]
    assert [entry["energy_kcal"] for entry in history] == [2000, 2100]
    assert save_targets(env, current=1)[:3:2] == (409, routes.CONFLICT_BODY)


def test_owner_energy_outside_the_app_limit_is_refused_with_the_n1_text(env):
    status, _, body = save_targets(env, energy=1700)
    assert status == 422
    assert body["code"] == "targets_refused"
    assert body["refused"] == {"energy_kcal": ["outside_bounds"]}
    assert body["messages"] == [routes.TARGET_TEXTS["outside_bounds"]]
    assert env.store.targets() is None


def test_a_wider_clinician_bound_lets_owner_targets_past_the_app_limit(env):
    path = f"{routes.PREFIX}/bounds/energy_kcal"
    assert env.call("PUT", path, {"low": 1650, "revision": 0})[0] == 200
    assert save_targets(env, energy=1700)[0] == 200


def test_no_clinician_bound_lifts_the_energy_floor(env):
    path = f"{routes.PREFIX}/bounds/energy_kcal"
    assert env.call("PUT", path, {"low": 1000, "revision": 0})[0] == 200
    status, _, body = save_targets(env, energy=1500)
    assert status == 422
    assert body["refused"] == {"energy_kcal": ["below_floor"]}
    assert body["messages"] == [routes.TARGET_TEXTS["below_floor"]]


def test_without_recorded_days_no_energy_target_but_others_save(tmp_path):
    env = Env(tmp_path, history=FakeHistory(days=5))
    status, _, body = save_targets(env, energy=2000)
    assert status == 422
    assert body["messages"] == ["Not enough recorded days."]
    assert body["requirement"] == RECORDED_DAYS_REQUIREMENT
    assert env.get(routes.BOUNDS_ROUTE)[2]["baseline"]["requirement"] == (
        RECORDED_DAYS_REQUIREMENT
    )
    status, _, body = env.call(
        "POST", routes.TARGETS_ROUTE, {"protein_g": 100, "current_version": 0}
    )
    assert status == 200, body


RECORDED_DAYS_REQUIREMENT = (
    "At least 14 of the last 28 days need resting energy (and active energy for the app limit) "
    "from Apple Health."
)


def test_a_plan_without_recorded_days_carries_the_detail_beside_the_pinned_sentence(env):
    """NUT-11 N3: "Not enough recorded days." is unchanged; its context is a separate field."""
    plan = ready_plan(env)
    # The baseline always carries the requirement (the page reads `baseline.requirement`).
    assert env.get(routes.BOUNDS_ROUTE)[2]["baseline"]["requirement"] == (
        RECORDED_DAYS_REQUIREMENT
    )
    env.history.days = 5  # the floor can no longer be computed
    acceptance = env.get(plan_path(plan["plan_id"]))[2]["acceptance"]
    assert acceptance["codes"] == ["energy_floor_unavailable"]
    assert acceptance["messages"] == ["Not enough recorded days."]
    assert acceptance["requirement"] == RECORDED_DAYS_REQUIREMENT
    status, _, body = env.call(
        "POST", plan_path(plan["plan_id"], "/accept"), {"version": plan["version"]}
    )
    assert status == 422
    assert body["detail"] == "Not enough recorded days."
    assert body["requirement"] == RECORDED_DAYS_REQUIREMENT


@pytest.mark.parametrize(
    "body",
    [
        {"energy_kcal": 2000},
        {"energy_kcal": 2000, "current_version": 0, "origin": "proposal"},
        {"energy_kcal": 2000, "current_version": 0, "proposal_id": "0" * 32},
        {"energy_kcal": 2000, "current_version": 0, "clinician_confirmed": "yes"},
        {"energy_kcal": "2000", "current_version": 0},
        {"current_version": 0},
        {"energy_kcal": 2000, "current_version": 0, "limits": [CANARY]},
    ],
)
def test_bad_target_bodies_are_fixed_422s(env, body):
    status, _, answer = env.call("POST", routes.TARGETS_ROUTE, body)
    assert status == 422
    assert CANARY not in json.dumps(answer)
    assert env.store.targets() is None


# --------------------------------------------------------------------------- banner (N-4, L3)


@pytest.mark.parametrize(
    ("flag", "medicines", "kind", "list_state"),
    [
        ("not_said", FakeMedicines(False), "not_adjusted", "readable"),
        ("no", FakeMedicines(False), "not_adjusted", "readable"),
        ("yes", FakeMedicines(False), "medicines_or_condition", "readable"),
        ("no", FakeMedicines(True), "medicines_or_condition", "readable"),
    ],
)
def test_banner_from_the_flag_and_the_medicines_list(tmp_path, flag, medicines, kind, list_state):
    env = Env(tmp_path, medicines=medicines)
    assert save_profile(env, clinician_flag=flag)[0] == 200
    banner = env.get(routes.TARGETS_ROUTE)[2]["banner"]
    assert banner["kind"] == kind and banner["medicines_list"] == list_state
    assert banner["text"] == routes.BANNER_TEXTS[kind]
    assert banner["confirmation_required"] is (kind == "medicines_or_condition")
    assert medicines.calls == [TODAY]


@pytest.mark.parametrize(
    "error",
    [
        LocalStorageUnavailable(STARTING),
        LocalStorageUnavailable(SCHEMA_BEHIND),
        sqlite3.OperationalError(CANARY),
        RuntimeError(CANARY),
    ],
)
def test_an_unreadable_medicines_list_counts_as_listed(tmp_path, error):
    medicines = FakeMedicines(False)
    medicines.fail = error
    env = Env(tmp_path, medicines=medicines)
    assert save_profile(env, clinician_flag="no")[0] == 200
    status, _, body = env.get(routes.TARGETS_ROUTE)
    assert status == 200
    assert body["banner"]["kind"] == "medicines_or_condition"
    assert body["banner"]["medicines_list"] == "unreadable"
    assert CANARY not in json.dumps(body)


def test_a_summary_of_the_wrong_shape_counts_as_listed(tmp_path):
    medicines = FakeMedicines(False)
    medicines.listed_summary = lambda today: {"any_current": "no"}
    env = Env(tmp_path, medicines=medicines)
    assert env.get(routes.TARGETS_ROUTE)[2]["banner"]["kind"] == "medicines_or_condition"


def test_no_medicines_store_counts_as_listed(tmp_path):
    env = Env(tmp_path)
    env.medicines = None
    env.build()
    assert env.get(routes.TARGETS_ROUTE)[2]["banner"]["medicines_list"] == "unreadable"


def test_targets_need_the_confirmation_while_the_stricter_banner_applies(tmp_path):
    env = Env(tmp_path, medicines=FakeMedicines(True))
    status, _, body = save_targets(env)
    assert (status, body["code"]) == (422, "clinician_confirmation_required")
    assert body["detail"] == routes.CONFIRMATION_REQUIRED
    assert env.store.targets() is None
    status, _, body = save_targets(env, clinician_confirmed=True)
    assert status == 200 and body["targets"]["clinician_confirmed"] is True


def test_plan_acceptance_needs_the_confirmation_while_the_stricter_banner_applies(tmp_path):
    env = Env(tmp_path)
    plan = ready_plan(env, clinician_flag="yes")
    path = plan_path(plan["plan_id"], "/accept")
    status, _, body = env.call("POST", path, {"version": plan["version"]})
    assert (status, body["code"]) == (422, "clinician_confirmation_required")
    assert env.get(plan_path(plan["plan_id"]))[2]["acceptance"][
        "clinician_confirmation_required"
    ] is True
    status, _, body = env.call(
        "POST", path, {"version": plan["version"], "clinician_confirmed": True}
    )
    assert status == 200 and body["plan"]["clinician_confirmed"] is True


def test_the_first_ai_plan_acceptance_needs_the_confirmation_whatever_the_flag(tmp_path):
    env = Env(tmp_path)
    assert save_profile(env, clinician_flag="no")[0] == 200
    assert save_targets(env)[0] == 200
    owner_plan = draft(env)

    def ai_plan(week):
        stored = env.store.plan(owner_plan["plan_id"], None)
        fields = {
            "week_start": week.isoformat(),
            "target_version": 1,
            "food_build": "20261211T000000Z",
            "created_by": "ai",
            "model": "example/model-a",
            "prompt_version": "nutrition_plan_v1",
            "share_id": "share-1",
            "solver": None,
            "meals": [
                {**meal, "day": (week + (date.fromisoformat(meal["day"]) - WEEK)).isoformat()}
                for meal in stored["meals"]
            ],
        }
        created = env.store.create_plan(fields)
        return solved(env, created)["plan"]

    first = ai_plan(WEEK)
    path = plan_path(first["plan_id"], "/accept")
    status, _, body = env.call("POST", path, {"version": first["version"]})
    assert (status, body["code"]) == (422, "clinician_confirmation_required")
    status, _, body = env.call(
        "POST", path, {"version": first["version"], "clinician_confirmed": True}
    )
    assert status == 200, body
    later = ai_plan(WEEK + timedelta(days=7))
    status, _, body = env.call(
        "POST", plan_path(later["plan_id"], "/accept"), {"version": later["version"]}
    )
    assert status == 200, body


# --------------------------------------------------------------------------- plans


def test_draft_takes_names_and_snapshots_from_the_library_and_times_from_placement(env):
    assert save_profile(env)[0] == 200
    plan = draft(
        env,
        [
            meal(WEEK, "lunch", (GRAIN["food_ref"], 150), label="Example label"),
            meal(WEEK, "dinner", (FRUIT["food_ref"], 100), start="19:15"),
        ],
    )
    assert plan["version"] == 1 and plan["state"] == "draft" and plan["created_by"] == "owner"
    assert plan["food_build"] == "20261211T000000Z" and plan["target_version"] is None
    lunch, dinner = plan["meals"]
    assert (lunch["start_local"], lunch["timing_basis"]) == ("12:30", "schedule")
    assert (dinner["start_local"], dinner["timing_basis"]) == ("19:15", "owner")
    assert lunch["items"][0]["food_name"] == "Example grain dish"
    assert lunch["items"][0]["nutrients"]["energy_kcal"] == {"amount": "300", "state": "known"}
    assert lunch["label"] == "Example label"


def test_draft_meals_are_moved_around_a_timed_session(env):
    env.profile_store = FakeProfile(
        training_plan=training(mon={"type": "run", "minutes": 60, "start_time": "12:00"})
    )
    env.build()
    assert save_profile(env)[0] == 200
    plan = draft(env, [meal(WEEK, "lunch", (GRAIN["food_ref"], 150))])
    (lunch,) = plan["meals"]
    assert lunch["timing_basis"] == "moved_for_training"
    placement = env.get(routes.PLACEMENT_ROUTE, query={"week_start": WEEK.isoformat()})[2]
    assert placement["week_start"] == WEEK.isoformat() and len(placement["days"]) == 7
    assert placement["days"][0]["window"]["label"] == "your spacing setting"


def test_placement_defaults_to_this_week_and_needs_a_monday(env):
    status, _, body = env.get(routes.PLACEMENT_ROUTE)
    assert status == 200 and body["week_start"] == "2026-12-07"
    assert body["profile_saved"] is False
    status, _, body = env.get(routes.PLACEMENT_ROUTE, query={"week_start": "2026-12-15"})
    assert (status, body) == (422, {"detail": routes.BAD_WEEK})


@pytest.mark.parametrize(
    ("meals", "detail"),
    [
        ([meal(WEEK, "lunch", (UNKNOWN_REF, 100))], routes.BAD_PLAN_FOOD),
        ([meal(WEEK, "lunch", (CANARY, 100))], routes.BAD_PLAN_FOOD),
        ([meal(WEEK, "lunch", (GRAIN["food_ref"], 4))], routes.BAD_PLAN_FOOD),
        ([meal(WEEK, "lunch", (GRAIN["food_ref"], 601))], routes.BAD_PLAN_FOOD),
        (
            [{"day": WEEK.isoformat(), "slot": "lunch",
              "items": [{"food_ref": GRAIN["food_ref"], "grams": 100, "food_name": CANARY}]}],
            routes.BAD_PLAN_FOOD,
        ),
        (
            [{"day": WEEK.isoformat(), "slot": "lunch", "timing_basis": "moved_for_training",
              "items": [{"food_ref": GRAIN["food_ref"], "grams": 100}]}],
            routes.BAD_MEALS,
        ),
        ([{"day": WEEK.isoformat(), "slot": ["lunch"], "items": []}], routes.BAD_MEALS),
        ([meal(WEEK, "snack_2", (GRAIN["food_ref"], 100))], routes.MEAL_TIME_NEEDED),
        ([meal(WEEK, "lunch", (GRAIN["food_ref"], 100), start="25:00")], routes.BAD_MEALS),
    ],
)
def test_plan_foods_come_only_from_the_library(env, meals, detail):
    assert save_profile(env)[0] == 200
    status, _, body = env.call(
        "POST", routes.PLANS_ROUTE, {"week_start": WEEK.isoformat(), "meals": meals}
    )
    assert (status, body) == (422, {"detail": detail})
    assert CANARY not in json.dumps(body)


@pytest.mark.parametrize("ref", [SUPPLEMENT["food_ref"], MIXED["food_ref"], MILKY["food_ref"]])
def test_foods_failing_the_owner_entries_are_refused_in_a_draft(env, ref):
    assert save_profile(env, allergens=["milk"])[0] == 200
    status, _, body = env.call(
        "POST",
        routes.PLANS_ROUTE,
        {"week_start": WEEK.isoformat(), "meals": [meal(WEEK, "lunch", (ref, 100))]},
    )
    assert status == 422 and body["code"] == "food_filters"
    assert body["detail"] == routes.FOOD_NOT_ALLOWED
    assert [food_["food_ref"] for food_ in body["foods"]] == [ref]


def test_plan_week_must_be_a_monday(env):
    status, _, body = env.call(
        "POST", routes.PLANS_ROUTE, {"week_start": "2026-12-15", "meals": []}
    )
    assert (status, body) == (422, {"detail": routes.BAD_WEEK})


def test_solve_needs_targets_then_saves_a_solved_draft(env):
    assert save_profile(env)[0] == 200
    plan = draft(env)
    status, _, body = env.call(
        "POST", plan_path(plan["plan_id"], "/solve"), {"version": 1}
    )
    assert (status, body["code"]) == (422, "targets_needed")
    assert save_targets(env)[0] == 200
    result = solved(env, plan)
    assert result["acceptable"] is True and result["codes"] == []
    assert result["plan"]["version"] == 2 and result["plan"]["target_version"] == 1
    assert result["plan"]["solver"]["energy_floor"] == 1600
    assert result["filter_notice"] == library_module.PLAN_FILTER_NOTICE
    # A stale version is a conflict.
    status, _, body = env.call("POST", plan_path(plan["plan_id"], "/solve"), {"version": 1})
    assert (status, body) == (409, routes.CONFLICT_BODY)


def test_plan_notices_follow_the_stored_profile(env):
    plan = ready_plan(env, pattern="vegetarian", intolerances=["lactose"])
    detail = env.get(plan_path(plan["plan_id"]))[2]
    assert detail["totals"]["pattern_notice"] == library_module.PATTERN_NOTICE
    assert detail["totals"]["intolerance_notice"] == library_module.INTOLERANCE_NOTICE
    result = solved(env, plan)
    assert result["pattern_notice"] == library_module.PATTERN_NOTICE
    assert result["intolerance_notice"] == library_module.INTOLERANCE_NOTICE


def test_omnivore_without_intolerances_has_only_the_filter_notice(env):
    plan = ready_plan(env)
    totals = env.get(plan_path(plan["plan_id"]))[2]["totals"]
    assert totals["filter_notice"] == library_module.PLAN_FILTER_NOTICE
    assert "pattern_notice" not in totals and "intolerance_notice" not in totals


def test_a_plan_below_the_floor_or_off_target_cannot_be_accepted(env):
    assert save_profile(env)[0] == 200
    assert save_targets(env)[0] == 200
    plan = draft(env, [meal(WEEK, "lunch", (FRUIT["food_ref"], 100))])
    result = solved(env, plan)
    assert result["acceptable"] is False
    assert {"below_floor", "residual_over_limit"} <= set(result["codes"])
    status, _, body = env.call(
        "POST",
        plan_path(plan["plan_id"], "/accept"),
        {"version": result["plan"]["version"], "clinician_confirmed": True},
    )
    assert status == 422 and body["code"] == "not_acceptable"
    assert rules.TEXTS["plan_below_floor"] in body["messages"]
    assert any(message.startswith("Totals differ from your accepted targets by more than 10 %")
               for message in body["messages"])


def test_acceptance_needs_a_solve_against_the_current_targets(env):
    assert save_profile(env)[0] == 200
    assert save_targets(env)[0] == 200
    plan = draft(env)
    accept = plan_path(plan["plan_id"], "/accept")
    status, _, body = env.call("POST", accept, {"version": 1})
    assert status == 422 and body["codes"] == ["not_solved"]
    solved_plan = solved(env, plan)["plan"]
    assert save_targets(env, current=1, energy=2100)[0] == 200
    status, _, body = env.call("POST", accept, {"version": solved_plan["version"]})
    assert status == 422 and body["codes"] == ["targets_changed"]


def test_acceptance_checks_today_s_floor_again(tmp_path):
    env = Env(tmp_path)
    plan = ready_plan(env)
    env.history.basal = 2050  # the recorded resting mean rose after the solve
    env.history.active = 0
    status, _, body = env.call(
        "POST", plan_path(plan["plan_id"], "/accept"), {"version": plan["version"]}
    )
    assert status == 422 and "below_floor" in body["codes"]


def test_accept_supersedes_and_keeps_history_and_diff(env):
    plan = ready_plan(env)
    accept = plan_path(plan["plan_id"], "/accept")
    status, _, body = env.call("POST", accept, {"version": plan["version"]})
    assert status == 200 and body["plan"]["state"] == "accepted"
    # A revision is a new draft compared with the accepted version.
    status, _, revised = env.call(
        "PUT",
        plan_path(plan["plan_id"]),
        {
            "version": plan["version"],
            "meals": [
                meal(WEEK, "lunch", (GRAIN["food_ref"], 500)),
                meal(WEEK, "dinner", (GRAIN["food_ref"], 400), (FRUIT["food_ref"], 100)),
                meal(WEEK, "breakfast", (FRUIT["food_ref"], 200)),
            ],
        },
    )
    assert status == 200, revised
    assert revised["plan"]["version"] == 3 and revised["plan"]["solver"] is None
    status, _, diff = env.get(plan_path(plan["plan_id"], "/diff"))
    assert status == 200
    assert (diff["from"]["version"], diff["to"]["version"]) == (2, 3)
    assert [entry["slot"] for entry in diff["meals"]["added"]] == ["breakfast"]
    assert [entry["slot"] for entry in diff["meals"]["changed"]] == ["dinner"]
    assert diff["meals"]["removed"] == []
    assert diff["totals"]["to"]["week"]["energy_kcal"]["state"] == "known"
    explicit = env.get(plan_path(plan["plan_id"], "/diff"), query={"from": "1", "to": "2"})[2]
    assert (explicit["from"]["version"], explicit["to"]["version"]) == (1, 2)
    assert env.get(plan_path(plan["plan_id"], "/diff"), query={"from": "3", "to": "3"})[0] == 422
    assert env.get(plan_path(plan["plan_id"], "/diff"), query={"from": "9"})[0] == 404
    versions = env.get(plan_path(plan["plan_id"], "/history"))[2]["versions"]
    assert [(entry["version"], entry["state"]) for entry in versions] == [
        (1, "superseded"),
        (2, "accepted"),
        (3, "draft"),
    ]
    listed = env.get(routes.PLANS_ROUTE)[2]
    assert listed["first"] == "2026-11-09" and listed["last"] == "2027-02-07"
    assert {entry["version"] for entry in listed["plans"]} == {1, 2, 3}


def test_plan_detail_carries_banner_totals_labels_and_attribution(env):
    plan = ready_plan(env)
    status, _, body = env.get(plan_path(plan["plan_id"]))
    assert status == 200
    assert body["origin_label"] == "Planned by you."
    assert body["banner"]["kind"] == "not_adjusted"
    assert body["acceptance"] == {
        "acceptable": True,
        "codes": [],
        "messages": [],
        "requirement": None,
        "clinician_confirmation_required": False,
    }
    assert body["targets"] == {"plan_version": 1, "current_version": 1, "stale": False}
    assert body["food_library"]["sources"][0]["attribution"] == "Synthetic attribution"
    assert body["totals"]["days"][0]["totals"]["energy_kcal"]["amount"] == "2000"
    older = env.get(plan_path(plan["plan_id"]), query={"version": "1"})[2]
    assert older["plan"]["version"] == 1 and older["acceptance"]["codes"][0] == "not_draft"


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "", None),
        ("GET", "/history", None),
        ("GET", "/diff", None),
        ("PUT", "", {"version": 1, "meals": []}),
        ("POST", "/solve", {"version": 1}),
        ("POST", "/accept", {"version": 1}),
    ],
)
@pytest.mark.parametrize("plan_id", ["0" * 32, CANARY])
def test_unknown_plans_are_404(env, method, suffix, body, plan_id):
    status, _, answer = env.call(method, plan_path(plan_id, suffix), body)
    assert (status, answer) == (404, {"detail": routes.NOT_FOUND})


# --------------------------------------------------------------------------- food routes


def test_search_is_filtered_by_the_owner_entries(env):
    status, _, body = env.get(routes.FOODS_ROUTE, query={"q": "example"})
    assert status == 200 and body["state"] == "ready" and body["profile_saved"] is False
    # Supplements are never listed; unclassified foods are hidden only when allergens are set.
    names = [entry["name"] for entry in body["foods"]]
    assert "Example supplement" not in names and "Example milk drink" in names
    assert save_profile(env, allergens=["milk"])[0] == 200
    body = env.get(routes.FOODS_ROUTE, query={"q": "example", "limit": "2"})[2]
    names = [entry["name"] for entry in body["foods"]]
    assert names == ["Example grain dish", "Example fruit"]
    assert body["hidden"] == 2
    assert body["notices"]["plan_filter"] == library_module.PLAN_FILTER_NOTICE


@pytest.mark.parametrize(
    ("query", "detail"),
    [
        ({}, routes.BAD_SEARCH),
        ({"q": ""}, routes.BAD_SEARCH),
        ({"q": "x" * 81}, routes.BAD_SEARCH),
        ({"q": "example", "limit": "0"}, routes.BAD_LIMIT),
        ({"q": "example", "limit": "51"}, routes.BAD_LIMIT),
        ({"q": "example", "limit": CANARY}, routes.BAD_LIMIT),
    ],
)
def test_bad_searches_are_fixed_422s(env, query, detail):
    assert env.get(routes.FOODS_ROUTE, query=query)[::2] == (422, {"detail": detail})


def test_food_detail_and_groups(env):
    status, _, body = env.get(f"{routes.FOODS_ROUTE}/{MILKY['food_ref']}")
    assert status == 200 and body["food"]["name"] == "Example milk drink"
    assert body["review_codes"] == []
    assert env.get(f"{routes.FOODS_ROUTE}/{UNKNOWN_REF}")[0] == 404
    assert env.get(f"{routes.FOODS_ROUTE}/{CANARY}")[0] == 404
    groups = env.get(routes.FOOD_GROUPS_ROUTE)[2]
    assert groups["state"] == "ready" and "Cereal products" in groups["groups"]
    library = env.get(routes.LIBRARY_ROUTE)[2]
    assert library["state"] == "ready" and library["info"]["build_id"] == "20261211T000000Z"


@pytest.mark.parametrize(
    ("provider", "state"),
    [
        (lambda: None, "not_built"),
        (None, "not_built"),
        (lambda: (_ for _ in ()).throw(FoodLibraryError("food-library-hash-mismatch")),
         "unavailable"),
    ],
)
def test_without_a_library_food_routes_answer_a_calm_state_and_the_rest_works(
    env, provider, state
):
    env.build(library=provider)
    for path, empty in (
        (routes.FOODS_ROUTE + "?q=example", "foods"),
        (routes.FOOD_GROUPS_ROUTE, "groups"),
        (routes.LIBRARY_ROUTE, "sources"),
        (f"{routes.FOODS_ROUTE}/{GRAIN['food_ref']}", "food"),
    ):
        target, _, query = path.partition("?")
        status, _, body = env.get(target, query=dict([query.split("=")]) if query else None)
        assert status == 200
        assert body["state"] == state and body["detail"] == routes.FOOD_LIBRARY_TEXTS[state]
        assert body[empty] in ([], None)
    assert save_profile(env)[0] == 200
    assert save_targets(env)[0] == 200
    assert env.get(routes.BOUNDS_ROUTE)[0] == 200
    status, _, body = env.call(
        "POST",
        routes.PLANS_ROUTE,
        {"week_start": WEEK.isoformat(), "meals": [meal(WEEK, "lunch", (GRAIN["food_ref"], 100))]},
    )
    assert status == 409 and body["code"] == f"food_library_{state}"


def test_the_real_synthetic_library_works_through_the_routes(tmp_path, built):  # noqa: F811
    _summary, food_library = built
    (tmp_path / "profile").mkdir()
    env = Env(tmp_path / "profile", library=food_library)
    groups = env.get(routes.FOOD_GROUPS_ROUTE)[2]["groups"]
    assert groups and all(isinstance(group, str) for group in groups)
    names = [entry["name"] for entry in env.get(routes.FOODS_ROUTE, query={"q": "apple"})[2]["foods"]]
    assert "Apple, red, raw" in names
    assert save_profile(env, allergens=["milk"], excluded_groups=[groups[0].upper()])[0] == 200
    assert env.store.profile()["excluded_groups"] == [groups[0]]
    body = env.get(routes.FOODS_ROUTE, query={"q": "apple"})[2]
    assert all("milk" not in entry["name"].lower() for entry in body["foods"])


# --------------------------------------------------------------------------- 503, owner, rules

READ_ROUTES = (
    routes.PROFILE_ROUTE,
    routes.BOUNDS_ROUTE,
    routes.TARGETS_ROUTE,
    routes.TARGET_HISTORY_ROUTE,
    routes.PLACEMENT_ROUTE,
    routes.PLANS_ROUTE,
    plan_path("0" * 32),
    plan_path("0" * 32, "/history"),
    plan_path("0" * 32, "/diff"),
)
WRITE_ROUTES = (
    ("PUT", routes.PROFILE_ROUTE, {"profile": profile(), "revision": 0}),
    ("POST", routes.TARGETS_ROUTE, {"energy_kcal": 2000, "current_version": 0}),
    ("PUT", f"{routes.PREFIX}/bounds/energy_kcal", {"low": 1700, "revision": 0}),
    ("POST", routes.PLANS_ROUTE, {"week_start": WEEK.isoformat(), "meals": []}),
    ("POST", plan_path("0" * 32, "/solve"), {"version": 1}),
    ("POST", plan_path("0" * 32, "/accept"), {"version": 1}),
)


@pytest.mark.parametrize("path", READ_ROUTES)
def test_postgres_storage_errors_answer_their_public_bodies(env, path):
    env.build(planning=Failing(LocalStorageUnavailable(STARTING)))
    status, headers, body = env.get(path)
    assert (status, body) == (503, {"detail": "Local storage unavailable", "storage": "starting"})
    assert headers["retry-after"] == "5"
    env.build(planning=Failing(LocalStorageUnavailable(SCHEMA_BEHIND)))
    status, headers, body = env.get(path)
    assert (status, body) == (
        503,
        {"detail": "Local storage unavailable", "storage": "schema_behind"},
    )
    assert "retry-after" not in headers
    env.build(planning=Failing(StorageFailure("57014")))
    assert env.get(path)[::2] == (500, {"detail": "Local storage error", "sqlstate": "57014"})


@pytest.mark.parametrize("method_path_body", WRITE_ROUTES)
@pytest.mark.parametrize(
    "error", [UnreadablePlanning(), sqlite3.OperationalError(CANARY), LocalStorageUnavailable()]
)
def test_writes_answer_503_when_the_planning_store_cannot_be_read(env, method_path_body, error):
    method, path, body = method_path_body
    env.build(planning=Failing(error))
    status, _, answer = env.call(method, path, body)
    assert status == 503 and answer["detail"] == "Local storage unavailable"
    assert CANARY not in json.dumps(answer)


def test_an_unreadable_history_is_a_503_not_a_missing_floor(env):
    env.history.fail = LocalStorageUnavailable(STARTING)
    status, headers, _ = save_targets(env)
    assert status == 503 and headers["retry-after"] == "5"
    assert env.store.targets() is None


def test_bad_timezones_are_fixed_422s(env):
    for query in ({"timezone": CANARY}, [("timezone", "UTC"), ("timezone", "UTC")]):
        status, _, body = env.get(routes.TARGETS_ROUTE, query=query)
        assert (status, body) == (422, {"detail": routes.BAD_TIMEZONE})


ALL_ROUTES = (
    *(("GET", path, None) for path in READ_ROUTES),
    ("GET", routes.FOODS_ROUTE, None),
    ("GET", routes.FOOD_GROUPS_ROUTE, None),
    ("GET", routes.LIBRARY_ROUTE, None),
    ("GET", f"{routes.FOODS_ROUTE}/{GRAIN['food_ref']}", None),
    ("DELETE", f"{routes.PREFIX}/bounds/energy_kcal", None),
    ("PUT", plan_path("0" * 32), {"version": 1, "meals": []}),
    *WRITE_ROUTES,
)


@pytest.mark.parametrize(("method", "path", "body"), ALL_ROUTES)
def test_every_route_is_owner_only(env, method, path, body):
    for options in (
        {"peer": "192.0.2.10"},
        {"origin": "https://synthetic.example.invalid"},
        {"headers": {"host": "synthetic.example.invalid"}},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        status = env.call(method, path, body, **options)[0]
        assert status == 403, (method, path, options)
    if method != "GET":
        # Writes need this computer's own origin.
        assert env.call(method, path, body, origin=None)[0] == 403
    else:
        assert env.call(method, path, body, origin=None)[0] != 403


def test_writes_need_json(env):
    status, _, _ = env.call(
        "PUT", routes.PROFILE_ROUTE, None, headers={"content-type": "text/plain"}
    )
    assert status == 415
    status, _, _ = env.call(
        "PUT", routes.PROFILE_ROUTE, None, headers={"content-length": str(routes.MAX_BODY + 1)}
    )
    assert status == 413


BANNED = re.compile(
    r"\b(?:cheat|clean eating|junk|guilt|burn off|earn|deserve|detox|fat-burning|toxin|"
    r"superfood|good food|bad food|avoid|bad|unhealthy|allergen-free|safe for you|suitable)",
    re.IGNORECASE,
)


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)


def test_no_fixed_text_uses_a_banned_word():
    texts = [
        text
        for name, value in vars(routes).items()
        if name.isupper()
        for text in _texts(value)
    ]
    texts += list(rules.TEXTS.values()) + list(library_module.allergen_notices().values())
    texts += list(library_module.allergen_labels().values())
    assert len(texts) > 40
    for text in texts:
        assert not BANNED.search(text), text
    # The scan itself catches the banned words.
    assert BANNED.search("Example: you earned it") and BANNED.search("Allergen-free choice")


def test_the_module_has_no_ai_or_network_path():
    source = (CHECKOUT / "src" / "api" / "nutrition_routes.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
    assert not {name for name in imported if re.search(r"research|model|http|socket|url", name)}


def test_stored_missing_and_partial_residuals_never_become_residual_sentences():
    """NUT-11 S1: a missing total (pct null) or a partial one is not quoted as over the limit."""
    solver = {
        "days": [
            {
                "residuals": {
                    "fat_g": {
                        "total": None,
                        "target": "27",
                        "pct": None,
                        "state": "missing",
                        "line": "Fat: no value in the source database (target 27 g)",
                    },
                    "protein_g": {
                        "total": "20",
                        "target": "52.5",
                        "pct": "-61.9",
                        "state": "partial",
                        "line": "Protein 20 of 52 g (−61.9 %), partial total",
                    },
                }
            }
        ]
    }
    assert routes._residual_messages(solver) == []
