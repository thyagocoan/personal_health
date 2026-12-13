"""NUT-06: pure nutrition planning rules (NUTRITION_AND_CALENDAR.md 4.1, 5.1, 5.2, 5.5).

Synthetic foods, history and profiles only. No food library file, network or owner data.
"""

from __future__ import annotations

import ast
import copy
import json
import re
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api import nutrition_plan as plan_rules
from api.food_library import FoodQueryError, planning_nutrients
from api.planning_store import (
    ALLERGENS,
    ITEM_NUTRIENTS,
    REVIEW_CODES,
    InvalidPlanning,
    PlanningStore,
    validate_plan,
)

CHECKOUT = Path(__file__).resolve().parents[2]
REGISTER_PATH = CHECKOUT / "src" / "api" / "nutrition_sources.json"
MODULE_PATH = CHECKOUT / "src" / "api" / "nutrition_plan.py"
TODAY = date(2026, 12, 11)
WEEK = date(2026, 12, 14)  # a Monday
UTC_ZONE = ZoneInfo("UTC")
SYDNEY = ZoneInfo("Australia/Sydney")
FILTER_NOTICE = plan_rules.PLAN_FILTER_NOTICE


# --------------------------------------------------------------------------- helpers


def register(usable: bool | object = False) -> dict:
    data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    for item in data["reference_items"]:
        if item["id"] == "nrv_amdr_adults":
            item["usable_as_bound"] = usable
    return data


def history(days: int, *, active=500, basal=1600, end: date = TODAY) -> list[dict]:
    return [
        {
            "day": (end - timedelta(days=offset)).isoformat(),
            "active_energy_kcal": active,
            "basal_energy_kcal": basal,
        }
        for offset in range(1, days + 1)
    ]


def bounds(*, usable=True, clinician=(), baseline=None) -> dict:
    return plan_rules.bound_set(
        register=register(usable),
        baseline=baseline or plan_rules.energy_baseline(history(20), TODAY),
        clinician=list(clinician),
    )


def clinician(nutrient: str, low=None, high=None) -> dict:
    return {
        "nutrient": nutrient,
        "low": low,
        "high": high,
        "source": "clinician",
        "source_label": "Example clinic",
        "note": None,
        "entered_at": "2026-12-03T10:00:00+00:00",
        "revision": 1,
    }


def food(
    ref: str,
    *,
    name: str = "Example food",
    group: str | None = "vegetables and vegetable products",
    basis: str = "rule:vegetables",
    contains: tuple[str, ...] = (),
    unclassified: bool = False,
    supplement: bool = False,
    kcal: float | None = 100.0,
    protein: float | None = 1.0,
    carb: float | None = 1.0,
    fat: float | None = 1.0,
    blr: tuple[str, ...] = (),
) -> dict:
    states = dict.fromkeys(ALLERGENS, "uncertain" if unclassified else "none_known")
    for allergen in contains:
        states[allergen] = "contains"
    values = {
        "energy_kj": None if kcal is None else kcal * 4.184,
        "protein_g": protein,
        "fat_g": fat,
        "saturated_fat_g": 0.5,
        "carb_g": carb,
        "sugars_g": 0.5,
        "fibre_g": 1.0,
        "sodium_mg": None,
    }
    nutrients = {}
    for key, value in values.items():
        if key in blr:
            nutrients[key] = {"per_100g": 0.0, "state": "blr", "unit": "g", "derivation": None}
        elif value is None:
            nutrients[key] = {"per_100g": None, "state": "missing", "unit": "g", "derivation": None}
        else:
            nutrients[key] = {"per_100g": value, "state": "value", "unit": "g", "derivation": None}
    energy = nutrients["energy_kj"]
    nutrients["energy_kcal"] = (
        {"per_100g": None, "state": "missing", "unit": "kcal", "derivation": None}
        if energy["per_100g"] is None
        else {
            "per_100g": energy["per_100g"] / 4.184,
            "state": energy["state"],
            "unit": "kcal",
            "derivation": "kJ / 4.184",
        }
    )
    return {
        "food_ref": ref,
        "name": name,
        "food_group": group,
        "is_supplement": supplement,
        "is_recipe": basis == "recipe",
        "nutrients": nutrients,
        "allergens": {
            "status": "uncertain" if unclassified else "classified",
            "basis": "unclassified" if unclassified else basis,
            "allergens": states,
        },
    }


class Library:
    """A synthetic food source with the `FoodLibrary` methods this module uses.

    `conflicts` follows NUT-02c: an unknown food, or a food not classified by the map with any
    allergen asked about, conflicts; otherwise any state other than `none_known` does.
    `verdict` replaces it, to show the module relies on `conflicts` alone.
    """

    def __init__(self, *records: dict, verdict=None):
        self.records = {record["food_ref"]: record for record in records}
        self.verdict = verdict
        self.conflict_calls: list[tuple[str, frozenset]] = []

    def lookup(self, food_ref: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}(:[A-Za-z0-9_.-]{1,40}){2}", food_ref):
            raise FoodQueryError("food_ref is not valid")
        return copy.deepcopy(self.records.get(food_ref))

    def conflicts(self, food_ref: str, allergens) -> bool:
        wanted = frozenset(allergens)
        self.conflict_calls.append((food_ref, wanted))
        if self.verdict is not None:
            return self.verdict
        record = self.records.get(food_ref)
        if record is None:
            return True
        block = record["allergens"]
        if block["status"] != "classified" and wanted:
            return True
        return any(block["allergens"][name] != "none_known" for name in wanted)


def item(record: dict, grams: float = 100.0) -> dict:
    return {
        "food_ref": record["food_ref"],
        "food_name": record["name"],
        "grams": grams,
        "nutrients": planning_nutrients(record, grams)["nutrients"],
    }


def meal(day: date, items: list[dict], slot="lunch", start="12:30") -> dict:
    return {
        "day": day.isoformat(),
        "slot": slot,
        "label": None,
        "start_local": start,
        "timing_basis": "schedule",
        "items": items,
    }


def profile(**extra) -> dict:
    return {
        "allergens": [],
        "intolerances": [],
        "pattern": "omnivore",
        "excluded_food_refs": [],
        "excluded_groups": [],
        "meal_schedule": {
            "work": [
                {"slot": "breakfast", "time": "07:00"},
                {"slot": "lunch", "time": "12:30"},
                {"slot": "dinner", "time": "18:30"},
            ],
            "free": [{"slot": "breakfast", "time": "08:30"}, {"slot": "lunch", "time": "13:00"}],
        },
        "meal_schedule_labels": {},
        "training_gap_before_min": 60,
        "training_gap_after_min": 30,
        "clinician_flag": "not_said",
        "sex_for_reference": "not_said",
        "goal": "not_set",
        "calendar_privacy": "minimal",
        **extra,
    }


WORK_WEEK = {
    key: {"day_type": "work" if key not in {"sat", "sun"} else "free", "wake": None, "bed": None}
    for key in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
}


def training(**days) -> dict:
    plan = {key: {"type": "rest", "minutes": None, "intensity": None} for key in WORK_WEEK}
    for key, session in days.items():
        plan[key] = {"intensity": "moderate", **session}
    return plan


def placed(days: list[dict], weekday: str) -> dict:
    day = next(day for day in days if day["weekday"] == weekday)
    return {meal["slot"]: meal for meal in day["meals"]} | {"_day": day}


