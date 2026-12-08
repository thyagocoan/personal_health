"""Bounded normalization of deliberately marked local wearable fixtures."""

import io
import math
import re
import stat
import struct
import zipfile
import zlib
from datetime import UTC, datetime
from typing import Any, Literal, get_args
from xml.parsers import expat

import fitdecode

from . import wearable_csv, wearable_gpx, wearable_tcx

WearableFormat = Literal["apple-health", "fit", "tcx", "gpx", "csv"]
WEARABLE_FORMATS = frozenset(get_args(WearableFormat))
from fitdecode.types import FieldData

MAX_WEARABLE_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 10_000
MAX_ELEMENTS = 100_000
MAX_ZIP_MEMBERS = 128
MAX_ZIP_DIRECTORY_BYTES = 64 * 1024
MAX_TEXT_LENGTH = 512
FIT_DEVELOPMENT_MANUFACTURER = 255
FIT_SYNTHETIC_PRODUCT = 65_000

APPLE_EXPORT_PATHS = {"export.xml", "apple_health_export/export.xml"}
APPLE_DATE = re.compile(
    r"(?P<local>[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?)"
    r" ?(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])"
)
NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
APPLE_QUANTITIES = {
    "HeartRate": ("heart_rate", "bpm", {"count/min": 1}),
    "RestingHeartRate": ("resting_heart_rate", "bpm", {"count/min": 1}),
    "HeartRateVariabilitySDNN": ("hrv_sdnn", "ms", {"ms": 1, "s": 1000}),
    "RespiratoryRate": ("respiratory_rate", "breaths/min", {"count/min": 1}),
    "OxygenSaturation": ("spo2", "%", {"%": 1, "fraction": 100}),
    "StepCount": ("steps", "count", {"count": 1}),
    "ActiveEnergyBurned": ("active_energy", "kcal", {"kcal": 1, "kJ": 1 / 4.184}),
    "BasalEnergyBurned": ("basal_energy", "kcal", {"kcal": 1, "kJ": 1 / 4.184}),
    "DistanceWalkingRunning": ("walking_running_distance", "m", {"m": 1, "km": 1000}),
    "DistanceCycling": ("cycling_distance", "m", {"m": 1, "km": 1000}),
    "RunningSpeed": ("running_speed", "m/s", {"m/s": 1, "km/hr": 1 / 3.6, "km/h": 1 / 3.6}),
    "CyclingSpeed": ("cycling_speed", "m/s", {"m/s": 1, "km/hr": 1 / 3.6, "km/h": 1 / 3.6}),
    "RunningPower": ("running_power", "W", {"W": 1}),
    "CyclingPower": ("cycling_power", "W", {"W": 1}),
    "VO2Max": ("vo2_max", "mL/kg/min", {"mL/min·kg": 1, "mL/kg/min": 1}),
}
APPLE_SLEEP_STAGES = {
    "InBed": "in_bed",
    "Asleep": "asleep_unspecified",
    "AsleepUnspecified": "asleep_unspecified",
    "Awake": "awake",
    "AsleepCore": "core",
    "AsleepDeep": "deep",
    "AsleepREM": "rem",
}
APPLE_WORKOUTS = {
    "Walking": "walking",
    "Running": "running",
    "Cycling": "cycling",
    "Swimming": "swimming",
    "Hiking": "hiking",
    "Rowing": "rowing",
    "Yoga": "yoga",
    "TraditionalStrengthTraining": "strength_training",
    "FunctionalStrengthTraining": "functional_strength_training",
}
FIT_RECORD_METRICS = {
    "heart_rate": ("heart_rate", "bpm"),
    "cadence": ("cadence", "rpm"),
    "distance": ("distance", "m"),
    "power": ("power", "W"),
}
FIT_SESSION_METRICS = {
    "total_elapsed_time": ("workout_elapsed_time", "s"),
    "total_timer_time": ("workout_timer_time", "s"),
    "total_distance": ("workout_distance", "m"),
    "total_calories": ("workout_energy", "kcal"),
}


class InvalidWearable(ValueError):
    """The bytes do not meet the import format or supported value contract."""


class NonSyntheticWearable(InvalidWearable):
    """The synthetic fixture marker is absent or does not match."""


def _invalid() -> InvalidWearable:
    return InvalidWearable("invalid wearable fixture")


def _not_synthetic() -> NonSyntheticWearable:
    return NonSyntheticWearable("synthetic wearable fixture required")


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _offset(minutes: int) -> str:
    hours, remainder = divmod(abs(minutes), 60)
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{hours:02d}:{remainder:02d}"


