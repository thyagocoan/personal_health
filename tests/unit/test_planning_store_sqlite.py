"""SQLite planning store (NUT-04, NUTRITION_AND_CALENDAR.md 3). Synthetic data only."""

import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

from api.localdb.contracts import PlanningStoreContract, RevisionConflict
from api.planning_store import (
    ALLERGENS,
    FILE_NAME,
    ITEM_NUTRIENTS,
    REVIEW_CODES,
    SLOT_KEYS,
    InvalidPlanning,
    PlanningStore,
    UnreadablePlanning,
)

CANARY = "CANARY-planning-7f3e"
WEEK = date(2026, 12, 14)  # a Monday
TODAY = date(2026, 12, 11)
SHA = "a" * 64


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return tmp_path


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(home, clock):
    return PlanningStore(home, now=clock)


def no_review(profile, plans):
    return []


def snapshot(energy="250"):
    nutrients = {nutrient: {"amount": "1.5", "state": "known"} for nutrient in ITEM_NUTRIENTS}
    nutrients["energy_kcal"] = {"amount": energy, "state": "known"}
    nutrients["sodium_mg"] = {"amount": None, "state": "missing"}
    return nutrients


def item(ref="afcd:r3:F000001", name="Example food A", grams=120):
    return {"food_ref": ref, "food_name": name, "grams": grams, "nutrients": snapshot()}


def meal(day=WEEK, slot="breakfast", time="07:30", label=None, items=None):
    return {
        "day": day.isoformat(),
        "slot": slot,
        "label": label,
        "start_local": time,
        "timing_basis": "schedule",
        "items": [item()] if items is None else items,
    }


def plan_fields(week=WEEK, meals=None, **extra):
    return {
        "week_start": week.isoformat(),
        "target_version": 1,
        "food_build": "foods-2026-12-01",
        "created_by": "owner",
        "solver": {"residuals": {"energy_kcal": "-1.6"}},
        "meals": meals if meals is not None else [meal(day=week)],
        **extra,
    }


def profile_fields(**extra):
    return {
        "allergens": ["sesame", "peanut"],
        "intolerances": ["lactose"],
        "pattern": "vegetarian",
        "meal_schedule": {
            "work": [{"slot": "lunch", "time": "12:30"}, {"slot": "breakfast", "time": "07:00"}],
            "free": [{"slot": "breakfast", "time": "08:30"}],
        },
        "meal_schedule_labels": {"breakfast": "Morning meal"},
        "training_gap_before_min": 90,
        "training_gap_after_min": 30,
        **extra,
    }


def file_bytes(home) -> bytes:
    return b"".join(
        path.read_bytes() for path in home.iterdir() if path.name.startswith(FILE_NAME)
    )


# --------------------------------------------------------------------------- contract and file


def test_store_satisfies_the_contract(store):
    assert isinstance(store, PlanningStoreContract)


def test_file_is_created_with_the_planning_tables(store, home):
    with closing(sqlite3.connect(home / FILE_NAME)) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert {
        "nutrition_profile",
        "safety_bound",
        "target_proposal",
        "target_set",
        "meal_plan",
        "calendar_entry",
        "risk_acceptance",
    } <= tables


def test_reopening_keeps_records(home, clock):
    PlanningStore(home, now=clock).save_profile(profile_fields(), 0, no_review, TODAY)
    assert PlanningStore(home, now=clock).profile()["pattern"] == "vegetarian"


def test_no_plaintext_canary_in_the_file(store, home):
    """L7: slot labels, meal labels, bound source labels, notes and food names are sealed."""
    store.save_profile(
        profile_fields(meal_schedule_labels={"breakfast": CANARY + " slot"}), 0, no_review, TODAY
    )
    store.set_bound(
        "energy_kcal", {"low": 1800, "source_label": CANARY + " source", "note": CANARY}, 0
    )
    store.add_targets({"origin": "owner", "energy_kcal": 2200, "note": CANARY + " note"}, 0)
    store.create_plan(
        plan_fields(meals=[meal(label=CANARY + " meal", items=[item(name=CANARY + " food")])])
    )
    store.accept_risk("NUT-RA-1b", SHA)
    store.stamp_calendar([{"uid": "ph-meal-" + "b" * 32, "kind": "meal", "state_sha256": SHA}])
    data = file_bytes(home)
    assert data
    assert CANARY.encode() not in data
    assert CANARY.encode("utf-16-le") not in data
    for closed in (b"vegetarian", b"sesame", b"lactose", b"Morning meal"):
        assert closed not in data