# --------------------------------------------------------------------------- 4.1 baseline

RECORDED_DAYS_REQUIREMENT = (
    "At least 14 of the last 28 days need resting energy (and active energy for the app limit) "
    "from Apple Health."
)


def test_app_limit_needs_fourteen_days_with_both_totals():
    short = plan_rules.energy_baseline(history(13), TODAY)
    assert short["app_limit"] is None and short["floor"] is None
    assert short["codes"] == ["not_enough_recorded_days"]
    assert short["messages"] == ["Not enough recorded days."]
    # NUT-11 N3: the pinned sentence stays as it is; its context is a separate field.
    assert short["requirement"] == plan_rules.RECORDED_DAYS_REQUIREMENT
    assert short["requirement"] == RECORDED_DAYS_REQUIREMENT

    enough = plan_rules.energy_baseline(history(14, active=500, basal=1600), TODAY)
    assert enough["codes"] == [] and enough["requirement"] == RECORDED_DAYS_REQUIREMENT
    assert enough["app_limit"]["low"] == 1890  # 2100 - 10 %
    assert enough["app_limit"]["high"] == 2310  # 2100 + 10 %
    assert enough["app_limit"]["days"] == 14
    assert enough["app_limit"]["label"] == (
        "App limit: within 10 % of your recorded average daily energy use. "
        "Not a clinical recommendation."
    )
    assert enough["floor"] == {
        "value": 1600,
        "days": 14,
        "source": "floor",
        "label": "Energy floor: your recorded average resting energy use. A fixed product rule.",
    }
    assert enough["codes"] == []


def test_baseline_uses_the_28_days_before_today_only():
    rows = history(13) + [
        {"day": TODAY.isoformat(), "active_energy_kcal": 500, "basal_energy_kcal": 1600},
        {
            "day": (TODAY - timedelta(days=29)).isoformat(),
            "active_energy_kcal": 500,
            "basal_energy_kcal": 1600,
        },
    ]
    result = plan_rules.energy_baseline(rows, TODAY)
    assert result["app_limit"] is None
    assert result["window"] == {"first": "2026-11-13", "last": "2026-12-10"}


def test_baseline_edges_round_inward_and_floor_rounds_up():
    rows = history(14, active=500, basal=1600)
    rows[0]["basal_energy_kcal"] = 1601  # mean basal 1600.07, mean total 2100.07
    result = plan_rules.energy_baseline(rows, TODAY)
    assert result["floor"]["value"] == 1601
    assert result["app_limit"]["low"] == 1891  # ceil(1890.06)
    assert result["app_limit"]["high"] == 2310  # floor(2310.08)


def test_baseline_ignores_unrecorded_and_zero_resting_days():
    rows = history(20)
    for row in rows[:5]:
        row["basal_energy_kcal"] = 0
    for row in rows[5:8]:
        row["basal_energy_kcal"] = None
    for row in rows[8:12]:
        row["active_energy_kcal"] = None
    result = plan_rules.energy_baseline(rows, TODAY)
    # 12 days with a resting total (floor needs 14) and 8 with both totals.
    assert result["floor"] is None and result["app_limit"] is None


@pytest.mark.parametrize(
    "row",
    [
        {"day": "2026-12-01", "active_energy_kcal": -1, "basal_energy_kcal": 1600},
        {"day": "2026-12-01", "active_energy_kcal": True, "basal_energy_kcal": 1600},
        {"day": "2026-12-01", "active_energy_kcal": "500", "basal_energy_kcal": 1600},
        {"day": "not a day", "active_energy_kcal": 1, "basal_energy_kcal": 1600},
        {"day": "2026-12-01", "active_energy_kcal": float("nan"), "basal_energy_kcal": 1},
    ],
)
def test_baseline_refuses_malformed_rows(row):
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.energy_baseline([row], TODAY)


def test_baseline_refuses_duplicate_days():
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.energy_baseline(history(1) + history(1), TODAY)


def test_hard_floor_is_floor_then_app_limit_then_nothing():
    baseline = plan_rules.energy_baseline(history(20), TODAY)
    assert plan_rules.hard_energy_floor(baseline) == {"value": 1600, "basis": "floor"}
    no_floor = {**baseline, "floor": None}
    assert plan_rules.hard_energy_floor(no_floor) == {"value": 1890, "basis": "app_limit"}
    assert plan_rules.hard_energy_floor({"app_limit": None, "floor": None}) == {
        "value": None,
        "basis": None,
    }


# --------------------------------------------------------------------------- 4.1 AMDR flag


def test_amdr_is_not_a_bound_while_the_register_says_not_usable():
    data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    amdr = next(item for item in data["reference_items"] if item["id"] == "nrv_amdr_adults")
    assert amdr["usable_as_bound"] is False  # the checked-in register today
    assert plan_rules.reference_bounds(data) == {}
    ranges = plan_rules.bound_set(
        register=data, baseline=plan_rules.energy_baseline(history(20), TODAY), clinician=[]
    )["ranges"]
    for dimension in ("protein_pct", "fat_pct", "carb_pct"):
        assert ranges[dimension]["owner"] == {"low": None, "high": None}
        assert ranges[dimension]["ai"] is None


def test_amdr_flag_is_read_at_run_time():
    usable = plan_rules.reference_bounds(register(True))
    assert usable["protein_pct"]["low"] == 15 and usable["protein_pct"]["high"] == 25
    assert usable["fat_pct"]["low"] == 20 and usable["fat_pct"]["high"] == 35
    assert usable["carb_pct"]["low"] == 45 and usable["carb_pct"]["high"] == 65
    assert usable["carb_pct"]["label"] == "NHMRC population range for adults (AMDR)"
    assert plan_rules.reference_bounds(register(False)) == {}
    assert plan_rules.reference_bounds(register("true")) == {}  # only the JSON true counts
    assert plan_rules.reference_bounds(register(1)) == {}


@pytest.mark.parametrize(
    "values",
    [
        None,
        {"protein_pct_energy": [15, 25], "fat_pct_energy": [20, 35]},
        {
            "protein_pct_energy": [25, 15],
            "fat_pct_energy": [20, 35],
            "carbohydrate_pct_energy": [45, 65],
        },
        {
            "protein_pct_energy": [15, 125],
            "fat_pct_energy": [20, 35],
            "carbohydrate_pct_energy": [45, 65],
        },
        {
            "protein_pct_energy": ["15", 25],
            "fat_pct_energy": [20, 35],
            "carbohydrate_pct_energy": [45, 65],
        },
    ],
)
def test_malformed_amdr_values_mean_the_bound_is_not_used(values):
    data = register(True)
    for entry in data["reference_items"]:
        if entry["id"] == "nrv_amdr_adults":
            entry["values_reported"] = values
    assert plan_rules.reference_bounds(data) == {}
    assert plan_rules.reference_bounds({"reference_items": "x"}) == {}
    assert plan_rules.reference_bounds(None) == {}


def test_clinician_bound_label_names_the_entry_date():
    result = plan_rules.clinician_bounds([clinician("energy_kcal", 1700, 2600)])
    assert result["energy_kcal"]["label"] == "Entered by you from your clinician on 3 Dec 2026"
    assert result["energy_kcal"]["low"] == 1700 and result["energy_kcal"]["high"] == 2600


