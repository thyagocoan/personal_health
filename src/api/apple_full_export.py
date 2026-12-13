"""Normalize dashboard readings and retain detail from HealthyApps JSON uploads."""

import json
import math
import re
from hashlib import sha256

from .apple_auto_export_payload import (
    HEART_RATE_RANGE,
    MAX_BODY_BYTES,
    MAX_RECORDS,
    MAX_TEXT_LENGTH,
    _interval,
    _invalid,
    _invalid_constant,
    _json_object,
    _timestamp,
    _workout,
)
from .apple_metric_rules import BLOOD_PRESSURE_PARTS

SECTIONS = (
    "metrics",
    "workouts",
    "stateOfMind",
    "medications",
    "symptoms",
    "cycleTracking",
    "ecg",
    "heartRateNotifications",
)
MAX_TREE_NODES = 750_000
MAX_TREE_DEPTH = 40
MAX_TEXT_VALUE = 65_536
NAME = re.compile(r"[a-z][a-z0-9_]{0,99}")
SLEEP_STAGES = {
    "awake": "awake",
    "asleep": "asleep",
    "asleepunspecified": "asleep",
    "inbed": "in_bed",
    "core": "core",
    "asleepcore": "core",
    "rem": "rem",
    "asleeprem": "rem",
    "deep": "deep",
    "asleepdeep": "deep",
    "unspecified": "unspecified",
}
# Stage hours in a HealthyApps aggregated sleep summary, and the derived metric name suffix
# (HEALTH_RECORD_EXTENSIONS.md 4.3). ``asleep`` is the uncategorised asleep time.
SUMMARY_SLEEP_STAGES = (
    ("core", "core"),
    ("deep", "deep"),
    ("rem", "rem"),
    ("awake", "awake"),
    ("asleep", "asleep"),
    ("inBed", "in_bed"),
)


def _finite_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        _invalid()
    return value


def _bounded_json(value, depth: int = 0, remaining: int = MAX_TREE_NODES) -> int:
    if depth > MAX_TREE_DEPTH or remaining <= 0:
        _invalid()
    remaining -= 1
    if isinstance(value, str):
        if len(value) > MAX_TEXT_VALUE:
            _invalid()
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            remaining = _bounded_json(key, depth + 1, remaining)
            remaining = _bounded_json(item, depth + 1, remaining)
    elif isinstance(value, list):
        for item in value:
            remaining = _bounded_json(item, depth + 1, remaining)
    return remaining


def _label(value) -> str | None:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_TEXT_LENGTH
        and value.isprintable()
        and value.strip()
    ):
        return value
    return None


def _number(value) -> int | float | None:
    if type(value) in {int, float} and -(10**12) <= value <= 10**12:
        integer = int(value)
        return integer if value == integer else value
    return None


def _sample_interval(sample: dict) -> dict:
    try:
        return _interval(
            sample.get(
                "start", sample.get("startDate", sample.get("date", sample.get("timestamp")))
            ),
            sample.get("end", sample.get("endDate")),
        )
    except (ValueError, OverflowError):
        return {}


def _detail(section: str, name: str, detail: dict, start: str | None = None) -> dict:
    record = {"kind": "apple_detail", "section": section, "name": name, "detail": detail}
    if start:
        record["start"] = start
    return record


def _metric(name: str, units: str | None, interval: dict, sample: dict) -> dict | None:
    if units is None or not interval:
        return None
    record = {"kind": "metric", "name": name, "unit": units, **interval}
    if source := _label(sample.get("source")):
        record["source"] = source
    if name == "heart_rate" and HEART_RATE_RANGE.intersection(sample):
        low, average, high = (_number(sample.get(key)) for key in ("Min", "Avg", "Max"))
        if None not in (low, average, high) and 0 <= low <= average <= high and "qty" not in sample:
            return record | {"value": average, "minimum": low, "maximum": high}
        return None
    if (quantity := _number(sample.get("qty"))) is not None:
        return record | {"value": quantity}
    return None


def _blood_pressure(units: str | None, interval: dict, sample: dict) -> list[dict]:
    """Two metric records for a complete pair, or none. Order is not checked: a reversed pair
    is stored as received and gets its display state when read (design 4.2 and 4.3, V-2)."""
    values = [_number(sample.get(part)) for part in BLOOD_PRESSURE_PARTS]
    if units is None or not interval or None in values:
        return []
    source = {"source": source} if (source := _label(sample.get("source"))) else {}
    return [
        {
            "kind": "metric",
            "name": f"blood_pressure_{part}",
            "unit": units,
            "value": value,
            **interval,
            **source,
        }
        for part, value in zip(BLOOD_PRESSURE_PARTS, values, strict=True)
    ]


