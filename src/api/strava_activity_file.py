"""Read workout summaries from owner-downloaded activity files."""

import io
import math
import struct
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import NoReturn
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

import fitdecode

from .wearable_tcx import TCX_ROOTS
from .wearable_xml import (
    MAX_ELEMENTS,
    MAX_INPUT_BYTES,
    MAX_TEXT,
    child,
    child_text,
    namespace,
    numeric,
    times,
)
from .wearables import _fit_native_field

MAX_WORKOUTS = 64
MAX_WORKOUT_SECONDS = 31 * 24 * 60 * 60
TCX_SPORTS = {"Running": "running", "Biking": "cycling", "Other": "other"}


def _invalid(*_: object) -> NoReturn:
    raise ValueError("Invalid Strava activity file") from None


def _parse_tcx_root(raw: bytes) -> Element:
    builder = TreeBuilder()
    parser = expat.ParserCreate("UTF-8", "}")
    parser.StartDoctypeDeclHandler = _invalid
    parser.EntityDeclHandler = _invalid
    parser.ExternalEntityRefHandler = _invalid
    parser.SkippedEntityHandler = _invalid
    depth = 0
    count = 0

    def qualified(name: str) -> str:
        return "{" + name if "}" in name else name

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, count
        depth += 1
        count += 1
        if (
            depth > 32
            or count > MAX_ELEMENTS
            or len(name) > MAX_TEXT
            or len(attrs) > 64
            or any(len(key) > MAX_TEXT or len(value) > MAX_TEXT for key, value in attrs.items())
        ):
            _invalid()
        builder.start(qualified(name), {qualified(key): value for key, value in attrs.items()})

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(qualified(name))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.Parse(raw, True)
    root = builder.close()
    if root.tag not in TCX_ROOTS:
        _invalid()
    return root


def _timestamp(raw: str | None) -> datetime:
    parsed = times(raw)
    if "start_at" not in parsed:
        _invalid()
    return datetime.fromisoformat(parsed["start_at"])


def _summary(name: str, start: datetime, end: datetime, duration: float) -> dict:
    elapsed = (end - start).total_seconds()
    if (
        not math.isfinite(duration)
        or not 0 < duration <= MAX_WORKOUT_SECONDS
        or not 0 < elapsed <= MAX_WORKOUT_SECONDS
    ):
        _invalid()
    return {
        "kind": "workout",
        "name": name,
        "start": start.astimezone(UTC).isoformat(),
        "end": end.astimezone(UTC).isoformat(),
        "duration_seconds": duration,
    }


def _parse_tcx(raw: bytes) -> list[dict]:
    root = _parse_tcx_root(raw)
    prefix = namespace(root)
    collection = child(root, prefix + "Activities")
    if collection is None:
        _invalid()
    summaries = []
    for item in collection.iterfind(prefix + "Activity"):
        if len(summaries) >= MAX_WORKOUTS:
            _invalid()
        sport = TCX_SPORTS.get(item.get("Sport"))
        if sport is None:
            _invalid()
        start = _timestamp(child_text(item, prefix + "Id"))
        end = start
        duration = 0.0
        for lap in item.iterfind(prefix + "Lap"):
            lap_start = _timestamp(lap.get("StartTime"))
            seconds = child_text(lap, prefix + "TotalTimeSeconds")
            if seconds is None or lap_start < start:
                _invalid()
            lap_duration = numeric(seconds, 0, MAX_WORKOUT_SECONDS)
            end = max(end, lap_start + timedelta(seconds=lap_duration))
            duration += lap_duration
            for point in lap.iterfind(prefix + "Track/" + prefix + "Trackpoint"):
                point_time = child_text(point, prefix + "Time")
                if point_time is not None:
                    end = max(end, _timestamp(point_time))
        summaries.append(_summary(sport, start, end, duration))
    return summaries


def _fit_value(message: fitdecode.FitDataMessage, field_name: str) -> object:
    field = _fit_native_field(message, field_name)
    return None if field is None else field.value


def _fit_summary(message: fitdecode.FitDataMessage) -> dict:
    sport = _fit_value(message, "sport")
    start = _fit_value(message, "start_time")
    end = _fit_value(message, "timestamp")
    duration = _fit_value(message, "total_timer_time")
    if duration is None:
        duration = _fit_value(message, "total_elapsed_time")
    if (
        not isinstance(sport, str)
        or not sport
        or not isinstance(start, datetime)
        or not isinstance(end, datetime)
        or start.utcoffset() is None
        or end.utcoffset() is None
        or type(duration) not in {float, int}
    ):
        _invalid()
    return _summary(sport, start, end, duration)


def _parse_fit(raw: bytes) -> list[dict]:
    if len(raw) < 14 or raw[0] not in {12, 14} or raw[8:12] != b".FIT":
        _invalid()
    size = struct.unpack_from("<I", raw, 4)[0]
    if not size or raw[0] + size + 2 != len(raw):
        _invalid()
    summaries = []
    activity_file = False
    checksum_valid = False
    consumed = 0
    with fitdecode.FitReader(
        io.BytesIO(raw),
        check_crc=fitdecode.CrcCheck.RAISE,
        error_handling=fitdecode.ErrorHandling.RAISE,
        keep_raw_chunks=True,
    ) as reader:
        for index, frame in enumerate(reader):
            if index >= MAX_ELEMENTS or frame.chunk.offset != consumed:
                _invalid()
            consumed += len(frame.chunk.bytes)
            if isinstance(frame, fitdecode.FitCRC):
                checksum_valid = frame.chunk.offset == len(raw) - 2 and frame.matched is True
            elif consumed > len(raw) - 2:
                _invalid()
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if not activity_file:
                if frame.name != "file_id" or _fit_value(frame, "type") != "activity":
                    _invalid()
                activity_file = True
            elif frame.name == "file_id":
                _invalid()
            elif frame.name == "session":
                if len(summaries) >= MAX_WORKOUTS:
                    _invalid()
                summaries.append(_fit_summary(frame))
    if not checksum_valid or consumed != len(raw):
        _invalid()
    return summaries


def parse_activity_file(raw: bytes, source_format: str) -> list[dict]:
    """Return bounded TCX or FIT workout summaries without retaining route data."""
    if not raw or len(raw) > MAX_INPUT_BYTES:
        _invalid()
    try:
        if source_format == "tcx":
            summaries = _parse_tcx(raw)
        elif source_format == "fit":
            summaries = _parse_fit(raw)
        else:
            _invalid()
        if not summaries:
            _invalid()
    except (
        AssertionError,
        ValueError,
        TypeError,
        OverflowError,
        LookupError,
        expat.ExpatError,
        fitdecode.FitError,
        struct.error,
    ):
        _invalid()
    digest = sha256(raw).hexdigest()
    return [summary | {"id": f"{digest}:{index}"} for index, summary in enumerate(summaries)]