@pytest.mark.parametrize(
    "record",
    [
        {**clinician("energy_kcal"), "low": None, "high": None},
        {**clinician("energy_kcal"), "low": 3000, "high": 2000},
        {**clinician("carb_g"), "low": 10},
        {**clinician("energy_kcal", 1), "source": "reference"},
        {**clinician("energy_kcal", 1), "entered_at": "yesterday"},
    ],
)
def test_clinician_bounds_refuse_malformed_records(record):
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.clinician_bounds([record])


# --------------------------------------------------------------------------- owner targets (N0)


def test_owner_energy_inside_the_app_limit_passes():
    assert plan_rules.check_owner_targets({"energy_kcal": 2000}, bounds()) == {
        "ok": True,
        "refused": {},
        "messages": [],
        "requirement": None,
    }


def test_owner_energy_outside_the_app_limit_is_refused_without_a_clinician_bound():
    result = plan_rules.check_owner_targets({"energy_kcal": 2400}, bounds())
    assert result["refused"] == {"energy_kcal": ["outside_bounds"]}


def test_owner_targets_may_follow_a_wider_clinician_bound():
    wide = bounds(clinician=[clinician("energy_kcal", 1000, 2600)])
    assert plan_rules.check_owner_targets({"energy_kcal": 2400}, wide)["ok"] is True
    assert plan_rules.check_owner_targets({"energy_kcal": 1700}, wide)["ok"] is True  # < app low
    assert wide["ranges"]["energy_kcal"]["owner"] == {"low": 1600, "high": 2600}


def test_no_clinician_bound_lifts_the_resting_energy_floor():
    wide = bounds(clinician=[clinician("energy_kcal", 1000, 2600)])
    result = plan_rules.check_owner_targets({"energy_kcal": 1500}, wide)
    assert result["refused"] == {"energy_kcal": ["below_floor"]}


def test_a_narrower_clinician_bound_also_limits_owner_targets():
    narrow = bounds(clinician=[clinician("energy_kcal", None, 2000)])
    result = plan_rules.check_owner_targets({"energy_kcal": 2200}, narrow)
    assert result["refused"] == {"energy_kcal": ["outside_bounds"]}


def test_without_a_floor_nothing_below_the_app_limit_is_allowed():
    baseline = {**plan_rules.energy_baseline(history(20), TODAY), "floor": None}
    wide = bounds(baseline=baseline, clinician=[clinician("energy_kcal", 1000, 2600)])
    assert plan_rules.check_owner_targets({"energy_kcal": 1800}, wide)["refused"] == {
        "energy_kcal": ["below_floor"]
    }
    assert plan_rules.check_owner_targets({"energy_kcal": 1890}, wide)["ok"] is True


def test_without_floor_or_app_limit_no_energy_target_but_others_still_save():
    empty = bounds(usable=False, baseline=plan_rules.energy_baseline([], TODAY))
    result = plan_rules.check_owner_targets({"energy_kcal": 2000, "fibre_g": 30}, empty)
    assert result["refused"] == {"energy_kcal": ["not_enough_recorded_days"]}
    assert result["messages"] == ["Not enough recorded days."]
    assert result["requirement"] == RECORDED_DAYS_REQUIREMENT
    others = plan_rules.check_owner_targets({"fibre_g": 30, "protein_g": 90}, empty)
    assert others["ok"] is True and others["requirement"] is None


def test_owner_macro_percentages_use_the_amdr_only_when_usable():
    targets = {"energy_kcal": 2000, "protein_g": 150}  # 30 % of energy
    assert plan_rules.check_owner_targets(targets, bounds(usable=True))["refused"] == {
        "protein_g": ["outside_bounds"]
    }
    assert plan_rules.check_owner_targets(targets, bounds(usable=False))["ok"] is True
    widened = bounds(usable=True, clinician=[clinician("protein_pct", None, 32)])
    assert plan_rules.check_owner_targets(targets, widened)["ok"] is True


def test_percent_bound_without_an_energy_target_is_refused():
    result = plan_rules.check_owner_targets({"protein_g": 100}, bounds(usable=True))
    assert result["refused"] == {"protein_g": ["energy_needed_for_percent"]}
    assert plan_rules.check_owner_targets({"protein_g": 100}, bounds(usable=False))["ok"] is True


def test_owner_gram_targets_follow_clinician_bounds():
    limited = bounds(usable=False, clinician=[clinician("fibre_g", 20, 40)])
    assert plan_rules.check_owner_targets({"fibre_g": 45}, limited)["refused"] == {
        "fibre_g": ["outside_bounds"]
    }
    assert plan_rules.check_owner_targets({"fibre_g": 30}, limited)["ok"] is True


@pytest.mark.parametrize("targets", [{"energy_kcal": "2000"}, {"sugar_g": 1}, {"energy_kcal": -1}])
def test_owner_targets_refuse_malformed_values(targets):
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.check_owner_targets(targets, bounds())


# --------------------------------------------------------------------------- AI checks (N2)

GOOD_PROPOSAL = {
    "energy_kcal": 2000,
    "protein_g": 100,  # 20 %
    "carb_g": 250,  # 50 %
    "fat_g": 60,  # 27 %
    "fibre_g": 30,
}


def ai(values=None, *, goal="maintain", height=175, weight=70, **bound_args) -> list[str]:
    return plan_rules.check_ai_proposal(
        GOOD_PROPOSAL if values is None else values,
        bounds(**bound_args),
        goal=goal,
        height_cm=height,
        weight_kg=weight,
    )


def test_ai_proposal_inside_the_intersection_passes():
    assert ai() == []


def test_a_wide_clinician_bound_does_not_widen_an_ai_proposal():
    values = {**GOOD_PROPOSAL, "energy_kcal": 2500, "carb_g": 375}
    assert ai(values, clinician=[clinician("energy_kcal", 1000, 4000)]) == ["outside_bounds"]


def test_a_narrow_clinician_bound_narrows_an_ai_proposal():
    assert ai(clinician=[clinician("energy_kcal", None, 1950)]) == ["outside_bounds"]
    assert ai(clinician=[clinician("protein_g", None, 90)]) == ["outside_bounds"]
    assert ai(clinician=[clinician("carb_pct", 55, None)]) == ["outside_bounds"]


def test_ai_proposal_below_the_floor_is_refused_whatever_the_clinician_bound():
    baseline = plan_rules.energy_baseline(history(20, active=200, basal=1900), TODAY)
    # app limit 1890-2310, floor 1900; a clinician low of 1000 does not lower the floor.
    values = {**GOOD_PROPOSAL, "energy_kcal": 1895, "carb_g": 234}
    codes = ai(values, baseline=baseline, clinician=[clinician("energy_kcal", 1000, None)])
    assert codes == ["below_floor"]


def test_ai_needs_the_app_limit_and_a_usable_reference():
    no_days = plan_rules.energy_baseline(history(10), TODAY)
    assert ai(baseline=no_days) == ["not_enough_recorded_days"]
    assert ai(usable=False) == ["reference_bound_unavailable"]


def test_ai_macro_energy_must_agree_within_five_percent():
    # Macro energy is 4 x protein + 4 x carbohydrate + 9 x fat against 2,000 kcal.
    assert ai({**GOOD_PROPOSAL, "carb_g": 291}) == ["macro_energy_mismatch"]  # 2,104: +5.2 %
    assert ai({**GOOD_PROPOSAL, "carb_g": 290}) == []  # 2,100: +5.0 %, allowed


def test_ai_values_must_all_be_present():
    assert ai({**GOOD_PROPOSAL, "fibre_g": None}) == ["incomplete_values"]


