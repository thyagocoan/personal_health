from copy import deepcopy

import pytest

from api import meal_planning
from api.meal_planning import (
    calculate_meal_plan,
    meal_planning_foods,
    supplement_review,
    supplement_review_evidence,
)
from api.nutrition import NutritionInputError


def _request():
    return {
        "synthetic": True,
        "week_start": "2026-02-02",
        "allergens": [],
        "budget": {"amount": "6.00", "currency": "AUD"},
        "meals": [
            {
                "day": "2026-02-02",
                "slot": "breakfast",
                "training_context": "training",
                "items": [
                    {"food_id": "fixture-oats", "amount": 1, "unit": "serving"},
                    {"food_id": "fixture-yogurt", "amount": 1, "unit": "serving"},
                ],
            }
        ],
    }


def test_decimal_budget_and_planned_food_energy_are_explicit():
    result = calculate_meal_plan(_request())
    assert result["status"] == "ready"
    assert result["budget"] == {"amount": "6.00", "total": "6.00", "currency": "AUD"}
    assert result["grocery_list"][0]["cost"] == "1.00"
    assert result["meals"][0]["training_context"] == "training"
    assert result["energy"] == {
        "planned_food_energy": {"amount": "257.5", "state": "known", "unit": "kcal"},
        "target": None,
        "target_state": "not_estimated",
    }
    assert meal_planning_foods()[0]["provenance"]["synthetic"] is True


def test_combines_grocery_lines_before_conservative_cent_rounding():
    payload = _request()
    slot = payload["meals"][0]
    slot["items"] = [{"food_id": "fixture-oats", "amount": "0.1", "unit": "g"}]
    payload["meals"].append({**slot, "slot": "snack"})
    payload["budget"]["amount"] = "0.01"
    result = calculate_meal_plan(payload)
    assert result["status"] == "ready"
    assert result["grocery_list"] == [
        {
            "food_id": "fixture-oats",
            "name": "Fixture oats",
            "grams": "0.2",
            "cost": "0.01",
        }
    ]
    payload["budget"]["amount"] = "0.00"
    result = calculate_meal_plan(payload)
    assert result["blockers"] == [{"reason": "budget_exceeded"}]
    assert result["meals"] == result["grocery_list"] == []


def test_confirmed_and_possible_allergens_and_preferences_block_output():
    payload = {**_request(), "allergens": ["milk", "gluten"], "excluded_food_ids": ["fixture-oats"]}
    result = calculate_meal_plan(payload)
    assert result["status"] == "blocked"
    assert {row["reason"] for row in result["blockers"]} == {
        "excluded_food",
        "possible_allergen",
        "allergen_present",
    }
    assert result["meals"] == result["grocery_list"] == []
    assert result["energy"]["planned_food_energy"] is None


def test_unknown_allergen_unknown_ingredient_and_invalid_schedule_are_refused(monkeypatch):
    payload = _request()
    with pytest.raises(NutritionInputError, match="unknown constraint"):
        calculate_meal_plan({**payload, "allergens": ["nuts"]})
    outside = deepcopy(payload)
    outside["meals"][0]["day"] = "2026-02-09"
    with pytest.raises(NutritionInputError, match="outside the selected week"):
        calculate_meal_plan(outside)
    unknown = deepcopy(payload)
    unknown["meals"][0]["items"][0]["food_id"] = "fixture-unknown"
    with pytest.raises(NutritionInputError, match="unknown synthetic catalog food"):
        calculate_meal_plan(unknown)
    metadata = meal_planning._COSTS["fixture-oats"]
    monkeypatch.setitem(meal_planning._COSTS, "fixture-oats", {**metadata, "ingredients": None})
    with pytest.raises(NutritionInputError, match="ingredient or allergen information is unknown"):
        calculate_meal_plan(payload)


def test_supplement_review_is_separate_and_never_clinical_clearance():
    payload = {
        "synthetic": True,
        "record": {
            "id": "fixture-log",
            "day": "2026-01-08",
            "product_id": "fixture-supplement-a",
            "interaction_flag": "unknown",
        },
    }
    with pytest.raises(NutritionInputError):
        calculate_meal_plan({**_request(), "supplements": [payload["record"]]})
    pending = supplement_review(payload)
    assert pending["status"] == "needs_professional_review"
    evidence = supplement_review_evidence()[0]
    payload["review"] = {
        "record_id": "fixture-log",
        "record_digest": pending["record_digest"],
        "reviewer": "synthetic-pharmacist",
        "reviewed_on": "2026-01-09",
        "evidence_ref": {"id": evidence["id"], "version": evidence["version"]},
    }
    reviewed = supplement_review(payload)
    assert reviewed["status"] == "review_recorded" and reviewed["clinical_clearance"] is False
    payload["record"]["interaction_flag"] = "none_recorded"
    with pytest.raises(NutritionInputError, match="must match the dated supplement record"):
        supplement_review(payload)
