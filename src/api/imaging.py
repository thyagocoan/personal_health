"""Bounded import and review for a deliberately marked synthetic DICOM profile."""

import hashlib
import json
import re
import struct
import zlib
from datetime import datetime
from decimal import Decimal
from typing import NoReturn

MAX_DICOM_BYTES = 512 * 1024
MAX_DIMENSION = 512
EXPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2.1"
SECONDARY_CAPTURE = "1.2.840.10008.5.1.4.1.1.7"
ULTRASOUND_IMAGE = "1.2.840.10008.5.1.4.1.1.6.1"
PROFILE_UID = "2.25.144433696082335213568994469184001"
PROFILE_CREATOR = "SYNTHETIC_IMAGING"
PIXEL_DATA = 0x7FE00010
UID = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+")
DS = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,2})?")
MODALITIES = {"OT", "US", "CR", "DX", "MR", "CT"}
FILE_META = {
    0x00020000: b"UL",
    0x00020001: b"OB",
    0x00020002: b"UI",
    0x00020003: b"UI",
    0x00020010: b"UI",
    0x00020012: b"UI",
    0x00020013: b"SH",
}
DATASET = {
    0x00080005: b"CS",
    0x00080008: b"CS",
    0x00080016: b"UI",
    0x00080018: b"UI",
    0x00080020: b"DA",
    0x00080021: b"DA",
    0x00080022: b"DA",
    0x00080032: b"TM",
    0x00080060: b"CS",
    0x00080064: b"CS",
    0x00110010: b"LO",
    0x00111001: b"CS",
    0x0020000D: b"UI",
    0x0020000E: b"UI",
    0x00200037: b"DS",
    0x00200060: b"CS",
    0x00200062: b"CS",
    0x00280002: b"US",
    0x00280004: b"CS",
    0x00280008: b"IS",
    0x00280010: b"US",
    0x00280011: b"US",
    0x00280030: b"DS",
    0x00280100: b"US",
    0x00280101: b"US",
    0x00280102: b"US",
    0x00280103: b"US",
    0x00280301: b"CS",
    0x00280A02: b"CS",
    PIXEL_DATA: b"OB",
}


class InvalidDicom(ValueError):
    """The bytes or review fall outside the supported synthetic profile."""


def _invalid(message: str = "Invalid synthetic DICOM fixture") -> NoReturn:
    raise InvalidDicom(message) from None


def _tag(raw: bytes, start: int) -> int:
    if start + 4 > len(raw):
        _invalid()
    group, item = struct.unpack_from("<HH", raw, start)
    return group << 16 | item


def _read_elements(raw: bytes, start: int, end: int, allowed: dict[int, bytes]) -> dict[int, bytes]:
    values = {}
    prior = -1
    while start < end:
        if start + 8 > end:
            _invalid()
        tag = _tag(raw, start)
        vr = raw[start + 4 : start + 6]
        if tag <= prior or allowed.get(tag) != vr:
            _invalid("Unsupported or duplicated DICOM data element")
        prior = tag
        if vr == b"OB":
            if start + 12 > end or raw[start + 6 : start + 8] != b"\x00\x00":
                _invalid()
            length = struct.unpack_from("<I", raw, start + 8)[0]
            start += 12
        else:
            length = struct.unpack_from("<H", raw, start + 6)[0]
            start += 8
        if length % 2 or start + length > end or tag != PIXEL_DATA and length > 256:
            _invalid()
        values[tag] = raw[start : start + length]
        start += length
    return values


def _string(values: dict[int, bytes], tag: int, *, required: bool = False) -> str | None:
    raw = values.get(tag)
    if raw is None:
        if required:
            _invalid()
        return None
    try:
        value = raw.decode("ascii")
    except UnicodeError:
        _invalid()
    if not value.isprintable():
        _invalid()
    value = value.rstrip(" ")
    if not value:
        _invalid()
    return value


def _uid(values: dict[int, bytes], tag: int) -> str:
    raw = values.get(tag, b"")
    if not raw or len(raw) > 64:
        _invalid()
    try:
        value = raw.removesuffix(b"\x00").decode("ascii")
    except UnicodeError:
        _invalid()
    if not UID.fullmatch(value):
        _invalid()
    return value