def test_lose_is_not_proposed_under_bmi_18_5_or_without_bmi():
    assert ai(goal="lose", height=180, weight=59.8) == ["lose_not_proposed"]  # 18.46
    assert ai(goal="lose", height=180, weight=59.94) == []  # 18.5
    assert ai(goal="lose", height=None, weight=70) == ["lose_not_proposed"]
    assert ai(goal="lose", height=175, weight=None) == ["lose_not_proposed"]
    assert ai(goal="lose", height=True, weight=70) == ["lose_not_proposed"]
    assert ai(goal="maintain", height=None, weight=None) == []
    assert plan_rules.TEXTS["lose_not_proposed"] == (
        "Weight-loss targets are not proposed at the weight and height in your profile. "
        "This is a fixed product rule. Your clinician can help with goals."
    )


def test_lose_rule_boundary():
    assert plan_rules.lose_proposal_allowed(200, 74) is True  # 18.5 exactly
    assert plan_rules.lose_proposal_allowed(200, 73.99) is False
    assert plan_rules.lose_proposal_allowed(float("nan"), 70) is False
    assert plan_rules.lose_proposal_allowed(0, 70) is False


# --------------------------------------------------------------------------- food filters

PLAIN = food("afcd:r3:V1", name="Example vegetable")


@pytest.mark.parametrize(
    ("record", "entries", "codes"),
    [
        (PLAIN, {}, []),
        (food("afcd:r3:S1", contains=("sesame",)), {"allergens": ["sesame"]}, ["allergen"]),
        (food("afcd:r3:S1", contains=("sesame",)), {"allergens": ["peanut"]}, []),
        (food("afcd:r3:U1", unclassified=True), {"allergens": ["peanut"]}, ["allergen_uncertain"]),
        (food("afcd:r3:U1", unclassified=True), {}, []),
        (food("afcd:r3:P1", supplement=True), {}, ["supplement"]),
        (PLAIN, {"excluded_food_refs": ["afcd:r3:V1"]}, ["excluded_food"]),
        (PLAIN, {"excluded_groups": ["Vegetables AND vegetable products"]}, ["excluded_group"]),
        (food("afcd:r3:G0", group=None), {"excluded_groups": ["Fruit"]}, ["excluded_group"]),
        (food("afcd:r3:G0", group=None), {}, []),
        (food("afcd:r3:M1", basis="rule:dairy", contains=("milk",)), {"intolerances": ["lactose"]},
         ["intolerance"]),
        (food("afcd:r3:W1", basis="rule:grains", contains=("wheat", "gluten_cereals")),
         {"intolerances": ["gluten"]}, ["intolerance"]),
        (food("afcd:r3:U1", unclassified=True), {"intolerances": ["gluten"]}, ["intolerance"]),
    ],
)
def test_food_filters(record, entries, codes):
    library = Library(record)
    assert plan_rules.food_review_codes(record["food_ref"], profile(**entries), library) == codes
    assert plan_rules.food_passes(record["food_ref"], profile(**entries), library) is (not codes)


def test_unknown_foods_fail_closed():
    assert plan_rules.food_review_codes("afcd:r3:X9", profile(), Library()) == ["unknown_food"]
    assert plan_rules.food_review_codes("bad ref", profile(), Library()) == ["unknown_food"]


@pytest.mark.parametrize("flag", ["missing", None, 1, "false"])
def test_a_food_not_marked_as_no_supplement_is_never_offered(flag):
    record = copy.deepcopy(PLAIN)
    if flag == "missing":
        del record["is_supplement"]
    else:
        record["is_supplement"] = flag
    assert plan_rules.food_review_codes("afcd:r3:V1", profile(), Library(record)) == [
        "supplement"
    ]


def test_allergen_decisions_come_only_from_conflicts():
    # The map says none_known, but conflicts() says the food conflicts: it is excluded.
    yes = Library(PLAIN, verdict=True)
    assert plan_rules.food_review_codes("afcd:r3:V1", profile(allergens=["egg"]), yes) == [
        "allergen_uncertain"
    ]
    assert yes.conflict_calls == [("afcd:r3:V1", frozenset({"egg"}))]
    # The map says uncertain, but conflicts() says no conflict: nothing is re-derived here.
    unclassified = food("afcd:r3:U1", unclassified=True)
    no = Library(unclassified, verdict=False)
    entries = profile(allergens=["egg"], intolerances=["lactose"], pattern="vegetarian")
    assert plan_rules.food_review_codes("afcd:r3:U1", entries, no) == ["pattern"]  # basis only
    assert ("afcd:r3:U1", frozenset({"milk"})) in no.conflict_calls
    assert ("afcd:r3:U1", frozenset({"fish", "crustacea", "molluscs"})) in no.conflict_calls


@pytest.mark.parametrize(
    ("basis", "contains", "allowed"),
    [
        ("rule:vegetables", (), {"omnivore", "pescatarian", "vegetarian", "vegan"}),
        ("rule:dairy", ("milk",), {"omnivore", "pescatarian", "vegetarian"}),
        ("rule:egg", ("egg",), {"omnivore", "pescatarian", "vegetarian"}),
        ("rule:sugars", (), {"omnivore", "pescatarian", "vegetarian"}),
        ("rule:seafood", ("fish",), {"omnivore", "pescatarian"}),
        ("rule:meat", (), {"omnivore"}),
        ("recipe", (), {"omnivore"}),
        ("rule:something_new", (), {"omnivore"}),
        ("rule:vegetables", ("milk",), {"omnivore", "pescatarian", "vegetarian"}),
    ],
)
def test_eating_pattern_fails_closed(basis, contains, allowed):
    library = Library(food("afcd:r3:Q1", basis=basis, contains=contains))
    for pattern in ("omnivore", "pescatarian", "vegetarian", "vegan"):
        codes = plan_rules.food_review_codes("afcd:r3:Q1", profile(pattern=pattern), library)
        assert (codes == []) is (pattern in allowed), pattern
        assert codes in ([], ["pattern"])


def test_unclassified_food_passes_only_omnivore():
    library = Library(food("afcd:r3:U1", unclassified=True))
    assert plan_rules.food_passes("afcd:r3:U1", profile(pattern="omnivore"), library)
    assert not plan_rules.food_passes("afcd:r3:U1", profile(pattern="pescatarian"), library)


def test_filters_refuse_a_malformed_profile():
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.food_review_codes("afcd:r3:V1", profile(allergens=["kiwi"]), Library(PLAIN))
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.food_review_codes("afcd:r3:V1", profile(pattern="paleo"), Library(PLAIN))


# --------------------------------------------------------------------------- N-2 re-check

SESAME = food("afcd:r3:S1", name="Example seed paste", basis="rule:nuts_and_seeds",
              contains=("sesame",))
FISH = food("afcd:r3:F1", name="Example fish", basis="rule:seafood", contains=("fish",))


def stored_plan(plan_id, version, state, records, week=WEEK) -> dict:
    return {
        "plan_id": plan_id,
        "version": version,
        "state": state,
        "review_codes": [],
        "week_start": week.isoformat(),
        "meals": [meal(week, [item(record) for record in records])],
    }


