"""Synthetic rehabilitation observations and version-bound review records."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Any

ACTIVITIES = ("walking", "running", "cycling", "swimming", "mobility", "strength", "rest", "other")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9-]{0,47}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RATINGS = {
    "first_step_discomfort",
    "activity_discomfort",
    "next_morning_discomfort",
    "function_rating",
}
_ADHERENCE = {"completed", "partial", "not_done"}
_FOOTWEAR = {"usual", "alternate", "not_recorded"}
_DECISIONS = {"approved", "changes_requested", "declined"}
_EVIDENCE = {
    ("rehab-diary-evidence", 1): "Synthetic symptom and activity diary reference",
    ("rehab-review-evidence", 1): "Synthetic clinician-review workflow reference",
}


class RehabInputError(ValueError):
    """The input cannot produce a synthetic diary or plan review."""


def _object(value: Any, required: set[str], allowed: set[str] | None = None) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() <= required | (allowed or set()):
        raise RehabInputError("invalid rehabilitation fields")
    return value


def _synthetic(payload: Any, required: set[str], allowed: set[str] | None = None) -> dict:
    data = _object(payload, {"synthetic", *required}, allowed)
    if data["synthetic"] is not True:
        raise RehabInputError("synthetic rehabilitation input required")
    return data


def _id(value: Any) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise RehabInputError("invalid synthetic identifier")
    return value


def _day(value: Any) -> str:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise RehabInputError("expected an ISO calendar date")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise RehabInputError("invalid calendar date") from None


def _integer(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise RehabInputError("invalid bounded observation or version")
    return value


def _choice(value: Any, options: tuple[str, ...] | set[str]) -> str:
    if not isinstance(value, str) or value not in options:
        raise RehabInputError("unsupported rehabilitation value")
    return value


def _consent(value: Any, scope: str) -> dict:
    consent = _object(value, {"id", "version", "scope", "status", "recorded_on"})
    if consent["scope"] != scope or consent["status"] != "granted":
        raise RehabInputError("active consent for this scope is required")
    return {
        "id": _id(consent["id"]),
        "version": _integer(consent["version"], 1, 9999),
        "scope": scope,
        "status": "granted",
        "recorded_on": _day(consent["recorded_on"]),
    }


def rehab_evidence() -> list[dict[str, Any]]:
    return [
        {"id": identifier, "version": version, "title": title, "synthetic": True}
        for (identifier, version), title in _EVIDENCE.items()
    ]


def _diary_entry(value: Any) -> dict:
    entry = _object(
        value,
        {"id", "day", "activity"},
        {*_RATINGS, "duration_minutes", "adherence", "footwear"},
    )
    result = {
        "id": _id(entry["id"]),
        "day": _day(entry["day"]),
        "activity": _choice(entry["activity"], ACTIVITIES),
    }
    for name in sorted(entry.keys() & _RATINGS):
        result[name] = _integer(entry[name], 0, 10)
    if "duration_minutes" in entry:
        result["duration_minutes"] = _integer(entry["duration_minutes"], 0, 1440)
    if "adherence" in entry:
        result["adherence"] = _choice(entry["adherence"], _ADHERENCE)
    if "footwear" in entry:
        result["footwear"] = _choice(entry["footwear"], _FOOTWEAR)
    return result


def rehab_diary(payload: Any) -> dict[str, Any]:
    data = _synthetic(payload, {"consent", "entries"})
    consent = _consent(data["consent"], "rehab_diary")
    if not isinstance(data["entries"], list) or len(data["entries"]) > 100:
        raise RehabInputError("expected at most 100 rehabilitation entries")
    entries = [_diary_entry(original) for original in data["entries"]]
    if len({entry["id"] for entry in entries}) != len(entries):
        raise RehabInputError("duplicate rehabilitation entry")
    return {
        "schema_version": 1,
        "synthetic": True,
        "consent": consent,
        "entries": sorted(entries, key=lambda entry: (entry["day"], entry["id"])),
        "source": "synthetic_self_report",
    }


def _plan(value: Any) -> dict:
    plan = _object(value, {"id", "version", "created_on", "activities", "evidence_refs"})
    activities = plan["activities"]
    if not isinstance(activities, list) or not 1 <= len(activities) <= len(ACTIVITIES):
        raise RehabInputError("expected a bounded activity list")
    activities = [_choice(activity, ACTIVITIES) for activity in activities]
    if len(set(activities)) != len(activities):
        raise RehabInputError("duplicate plan activity")
    refs = plan["evidence_refs"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= len(_EVIDENCE):
        raise RehabInputError("expected a bounded evidence reference list")
    keys = set()
    for original in refs:
        ref = _object(original, {"id", "version"})
        key = (_id(ref["id"]), _integer(ref["version"], 1, 9999))
        if key not in _EVIDENCE or key in keys:
            raise RehabInputError("unknown or duplicate evidence revision")
        keys.add(key)
    return {
        "id": _id(plan["id"]),
        "version": _integer(plan["version"], 1, 9999),
        "created_on": _day(plan["created_on"]),
        "activities": activities,
        "evidence_refs": [
            {"id": identifier, "version": version} for identifier, version in sorted(keys)
        ],
    }


def _review(value: Any, plan: dict, consent: dict, digest: str) -> dict:
    review = _object(
        value,
        {
            "plan_id",
            "plan_version",
            "plan_digest",
            "consent_id",
            "consent_version",
            "reviewer",
            "reviewed_on",
            "decision",
        },
    )
    if (
        _id(review["plan_id"]) != plan["id"]
        or _integer(review["plan_version"], 1, 9999) != plan["version"]
        or review["plan_digest"] != digest
        or _id(review["consent_id"]) != consent["id"]
        or _integer(review["consent_version"], 1, 9999) != consent["version"]
    ):
        raise RehabInputError("review targets a different plan or consent revision")
    day = _day(review["reviewed_on"])
    if day < max(plan["created_on"], consent["recorded_on"]):
        raise RehabInputError("review predates plan creation or consent")
    return {
        **review,
        "reviewed_on": day,
        "reviewer": _choice(review["reviewer"], {"synthetic-clinician"}),
        "decision": _choice(review["decision"], _DECISIONS),
    }


def review_rehab_plan(payload: Any) -> dict[str, Any]:
    data = _synthetic(payload, {"consent", "plan"}, {"review"})
    consent = _consent(data["consent"], "rehab_plan_review")
    plan = _plan(data["plan"])
    canonical = json.dumps(
        {"plan": plan, "consent": consent}, sort_keys=True, separators=(",", ":")
    ).encode()
    digest = hashlib.sha256(canonical).hexdigest()
    review = _review(data["review"], plan, consent, digest) if "review" in data else None
    return {
        "schema_version": 1,
        "synthetic": True,
        "status": "review_recorded" if review else "pending_review",
        "plan": plan,
        "plan_digest": digest,
        "consent": consent,
        "review": review,
        "clinical_authorization": False,
    }