def _u16(values: dict[int, bytes], tag: int) -> int:
    raw = values.get(tag, b"")
    if len(raw) != 2:
        _invalid()
    return struct.unpack("<H", raw)[0]


def _date(values: dict[int, bytes], tag: int) -> str | None:
    value = _string(values, tag)
    if value is None:
        return None
    try:
        if not re.fullmatch(r"[0-9]{8}", value):
            _invalid()
        return datetime.strptime(value, "%Y%m%d").date().isoformat()
    except ValueError:
        _invalid()


def _numbers(values: dict[int, bytes], tag: int, count: int) -> list[str] | None:
    value = _string(values, tag)
    if value is None:
        return None
    fields = [part.strip() for part in value.split("\\")]
    if len(fields) != count or any(len(part) > 16 or DS.fullmatch(part) is None for part in fields):
        _invalid()
    return fields


def _decode_dicom(raw: bytes) -> tuple[dict, bytes]:
    if not 144 <= len(raw) <= MAX_DICOM_BYTES or raw[:132] != bytes(128) + b"DICM":
        _invalid()
    if _tag(raw, 132) != 0x00020000 or raw[136:140] != b"UL\x04\x00":
        _invalid()
    meta_end = 144 + struct.unpack_from("<I", raw, 140)[0]
    if not 144 < meta_end < len(raw) or meta_end > 2192:
        _invalid()
    meta = _read_elements(raw, 132, meta_end, FILE_META)
    transfer_syntax = _uid(meta, 0x00020010)
    if transfer_syntax != EXPLICIT_VR_LITTLE_ENDIAN:
        _invalid("Only uncompressed Explicit VR Little Endian DICOM is supported")
    if meta.get(0x00020001) != b"\x00\x01":
        _invalid()
    _uid(meta, 0x00020012)
    if _string(meta, 0x00020013) not in {None, "SYNTHETIC_1"}:
        _invalid()
    values = _read_elements(raw, meta_end, len(raw), DATASET)
    if _string(values, 0x00110010) != PROFILE_CREATOR or _string(values, 0x00111001) != "SYNTHETIC":
        _invalid("A marked synthetic DICOM fixture is required")
    if (
        _string(values, 0x00080005) not in {None, "ISO_IR 6"}
        or _string(values, 0x00080008) not in {None, "DERIVED\\SECONDARY"}
        or _string(values, 0x00080064) not in {None, "SYN"}
    ):
        _invalid()
    instance = _uid(values, 0x00080018)
    sop_class = _uid(values, 0x00080016)
    if (
        sop_class not in {SECONDARY_CAPTURE, ULTRASOUND_IMAGE}
        or sop_class != _uid(meta, 0x00020002)
        or instance != _uid(meta, 0x00020003)
    ):
        _invalid("Unsupported DICOM SOP class or inconsistent instance metadata")
    modality = _string(values, 0x00080060, required=True)
    if modality not in MODALITIES or sop_class == ULTRASOUND_IMAGE and modality != "US":
        _invalid()
    rows = _u16(values, 0x00280010)
    columns = _u16(values, 0x00280011)
    interpretation = _string(values, 0x00280004, required=True)
    layout = tuple(
        _u16(values, tag) for tag in (0x00280002, 0x00280100, 0x00280101, 0x00280102, 0x00280103)
    )
    if (
        not 1 <= rows <= MAX_DIMENSION
        or not 1 <= columns <= MAX_DIMENSION
        or interpretation not in {"MONOCHROME1", "MONOCHROME2"}
        or layout != (1, 8, 8, 7, 0)
        or _string(values, 0x00280008) not in {None, "1"}
    ):
        _invalid("Only bounded single-frame unsigned 8-bit monochrome DICOM is supported")
    pixels = values.get(PIXEL_DATA, b"")
    pixel_count = rows * columns
    if len(pixels) != pixel_count + pixel_count % 2 or pixel_count % 2 and pixels[-1] != 0:
        _invalid("DICOM pixel data length does not match its geometry")
    pixels = pixels[:pixel_count]

    row_spacing = column_spacing = None
    spacing = _numbers(values, 0x00280030, 2)
    warnings = ["not_validated_for_clinical_use", "burned_in_content_requires_review"]
    calibration_status = "unavailable"
    if spacing is None:
        warnings.append("pixel_spacing_missing")
    else:
        row_spacing, column_spacing = spacing
        if any(not Decimal(0) < Decimal(field) <= Decimal(1000) for field in spacing):
            _invalid("Invalid DICOM Pixel Spacing")
        calibration_status = "reported_unverified"
    if modality == "US":
        calibration_status = "ultrasound_region_unavailable"
        warnings.append("ultrasound_region_calibration_unsupported")
    burned = _string(values, 0x00280301)
    if burned not in {None, "YES", "NO"}:
        _invalid()
    if burned is None:
        warnings.append("burned_in_annotation_missing")
    if burned == "YES":
        warnings.append("burned_in_annotation_present")
    calibration = {"status": calibration_status}
    if row_spacing is not None:
        calibration.update({"row_mm": row_spacing, "column_mm": column_spacing})
    calibration_type = _string(values, 0x00280A02)
    if calibration_type is not None:
        if calibration_type not in {"GEOMETRY", "FIDUCIAL"} or spacing is None:
            _invalid()
        calibration["reported_type"] = calibration_type

    metadata = {
        "schema_version": 1,
        "synthetic": True,
        "source": {
            "format": "dicom",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "profile": "synthetic-dicom-v1",
        },
        "study_instance_uid": _uid(values, 0x0020000D),
        "series_instance_uid": _uid(values, 0x0020000E),
        "sop_instance_uid": instance,
        "sop_class_uid": sop_class,
        "transfer_syntax_uid": transfer_syntax,
        "modality": modality,
        "rows": rows,
        "columns": columns,
        "photometric_interpretation": interpretation,
        "pixel_sha256": hashlib.sha256(pixels).hexdigest(),
        "burned_in_annotation": burned.lower() if burned is not None else "unknown",
        "calibration": calibration,
        "warnings": warnings,
        "measurement_allowed": False,
        "deidentified_export_allowed": False,
    }
    for key, tag in (
        ("study_date", 0x00080020),
        ("series_date", 0x00080021),
        ("acquisition_date", 0x00080022),
    ):
        if (value := _date(values, tag)) is not None:
            metadata[key] = value
    time = _string(values, 0x00080032)
    if time is not None:
        if not re.fullmatch(
            r"(?:[01][0-9]|2[0-3])(?:[0-5][0-9](?:[0-5][0-9](?:\.[0-9]{1,6})?)?)?", time
        ):
            _invalid()
        metadata["acquisition_time_original"] = time
    laterality = _string(values, 0x00200062) or _string(values, 0x00200060)
    if laterality is not None:
        if laterality not in {"R", "L", "U", "B"}:
            _invalid()
        metadata["laterality"] = laterality
    orientation = _numbers(values, 0x00200037, 6)
    if orientation is not None:
        if any(abs(Decimal(component)) > 1 for component in orientation):
            _invalid()
        metadata["image_orientation_patient"] = orientation
    return metadata, pixels