def test_review_returns_codes_for_failing_open_plans_only():
    lookup = Library(PLAIN, SESAME, FISH)
    plans = [
        stored_plan("b" * 32, 2, "accepted", [PLAIN, SESAME, FISH]),
        stored_plan("a" * 32, 1, "draft", [PLAIN]),
        stored_plan("c" * 32, 1, "draft", [SESAME]),
        stored_plan("d" * 32, 1, "needs_review", [SESAME]),
        stored_plan("e" * 32, 1, "superseded", [SESAME]),
    ]
    entries = profile(allergens=["sesame"], pattern="vegetarian")
    result = plan_rules.review_plans(entries, plans, lookup)
    assert result == [
        {"plan_id": "b" * 32, "version": 2, "review_codes": ["allergen", "pattern"]},
        {"plan_id": "c" * 32, "version": 1, "review_codes": ["allergen"]},
    ]
    assert plan_rules.review_plans(entries, list(reversed(plans)), lookup) == result
    for row in result:
        assert set(row["review_codes"]) <= set(REVIEW_CODES)


def test_review_flags_foods_no_longer_in_the_build():
    plans = [stored_plan("a" * 32, 1, "accepted", [PLAIN])]
    assert plan_rules.review_plans(profile(), plans, Library()) == [
        {"plan_id": "a" * 32, "version": 1, "review_codes": ["unknown_food"]}
    ]
    plans[0]["meals"][0]["items"][0]["food_ref"] = "not a ref"
    assert plan_rules.review_plans(profile(), plans, Library(PLAIN))[0]["review_codes"] == [
        "unknown_food"
    ]


def test_failing_foods_and_the_needs_review_text():
    plan = stored_plan("a" * 32, 1, "accepted", [PLAIN, SESAME, SESAME, FISH])
    failing = plan_rules.failing_foods(
        profile(allergens=["sesame", "fish"]), plan, Library(PLAIN, SESAME, FISH)
    )
    assert [food_["food_ref"] for food_ in failing] == ["afcd:r3:S1", "afcd:r3:F1"]
    assert plan_rules.needs_review_text(failing) == (
        "This plan has foods that no longer pass your allergy or food entries: "
        "Example seed paste, Example fish. Edit the plan before using it."
    )


def _store(tmp_path) -> PlanningStore:
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return PlanningStore(tmp_path, now=lambda: datetime(2026, 12, 11, 9, 0, tzinfo=UTC))


def _store_profile(**extra) -> dict:
    fields = profile(**extra)
    for key in ("clinician_flag", "sex_for_reference", "goal", "calendar_privacy"):
        fields.pop(key)
    return fields


def _plan_fields(records) -> dict:
    return {
        "week_start": WEEK.isoformat(),
        "target_version": None,
        "food_build": "foods-2026-12-01",
        "created_by": "owner",
        "solver": None,
        "meals": [meal(WEEK, [item(record) for record in records])],
    }


def test_make_review_is_the_planning_store_callback(tmp_path):
    store = _store(tmp_path)
    review = plan_rules.make_review(Library(PLAIN, SESAME))
    store.save_profile(_store_profile(), 0, review, TODAY)
    kept = store.create_plan(_plan_fields([PLAIN]))
    flagged = store.create_plan(_plan_fields([PLAIN, SESAME]))
    result = store.save_profile(_store_profile(allergens=["sesame"]), 1, review, TODAY)
    assert result["needs_review"] == [
        {"plan_id": flagged["plan_id"], "version": 1, "review_codes": ["allergen"]}
    ]
    assert store.plan(flagged["plan_id"], None)["state"] == "needs_review"
    assert store.plan(kept["plan_id"], None)["state"] == "draft"
    with pytest.raises(InvalidPlanning):
        store.accept_plan(flagged["plan_id"], 1, False)


def test_a_failed_recheck_leaves_profile_and_plans_unchanged(tmp_path):
    store = _store(tmp_path)
    store.save_profile(_store_profile(), 0, plan_rules.make_review(Library(PLAIN)), TODAY)
    created = store.create_plan(_plan_fields([PLAIN]))

    class Broken(Library):
        def lookup(self, food_ref):
            raise OSError("food library unreadable")

    with pytest.raises(OSError):
        store.save_profile(
            _store_profile(allergens=["egg"]), 1, plan_rules.make_review(Broken()), TODAY
        )
    assert store.profile()["allergens"] == []
    assert store.plan(created["plan_id"], None)["state"] == "draft"


# --------------------------------------------------------------------------- totals


def snap(**states) -> dict:
    nutrients = {name: {"amount": "1", "state": "known"} for name in ITEM_NUTRIENTS}
    for name, value in states.items():
        if value is None:
            nutrients[name] = {"amount": None, "state": "missing"}
        elif value == "blr":
            nutrients[name] = {"amount": "0", "state": "below_reporting_limit"}
        else:
            nutrients[name] = {"amount": value, "state": "known"}
    return {"food_ref": "afcd:r3:V1", "food_name": "Example", "grams": 100, "nutrients": nutrients}


def test_totals_known_below_limit_incomplete_and_missing():
    totals = plan_rules.nutrient_totals(
        [
            snap(protein_g="0.1", fat_g="2", sodium_mg=None, fibre_g=None),
            snap(protein_g="0.2", fat_g="blr", sodium_mg=None, sugars_g=None),
            snap(protein_g="3", fat_g="blr", sodium_mg=None),
        ]
    )
    assert totals["protein_g"] == {
        "amount": "3.3",
        "state": "known",
        "complete": True,
        "unit": "g",
        "items": 3,
        "missing_items": 0,
        "below_reporting_limit_items": 0,
        "labels": [],
    }
    assert totals["fat_g"]["amount"] == "2" and totals["fat_g"]["state"] == "known"
    assert totals["fat_g"]["below_reporting_limit_items"] == 2
    assert totals["fat_g"]["labels"] == [
        {
            "code": "below_reporting_limit",
            "n": 2,
            "m": 3,
            "nutrient": "fat",
            "text": "Includes 2 values reported as 0 or below the limit of reporting; they are "
            "counted as 0.",
        }
    ]
    assert totals["sugars_g"]["state"] == "partial"
    assert totals["sugars_g"]["amount"] == "2" and totals["sugars_g"]["missing_items"] == 1
    assert totals["sugars_g"]["complete"] is False
    assert totals["sugars_g"]["labels"] == [
        {
            "code": "partial",
            "n": 1,
            "m": 3,
            "nutrient": "sugars",
            "text": "Partial total: 1 of 3 foods have no sugars value in the source database, "
            "so this total counts only the others.",
        }
    ]
    assert totals["sodium_mg"]["state"] == "missing" and totals["sodium_mg"]["amount"] is None
    assert totals["sodium_mg"]["unit"] == "mg" and totals["energy_kcal"]["unit"] == "kcal"


def test_only_below_limit_values_total_zero_with_the_label():
    totals = plan_rules.nutrient_totals([snap(fibre_g="blr"), snap(fibre_g="blr")])
    assert totals["fibre_g"]["amount"] == "0" and totals["fibre_g"]["state"] == "known"
    assert [label["code"] for label in totals["fibre_g"]["labels"]] == ["below_reporting_limit"]
    assert totals["fibre_g"]["labels"][0]["n"] == 2


def test_partial_and_below_limit_labels_together():
    totals = plan_rules.nutrient_totals([snap(fibre_g="blr"), snap(fibre_g=None)])
    assert totals["fibre_g"]["state"] == "partial"
    assert [label["text"] for label in totals["fibre_g"]["labels"]] == [
        "Includes 1 values reported as 0 or below the limit of reporting; they are counted as 0.",
        ("Partial total: 1 of 2 foods have no fibre value in the source database, so this total "
        "counts only the others."),
    ]


