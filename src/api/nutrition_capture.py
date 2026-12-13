"""Pure synthetic nutrition drafts. Media and external analysis are never accepted."""

from __future__ import annotations

import re
from decimal import Decimal, localcontext
from typing import Any

from .nutrition import (
    _CALC_CONTEXT,
    _MASS_UNITS,
    NutritionInputError,
    _catalog_food,
    _decimal_text,
    _grams,
    _object,
    _portion_kind,
    _quantity,
    synthetic_foods,
)

_FIXTURE_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_GTIN = re.compile(r"(?:[0-9]{8}|[0-9]{12,14})")
_METHOD_FIELDS = {
    "manual": "food_id",
    "photo": "fixture_id",
    "voice": "fixture_id",
    "barcode": "barcode",
    "hydration": "fluid_type",
}
_FLUID_TYPES = {"water", "coffee", "tea", "milk", "sports_drink", "other"}
_VOLUME_FACTORS = {"ml": Decimal(1), "l": Decimal(1000)}
_MAX_VOLUME_ML = Decimal(20_000)
_AMBIGUOUS_FIXTURES = {"photo": "photo-blurry", "voice": "voice-ambiguous"}


class NutritionCaptureError(NutritionInputError):
    """A synthetic nutrition draft is invalid or has not been confirmed."""


def _validate_barcode(value: Any) -> str:
    if not isinstance(value, str) or not _GTIN.fullmatch(value):
        raise NutritionCaptureError("expected a GTIN barcode")
    digits = [int(character) for character in value]
    weighted = sum(
        digit * (3 if index % 2 == 0 else 1) for index, digit in enumerate(reversed(digits[:-1]))
    )
    if (-weighted) % 10 != digits[-1]:
        raise NutritionCaptureError("invalid GTIN check digit")
    return value


def capture_draft(payload: Any) -> dict[str, Any]:
    candidate = _object(payload, {"synthetic", "method"}, set(_METHOD_FIELDS.values()))
    if candidate["synthetic"] is not True:
        raise NutritionCaptureError("synthetic capture input required")
    method = candidate["method"]
    if not isinstance(method, str) or method not in _METHOD_FIELDS:
        raise NutritionCaptureError("unsupported capture method")
    field = _METHOD_FIELDS[method]
    if method == "manual":
        candidate = _object(candidate, {"synthetic", "method"}, {field})
    else:
        candidate = _object(candidate, {"synthetic", "method", field})
    value = candidate.get(field)
    matches = []
    if method == "manual" and field in candidate:
        matches = [{"id": value, "name": _catalog_food(value)["name"]}]
    elif method in {"photo", "voice"}:
        if not isinstance(value, str) or not _FIXTURE_ID.fullmatch(value):
            raise NutritionCaptureError("expected a local synthetic fixture ID")
        if value == _AMBIGUOUS_FIXTURES[method]:
            matches = [{"id": food["id"], "name": food["name"]} for food in synthetic_foods()[:2]]
    elif method == "barcode":
        barcode = _validate_barcode(value).zfill(14)
        matches = [
            {"id": food["id"], "name": food["name"]}
            for food in synthetic_foods()
            if food["barcode"].zfill(14) == barcode
        ]
    elif method == "hydration" and (not isinstance(value, str) or value not in _FLUID_TYPES):
        raise NutritionCaptureError("invalid fluid type")
    return {
        "schema_version": 1,
        "synthetic": True,
        "status": "needs_review",
        "input": dict(candidate),
        "candidates": matches,
        "review_required": True,
    }


def confirm_capture(payload: Any) -> dict[str, Any]:
    data = _object(
        payload, {"synthetic", "draft", "confirm", "amount", "unit"}, {"food_id", "portion_kind"}
    )
    if data["synthetic"] is not True or data["confirm"] is not True:
        raise NutritionCaptureError("explicit synthetic confirmation required")
    draft = _object(
        data["draft"],
        {"schema_version", "synthetic", "status", "input", "candidates", "review_required"},
    )
    rebuilt = capture_draft(draft["input"])
    if (
        type(draft["schema_version"]) is not int
        or draft["synthetic"] is not True
        or draft["review_required"] is not True
        or draft != rebuilt
    ):
        raise NutritionCaptureError("draft must match a current synthetic preview")
    method = rebuilt["input"]["method"]
    amount = _quantity(data["amount"])
    unit = data["unit"]
    portion_kind = _portion_kind(data.get("portion_kind", "unspecified"))
    if not isinstance(unit, str):
        raise NutritionCaptureError("invalid capture unit")
    entry = {"amount": _decimal_text(amount), "unit": unit}
    if method == "hydration":
        if "food_id" in data or unit not in _VOLUME_FACTORS:
            raise NutritionCaptureError("choose ml or l for hydration")
        with localcontext(_CALC_CONTEXT):
            volume = amount * _VOLUME_FACTORS[unit]
        if volume > _MAX_VOLUME_ML:
            raise NutritionCaptureError("volume exceeds the synthetic limit")
        entry.update(fluid_type=rebuilt["input"]["fluid_type"], volume_ml=_decimal_text(volume))
    else:
        if "food_id" not in data or unit not in _MASS_UNITS:
            raise NutritionCaptureError("choose a catalog food and a mass or serving unit")
        food_id = data["food_id"]
        food = _catalog_food(food_id)
        with localcontext(_CALC_CONTEXT):
            _grams(amount, unit, food["serving_g"])
        entry.update(food_id=food_id, portion_kind=portion_kind)
    return {
        "schema_version": 1,
        "synthetic": True,
        "status": "confirmed",
        "entry": entry,
        "method": method,
    }