def test_another_key_cannot_read_the_file(store, home, clock):
    store.save_profile(profile_fields(), 0, no_review, TODAY)
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    with pytest.raises(UnreadablePlanning):
        PlanningStore(home, now=clock).profile()


def test_a_sealed_row_is_bound_to_its_key(store, home):
    """The associated data names the table and row: a copied row does not open elsewhere."""
    store.set_bound("energy_kcal", {"low": 1800}, 0)
    store.set_bound("fibre_g", {"low": 25}, 0)
    with closing(sqlite3.connect(home / FILE_NAME)) as connection, connection:
        connection.execute(
            "UPDATE safety_bound SET data = (SELECT data FROM safety_bound "
            "WHERE nutrient = 'energy_kcal') WHERE nutrient = 'fibre_g'"
        )
    with pytest.raises(UnreadablePlanning):
        store.bounds()


# --------------------------------------------------------------------------- profile


def test_profile_round_trip_normalises_closed_sets(store):
    assert store.profile() is None
    saved = store.save_profile(profile_fields(), 0, no_review, TODAY)
    profile = saved["profile"]
    assert saved["needs_review"] == []
    assert profile["revision"] == 1
    assert profile["allergens"] == ["peanut", "sesame"]  # in ALLERGENS order
    assert profile["meal_schedule"]["work"] == [
        {"slot": "breakfast", "time": "07:00"},
        {"slot": "lunch", "time": "12:30"},
    ]
    assert profile["meal_schedule_labels"] == {"breakfast": "Morning meal"}
    assert profile["clinician_flag"] == "not_said"
    assert profile["sex_for_reference"] == "not_said"
    assert profile["goal"] == "not_set"
    assert profile["calendar_privacy"] == "minimal"  # ND8 default
    assert store.profile() == profile


def test_gaps_have_no_default(store):
    profile = store.save_profile(
        profile_fields(training_gap_before_min=None, training_gap_after_min=None),
        0,
        no_review,
        TODAY,
    )["profile"]
    assert profile["training_gap_before_min"] is None
    assert profile["training_gap_after_min"] is None


def test_profile_revision_conflicts(store):
    store.save_profile(profile_fields(), 0, no_review, TODAY)
    with pytest.raises(RevisionConflict):
        store.save_profile(profile_fields(pattern="vegan"), 0, no_review, TODAY)
    with pytest.raises(RevisionConflict):
        store.save_profile(profile_fields(pattern="vegan"), 2, no_review, TODAY)
    assert store.profile()["pattern"] == "vegetarian"
    assert store.save_profile(profile_fields(pattern="vegan"), 1, no_review, TODAY)["profile"][
        "revision"
    ] == 2


@pytest.mark.parametrize(
    "change",
    [
        {"allergens": ["mustard"]},
        {"allergens": ["peanut", "peanut"]},
        {"intolerances": ["fructose"]},
        {"pattern": "keto"},
        {"pattern": None},
        {"clinician_flag": "maybe"},
        {"sex_for_reference": "other"},
        {"goal": "cut"},
        {"calendar_privacy": "full"},
        {"training_gap_before_min": 241},
        {"training_gap_after_min": True},
        {"meal_schedule": {"work": [{"slot": "brunch", "time": "10:00"}]}},
        {"meal_schedule": {"holiday": []}},
        {"meal_schedule": {"work": [{"slot": "lunch", "time": "25:00"}]}},
        {
            "meal_schedule": {
                "work": [{"slot": "lunch", "time": "12:00"}, {"slot": "lunch", "time": "13:00"}]
            }
        },
        {
            "meal_schedule": {
                "work": [{"slot": "lunch", "time": "12:00"}, {"slot": "dinner", "time": "12:00"}]
            }
        },
        {"meal_schedule_labels": {"brunch": "Late meal"}},
        {"meal_schedule_labels": {"lunch": "x" * 41}},
        {"meal_schedule_labels": {"lunch": "Line\u202eone"}},
        {"excluded_food_refs": ["not a reference"]},
        {"excluded_food_refs": ["afcd:r3:F1", "afcd:r3:F1"]},
        {"excluded_groups": ["Group A", "Group A"]},
        {"unknown": 1},
    ],
)
def test_profile_refuses_values_outside_the_closed_sets(store, change):
    with pytest.raises(InvalidPlanning) as raised:
        store.save_profile(profile_fields(**change), 0, no_review, TODAY)
    assert "brunch" not in str(raised.value) and "keto" not in str(raised.value)
    assert store.profile() is None