def test_no_items_is_missing_not_zero():
    totals = plan_rules.nutrient_totals([])
    assert all(total["state"] == "missing" for total in totals.values())
    assert all(total["amount"] is None for total in totals.values())


@pytest.mark.parametrize(
    "entry",
    [
        {"amount": "0", "state": "missing"},
        {"amount": "1", "state": "below_reporting_limit"},
        {"amount": 1, "state": "known"},
        {"amount": "-1", "state": "known"},
        {"amount": "NaN", "state": "known"},
        {"amount": "x", "state": "known"},
    ],
)
def test_totals_refuse_malformed_snapshots(entry):
    bad = snap()
    bad["nutrients"]["fat_g"] = entry
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.nutrient_totals([bad])


def test_plan_totals_lists_every_day_of_the_week():
    plan = {"week_start": WEEK.isoformat(), "meals": [meal(WEEK, [snap(protein_g="2")])]}
    result = plan_rules.plan_totals(plan)
    assert [day["day"] for day in result["days"]] == [
        (WEEK + timedelta(days=offset)).isoformat() for offset in range(7)
    ]
    assert result["days"][0]["totals"]["protein_g"]["amount"] == "2"
    assert result["days"][1]["totals"]["protein_g"]["state"] == "missing"
    assert result["week"]["protein_g"]["amount"] == "2"
    assert result["filter_notice"] == FILTER_NOTICE
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.plan_totals({**plan, "week_start": "2026-12-15"})


# --------------------------------------------------------------------------- 5.2 solver

GRAIN = food("afcd:r3:A1", name="Example grain", basis="rule:grains", kcal=400, protein=10,
             carb=70, fat=8)
BEAN = food("afcd:r3:B1", name="Example bean", basis="rule:legumes", kcal=200, protein=25,
            carb=0, fat=10)
TARGETS = {"energy_kcal": 900, "protein_g": 52.5, "carb_g": 105, "fat_g": 27, "fibre_g": None}


def solve(meals, targets=None, floor=800, records=(GRAIN, BEAN)):
    return plan_rules.solve_plan(
        meals, TARGETS if targets is None else targets, Library(*records), energy_floor=floor
    )


def day_meals(day=WEEK, grains=100.0, beans=100.0):
    return [meal(day, [item(GRAIN, grains), item(BEAN, beans)])]


def test_solver_scales_portions_toward_the_targets():
    result = solve(day_meals())
    grams = [entry["grams"] for entry in result["meals"][0]["items"]]
    assert grams == [150.0, 150.0]
    assert result["acceptable"] is True and result["codes"] == []
    day = result["solver"]["days"][0]
    assert day["residuals"]["energy_kcal"]["pct"] == "0.0"
    assert day["residuals"]["energy_kcal"]["line"] == "Energy 900 of 900 kcal (0.0 %)"
    snapshot = result["meals"][0]["items"][0]["nutrients"]
    assert snapshot == planning_nutrients(GRAIN, 150.0)["nutrients"]


def test_solver_factors_stay_within_half_and_double():
    result = solve(day_meals(), targets={"energy_kcal": 3000}, floor=500)
    assert [entry["grams"] for entry in result["meals"][0]["items"]] == [200.0, 200.0]
    low = solve(day_meals(), targets={"energy_kcal": 100}, floor=50)
    assert [entry["grams"] for entry in low["meals"][0]["items"]] == [50.0, 50.0]


def test_solver_respects_the_5_to_600_gram_item_limits():
    result = solve(day_meals(grains=400.0, beans=8.0), targets={"energy_kcal": 9000}, floor=0)
    assert [entry["grams"] for entry in result["meals"][0]["items"]] == [600.0, 16.0]
    small = solve(day_meals(grains=8.0, beans=8.0), targets={"energy_kcal": 1}, floor=0)
    assert [entry["grams"] for entry in small["meals"][0]["items"]] == [5.0, 5.0]


def test_residual_over_ten_percent_blocks_acceptance_with_the_fixed_text():
    result = solve(day_meals(), targets={"energy_kcal": 3000}, floor=500)
    assert result["acceptable"] is False and result["codes"] == ["residual_over_limit"]
    assert result["messages"] == [
        ("Totals differ from your accepted targets by more than 10 %: "
        "Energy 1,200 of 3,000 kcal (−60.0 %). Edit the plan before accepting it.")
    ]
    assert result["solver"]["days"][0]["residuals"]["energy_kcal"]["pct"] == "-60.0"


def test_residual_of_exactly_ten_percent_is_allowed():
    # Both foods at 2.0 give 1200 kcal; a target of 1333.33 is 10.0 % away after rounding.
    result = solve(day_meals(), targets={"energy_kcal": 1333.33}, floor=500)
    assert result["solver"]["days"][0]["residuals"]["energy_kcal"]["pct"] == "-10.0"
    assert result["acceptable"] is True


def test_a_day_below_the_energy_floor_blocks_acceptance():
    result = solve(day_meals(), targets={}, floor=800)
    assert result["codes"] == ["below_floor"]
    assert result["solver"]["days"][0]["below_floor"] is True
    assert result["messages"] == [
        ("A day's energy total is below the energy floor (your recorded average resting energy "
        "use), or it is missing or partial, so it cannot be checked against the floor. Edit the "
        "plan before accepting it.")
    ]


def test_no_floor_at_all_blocks_acceptance():
    result = solve(day_meals(), floor=None)
    assert result["acceptable"] is False and result["codes"] == ["energy_floor_unavailable"]


def test_solver_never_presents_an_incomplete_total_as_complete():
    no_fat = food("afcd:r3:N1", name="Example no fat value", kcal=300, protein=5, carb=60,
                  fat=None)
    meals = [meal(WEEK, [item(no_fat), item(BEAN)])]
    result = solve(meals, records=(no_fat, BEAN))
    residual = result["solver"]["days"][0]["residuals"]["fat_g"]
    assert residual["state"] == "partial"
    assert "total_partial" in result["codes"] and result["acceptable"] is False
    # NUT-11 S1: a partial total is labelled in its residual line.
    assert residual["line"] == "Fat 20 of 27 g (−25.9 %), partial total"
    assert residual["pct"] == "-25.9" and residual["total"] == "20"


@pytest.mark.parametrize(
    ("missing", "nutrient", "line"),
    [
        ({"fat": None}, "fat_g", "Fat: no value in the source database (target 27 g)"),
        ({"kcal": None}, "energy_kcal",
         "Energy: no value in the source database (target 900 kcal)"),
    ],
)
def test_a_missing_solved_total_is_not_zero_and_has_no_percentage(missing, nutrient, line):
    """NUT-11 S1: no value at all is never shown as "0 of 27 g (-100.0 %)"."""
    values = {"kcal": 300, "protein": 5, "carb": 60, "fat": 2, **missing}
    blank = food("afcd:r3:N2", name="Example blank value", **values)
    result = solve([meal(WEEK, [item(blank)])], records=(blank,))
    residual = result["solver"]["days"][0]["residuals"][nutrient]
    assert residual == {
        "total": None,
        "target": residual["target"],
        "pct": None,
        "state": "missing",
        "line": line,
    }
    assert "%" not in residual["line"]
    # Acceptance stays blocked by total_partial; no residual sentence quotes the missing total.
    assert "total_partial" in result["codes"] and result["acceptable"] is False
    assert not any(line in message for message in result["messages"])


