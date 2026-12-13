"""Constraint checking for synthetic food plans, with a separate supplement review."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Any

from .nutrition import (
    _CALC_CONTEXT,
    NutritionInputError,
    _catalog_food,
    _combine,
    _decimal_text,
    _food_nutrients,
    _grams,
    _object,
    _portion,
    _report,
    synthetic_foods,
)

ALLERGENS = (
    "blueberries",
    "eggs",
    "fish",
    "gluten",
    "milk",
    "oats",
    "peanuts",
    "sesame",
    "shellfish",
    "soy",
    "tree_nuts",
    "wheat",
)
SLOTS = ("breakfast", "lunch", "dinner", "snack")
_TRAINING = {"rest", "training", "unspecified"}
_KNOWN_INGREDIENTS = {"oats", "milk", "cultures", "blueberries"}
_PRICE_VERSION = "1"
_MONEY = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,2})?")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9-]{0,47}")
_CENT = Decimal("0.01")
_COSTS = {
    "fixture-oats": {
        "ingredients": ("oats",),
        "contains": ("oats",),
        "may_contain": ("gluten", "wheat"),
        "cost_per_100g": Decimal("2.50"),
    },
    "fixture-yogurt": {
        "ingredients": ("milk", "cultures"),
        "contains": ("milk",),
        "may_contain": (),
        "cost_per_100g": Decimal("4.00"),
    },
    "fixture-blueberries": {
        "ingredients": ("blueberries",),
        "contains": ("blueberries",),
        "may_contain": (),
        "cost_per_100g": Decimal("5.00"),
    },
}
_SUPPLEMENTS = {"fixture-supplement-a", "fixture-supplement-b"}
_SUPPLEMENT_EVIDENCE = {
    "supplement-review-evidence": "Synthetic supplement review workflow reference",
}


class MealPlanningInputError(NutritionInputError):
    """The input lacks known constraints or valid synthetic planning data."""


def _date(value: Any) -> date:
    if isinstance(value, str) and len(value) == 10:
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except ValueError:
            pass
    raise MealPlanningInputError("expected an ISO calendar date")


def _choice(value: Any, options: tuple[str, ...] | set[str]) -> str:
    if not isinstance(value, str) or value not in options:
        raise MealPlanningInputError("unknown constraint or fixture value")
    return value


def _money_value(value: Any) -> Decimal:
    if type(value) is int and 0 <= value <= 999_999:
        return Decimal(value)
    if isinstance(value, str) and 1 <= len(value) <= 9 and _MONEY.fullmatch(value):
        return Decimal(value)
    raise MealPlanningInputError("expected an exact AUD budget with at most two decimals")


def _currency(value: Decimal) -> str:
    return format(value.quantize(_CENT, rounding=ROUND_CEILING), "f")


def _metadata(food_id: str) -> dict:
    item = _COSTS.get(food_id)
    if item is None:
        raise MealPlanningInputError("ingredient or allergen information is unknown")
    ingredients = item.get("ingredients")
    contains = item.get("contains")
    possible = item.get("may_contain")
    cost = item.get("cost_per_100g")
    if (
        not isinstance(ingredients, tuple)
        or not ingredients
        or not isinstance(contains, tuple)
        or not isinstance(possible, tuple)
        or any(
            not isinstance(ingredient, str) or ingredient not in _KNOWN_INGREDIENTS
            for ingredient in ingredients
        )
        or any(allergen not in ALLERGENS for allergen in (*contains, *possible))
    ):
        raise MealPlanningInputError("ingredient or allergen information is unknown")
    if not isinstance(cost, Decimal) or not cost.is_finite() or cost <= 0:
        raise MealPlanningInputError("synthetic food cost is unknown")
    return item


def meal_planning_foods() -> list[dict[str, Any]]:
    foods = []
    for food in synthetic_foods():
        metadata = _metadata(food["id"])
        foods.append(
            {
                "id": food["id"],
                "name": food["name"],
                "ingredients": list(metadata["ingredients"]),
                "contains": list(metadata["contains"]),
                "may_contain": list(metadata["may_contain"]),
                "cost_per_100g": _currency(metadata["cost_per_100g"]),
                "currency": "AUD",
                "provenance": {**food["provenance"], "price_version": _PRICE_VERSION},
            }
        )
    return foods


def _constraint_set(values: Any, choices: tuple[str, ...] | set[str]) -> list[str]:
    if not isinstance(values, list) or len(values) > len(choices):
        raise MealPlanningInputError("invalid planning constraint list")
    selected = [_choice(value, choices) for value in values]
    if len(set(selected)) != len(selected):
        raise MealPlanningInputError("duplicate planning constraint")
    return sorted(selected)


def _meal(value: Any, week_start: date) -> tuple[dict, dict[str, Decimal]]:
    meal = _object(value, {"day", "slot", "items"}, {"training_context"})
    day = _date(meal["day"])
    if not 0 <= (day - week_start).days <= 6:
        raise MealPlanningInputError("meal is outside the selected week")
    slot = _choice(meal["slot"], SLOTS)
    training = _choice(meal.get("training_context", "unspecified"), _TRAINING)
    if not isinstance(meal["items"], list) or not 1 <= len(meal["items"]) <= 12:
        raise MealPlanningInputError("expected 1–12 food items per meal")
    items = []
    grocery: dict[str, Decimal] = {}
    for raw in meal["items"]:
        item = _object(raw, {"food_id", "amount", "unit"}, {"portion_kind"})
        food_id = item["food_id"]
        food = _catalog_food(food_id)
        _metadata(food_id)
        amount, unit, kind = _portion(
            item["amount"], item["unit"], item.get("portion_kind", "unspecified")
        )
        mass = _grams(amount, unit, food["serving_g"])
        grocery[food_id] = grocery.get(food_id, Decimal(0)) + mass
        items.append(
            {
                "food_id": food_id,
                "amount": _decimal_text(amount),
                "unit": unit,
                "portion_kind": kind,
            }
        )
    return {
        "day": day.isoformat(),
        "slot": slot,
        "training_context": training,
        "items": items,
    }, grocery


def _grocery_summary(
    amounts: dict[str, Decimal], allergens: list[str], excluded: list[str]
) -> tuple[list[dict], list[dict], Decimal]:
    grocery = []
    blockers = []
    total = Decimal(0)
    for food_id, grams in sorted(amounts.items()):
        metadata = _metadata(food_id)
        if food_id in excluded:
            blockers.append({"reason": "excluded_food", "food_id": food_id})
        for allergen in allergens:
            if allergen in metadata["contains"]:
                blockers.append(
                    {"reason": "allergen_present", "food_id": food_id, "allergen": allergen}
                )
            elif allergen in metadata["may_contain"]:
                blockers.append(
                    {"reason": "possible_allergen", "food_id": food_id, "allergen": allergen}
                )
        cost = (metadata["cost_per_100g"] * grams / 100).quantize(_CENT, rounding=ROUND_CEILING)
        total += cost
        grocery.append(
            {
                "food_id": food_id,
                "name": _catalog_food(food_id)["name"],
                "grams": _decimal_text(grams),
                "cost": _currency(cost),
            }
        )
    return grocery, blockers, total


def calculate_meal_plan(payload: Any) -> dict[str, Any]:
    data = _object(
        payload, {"synthetic", "week_start", "allergens", "budget", "meals"}, {"excluded_food_ids"}
    )
    if data["synthetic"] is not True:
        raise MealPlanningInputError("synthetic meal planning input required")
    week_start = _date(data["week_start"])
    allergens = _constraint_set(data["allergens"], ALLERGENS)
    excluded = _constraint_set(data.get("excluded_food_ids", []), set(_COSTS))
    budget = _object(data["budget"], {"amount", "currency"})
    if budget["currency"] != "AUD":
        raise MealPlanningInputError("synthetic budget requires AUD")
    budget_amount = _money_value(budget["amount"])
    if not isinstance(data["meals"], list) or not 1 <= len(data["meals"]) <= 28:
        raise MealPlanningInputError("expected 1–28 scheduled meals")
    meals = []
    amounts: dict[str, Decimal] = {}
    slots = set()
    with localcontext(_CALC_CONTEXT):
        for value in data["meals"]:
            meal, grocery = _meal(value, week_start)
            key = (meal["day"], meal["slot"])
            if key in slots:
                raise MealPlanningInputError("duplicate scheduled meal slot")
            slots.add(key)
            meals.append(meal)
            for food_id, mass in grocery.items():
                amounts[food_id] = amounts.get(food_id, Decimal(0)) + mass
        grocery_list, blockers, total = _grocery_summary(amounts, allergens, excluded)
        if total > budget_amount:
            blockers.append({"reason": "budget_exceeded"})
        energy = None if blockers else _planned_energy(amounts)
        return {
            "schema_version": 1,
            "synthetic": True,
            "status": "blocked" if blockers else "ready",
            "week_start": week_start.isoformat(),
            "blockers": blockers,
            "allergens": allergens,
            "excluded_food_ids": excluded,
            "meals": []
            if blockers
            else sorted(meals, key=lambda meal: (meal["day"], SLOTS.index(meal["slot"]))),
            "grocery_list": [] if blockers else grocery_list,
            "budget": {
                "amount": _currency(budget_amount),
                "total": _currency(total),
                "currency": "AUD",
            },
            "energy": {
                "planned_food_energy": energy,
                "target": None,
                "target_state": "not_estimated",
            },
            "provenance": {
                "catalog_id": "synthetic-local",
                "version": "1",
                "price_version": _PRICE_VERSION,
            },
        }


def _planned_energy(amounts: dict[str, Decimal]) -> dict:
    portions = [_food_nutrients(_catalog_food(food_id), mass) for food_id, mass in amounts.items()]
    return _report(_combine(portions))["energy_kcal"]


def _id(value: Any) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise MealPlanningInputError("invalid synthetic supplement record ID")
    return value


def supplement_review_evidence() -> list[dict[str, Any]]:
    return [
        {"id": identifier, "version": 1, "title": title, "synthetic": True}
        for identifier, title in _SUPPLEMENT_EVIDENCE.items()
    ]


def supplement_review(payload: Any) -> dict[str, Any]:
    data = _object(payload, {"synthetic", "record"}, {"review"})
    if data["synthetic"] is not True:
        raise MealPlanningInputError("synthetic supplement review input required")
    record = _object(data["record"], {"id", "day", "product_id", "interaction_flag"})
    record = {
        "id": _id(record["id"]),
        "day": _date(record["day"]).isoformat(),
        "product_id": _choice(record["product_id"], _SUPPLEMENTS),
        "interaction_flag": _choice(
            record["interaction_flag"], {"reported", "unknown", "none_recorded"}
        ),
    }
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    review = _supplement_review_record(data["review"], record, digest) if "review" in data else None
    return {
        "schema_version": 1,
        "synthetic": True,
        "status": "review_recorded" if review else "needs_professional_review",
        "record": record,
        "record_digest": digest,
        "review": review,
        "clinical_clearance": False,
    }


def _supplement_review_record(value: Any, record: dict, digest: str) -> dict:
    review = _object(
        value, {"record_id", "record_digest", "reviewer", "reviewed_on", "evidence_ref"}
    )
    date_text = _date(review["reviewed_on"]).isoformat()
    if (
        _id(review["record_id"]) != record["id"]
        or review["record_digest"] != digest
        or date_text < record["day"]
    ):
        raise MealPlanningInputError("review must match the dated supplement record")
    evidence = _object(review["evidence_ref"], {"id", "version"})
    _choice(evidence["id"], set(_SUPPLEMENT_EVIDENCE))
    if type(evidence["version"]) is not int or evidence["version"] != 1:
        raise MealPlanningInputError("unknown supplement evidence revision")
    return {
        **review,
        "reviewer": _choice(review["reviewer"], {"synthetic-clinician", "synthetic-pharmacist"}),
        "reviewed_on": date_text,
        "evidence_ref": dict(evidence),
    }
