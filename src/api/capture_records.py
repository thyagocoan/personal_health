"""Store reviewed portions, fluid volumes, and local catalog favorites."""

from datetime import date

from .nutrition import NutritionInputError, synthetic_foods
from .nutrition_capture import confirm_capture


def capture_snapshot(payload: dict) -> dict:
    day = payload.get("day")
    if not isinstance(day, str):
        raise NutritionInputError("Choose a calendar date")
    try:
        canonical_day = date.fromisoformat(day).isoformat()
    except ValueError:
        raise NutritionInputError("Choose a calendar date") from None
    if canonical_day != day:
        raise NutritionInputError("Use a calendar date in YYYY-MM-DD form")
    kind = payload.get("type")
    if payload.get("synthetic") is not True:
        raise NutritionInputError("Synthetic capture required")
    if kind == "favorite" and set(payload) == {"synthetic", "revision", "day", "type", "food_id"}:
        for food in synthetic_foods():
            if food["id"] == payload["food_id"]:
                return {"synthetic": True, "day": day, "type": kind, "food": food}
    if kind == "confirmation" and set(payload) == {
        "synthetic",
        "revision",
        "day",
        "type",
        "confirmation",
    }:
        confirmation = payload["confirmation"]
        result = confirm_capture(confirmation)
        return result | {"day": day, "type": kind, "reviewed_draft": confirmation["draft"]}
    raise NutritionInputError("Expected a valid favorite or reviewed capture")