def test_below_limit_values_count_as_zero_in_the_solver():
    trace = food("afcd:r3:T1", name="Example trace fat", kcal=300, protein=5, carb=60,
                 blr=("fat_g",))
    meals = [meal(WEEK, [item(trace), item(BEAN)])]
    result = solve(meals, targets={"energy_kcal": 500}, records=(trace, BEAN), floor=400)
    assert result["solver"]["days"][0]["residuals"]["energy_kcal"]["state"] == "known"
    assert result["meals"][0]["items"][0]["nutrients"]["fat_g"] == {
        "amount": "0",
        "state": "below_reporting_limit",
    }


def test_solver_keeps_unknown_foods_and_refuses_acceptance():
    meals = [meal(WEEK, [item(GRAIN), item(BEAN)])]
    result = solve(meals, records=(GRAIN,))
    assert "unknown_food" in result["codes"]
    assert result["meals"][0]["items"][1] == item(BEAN)


@pytest.mark.parametrize("flag", [True, "missing"])
def test_solver_never_sizes_a_supplement(flag):
    pill = copy.deepcopy(BEAN)
    if flag == "missing":
        del pill["is_supplement"]
    else:
        pill["is_supplement"] = True
    meals = [meal(WEEK, [item(GRAIN), item(pill)])]
    result = solve(meals, records=(GRAIN, pill))
    assert "supplement" in result["codes"] and result["acceptable"] is False
    assert result["meals"][0]["items"][1] == item(pill)


def test_every_plan_result_carries_the_filter_notice():
    assert solve(day_meals())["filter_notice"] == FILTER_NOTICE
    assert FILTER_NOTICE == (
        "Filtered using your allergy and food entries and a curated allergen map. Not a "
        "guarantee; check labels. Cross-contact is not checked."
    )


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (None, set()),
        ({}, set()),
        ({"pattern": "vegan"}, {"pattern_notice"}),
        ({"pattern": "pescatarian"}, {"pattern_notice"}),
        ({"intolerances": ["gluten"]}, {"intolerance_notice"}),
        ({"pattern": "vegetarian", "intolerances": ["lactose"]},
         {"pattern_notice", "intolerance_notice"}),
    ],
)
def test_plan_results_carry_pattern_and_intolerance_notices(entries, expected):
    """NUT-02d S2: the notices appear only when the pattern or an intolerance applies."""
    owner = None if entries is None else profile(**entries)
    keys = {"pattern_notice", "intolerance_notice"}
    solved = plan_rules.solve_plan(
        day_meals(), TARGETS, Library(GRAIN, BEAN), energy_floor=800, profile=owner
    )
    plan = {"week_start": WEEK.isoformat(), "meals": [meal(WEEK, [snap(protein_g="2")])]}
    totals = plan_rules.plan_totals(plan, profile=owner)
    for result in (solved, totals):
        assert set(result) & keys == expected
        assert result["filter_notice"] == FILTER_NOTICE
        if "pattern_notice" in expected:
            assert result["pattern_notice"] == plan_rules.PATTERN_NOTICE
        if "intolerance_notice" in expected:
            assert result["intolerance_notice"] == plan_rules.INTOLERANCE_NOTICE


def test_plan_notices_refuse_a_malformed_profile():
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.solve_plan(
            day_meals(), TARGETS, Library(GRAIN, BEAN), energy_floor=800,
            profile={"pattern": "carnivore"},
        )
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.plan_totals(
            {"week_start": WEEK.isoformat(), "meals": []}, profile={"intolerances": ["x"]}
        )


def test_intolerance_notice_matches_what_the_filter_excludes():
    """The text names wheat, barley, oats and rye: gluten filters wheat and gluten_cereals."""
    assert plan_rules._INTOLERANCE_ALLERGENS == {
        "lactose": ("milk",),
        "gluten": ("gluten_cereals", "wheat"),
    }
    assert plan_rules.INTOLERANCE_NOTICE == (
        "Lactose is filtered as milk and gluten as wheat, barley, oats and rye, so lactose-free "
        "and gluten-free products are left out too. Cross-contact is not checked."
    )
    assert plan_rules.PATTERN_NOTICE == (
        "Eating pattern is judged from the food's generic name and group. Ingredients such as "
        "animal rennet or gelatine are not checked; check labels."
    )


def test_solver_is_deterministic_and_does_not_change_its_input():
    meals = day_meals() + day_meals(WEEK + timedelta(days=1), grains=60.0, beans=180.0)
    before = copy.deepcopy(meals)
    first = solve(meals)
    assert first == solve(copy.deepcopy(meals))
    assert meals == before
    assert [day["day"] for day in first["solver"]["days"]] == ["2026-12-14", "2026-12-15"]


def test_solved_plan_is_accepted_by_the_planning_store_validation():
    result = solve(day_meals())
    fields = {
        "week_start": WEEK.isoformat(),
        "target_version": 1,
        "food_build": "foods-2026-12-01",
        "created_by": "owner",
        "solver": result["solver"],
        "meals": result["meals"],
    }
    assert validate_plan(fields)["solver"] == result["solver"]


# --------------------------------------------------------------------------- 5.1 placement


def place(training_plan, *, zone=UTC_ZONE, week=WEEK, **entries):
    return plan_rules.place_meals(
        week_start=week,
        profile=profile(**entries),
        routine=WORK_WEEK,
        training_plan=training_plan,
        timezone=zone,
    )


def test_meals_follow_the_schedule_for_each_day_type():
    days = place(None)
    assert len(days) == 7
    monday = placed(days, "mon")
    assert [meal["start_local"] for meal in monday["_day"]["meals"]] == ["07:00", "12:30", "18:30"]
    assert all(meal["timing_basis"] == "schedule" for meal in monday["_day"]["meals"])
    saturday = placed(days, "sat")
    assert saturday["_day"]["day_type"] == "free"
    assert [meal["slot"] for meal in saturday["_day"]["meals"]] == ["breakfast", "lunch"]


def test_a_slot_inside_the_session_window_moves_to_the_nearer_edge():
    days = place(training(mon={"type": "run", "minutes": 45, "start_time": "12:00"}))
    monday = placed(days, "mon")
    # Window 11:00 to 13:15; lunch at 12:30 is 45 minutes from the end and 90 from the start.
    assert monday["lunch"]["start_local"] == "13:15"
    assert monday["lunch"]["scheduled_local"] == "12:30"
    assert monday["lunch"]["timing_basis"] == "moved_for_training"
    assert monday["breakfast"]["timing_basis"] == "schedule"
    assert monday["_day"]["window"]["label"] == "your spacing setting"
    assert placed(days, "tue")["lunch"]["timing_basis"] == "schedule"


def test_a_tie_moves_to_the_earlier_edge():
    schedule = {"work": [{"slot": "snack_1", "time": "07:45"}], "free": []}
    days = place(
        training(mon={"type": "run", "minutes": 30, "start_time": "07:30"}),
        meal_schedule=schedule,
        training_gap_before_min=30,
        training_gap_after_min=30,
    )
    assert placed(days, "mon")["snack_1"]["start_local"] == "07:00"


def test_a_slot_on_the_window_edge_does_not_move():
    days = place(training(mon={"type": "run", "minutes": 30, "start_time": "08:00"}))
    assert placed(days, "mon")["breakfast"]["timing_basis"] == "schedule"  # 07:00 is the edge