def _sleep(units: str | None, interval: dict, sample: dict) -> list[dict]:
    if not interval:
        return []
    value = sample.get("value")
    stage = None
    if isinstance(value, str):
        label = re.sub(r"[\s_.-]", "", value.casefold())
        stage = SLEEP_STAGES.get(label.removeprefix("hkcategoryvaluesleepanalysis"))
    source = {"source": source} if (source := _label(sample.get("source"))) else {}
    if (
        "end" in interval
        and stage is not None
        and _timestamp(interval["end"]) > _timestamp(interval["start"])
    ):
        return [{"kind": "sleep", "name": "sleep_analysis", "stage": stage, **interval, **source}]
    if "totalSleep" not in sample:
        return []
    result = []
    duration = _number(sample.get("totalSleep"))
    if units in {"hr", "h", "hours"} and duration is not None and 0 <= duration <= 24:
        result.append(
            {
                "kind": "metric",
                "name": "sleep_total",
                "unit": "hr",
                "value": duration,
                **interval,
                **source,
            }
        )
    if units is None:
        return result
    for key, suffix in SUMMARY_SLEEP_STAGES:
        hours = _number(sample.get(key))
        if hours is not None and 0 <= hours <= 24:
            result.append(
                {
                    "kind": "metric",
                    "name": f"sleep_stage_{suffix}",
                    "unit": units,
                    "value": hours,
                    **interval,
                    **source,
                }
            )
    return result


def _metric_records(group: dict) -> list[dict]:
    samples = group.get("data")
    name = _label(group.get("name"))
    if name is None or not isinstance(samples, list) or len(samples) > MAX_RECORDS:
        _invalid()
    units = _label(group.get("units"))
    if not samples:
        return [_detail("metrics", name, group)]

    descriptor = {"name": name}
    if units is not None:
        descriptor["units"] = units
    source_descriptor = {key: value for key, value in group.items() if key != "data"}
    result = []
    reference = {}
    if source_descriptor != descriptor:
        encoded = json.dumps(source_descriptor, sort_keys=True, separators=(",", ":")).encode()
        reference["metric_group_id"] = sha256(encoded).hexdigest()
        result.append(_detail("metrics", name, {"metric_group": source_descriptor, **reference}))
    for sample in samples:
        if not isinstance(sample, dict):
            _invalid()
        interval = _sample_interval(sample)
        if name == "sleep_analysis":
            result.extend(_sleep(units, interval, sample))
        elif name == "blood_pressure":
            result.extend(_blood_pressure(units, interval, sample))
        elif NAME.fullmatch(name) and (normalized := _metric(name, units, interval, sample)):
            result.append(normalized)
        result.append(
            _detail(
                "metrics",
                name,
                {"metric": descriptor, "sample": sample, **reference},
                interval.get("start"),
            )
        )
    return result


def _workout_records(item: dict) -> list[dict]:
    try:
        workout = _workout(item)
    except (ValueError, OverflowError):
        interval = _sample_interval(item)
        return [
            _detail("workouts", _label(item.get("name")) or "workout", item, interval.get("start"))
        ]
    return [workout, _detail("workouts", workout["name"], item, workout["start"])]


def projection_counts(records: list[dict]) -> tuple[int, int]:
    """Count dashboard records, and metric samples and workouts kept only as originals.

    A projected record is immediately followed by its archived original. Categories that
    are archive-only by design, group descriptors and empty groups are in neither count.
    """
    projected = unprojected = 0
    follows_projection = False
    for record in records:
        if record["kind"] != "apple_detail":
            projected += 1
            follows_projection = True
            continue
        attempted = record["section"] == "workouts" or (
            record["section"] == "metrics" and "sample" in record["detail"]
        )
        if attempted and not follows_projection:
            unprojected += 1
        follows_projection = False
    return projected, unprojected


def parse_full_export(raw: bytes) -> list[dict]:
    """Read bounded HealthyApps JSON and keep complex records as structured originals."""
    if not 0 < len(raw) <= MAX_BODY_BYTES:
        _invalid()
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_json_object,
            parse_constant=_invalid_constant,
            parse_float=_finite_number,
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or set(data) - set(SECTIONS):
            _invalid()
        _bounded_json(payload, remaining=MAX_TREE_NODES)
        records = []
        received = 0
        for section in SECTIONS:
            group = data.get(section, [])
            if not isinstance(group, list) or len(group) > MAX_RECORDS:
                _invalid()
            for item in group:
                if not isinstance(item, dict):
                    _invalid()
                if section == "metrics":
                    samples = item.get("data")
                    if not isinstance(samples, list):
                        _invalid()
                    received += max(1, len(samples))
                else:
                    received += 1
                if received > MAX_RECORDS:
                    _invalid()
                if section == "metrics":
                    records.extend(_metric_records(item))
                elif section == "workouts":
                    records.extend(_workout_records(item))
                else:
                    name = _label(item.get("name")) or section
                    start = _sample_interval(item).get("start")
                    records.append(_detail(section, name, item, start))
        return records
    except (ValueError, RecursionError, OverflowError):
        _invalid()