def import_dicom(raw: bytes) -> dict:
    """Return non-diagnostic metadata and provenance for a verified synthetic instance."""
    return _decode_dicom(raw)[0]


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def dicom_preview(raw: bytes) -> bytes:
    """Render pixels into a static preview for authenticated, local fixture review."""
    metadata, pixels = _decode_dicom(raw)
    columns, rows = metadata["columns"], metadata["rows"]
    if metadata["photometric_interpretation"] == "MONOCHROME1":
        pixels = bytes(255 - value for value in pixels)
    scanlines = b"".join(
        b"\x00" + pixels[offset : offset + columns] for offset in range(0, len(pixels), columns)
    )
    header = struct.pack(">IIBBBBB", columns, rows, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def review_dicom(imported: dict, review: dict) -> dict:
    """Record reviewer judgments against a server-produced import digest."""
    if not isinstance(review, dict) or set(review) != {
        "source_sha256",
        "burned_in_review",
        "calibration_review",
    }:
        _invalid("Invalid synthetic DICOM review")
    if (
        review["source_sha256"] != imported["source"]["sha256"]
        or review["burned_in_review"] not in ("present", "not_seen", "uncertain")
        or review["calibration_review"] not in ("accepted", "unavailable", "uncertain")
        or imported["burned_in_annotation"] == "yes"
        and review["burned_in_review"] == "not_seen"
        or imported["calibration"]["status"] != "reported_unverified"
        and review["calibration_review"] == "accepted"
    ):
        _invalid("Review does not match the synthetic DICOM instance or available evidence")
    review_id = hashlib.sha256(
        json.dumps(review, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "synthetic": True,
        "sop_instance_uid": imported["sop_instance_uid"],
        **review,
        "review_id": review_id,
        "measurement_allowed": False,
        "deidentified_export_allowed": False,
    }


def _encode_element(tag: int, vr: bytes, value: bytes | str | int) -> bytes:
    if isinstance(value, str):
        payload = value.encode("ascii")
    elif isinstance(value, int):
        payload = struct.pack("<I" if vr == b"UL" else "<H", value)
    else:
        payload = value
    if len(payload) % 2:
        payload += b"\x00" if vr in {b"UI", b"OB"} else b" "
    header = struct.pack("<HH", tag >> 16, tag & 0xFFFF) + vr
    length = (
        b"\x00\x00" + struct.pack("<I", len(payload))
        if vr == b"OB"
        else struct.pack("<H", len(payload))
    )
    return header + length + payload


def build_synthetic_dicom(
    *,
    rows: int = 2,
    columns: int = 2,
    pixels: bytes | None = None,
    pixel_spacing: tuple[str, str] | None = None,
    burned_in_annotation: str | None = None,
    modality: str = "OT",
    photometric_interpretation: str = "MONOCHROME2",
    instance_number: int = 1,
) -> bytes:
    """Build reproducible Part 10 bytes for generated fixtures, with explicit VR and no patient attributes."""
    if (
        type(rows) is not int
        or type(columns) is not int
        or not 1 <= rows <= MAX_DIMENSION
        or not 1 <= columns <= MAX_DIMENSION
        or type(instance_number) is not int
        or not 1 <= instance_number <= 1_000_000
    ):
        _invalid()
    sop_class = ULTRASOUND_IMAGE if modality == "US" else SECONDARY_CAPTURE
    instance = f"{PROFILE_UID}.3.{instance_number}"
    meta = {
        0x00020001: b"\x00\x01",
        0x00020002: sop_class,
        0x00020003: instance,
        0x00020010: EXPLICIT_VR_LITTLE_ENDIAN,
        0x00020012: PROFILE_UID,
        0x00020013: "SYNTHETIC_1",
    }
    meta_bytes = b"".join(
        _encode_element(tag, FILE_META[tag], value) for tag, value in sorted(meta.items())
    )
    header = bytes(128) + b"DICM" + _encode_element(0x00020000, b"UL", len(meta_bytes)) + meta_bytes
    elements = {
        0x00080008: "DERIVED\\SECONDARY",
        0x00080016: sop_class,
        0x00080018: instance,
        0x00080020: "20260104",
        0x00080022: "20260104",
        0x00080032: "093000",
        0x00080060: modality,
        0x00080064: "SYN",
        0x00110010: PROFILE_CREATOR,
        0x00111001: "SYNTHETIC",
        0x0020000D: f"{PROFILE_UID}.1",
        0x0020000E: f"{PROFILE_UID}.2",
        0x00200037: "1\\0\\0\\0\\1\\0",
        0x00200062: "L",
        0x00280002: 1,
        0x00280004: photometric_interpretation,
        0x00280010: rows,
        0x00280011: columns,
        0x00280100: 8,
        0x00280101: 8,
        0x00280102: 7,
        0x00280103: 0,
        PIXEL_DATA: pixels
        if pixels is not None
        else bytes(index % 256 for index in range(rows * columns)),
    }
    if pixel_spacing is not None:
        elements[0x00280030] = "\\".join(pixel_spacing)
    if burned_in_annotation is not None:
        elements[0x00280301] = burned_in_annotation
    encoded = header + b"".join(
        _encode_element(tag, DATASET[tag], value) for tag, value in sorted(elements.items())
    )
    _decode_dicom(encoded)
    return encoded