def _apple_timestamp(value: str) -> tuple[datetime, str]:
    match = APPLE_DATE.fullmatch(value)
    if match is None:
        raise _invalid()
    offset = match["offset"]
    if offset == "Z":
        offset = "+00:00"
    elif len(offset) == 5:
        offset = offset[:3] + ":" + offset[3:]
    return datetime.fromisoformat(match["local"] + offset), offset


def _time_fields(start: datetime, end: datetime | None) -> dict[str, str]:
    result = {"start_at": _utc(start)}
    if end is not None:
        if end < start:
            raise _invalid()
        result["end_at"] = _utc(end)
    return result


def _apple_time_fields(attrs: dict[str, str]) -> dict[str, str]:
    start, start_offset = _apple_timestamp(attrs.get("startDate", ""))
    end_value = attrs.get("endDate")
    if end_value is None:
        return {"start_at": _utc(start), "original_start_offset": start_offset}
    end, end_offset = _apple_timestamp(end_value)
    return {
        **_time_fields(start, end),
        "original_start_offset": start_offset,
        "original_end_offset": end_offset,
    }


def _apple_record(tag: str, attrs: dict[str, str], index: int) -> dict[str, Any] | None:
    original_type = attrs.get("type")
    raw_value = attrs.get("value")
    quantity = (original_type or "").removeprefix("HKQuantityTypeIdentifier")
    original_unit = attrs.get("unit")
    if tag == "Workout":
        original_type = attrs.get("workoutActivityType")
        sport = APPLE_WORKOUTS.get((original_type or "").removeprefix("HKWorkoutActivityType"))
        if sport is None:
            return None
        fields = {
            "metric": "workout",
            "value": sport,
            "original_value": original_type,
            "sport": sport,
        }
    elif original_type == "HKCategoryTypeIdentifierSleepAnalysis":
        stage = APPLE_SLEEP_STAGES.get(
            (raw_value or "").removeprefix("HKCategoryValueSleepAnalysis")
        )
        if stage is None:
            return None
        fields = {"metric": "sleep_stage", "value": stage, "original_value": raw_value}
    elif (
        original_type
        and original_type.startswith("HKQuantityTypeIdentifier")
        and quantity in APPLE_QUANTITIES
        and raw_value is not None
    ):
        metric, unit, factors = APPLE_QUANTITIES[quantity]
        if original_unit not in factors or NUMBER_TEXT.fullmatch(raw_value) is None:
            raise _invalid()
        value = float(raw_value) * factors[original_unit]
        if not math.isfinite(value) or value < 0 or metric == "spo2" and value > 100:
            raise _invalid()
        fields = {
            "metric": metric,
            "value": value,
            "unit": unit,
            "original_value": raw_value,
            "original_unit": original_unit,
        }
    else:
        return None

    source = {"format": "apple-health", "record_type": original_type, "index": index}
    for field, key in (
        ("sourceName", "application"),
        ("sourceVersion", "source_version"),
        ("device", "device"),
        ("uuid", "source_id"),
    ):
        if attrs.get(field):
            source[key] = attrs[field]
    return {**fields, **_apple_time_fields(attrs), "source": source}


def _reject_xml_feature(*_: object) -> None:
    raise _invalid()


def _parse_apple_xml(xml: bytes) -> list[dict[str, Any]]:
    parser = expat.ParserCreate("UTF-8")
    parser.specified_attributes = True
    parser.StartDoctypeDeclHandler = _reject_xml_feature
    parser.EntityDeclHandler = _reject_xml_feature
    parser.ExternalEntityRefHandler = _reject_xml_feature
    parser.SkippedEntityHandler = _reject_xml_feature
    records = []
    depth = 0
    elements = 0
    source_index = 0

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, elements, source_index
        depth += 1
        elements += 1
        if depth > 32 or elements > MAX_ELEMENTS or len(attrs) > 64:
            raise _invalid()
        if any(len(value) > MAX_TEXT_LENGTH for value in attrs.values()):
            raise _invalid()
        if depth == 1:
            if name != "HealthData":
                raise _invalid()
            if attrs.get("synthetic") != "true":
                raise _not_synthetic()
        if depth == 2 and name in {"Record", "Workout"}:
            record = _apple_record(name, attrs, source_index)
            source_index += 1
            if record is not None:
                _append(records, record)

    def end(_: str) -> None:
        nonlocal depth
        depth -= 1

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(xml, True)
    return records