def test_slot_keys_are_the_closed_m9_set():
    assert SLOT_KEYS == ("breakfast", "snack_1", "lunch", "snack_2", "dinner", "snack_3")
    assert len(ALLERGENS) == 13 and "sulphites" in ALLERGENS


# --------------------------------------------------------------------------- bounds (N-1)


def test_clinician_bound_is_stored_with_its_source(store, clock):
    bound = store.set_bound(
        "protein_pct", {"low": 15, "high": 20, "source_label": "Clinic letter A"}, 0
    )
    assert bound == {
        "nutrient": "protein_pct",
        "low": 15,
        "high": 20,
        "source": "clinician",
        "source_label": "Clinic letter A",
        "note": None,
        "entered_at": clock.now.isoformat(),
        "revision": 1,
    }
    store.set_bound("energy_kcal", {"high": 2600}, 0)
    assert [item["nutrient"] for item in store.bounds()] == ["energy_kcal", "protein_pct"]


def test_bound_revisions_and_delete(store):
    store.set_bound("fibre_g", {"low": 25}, 0)
    with pytest.raises(RevisionConflict):
        store.set_bound("fibre_g", {"low": 30}, 0)
    assert store.set_bound("fibre_g", {"low": 30}, 1)["revision"] == 2
    with pytest.raises(RevisionConflict):
        store.delete_bound("fibre_g", 1)
    assert store.delete_bound("fibre_g", 2) is True
    assert store.delete_bound("fibre_g", 2) is False
    assert store.delete_bound("vitamin_x", 1) is False
    assert store.bounds() == []


@pytest.mark.parametrize(
    ("nutrient", "fields"),
    [
        ("vitamin_x", {"low": 1}),
        ("energy_kcal", {}),
        ("energy_kcal", {"low": 2000, "high": 1800}),
        ("protein_pct", {"high": 101}),
        ("energy_kcal", {"low": float("nan")}),
        ("energy_kcal", {"low": True}),
        ("energy_kcal", {"low": 1800, "source": "reference"}),
    ],
)
def test_bound_refusals(store, nutrient, fields):
    with pytest.raises(InvalidPlanning):
        store.set_bound(nutrient, fields, 0)
    assert store.bounds() == []


# --------------------------------------------------------------------------- targets


def test_target_history_is_append_only(store, home):
    first = store.add_targets({"origin": "owner", "energy_kcal": 2200, "protein_g": 120}, 0)
    assert first["version"] == 1
    with pytest.raises(RevisionConflict):
        store.add_targets({"origin": "owner", "energy_kcal": 2300}, 0)
    second = store.add_targets({"origin": "owner", "energy_kcal": 2300}, 1)
    assert second["version"] == 2
    assert store.targets() == second
    assert [item["version"] for item in store.target_history()] == [1, 2]
    assert store.target_history()[0] == first
    with closing(sqlite3.connect(home / FILE_NAME)) as connection:
        for statement in ("UPDATE target_set SET data = x'00'", "DELETE FROM target_set"):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
    assert len(store.target_history()) == 2


def test_energy_target_may_be_absent_while_others_are_set(store):
    targets = store.add_targets({"origin": "owner", "protein_g": 110, "fibre_g": 30}, 0)
    assert targets["energy_kcal"] is None and targets["protein_g"] == 110


@pytest.mark.parametrize(
    "fields",
    [
        {"origin": "owner"},
        {"origin": "proposal", "energy_kcal": 2000},
        {"origin": "model", "energy_kcal": 2000},
        {"origin": "owner", "energy_kcal": 0},
        {"origin": "owner", "fibre_g": 301},
        {"origin": "owner", "energy_kcal": 2000, "clinician_confirmed": "yes"},
        {"origin": "owner", "energy_kcal": 2000, "limits": ["Bad Group"]},
    ],
)
def test_target_refusals(store, fields):
    with pytest.raises(InvalidPlanning):
        store.add_targets(fields, 0)
    assert store.targets() is None


