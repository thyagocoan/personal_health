"""Versioned synthetic annotations for stored wearable observations."""

from datetime import date
from uuid import UUID

from .wearables import WEARABLE_FORMATS


def training_snapshot(payload: dict, source: dict | None = None) -> dict:
    allowed = {
        "synthetic",
        "revision",
        "day",
        "sport",
        "planned_minutes",
        "completed_minutes",
        "effort",
        "splits_seconds",
        "preferred_source",
        "workout",
    }
    if payload.get("synthetic") is not True or set(payload) - allowed:
        raise ValueError("Expected a marked synthetic training annotation")
    day = date.fromisoformat(payload["day"])
    if day.isoformat() != payload["day"] or payload["sport"] not in {
        "running",
        "cycling",
        "walking",
        "other",
    }:
        raise ValueError("Unsupported date or sport")
    for field, maximum in (("planned_minutes", 1440), ("completed_minutes", 1440), ("effort", 10)):
        if field in payload and (
            type(payload[field]) is not int or not 0 <= payload[field] <= maximum
        ):
            raise ValueError("Annotation values must be bounded integers")
    splits = payload.get("splits_seconds", [])
    if (
        not isinstance(splits, list)
        or len(splits) > 100
        or any(type(split) is not int or not 0 < split <= 86_400 for split in splits)
        or sum(splits) > 86_400
    ):
        raise ValueError("Invalid workout splits")
    preferred = payload.get("preferred_source")
    if preferred is not None and preferred not in WEARABLE_FORMATS:
        raise ValueError("Unsupported preferred source")
    linked = payload.get("workout")
    result = {name: value for name, value in payload.items() if name not in {"revision", "workout"}}
    if linked is not None:
        if not isinstance(linked, dict) or set(linked) != {"import_id", "index"}:
            raise ValueError("Choose a valid source workout")
        if source is None or str(UUID(linked["import_id"])) != source["id"]:
            raise ValueError("Source workout is unavailable")
        index = linked["index"]
        if type(index) is not int or not 0 <= index < len(source["records"]):
            raise ValueError("Source workout is unavailable")
        original = source["records"][index]
        if original["metric"] != "workout":
            raise ValueError("The source observation is not a workout")
        result["workout"] = linked | {
            "format": source["source_format"],
            "source_sha256": source["source_sha256"],
        }
    return result