def test_no_start_time_means_no_move_and_the_fixed_text():
    days = place(training(mon={"type": "run", "minutes": 45}))
    monday = placed(days, "mon")
    assert monday["lunch"]["start_local"] == "12:30"
    assert monday["_day"]["codes"] == ["no_start_time"]
    assert monday["_day"]["messages"] == [
        "Add a start time to your training plan to place meals around it."
    ]


def test_no_spacing_setting_means_no_move():
    days = place(
        training(mon={"type": "run", "minutes": 45, "start_time": "12:00"}),
        training_gap_before_min=None,
    )
    monday = placed(days, "mon")
    assert monday["lunch"]["timing_basis"] == "schedule"
    assert monday["_day"]["codes"] == ["no_spacing_setting"]
    assert monday["_day"]["messages"] == []


def test_a_move_never_lands_on_another_meal():
    schedule = {
        "work": [{"slot": "breakfast", "time": "07:00"}, {"slot": "snack_1", "time": "07:40"}],
        "free": [],
    }
    days = place(
        training(mon={"type": "run", "minutes": 30, "start_time": "07:30"}),
        meal_schedule=schedule,
        training_gap_before_min=30,
        training_gap_after_min=30,
    )
    monday = placed(days, "mon")
    assert monday["breakfast"]["start_local"] == "07:00"
    assert monday["snack_1"]["start_local"] == "08:30"  # 07:00 is taken


def test_a_move_never_crosses_midnight():
    schedule = {"work": [{"slot": "snack_1", "time": "00:30"}], "free": []}
    days = place(
        training(mon={"type": "run", "minutes": 120, "start_time": "00:15"}),
        meal_schedule=schedule,
        training_gap_before_min=30,
        training_gap_after_min=60,
    )
    # The nearer edge is 23:45 on the day before, so the later edge is used.
    assert placed(days, "mon")["snack_1"]["start_local"] == "03:15"


def test_a_meal_that_cannot_move_stays_with_the_fixed_text():
    schedule = {
        "work": [{"slot": "snack_2", "time": "22:30"}, {"slot": "snack_3", "time": "23:30"}],
        "free": [],
    }
    days = place(
        training(mon={"type": "run", "minutes": 90, "start_time": "23:00"}),
        meal_schedule=schedule,
        training_gap_before_min=30,
        training_gap_after_min=30,
    )
    monday = placed(days, "mon")
    assert monday["snack_3"]["start_local"] == "23:30"
    assert monday["snack_3"]["timing_basis"] == "schedule"
    assert monday["snack_3"]["not_moved"] is True
    assert monday["_day"]["messages"] == [
        "This meal could not be moved around your session; it stays at its usual time."
    ]


def test_placement_counts_real_minutes_across_a_daylight_saving_change():
    # Sydney moves from 02:00 to 03:00 on Sunday 4 October 2026. A 60-minute session from
    # 01:30 ends at 03:30 local time; with 30 minutes after, the window ends at 04:00.
    schedule = {"work": [], "free": [{"slot": "breakfast", "time": "03:40"}]}
    days = place(
        training(sun={"type": "run", "minutes": 60, "start_time": "01:30"}),
        zone=SYDNEY,
        week=date(2026, 9, 28),
        meal_schedule=schedule,
        training_gap_before_min=0,
        training_gap_after_min=30,
    )
    sunday = placed(days, "sun")
    assert sunday["breakfast"]["start_local"] == "04:00"
    assert sunday["_day"]["window"]["end"] == "2026-10-04T04:00:00+11:00"
    # Without the change (UTC) the same session ends at 03:00 and 03:40 does not move.
    utc_days = place(
        training(sun={"type": "run", "minutes": 60, "start_time": "01:30"}),
        week=date(2026, 9, 28),
        meal_schedule=schedule,
        training_gap_before_min=0,
        training_gap_after_min=30,
    )
    assert placed(utc_days, "sun")["breakfast"]["timing_basis"] == "schedule"


def test_placement_without_a_routine_places_nothing():
    days = plan_rules.place_meals(
        week_start=WEEK, profile=profile(), routine=None, training_plan=None, timezone=UTC_ZONE
    )
    assert all(day["meals"] == [] and day["codes"] == ["no_routine"] for day in days)


def test_placement_is_deterministic():
    plan = training(
        mon={"type": "run", "minutes": 45, "start_time": "12:00"},
        thu={"type": "strength", "minutes": 60, "start_time": "06:30"},
    )
    assert place(plan) == place(copy.deepcopy(plan))


def test_placement_refuses_bad_input():
    with pytest.raises(plan_rules.NutritionPlanError):
        place(None, week=date(2026, 12, 15))
    with pytest.raises(plan_rules.NutritionPlanError):
        place(training(mon={"type": "run", "minutes": 45, "start_time": "7:00"}))
    with pytest.raises(plan_rules.NutritionPlanError):
        plan_rules.place_meals(
            week_start=WEEK, profile=profile(), routine=WORK_WEEK, training_plan=None,
            timezone="UTC",
        )


# --------------------------------------------------------------------------- wording and purity

BANNED = re.compile(
    r"\b(cheat|clean eating|junk|guilt\w*|burn off|earn\w*|deserve|detox\w*|fat-burning|"
    r"toxin\w*|superfood\w*|good food|bad food|avoid|bad|unhealthy|allergen-free|safe for you|"
    r"suitable|streak\w*|remaining|underweight)\b",
    re.IGNORECASE,
)


def _all_texts() -> list[str]:
    return [
        *plan_rules.TEXTS.values(),
        *plan_rules.BOUND_LABELS.values(),
        *plan_rules.TOTAL_LABELS.values(),
        FILTER_NOTICE,
        plan_rules.PATTERN_NOTICE,
        plan_rules.INTOLERANCE_NOTICE,
        plan_rules.CLINICIAN_LABEL,
        plan_rules.RESIDUAL_LINE,
        plan_rules.RESIDUAL_TEXT,
        plan_rules.NEEDS_REVIEW_TEXT,
    ]


def test_texts_are_the_design_labels_with_no_banned_words():
    design = (CHECKOUT / "docs" / "architecture" / "NUTRITION_AND_CALENDAR.md").read_text(
        encoding="utf-8"
    )
    for text in _all_texts():
        assert not BANNED.search(text), text
    for key in ("not_enough_recorded_days", "lose_not_proposed", "no_start_time", "not_moved",
                "plan_below_floor", "planned_by_owner"):
        assert plan_rules.TEXTS[key] in design, key
    assert FILTER_NOTICE in design
    for label in plan_rules.BOUND_LABELS.values():
        assert label in design


def test_codes_are_closed_sets():
    assert set(plan_rules.SOLVER_CODES) - {"unknown_food"} <= set(plan_rules.SOLVER_CODES)
    result = solve(day_meals(), targets={"energy_kcal": 3000}, floor=None)
    assert set(result["codes"]) <= set(plan_rules.SOLVER_CODES)
    assert set(ai(goal="lose", height=None, usable=False)) <= set(plan_rules.TARGET_CODES)


def test_module_is_pure():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0
    }
    assert not imported & {
        "sqlite3", "pathlib", "os", "socket", "urllib", "http", "httpx", "requests", "json",
        "subprocess", "shutil", "io",
    }
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "open" not in calls and "print" not in calls