def proposal_fields(**extra):
    return {
        "model": "example/model-a",
        "prompt_version": "nutrition_targets_v1",
        "share_id": "share-1",
        "values": {"energy_kcal": 2200},
        "citations": [{"item_id": "item-1"}],
        "state": "proposed",
        **extra,
    }


def test_accepting_a_proposal_marks_it_accepted(store):
    proposal = store.create_proposal(proposal_fields())
    assert proposal["state"] == "proposed"
    targets = store.add_targets(
        {
            "origin": "proposal",
            "proposal_id": proposal["proposal_id"],
            "energy_kcal": 2200,
            "clinician_confirmed": True,
        },
        0,
    )
    assert targets["proposal_id"] == proposal["proposal_id"]
    assert store.proposal(proposal["proposal_id"])["state"] == "accepted"
    with pytest.raises(InvalidPlanning):
        store.add_targets(
            {"origin": "proposal", "proposal_id": proposal["proposal_id"], "energy_kcal": 1}, 1
        )


def test_proposals_expire_after_seven_days(store, clock):
    proposal = store.create_proposal(proposal_fields())
    clock.now += timedelta(days=7)
    assert store.proposal(proposal["proposal_id"])["state"] == "expired"
    with pytest.raises(InvalidPlanning):
        store.add_targets(
            {"origin": "owner", "proposal_id": proposal["proposal_id"], "energy_kcal": 2100}, 0
        )
    with pytest.raises(InvalidPlanning):
        store.reject_proposal(proposal["proposal_id"])
    assert store.targets() is None


def test_invalid_proposals_keep_codes_and_cannot_be_accepted(store):
    with pytest.raises(InvalidPlanning):
        store.create_proposal(proposal_fields(state="invalid"))
    with pytest.raises(InvalidPlanning):
        store.create_proposal(proposal_fields(rejection_codes=["bounds"]))
    invalid = store.create_proposal(
        proposal_fields(state="invalid", rejection_codes=["word_ban", "bounds", "bounds"])
    )
    assert invalid["rejection_codes"] == ["bounds", "word_ban"]
    with pytest.raises(InvalidPlanning):
        store.add_targets(
            {"origin": "proposal", "proposal_id": invalid["proposal_id"], "energy_kcal": 2200}, 0
        )


def test_proposal_reject_and_listing(store, clock):
    first = store.create_proposal(proposal_fields())
    clock.now += timedelta(minutes=1)
    second = store.create_proposal(proposal_fields())
    assert store.reject_proposal(second["proposal_id"])["state"] == "rejected"
    assert store.reject_proposal("f" * 32) is None
    listed = store.proposals(10)
    assert [item["proposal_id"] for item in listed] == [
        second["proposal_id"],
        first["proposal_id"],
    ]
    assert len(store.proposals(1)) == 1
    with pytest.raises(InvalidPlanning):
        store.proposals(0)


# --------------------------------------------------------------------------- plans


def test_plan_snapshot_is_stored_exactly(store):
    created = store.create_plan(plan_fields())
    assert created["version"] == 1 and created["state"] == "draft"
    assert created["meals"][0]["items"][0]["nutrients"] == snapshot()
    assert created["meals"][0]["items"][0]["grams"] == 120.0
    assert store.plan(created["plan_id"], None) == created
    assert store.plan(created["plan_id"], 1) == created
    assert store.plan(created["plan_id"], 2) is None
    assert store.plan("f" * 32, None) is None
    assert store.plan("../x", None) is None


@pytest.mark.parametrize(
    "fields",
    [
        plan_fields(week=WEEK + timedelta(days=1)),
        plan_fields(meals=[meal(day=WEEK + timedelta(days=7))]),
        plan_fields(meals=[meal(slot="brunch")]),
        plan_fields(meals=[meal(items=[item(grams=4)])]),
        plan_fields(meals=[meal(items=[item(grams=601)])]),
        plan_fields(meals=[meal(items=[item(ref="bad ref")])]),
        plan_fields(meals=[meal(), meal(time="08:00")]),
        plan_fields(meals=[meal(items=[])]),
        plan_fields(created_by="dietitian"),
    ],
)
def test_plan_refusals(store, fields):
    with pytest.raises(InvalidPlanning):
        store.create_plan(fields)


