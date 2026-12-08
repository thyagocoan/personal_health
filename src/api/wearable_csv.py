"""Normalize the allowlisted, explicitly marked wearable CSV profile."""

import csv
import io
import re
from typing import Any

from .wearable_xml import (
    MAX_INPUT_BYTES,
    MAX_RECORDS,
    MAX_TEXT,
    invalid,
    measurement,
    numeric,
    times,
    unmarked,
)

MARKER = "# synthetic-wearables-v1"
HEADER = "metric,start_at,end_at,value,unit,source"
MAX_LINE_BYTES = 6 * MAX_TEXT + 16
CSV_FIELD = r'(?:[^",]*|"(?:[^"]|"")*")'
CSV_ROW = re.compile(rf"{CSV_FIELD}(?:,{CSV_FIELD}){{5}}")
NUMERIC_UNITS = {
    "heart_rate": "bpm",
    "resting_heart_rate": "bpm",
    "hrv_sdnn": "ms",
    "hrv_rmssd": "ms",
    "respiratory_rate": "breaths/min",
    "spo2": "%",
    "steps": "count",
    "active_energy": "kcal",
    "basal_energy": "kcal",
    "distance": "m",
    "speed": "m/s",
    "elevation": "m",
    "cadence": "rpm",
    "power": "W",
    "vo2_max": "mL/kg/min",
}
SLEEP_STAGES = {"in_bed", "asleep_unspecified", "awake", "core", "deep", "rem"}


def _line(source: io.BytesIO) -> str | None:
    raw = source.readline(MAX_LINE_BYTES + 1)
    if not raw:
        return None
    if len(raw) > MAX_LINE_BYTES:
        invalid()
    try:
        text = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
    except UnicodeError:
        invalid()
    if text and not text.isprintable():
        invalid()
    return text


def _fields(line: str) -> list[str]:
    if CSV_ROW.fullmatch(line) is None:
        invalid()
    try:
        values = next(csv.reader([line], strict=True))
    except csv.Error:
        invalid()
    if len(values) != 6 or any(len(value) > MAX_TEXT or value != value.strip() for value in values):
        invalid()
    return values


def parse(raw: bytes) -> list[dict[str, Any]]:
    if not raw or len(raw) > MAX_INPUT_BYTES:
        invalid()
    stream = io.BytesIO(raw)
    if _line(stream) != MARKER:
        unmarked()
    if _line(stream) != HEADER:
        invalid()

    records = []
    index = 0
    while (line := _line(stream)) is not None:
        if index >= MAX_RECORDS:
            invalid()
        metric, start, end, value, unit, application = _fields(line)
        if not start or not application:
            invalid()
        observed_at = times(start, end or None)
        source = {
            "format": "csv",
            "record_type": "sample",
            "index": index,
            "application": application,
        }
        index += 1

        if metric == "sleep_stage":
            if unit or value and value not in SLEEP_STAGES:
                invalid()
            if value:
                records.append(
                    {
                        "metric": metric,
                        "value": value,
                        "original_value": value,
                        **observed_at,
                        "source": source,
                    }
                )
            continue
        if metric not in NUMERIC_UNITS or unit != NUMERIC_UNITS[metric]:
            invalid()
        if not value:
            continue
        minimum = None if metric == "elevation" else 0
        maximum = 100 if metric == "spo2" else None
        normalized = numeric(value, minimum, maximum)
        if metric == "steps" and not normalized.is_integer():
            invalid()
        records.append(measurement(metric, unit, value, normalized, observed_at, source))
    return records
