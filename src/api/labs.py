"""Review and trend checked synthetic laboratory observations without interpretation."""

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
NUMBER = re.compile(r"-?[0-9]{1,9}(?:\.[0-9]{1,6})?")
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
UNITS = {"g/L": ("g/L", Decimal(1)), "mg/L": ("g/L", Decimal("0.001"))}
MAX_REPORTS = 50
MAX_OBSERVATIONS = 100


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid synthetic report identifier")
    return value


def _decimal(value: Any) -> Decimal:
    if not isinstance(value, str) or not NUMBER.fullmatch(value):
        raise ValueError("Enter an explicit decimal observation")
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Invalid observation value") from error


def _timestamp(value: Any) -> str:
    if not isinstance(value, str) or TIMESTAMP.fullmatch(value) is None:
        raise ValueError("Enter an ISO timestamp with a UTC offset")
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Enter an ISO timestamp with a UTC offset")
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _review_key(observation: dict) -> str:
    canonical = json.dumps(observation, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def normalize_report(raw: dict) -> dict:
    if not isinstance(raw, dict) or raw.get("synthetic") is not True:
        raise ValueError("A marked synthetic laboratory report is required")
    report_id = _identifier(raw.get("report_id"))
    amended = raw.get("amends")
    if amended is not None and _identifier(amended) == report_id:
        raise ValueError("Report cannot amend itself")
    collected = _timestamp(raw.get("collected_at"))
    entries = raw.get("observations")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_OBSERVATIONS:
        raise ValueError("Report must contain a bounded observation list")
    observations = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Invalid observation")
        code = _identifier(entry.get("code"))
        if code in seen:
            raise ValueError("Duplicate observation code in report")
        seen.add(code)
        unit = entry.get("unit")
        if not isinstance(unit, str) or not unit or len(unit) > 20:
            raise ValueError("Observation unit is required")
        value = _decimal(entry.get("value"))
        flag = entry.get("flag")
        if flag is not None and (not isinstance(flag, str) or len(flag) > 20):
            raise ValueError("Invalid source flag")
        canonical_unit, factor = UNITS.get(unit, (unit, Decimal(1)))
        row = {
            "code": code,
            "report_id": report_id,
            "amends": amended,
            "collected_at": collected,
            "reported_timestamp": raw["collected_at"],
            "original_value": entry["value"],
            "original_unit": unit,
            "flag": flag,
            "value": format(value * factor, "f"),
            "unit": canonical_unit,
        }
        row["review_id"] = _review_key(row)
        observations.append(row)
    return {
        "synthetic": True,
        "report_id": report_id,
        "amends": amended,
        "observations": observations,
    }


def verified_trends(raw_reports: list[dict], confirmed: list[str]) -> dict:
    if not isinstance(raw_reports, list) or not 1 <= len(raw_reports) <= MAX_REPORTS:
        raise ValueError("Select a bounded report list")
    if (
        not isinstance(confirmed, list)
        or len(confirmed) > MAX_REPORTS * MAX_OBSERVATIONS
        or any(not isinstance(value, str) or len(value) != 64 for value in confirmed)
    ):
        raise ValueError("Invalid verification selections")
    reports = [normalize_report(raw) for raw in raw_reports]
    by_id = {report["report_id"]: report for report in reports}
    if len(by_id) != len(reports):
        raise ValueError("Duplicate report ID")
    children = {}
    for report in reports:
        parent = report["amends"]
        if parent:
            if parent not in by_id or parent in children:
                raise ValueError("Missing or competing amended report")
            children[parent] = report["report_id"]
    for report_id, current in children.items():
        seen = {report_id}
        while current in children:
            if current in seen:
                raise ValueError("Cyclic report amendments")
            seen.add(current)
            current = children[current]
    known = {row["review_id"] for report in reports for row in report["observations"]}
    verified = set(confirmed)
    if not verified <= known:
        raise ValueError("Some verifications do not match the current report")
    grouped = {}
    for report in reports:
        if report["report_id"] in children:
            continue
        for row in report["observations"]:
            if row["review_id"] in verified:
                grouped.setdefault((row["code"], row["unit"]), []).append(row)
    return {
        "synthetic": True,
        "series": [
            {
                "code": code,
                "unit": unit,
                "observations": sorted(
                    rows,
                    key=lambda row: (datetime.fromisoformat(row["collected_at"]), row["report_id"]),
                ),
            }
            for (code, unit), rows in sorted(grouped.items())
        ],
        "unverified": sum(
            row["review_id"] not in verified
            for report in reports
            if report["report_id"] not in children
            for row in report["observations"]
        ),
        "superseded_report_ids": sorted(children),
    }