def test_missing_nutrients_stay_missing_and_must_be_explicit(store):
    broken = item()
    del broken["nutrients"]["sodium_mg"]
    with pytest.raises(InvalidPlanning):
        store.create_plan(plan_fields(meals=[meal(items=[broken])]))
    zero_for_missing = item()
    zero_for_missing["nutrients"]["sodium_mg"] = {"amount": "0", "state": "missing"}
    with pytest.raises(InvalidPlanning):
        store.create_plan(plan_fields(meals=[meal(items=[zero_for_missing])]))


def test_below_reporting_limit_is_kept_apart_from_a_real_zero(store):
    below = item()
    below["nutrients"]["fat_g"] = {"amount": "0", "state": "below_reporting_limit"}
    below["nutrients"]["protein_g"] = {"amount": "0", "state": "known"}
    created = store.create_plan(plan_fields(meals=[meal(items=[below])]))
    saved = created["meals"][0]["items"][0]["nutrients"]
    assert saved["fat_g"] == {"amount": "0", "state": "below_reporting_limit"}
    assert saved["protein_g"] == {"amount": "0", "state": "known"}
    assert store.plan(created["plan_id"], 1)["meals"][0]["items"][0]["nutrients"] == saved


@pytest.mark.parametrize("amount", ["0.0", "1.5", "00", "-0", "", None, 0, 0.0, False])
def test_below_reporting_limit_needs_amount_exactly_zero_text(store, amount):
    broken = item()
    broken["nutrients"]["fat_g"] = {"amount": amount, "state": "below_reporting_limit"}
    with pytest.raises(InvalidPlanning):
        store.create_plan(plan_fields(meals=[meal(items=[broken])]))


def test_revise_and_accept_supersede_older_versions(store, clock):
    plan = store.create_plan(plan_fields())
    plan_id = plan["plan_id"]
    accepted = store.accept_plan(plan_id, 1, True)
    assert accepted["state"] == "accepted"
    assert accepted["accepted_at"] == clock.now.isoformat()
    assert accepted["clinician_confirmed"] is True
    with pytest.raises(InvalidPlanning):
        store.accept_plan(plan_id, 1, False)  # already accepted
    with pytest.raises(RevisionConflict):
        store.revise_plan(plan_id, plan_fields(), 0)
    revised = store.revise_plan(plan_id, plan_fields(meals=[meal(time="08:00")]), 1)
    assert revised["version"] == 2 and revised["state"] == "draft"
    assert store.plan(plan_id, 1)["state"] == "accepted"  # until the draft is accepted
    with pytest.raises(RevisionConflict):
        store.accept_plan(plan_id, 1, False)
    store.accept_plan(plan_id, 2, False)
    assert [item["state"] for item in store.plan_history(plan_id)] == ["superseded", "accepted"]
    with pytest.raises(InvalidPlanning):
        store.revise_plan(plan_id, plan_fields(week=WEEK + timedelta(days=7)), 2)
    assert store.revise_plan("f" * 32, plan_fields(), 1) is None
    assert store.accept_plan("f" * 32, 1, True) is None
    assert store.plan_history("f" * 32) is None


def test_one_accepted_plan_per_week(store):
    first = store.create_plan(plan_fields())
    store.accept_plan(first["plan_id"], 1, True)
    other = store.create_plan(plan_fields())
    store.accept_plan(other["plan_id"], 1, False)
    assert store.plan(first["plan_id"], 1)["state"] == "superseded"
    later = store.create_plan(plan_fields(week=WEEK + timedelta(days=7)))
    store.accept_plan(later["plan_id"], 1, False)
    assert store.plan(other["plan_id"], 1)["state"] == "accepted"


def test_acceptance_count_by_maker(store):
    assert store.acceptance_count("ai") == 0
    plan = store.create_plan(plan_fields(created_by="ai", model="example/model-a"))
    store.accept_plan(plan["plan_id"], 1, True)
    assert store.acceptance_count("ai") == 1
    assert store.acceptance_count("owner") == 0
    with pytest.raises(InvalidPlanning):
        store.acceptance_count("anyone")


