"""Persist reproducible calculations from approved synthetic diary inputs."""

from datetime import date

from .nutrition import NutritionInputError, calculate_diary


def diary_snapshot(payload: dict) -> dict:
    if set(payload) - {"synthetic", "revision", "day", "entries", "recipes"}:
        raise NutritionInputError("Unexpected diary fields")
    day = payload.get("day")
    if not isinstance(day, str):
        raise NutritionInputError("Choose a calendar date")
    try:
        calendar_day = date.fromisoformat(day)
    except ValueError:
        raise NutritionInputError("Choose a calendar date") from None
    if calendar_day.isoformat() != day:
        raise NutritionInputError("Use a calendar date in YYYY-MM-DD form")
    inputs = {
        "synthetic": payload.get("synthetic"),
        "entries": payload.get("entries"),
        "recipes": payload.get("recipes", []),
    }
    return {
        **inputs,
        "day": day,
        "calculation": calculate_diary(inputs),
    }
