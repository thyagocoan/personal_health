"""Deterministic nutrition calculations for the local synthetic catalog."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Any

_DECIMAL = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?")
_RECIPE_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_PORTION_KINDS = {"measured", "estimated", "unspecified"}
_MASS_UNITS = {"g", "kg", "serving"}
_HUNDRED = Decimal(100)
_THOUSAND = Decimal(1000)
_MAX_GRAMS = Decimal(100_000)
_MAX_AMOUNT = Decimal(100_000)
_OUTPUT_STEP = Decimal("0.000001")
_CALC_CONTEXT = Context(prec=48, rounding=ROUND_HALF_EVEN)
_PROVENANCE = {"catalog_id": "synthetic-local", "version": "1", "synthetic": True}
_NUTRIENT_UNITS = {
    "energy_kcal": "kcal",
    "protein_g": "g",
    "carbohydrate_g": "g",
    "fat_g": "g",
    "fiber_g": "g",
    "sodium_mg": "mg",
    "iron_mg": "mg",
    "calcium_mg": "mg",
}
_FOODS = {
    "fixture-oats": {
        "name": "Fixture oats",
        "barcode": "0200000000011",
        "serving_g": "40",
        "preparation": "dry",
        "nutrients_per_100g": {
            "energy_kcal": "375",
            "protein_g": "12.5",
            "carbohydrate_g": "65",
            "fat_g": "7",
            "fiber_g": "10",
            "sodium_mg": "0",
            "iron_mg": "4",
            "calcium_mg": None,
        },
    },
    "fixture-yogurt": {
        "name": "Fixture yogurt",
        "barcode": "0200000000028",
        "serving_g": "125",
        "preparation": "prepared",
        "nutrients_per_100g": {
            "energy_kcal": "86",
            "protein_g": "6",
            "carbohydrate_g": "8",
            "fat_g": "3",
            "fiber_g": "0",
            "sodium_mg": "43",
            "iron_mg": None,
            "calcium_mg": "118",
        },
    },
    "fixture-blueberries": {
        "name": "Fixture blueberries",
        "barcode": "0200000000035",
        "serving_g": "75",
        "preparation": "raw",
        "nutrients_per_100g": {
            "energy_kcal": "57",
            "protein_g": "0.7",
            "carbohydrate_g": "14",
            "fat_g": "0.3",
            "fiber_g": "2.4",
            "sodium_mg": "1",
            "iron_mg": None,
            "calcium_mg": None,
        },
    },
}


class NutritionInputError(ValueError):
    """The synthetic input does not match the calculation contract."""


def synthetic_foods() -> list[dict[str, Any]]:
    """Return independent copies of the synthetic fixture catalog."""
    return [
        {"id": food_id, **deepcopy(food), "provenance": dict(_PROVENANCE)}
        for food_id, food in _FOODS.items()
    ]


def _object(
    value: Any, required: set[str], optional: frozenset[str] | set[str] = frozenset()
) -> dict[str, Any]:
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise NutritionInputError("invalid nutrition fields")
    return value


def _quantity(value: Any) -> Decimal:
    if type(value) is int and 0 < value <= _MAX_AMOUNT:
        return Decimal(value)
    if isinstance(value, str) and 1 <= len(value) <= 13 and _DECIMAL.fullmatch(value):
        result = Decimal(value)
        if 0 < result <= _MAX_AMOUNT:
            return result
    raise NutritionInputError("expected a positive bounded decimal amount")


def _decimal_text(value: Decimal) -> str:
    rounded = _CALC_CONTEXT.copy().quantize(value, _OUTPUT_STEP)
    return "0" if rounded.is_zero() else format(rounded, "f").rstrip("0").rstrip(".")


def _portion_kind(value: Any) -> str:
    if not isinstance(value, str) or value not in _PORTION_KINDS:
        raise NutritionInputError("invalid portion kind")
    return value


def _catalog_food(food_id: Any) -> dict[str, Any]:
    if not isinstance(food_id, str) or food_id not in _FOODS:
        raise NutritionInputError("unknown synthetic catalog food")
    return _FOODS[food_id]


def _grams(amount: Decimal, unit: str, serving_g: str | None = None) -> Decimal:
    if unit == "kg":
        amount *= _THOUSAND
    elif unit == "serving":
        if serving_g is None:
            raise NutritionInputError("serving mass is unavailable")
        amount *= Decimal(serving_g)
    _check_mass(amount)
    return amount


def _check_mass(mass: Decimal) -> None:
    if mass > _MAX_GRAMS:
        raise NutritionInputError("mass exceeds the synthetic limit")


@dataclass(frozen=True)
class _NutrientAmount:
    known: Decimal | None
    missing: bool

    @property
    def state(self) -> str:
        if self.known is None:
            return "missing"
        return "partial" if self.missing else "known"

    def scaled(self, factor: Decimal) -> _NutrientAmount:
        return _NutrientAmount(None if self.known is None else self.known * factor, self.missing)


def _combine(rows: list[dict[str, _NutrientAmount]]) -> dict[str, _NutrientAmount]:
    combined = {}
    for nutrient in _NUTRIENT_UNITS:
        amounts = [row[nutrient] for row in rows]
        known = [amount.known for amount in amounts if amount.known is not None]
        combined[nutrient] = _NutrientAmount(
            sum(known, Decimal(0)) if known else None, any(amount.missing for amount in amounts)
        )
    return combined


def _report(amounts: dict[str, _NutrientAmount]) -> dict[str, dict[str, str | None]]:
    return {
        nutrient: {
            "amount": None if amount.known is None else _decimal_text(amount.known),
            "state": amount.state,
            "unit": _NUTRIENT_UNITS[nutrient],
        }
        for nutrient, amount in amounts.items()
    }


def _food_nutrients(food: dict[str, Any], mass: Decimal) -> dict[str, _NutrientAmount]:
    return {
        nutrient: _NutrientAmount(
            None if value is None else Decimal(value) * mass / _HUNDRED,
            value is None,
        )
        for nutrient, value in food["nutrients_per_100g"].items()
    }


def _portion(amount: Any, unit: Any, portion_kind: Any) -> tuple[Decimal, str, str]:
    if not isinstance(unit, str) or unit not in _MASS_UNITS:
        raise NutritionInputError("invalid mass or serving unit")
    return _quantity(amount), unit, _portion_kind(portion_kind)


@dataclass(frozen=True)
class _Recipe:
    nutrients: dict[str, _NutrientAmount]
    yield_g: Decimal | None
    yield_servings: Decimal | None

    def portion(self, amount: Decimal, unit: str) -> tuple[Decimal | None, Decimal]:
        if unit == "serving":
            if self.yield_servings is None:
                raise NutritionInputError("recipe requires a serving yield")
            fraction = amount / self.yield_servings
            mass = None if self.yield_g is None else fraction * self.yield_g
            if mass is not None:
                _check_mass(mass)
            return mass, fraction
        if self.yield_g is None:
            raise NutritionInputError("recipe requires a mass yield")
        mass = _grams(amount, unit)
        return mass, mass / self.yield_g


def _recipes(value: Any) -> dict[str, _Recipe]:
    if not isinstance(value, list) or len(value) > 25:
        raise NutritionInputError("invalid recipe collection")
    recipes = {}
    for spec in value:
        recipe = _object(spec, {"id", "ingredients"}, {"yield_g", "yield_servings"})
        recipe_id = recipe["id"]
        if not isinstance(recipe_id, str) or not _RECIPE_ID.fullmatch(recipe_id):
            raise NutritionInputError("invalid recipe ID")
        if recipe_id in recipes:
            raise NutritionInputError("duplicate recipe ID")
        yield_g = _quantity(recipe["yield_g"]) if "yield_g" in recipe else None
        yield_servings = _quantity(recipe["yield_servings"]) if "yield_servings" in recipe else None
        if yield_g is None and yield_servings is None:
            raise NutritionInputError("recipe requires an explicit yield")
        ingredients = recipe["ingredients"]
        if not isinstance(ingredients, list) or not 1 <= len(ingredients) <= 32:
            raise NutritionInputError("invalid recipe ingredients")
        nutrients = []
        total_mass = Decimal(0)
        for original in ingredients:
            item = _object(original, {"food_id", "amount", "unit"}, {"portion_kind"})
            food = _catalog_food(item["food_id"])
            amount, unit, _ = _portion(
                item["amount"], item["unit"], item.get("portion_kind", "unspecified")
            )
            mass = _grams(amount, unit, food["serving_g"])
            total_mass += mass
            _check_mass(total_mass)
            nutrients.append(_food_nutrients(food, mass))
        recipes[recipe_id] = _Recipe(_combine(nutrients), yield_g, yield_servings)
    return recipes


def _diary_entry(
    original: Any, recipes: dict[str, _Recipe]
) -> tuple[dict[str, Any], dict[str, _NutrientAmount]]:
    entry = _object(original, {"amount", "unit"}, {"food_id", "recipe_id", "portion_kind"})
    sources = entry.keys() & {"food_id", "recipe_id"}
    if len(sources) != 1:
        raise NutritionInputError("choose exactly one food or recipe")
    amount, unit, portion_kind = _portion(
        entry["amount"], entry["unit"], entry.get("portion_kind", "unspecified")
    )
    source = next(iter(sources))
    source_id = entry[source]
    if source == "food_id":
        food = _catalog_food(source_id)
        mass = _grams(amount, unit, food["serving_g"])
        amounts = _food_nutrients(food, mass)
    else:
        if not isinstance(source_id, str) or source_id not in recipes:
            raise NutritionInputError("unknown recipe ID")
        recipe = recipes[source_id]
        mass, fraction = recipe.portion(amount, unit)
        amounts = {
            nutrient: subtotal.scaled(fraction) for nutrient, subtotal in recipe.nutrients.items()
        }
    return {
        source: source_id,
        "amount": _decimal_text(amount),
        "unit": unit,
        "portion_kind": portion_kind,
        "grams": None if mass is None else _decimal_text(mass),
        "nutrients": _report(amounts),
    }, amounts


def calculate_diary(payload: Any) -> dict[str, Any]:
    data = _object(payload, {"synthetic", "entries"}, {"recipes"})
    if data["synthetic"] is not True:
        raise NutritionInputError("synthetic nutrition input required")
    if not isinstance(data["entries"], list) or len(data["entries"]) > 100:
        raise NutritionInputError("invalid diary entries")
    with localcontext(_CALC_CONTEXT):
        recipes = _recipes(data.get("recipes", []))
        entries, portions = [], []
        for original in data["entries"]:
            entry, amounts = _diary_entry(original, recipes)
            entries.append(entry)
            portions.append(amounts)
        return {
            "schema_version": 1,
            "synthetic": True,
            "provenance": dict(_PROVENANCE),
            "entries": entries,
            "totals": _report(_combine(portions)),
        }