def test_plans_window(store):
    one = store.create_plan(plan_fields())
    two = store.create_plan(plan_fields(week=WEEK + timedelta(days=14)))
    found = store.plans(WEEK + timedelta(days=6), WEEK + timedelta(days=6))
    assert [plan["plan_id"] for plan in found] == [one["plan_id"]]
    found = store.plans(WEEK, WEEK + timedelta(days=20))
    assert [plan["plan_id"] for plan in found] == [one["plan_id"], two["plan_id"]]
    with pytest.raises(InvalidPlanning):
        store.plans(WEEK, WEEK - timedelta(days=1))
    with pytest.raises(InvalidPlanning):
        store.plans(WEEK, WEEK + timedelta(days=400))


# --------------------------------------------------------------------------- N-2 re-check


def failing(codes=("allergen",)):
    def review(profile, plans):
        return [
            {"plan_id": plan["plan_id"], "version": plan["version"], "review_codes": list(codes)}
            for plan in plans
        ]

    return review


def test_profile_save_moves_failing_plans_to_needs_review(store):
    store.save_profile(profile_fields(), 0, no_review, TODAY)
    past = store.create_plan(plan_fields(week=WEEK - timedelta(days=14)))
    store.accept_plan(past["plan_id"], 1, True)
    current = store.create_plan(plan_fields())
    store.accept_plan(current["plan_id"], 1, True)
    seen = []

    def review(profile, plans):
        seen.append((profile["allergens"], sorted(plan["plan_id"] for plan in plans)))
        return failing(("supplement", "allergen"))(profile, plans)

    saved = store.save_profile(profile_fields(allergens=["milk"]), 1, review, TODAY)
    assert seen == [(["milk"], [current["plan_id"]])]  # past weeks are not re-checked
    assert saved["needs_review"] == [
        {"plan_id": current["plan_id"], "version": 1, "review_codes": ["allergen", "supplement"]}
    ]
    moved = store.plan(current["plan_id"], 1)
    assert moved["state"] == "needs_review"
    assert moved["review_codes"] == ["allergen", "supplement"]
    assert store.plan(past["plan_id"], 1)["state"] == "accepted"


def test_a_needs_review_plan_cannot_be_accepted_until_edited(store):
    plan = store.create_plan(plan_fields())
    store.accept_plan(plan["plan_id"], 1, True)
    store.recheck_plans(failing(), TODAY)
    with pytest.raises(InvalidPlanning) as raised:
        store.accept_plan(plan["plan_id"], 1, True)
    assert str(raised.value) == "Edit the plan before accepting it"
    edited = store.revise_plan(plan["plan_id"], plan_fields(meals=[meal(items=[item("a:b:c")])]), 1)
    reaccepted = store.accept_plan(plan["plan_id"], edited["version"], False)
    assert reaccepted["state"] == "accepted" and reaccepted["review_codes"] == []
    history = store.plan_history(plan["plan_id"])
    assert [(item["state"], item["review_codes"]) for item in history] == [
        ("superseded", ["allergen"]),
        ("accepted", []),
    ]


def test_drafts_are_rechecked_too_and_needs_review_is_left_alone(store):
    draft = store.create_plan(plan_fields())
    assert store.recheck_plans(failing(), TODAY) == [
        {"plan_id": draft["plan_id"], "version": 1, "review_codes": ["allergen"]}
    ]
    assert store.recheck_plans(failing(), TODAY) == []  # not offered again


def test_failed_recheck_changes_nothing(store):
    """N-2: if the re-check cannot complete, the profile save is refused and nothing changes."""
    store.save_profile(profile_fields(), 0, no_review, TODAY)
    plan = store.create_plan(plan_fields())
    store.accept_plan(plan["plan_id"], 1, True)

    def broken(profile, plans):
        raise OSError("food library unavailable")

    with pytest.raises(OSError):
        store.save_profile(profile_fields(allergens=["egg"]), 1, broken, TODAY)

    def unknown_code(profile, plans):
        return [{"plan_id": plan["plan_id"], "version": 1, "review_codes": ["looks_bad"]}]

    with pytest.raises(InvalidPlanning):
        store.save_profile(profile_fields(allergens=["egg"]), 1, unknown_code, TODAY)

    def unknown_plan(profile, plans):
        return [{"plan_id": "f" * 32, "version": 1, "review_codes": ["allergen"]}]

    with pytest.raises(InvalidPlanning):
        store.save_profile(profile_fields(allergens=["egg"]), 1, unknown_plan, TODAY)
    profile = store.profile()
    assert profile["allergens"] == ["peanut", "sesame"] and profile["revision"] == 1
    assert store.plan(plan["plan_id"], 1)["state"] == "accepted"


