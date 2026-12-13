"""Validate the allowed subset of Health Auto Export JSON uploads."""

import json
import re
from datetime import UTC, datetime
from typing import NoReturn

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 20_000
MAX_TEXT_LENGTH = 200
METRIC_UNITS = {
    "step_count": {"count"},
    "heart_rate": {"count/min", "bpm"},
    "resting_heart_rate": {"count/min", "bpm"},
}
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})? ?(?:Z|[+-][0-9]{2}:?[0-5][0-9])"
)
HEART_RATE_RANGE = {"Min", "Avg", "Max"}


def _invalid() -> NoReturn:
    raise ValueError("Invalid Apple Health Auto Export payload") from None


def _invalid_constant(_: str) -> NoReturn:
    _invalid()


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _label(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_TEXT_LENGTH
        or not value.isprintable()
        or not value.strip()
    ):
        _invalid()
    return value


def _quantity(value: object) -> int | float:
    if type(value) not in (int, float) or not 0 <= value <= 10**12:
        _invalid()
    integer = int(value)
    return integer if integer == value else value


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        _invalid()
    parsed = datetime.fromisoformat(value.replace(" -", "-").replace(" +", "+").replace(" Z", "Z"))
    parsed.astimezone(UTC)
    return parsed


def _interval(start_value: object, end_value: object = None) -> dict:
    start = _timestamp(start_value)
    interval = {"start": start.isoformat()}
    if end_value is not None:
        end = _timestamp(end_value)
        if end < start:
            _invalid()
        interval["end"] = end.isoformat()
    return interval


def _metric(name: str, unit: str, sample: object) -> dict:
    if not isinstance(sample, dict):
        _invalid()
    record = {
        "kind": "metric",
        "name": name,
        "unit": unit,
        **_interval(
            sample.get("start", sample.get("startDate", sample.get("date"))),
            sample.get("end", sample.get("endDate")),
        ),
    }
    if sample.get("source") is not None:
        record["source"] = _label(sample["source"])
    if name == "heart_rate" and HEART_RATE_RANGE.intersection(sample):
        minimum = _quantity(sample.get("Min"))
        average = _quantity(sample.get("Avg"))
        maximum = _quantity(sample.get("Max"))
        if "qty" in sample or not minimum <= average <= maximum:
            _invalid()
        record.update(value=average, minimum=minimum, maximum=maximum)
    else:
        record["value"] = _quantity(sample.get("qty"))
    return record


def _workout(workout: object) -> dict:
    if not isinstance(workout, dict) or workout.get("end") is None:
        _invalid()
    record = {
        "kind": "workout",
        "name": _label(workout.get("name")),
        "id": _label(workout.get("id")),
        "duration_seconds": _quantity(workout.get("duration")),
        **_interval(workout.get("start"), workout["end"]),
    }
    source = workout.get("source")
    if isinstance(source, dict):
        source = source.get("name")
    if source is not None:
        record["source"] = _label(source)
    elapsed = datetime.fromisoformat(record["end"]) - datetime.fromisoformat(record["start"])
    if (
        not 0 < record["duration_seconds"] <= elapsed.total_seconds() + 1
        or elapsed.total_seconds() <= 0
    ):
        _invalid()
    return record


def _records(data: dict) -> list[dict]:
    metrics = data.get("metrics", [])
    workouts = data.get("workouts", [])
    if (
        not isinstance(metrics, list)
        or len(metrics) > len(METRIC_UNITS)
        or not isinstance(workouts, list)
        or len(workouts) > MAX_RECORDS
    ):
        _invalid()
    records = []
    for group in metrics:
        if not isinstance(group, dict):
            _invalid()
        name = _label(group.get("name"))
        unit = _label(group.get("units"))
        samples = group.get("data")
        if (
            unit not in METRIC_UNITS.get(name, ())
            or not isinstance(samples, list)
            or len(records) + len(samples) + len(workouts) > MAX_RECORDS
        ):
            _invalid()
        records.extend(_metric(name, unit, sample) for sample in samples)
    records.extend(_workout(workout) for workout in workouts)
    return records


def parse_export(raw: bytes) -> list[dict]:
    """Return allowlisted metric samples and workout summaries with offset-aware times."""
    if not 0 < len(raw) <= MAX_BODY_BYTES:
        _invalid()
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_json_object, parse_constant=_invalid_constant
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or set(data) - {"metrics", "workouts"}:
            _invalid()
        return _records(data)
    except (ValueError, RecursionError, OverflowError):
        _invalid()