def _check_zip_directory(raw: bytes) -> int:
    # Bound the directory before ZipFile allocates its member metadata. This profile omits ZIP64.
    end = raw.rfind(b"PK\x05\x06", max(0, len(raw) - 65_557))
    if end < 0 or end + 22 > len(raw):
        raise _invalid()
    disk, central_disk, local_count, count, size, offset, comment = struct.unpack_from(
        "<4H2IH", raw, end + 4
    )
    if (
        disk
        or central_disk
        or count != local_count
        or not 1 <= count <= MAX_ZIP_MEMBERS
        or size > MAX_ZIP_DIRECTORY_BYTES
        or offset + size != end
        or end + 22 + comment != len(raw)
    ):
        raise _invalid()
    return count


def _safe_zip_path(info: zipfile.ZipInfo) -> str:
    name = info.orig_filename
    path = name.removesuffix("/")
    kind = stat.S_IFMT(info.external_attr >> 16)
    if (
        not path
        or len(path) > MAX_TEXT_LENGTH
        or "\\" in path
        or ":" in path
        or any(ord(character) < 32 for character in path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or kind not in {0, stat.S_IFREG, stat.S_IFDIR}
        or info.flag_bits & 1
        or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
    ):
        raise _invalid()
    return path


def _apple_payload(raw: bytes) -> bytes:
    if not raw.startswith(b"PK"):
        return raw
    if not raw.startswith(b"PK\x03\x04"):
        raise _invalid()
    count = _check_zip_directory(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if len(archive.infolist()) != count:
            raise _invalid()
        paths = set()
        exports = []
        for info in archive.infolist():
            path = _safe_zip_path(info)
            if path.casefold() in paths:
                raise _invalid()
            paths.add(path.casefold())
            if info.is_dir():
                if path != "apple_health_export" or info.file_size != 0 or info.compress_size != 0:
                    raise _invalid()
            elif path in APPLE_EXPORT_PATHS:
                exports.append(info)
            else:
                raise _invalid()
        if len(exports) != 1 or not 0 < exports[0].file_size <= MAX_WEARABLE_BYTES:
            raise _invalid()
        with archive.open(exports[0]) as source:
            xml = source.read(MAX_WEARABLE_BYTES + 1)
        if len(xml) != exports[0].file_size:
            raise _invalid()
        return xml


def _append(records: list[dict[str, Any]], record: dict[str, Any]) -> None:
    if len(records) >= MAX_RECORDS:
        raise _invalid()
    records.append(record)


def _fit_source(message: fitdecode.FitDataMessage, index: int, field: str) -> dict[str, Any]:
    return {
        "format": "fit",
        "record_type": message.name,
        "index": index,
        "field": field,
        "manufacturer": FIT_DEVELOPMENT_MANUFACTURER,
        "product": FIT_SYNTHETIC_PRODUCT,
    }


def _fit_native_field(message: fitdecode.FitDataMessage, name: str) -> FieldData | None:
    return next(
        (
            field
            for field in message.get_fields(name)
            if field.field_type != "devfield"
            and (not field.is_expanded or name == "timestamp" and message.time_offset is not None)
        ),
        None,
    )


def _fit_datetime(message: fitdecode.FitDataMessage, name: str) -> datetime | None:
    field = _fit_native_field(message, name)
    value = field.value if field is not None else None
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def _fit_measurement(
    message: fitdecode.FitDataMessage,
    index: int,
    field_name: str,
    metric: str,
    unit: str,
    time_fields: dict[str, str],
) -> dict[str, Any] | None:
    field = _fit_native_field(message, field_name)
    if field is None:
        return None
    value = field.value
    if type(value) not in {int, float} or not math.isfinite(value):
        return None
    record = {
        "metric": metric,
        "value": value,
        "unit": unit,
        **time_fields,
        "source": _fit_source(message, index, field_name),
    }
    if field.units is not None:
        record["original_unit"] = field.units
        record["original_value"] = value
    return record


def _fit_records(
    message: fitdecode.FitDataMessage, index: int, records: list[dict[str, Any]]
) -> None:
    timestamp = _fit_datetime(message, "timestamp")
    if message.name == "record":
        if timestamp is None:
            return
        times = _time_fields(timestamp, None)
        fields = dict(FIT_RECORD_METRICS)
        for field, metric, unit in (("speed", "speed", "m/s"), ("altitude", "elevation", "m")):
            enhanced = f"enhanced_{field}"
            alternate = _fit_native_field(message, enhanced)
            chosen = enhanced if alternate is not None and alternate.value is not None else field
            fields[chosen] = metric, unit
    elif message.name == "session":
        start = _fit_datetime(message, "start_time")
        if start is None:
            return
        times = _time_fields(start, timestamp)
        fields = FIT_SESSION_METRICS
        sport_field = _fit_native_field(message, "sport")
        sport = sport_field.value if sport_field is not None else None
        if isinstance(sport, str):
            workout = {
                "metric": "workout",
                "value": sport,
                "original_value": sport,
                "sport": sport,
                **times,
                "source": _fit_source(message, index, "sport"),
            }
            sub_sport_field = _fit_native_field(message, "sub_sport")
            sub_sport = sub_sport_field.value if sub_sport_field is not None else None
            if isinstance(sub_sport, str):
                workout["sub_sport"] = sub_sport
            _append(records, workout)
    else:
        return
    for field, (metric, unit) in fields.items():
        record = _fit_measurement(message, index, field, metric, unit, times)
        if record is not None:
            _append(records, record)


def _fit_activity_offset(message: fitdecode.FitDataMessage) -> tuple[str, str] | None:
    absolute = _fit_datetime(message, "timestamp")
    timestamp = _fit_native_field(message, "timestamp")
    local = _fit_native_field(message, "local_timestamp")
    if absolute is None or local is None or timestamp is None:
        return None
    if type(local.raw_value) is not int or type(timestamp.raw_value) is not int:
        return None
    # Both encoded timestamps use the FIT epoch; the local field is device wall time.
    seconds = local.raw_value - timestamp.raw_value
    if abs(seconds) <= 14 * 3600 and seconds % 60 == 0:
        return _utc(absolute), _offset(seconds // 60)
    return None


def _fit_marker_matches(message: fitdecode.FitDataMessage) -> bool:
    if message.name != "file_id":
        return False
    manufacturer = _fit_native_field(message, "manufacturer")
    product = _fit_native_field(message, "product")
    return (
        manufacturer is not None
        and manufacturer.raw_value == FIT_DEVELOPMENT_MANUFACTURER
        and product is not None
        and product.raw_value == FIT_SYNTHETIC_PRODUCT
    )


def _parse_fit(raw: bytes) -> list[dict[str, Any]]:
    if len(raw) < 14 or raw[0] not in {12, 14} or raw[8:12] != b".FIT":
        raise _invalid()
    body_size = struct.unpack_from("<I", raw, 4)[0]
    if body_size <= 0 or raw[0] + body_size + 2 != len(raw):
        raise _invalid()

    records: list[dict[str, Any]] = []
    offsets = {}
    marked = False
    crc_checked = False
    consumed = 0
    with fitdecode.FitReader(
        io.BytesIO(raw),
        check_crc=fitdecode.CrcCheck.RAISE,
        error_handling=fitdecode.ErrorHandling.RAISE,
        keep_raw_chunks=True,
    ) as reader:
        for index, frame in enumerate(reader):
            if index >= MAX_ELEMENTS or frame.chunk.offset != consumed:
                raise _invalid()
            consumed += len(frame.chunk.bytes)
            if isinstance(frame, fitdecode.FitCRC):
                if frame.chunk.offset != len(raw) - 2:
                    raise _invalid()
                crc_checked = frame.matched is True
            elif consumed > len(raw) - 2:
                raise _invalid()
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if not marked:
                if not _fit_marker_matches(frame):
                    raise _not_synthetic()
                marked = True
            elif frame.name == "file_id":
                raise _invalid()
            elif frame.name == "activity":
                offset = _fit_activity_offset(frame)
                if offset is not None:
                    at, value = offset
                    if offsets.setdefault(at, value) != value:
                        raise _invalid()
            else:
                _fit_records(frame, index, records)
    if not crc_checked or consumed != len(raw):
        raise _invalid()
    if not marked:
        raise _not_synthetic()
    for record in records:
        if record["source"]["record_type"] == "session" and record.get("end_at") in offsets:
            record["original_end_offset"] = offsets[record["end_at"]]
    return records


def parse_wearable(raw: bytes, source_format: str) -> dict[str, Any]:
    """Validate a supported synthetic format and return reproducible JSON-safe records."""
    if not raw or len(raw) > MAX_WEARABLE_BYTES:
        raise _invalid()
    try:
        if source_format == "apple-health":
            records = _parse_apple_xml(_apple_payload(raw))
        elif source_format == "fit":
            records = _parse_fit(raw)
        elif source_format == "tcx":
            records = wearable_tcx.parse(raw)
        elif source_format == "gpx":
            records = wearable_gpx.parse(raw)
        elif source_format == "csv":
            records = wearable_csv.parse(raw)
        else:
            raise _invalid()
    except InvalidWearable:
        raise
    except (
        AssertionError,
        ValueError,
        TypeError,
        OverflowError,
        UnicodeError,
        LookupError,
        expat.ExpatError,
        zipfile.BadZipFile,
        fitdecode.FitError,
        struct.error,
        zlib.error,
    ):
        raise _invalid() from None
    return {
        "schema_version": 1,
        "source_format": source_format,
        "synthetic": True,
        "records": records,
    }