def test_review_receives_copies(store):
    store.create_plan(plan_fields())

    def mutating(profile, plans):
        plans[0]["meals"].clear()
        plans[0]["state"] = "accepted"
        return []

    store.recheck_plans(mutating, TODAY)
    (plan,) = store.plans(WEEK, WEEK)
    assert plan["state"] == "draft" and plan["meals"]


def test_review_codes_are_a_closed_set():
    assert REVIEW_CODES == (
        "allergen",
        "allergen_uncertain",
        "intolerance",
        "pattern",
        "excluded_food",
        "excluded_group",
        "supplement",
        "unknown_food",
    )


# --------------------------------------------------------------------------- calendar entries


def test_calendar_sequence_and_stamp(store, clock):
    uid = "ph-meal-" + "c" * 32
    first = store.stamp_calendar([{"uid": uid, "kind": "meal", "state_sha256": SHA}])
    assert first == [
        {
            "uid": uid,
            "kind": "meal",
            "state_sha256": SHA,
            "sequence": 0,
            "stamped_at": clock.now.isoformat(),
            "cancel_until": None,
        }
    ]
    clock.now += timedelta(hours=1)
    assert store.stamp_calendar([{"uid": uid, "kind": "meal", "state_sha256": SHA}]) == first
    changed = store.stamp_calendar([{"uid": uid, "kind": "meal", "state_sha256": "d" * 64}])
    assert changed[0]["sequence"] == 1 and changed[0]["stamped_at"] == clock.now.isoformat()
    cancelled = store.stamp_calendar(
        [{"uid": uid, "kind": "meal", "state_sha256": "d" * 64, "cancel_until": "2027-02-01"}]
    )
    assert cancelled[0]["sequence"] == 2
    assert store.calendar_entries() == cancelled
    with pytest.raises(InvalidPlanning):
        store.stamp_calendar([{"uid": uid, "kind": "workout", "state_sha256": SHA}])
    with pytest.raises(InvalidPlanning):
        store.stamp_calendar([{"uid": uid, "kind": "meal", "state_sha256": "short"}])
    with pytest.raises(InvalidPlanning):
        store.stamp_calendar(
            [{"uid": uid, "kind": "meal", "state_sha256": SHA}] * 2
        )


def test_prune_calendar_removes_only_past_cancellations(store):
    store.stamp_calendar(
        [
            {"uid": "ph-test-1", "kind": "test", "state_sha256": SHA, "cancel_until": "2026-12-10"},
            {"uid": "ph-test-2", "kind": "test", "state_sha256": SHA, "cancel_until": "2026-12-11"},
            {"uid": "ph-test-3", "kind": "test", "state_sha256": SHA},
        ]
    )
    assert store.prune_calendar(TODAY) == 1
    assert [entry["uid"] for entry in store.calendar_entries()] == ["ph-test-2", "ph-test-3"]


# --------------------------------------------------------------------------- risk acceptance


def test_risk_acceptance_is_insert_only(store, home, clock):
    assert store.risk_acceptance("NUT-RA-1b") is None
    first = store.accept_risk("NUT-RA-1b", SHA)
    assert first == {
        "text_version": "NUT-RA-1b",
        "text_sha256": SHA,
        "accepted_at": clock.now.isoformat(),
    }
    clock.now += timedelta(days=1)
    second = store.accept_risk("NUT-RA-1b", "e" * 64)
    assert store.risk_acceptance("NUT-RA-1b") == second
    assert store.risk_acceptance("NUT-RA-2") is None
    assert store.risk_acceptance("not a version") is None
    with closing(sqlite3.connect(home / FILE_NAME)) as connection:
        for statement in ("UPDATE risk_acceptance SET data = x'00'", "DELETE FROM risk_acceptance"):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
    assert store.risk_acceptance("NUT-RA-1b") == second


@pytest.mark.parametrize(
    ("version", "sha"),
    [("NUT-RA-1b", "A" * 64), ("NUT-RA-1b", None), (None, SHA), ("RA-1b", SHA)],
)
def test_risk_acceptance_refusals(store, version, sha):
    with pytest.raises(InvalidPlanning):
        store.accept_risk(version, sha)
    assert store.risk_acceptance("NUT-RA-1b") is None
