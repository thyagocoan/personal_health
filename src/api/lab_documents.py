"""Deterministic source-linked import for strictly synthetic laboratory reports."""

import hashlib
import json
import re
import textwrap
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, NoReturn

from .labs import IDENTIFIER, MAX_OBSERVATIONS, MAX_REPORTS, NUMBER, TIMESTAMP, UNITS

MAX_DOCUMENT_BYTES = 128 * 1024
PDF_PROFILE = b"%PDF-1.4\n%Synthetic-Lab-Report-v1\n"
PDF_TEXT = re.compile(r"^\(([^\r\n]*)\) Tj$", re.MULTILINE)
COMPARATORS = {"<", "<=", ">", ">="}
COMPARED_NUMBER = re.compile(r"(?P<operator><=|>=|<|>)\s*(?P<amount>" + NUMBER.pattern + ")")
REPORT_TEXT = {"issuer", "specimen", "method", "fasting"}
REPORT_FIELDS = {
    "synthetic",
    "schema_version",
    "report_id",
    "amends",
    "collected_at",
    "reported_at",
    "observations",
    *REPORT_TEXT,
}
ROW_FIELDS = {
    "code",
    "name",
    "value",
    "kind",
    "unit",
    "flag",
    "comparator",
    "specimen",
    "method",
    "reference_range",
    "comment",
    "code_system",
}
REFERENCE_FIELDS = {"low", "high", "unit", "text"}


class InvalidLabDocument(ValueError):
    """The document falls outside the validated synthetic profile."""


def _invalid(message: str = "Invalid synthetic laboratory document") -> NoReturn:
    raise InvalidLabDocument(message) from None


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _json_load(value: str) -> Any:
    try:
        return json.loads(value, object_pairs_hook=_json_object)
    except (ValueError, RecursionError):
        _invalid()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _shape(value: Any, allowed: set[str]) -> dict:
    if not isinstance(value, dict) or not value.keys() <= allowed:
        _invalid()
    return value


def _text(value: Any, limit: int = 120) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or value.strip() != value
        or not value.isprintable()
    ):
        _invalid()
    return value


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        _invalid()
    return value


def _timestamp(value: Any) -> str:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        _invalid()
    try:
        return datetime.fromisoformat(value).astimezone(UTC).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        _invalid()


def _reference(value: Any) -> dict | None:
    if value is None:
        return None
    reference = _shape(value, REFERENCE_FIELDS)
    if not reference:
        _invalid()
    for key, item in reference.items():
        if _text(item, 120 if key == "text" else 32) is None:
            _invalid()
        if key in {"low", "high"} and not NUMBER.fullmatch(item):
            _invalid()
    if {"low", "high"} <= reference.keys() and Decimal(reference["low"]) > Decimal(
        reference["high"]
    ):
        _invalid()
    return reference


def _read_value(entry: dict, unit: str | None) -> tuple[str, str | None, str | None, str | None]:
    raw = _text(entry.get("value"), 80)
    kind = entry.get("kind")
    if kind is not None and kind not in ("numeric", "qualitative", "missing"):
        _invalid()
    operator = _text(entry.get("comparator"), 2)
    if operator is not None and operator not in COMPARATORS:
        _invalid()
    if raw is None:
        if kind not in (None, "missing") or operator is not None:
            _invalid()
        return "missing", None, None, unit
    if kind == "qualitative":
        if operator is not None:
            _invalid()
        return kind, None, None, unit
    if kind == "missing":
        _invalid()

    comparison = COMPARED_NUMBER.fullmatch(raw)
    if comparison:
        if operator is not None and operator != comparison["operator"]:
            _invalid()
        operator = comparison["operator"]
        amount = comparison["amount"]
    else:
        amount = raw
    if not NUMBER.fullmatch(amount):
        _invalid("Non-numeric observations require an explicit qualitative classification")
    canonical_unit, factor = UNITS.get(unit, (unit, Decimal(1)))
    normalized = format(Decimal(amount) * factor, "f") if unit is not None else None
    return "comparator" if operator else "numeric", operator, normalized, canonical_unit


def _report_rows(raw: Any) -> tuple[dict, list[dict]]:
    report = _shape(raw, REPORT_FIELDS)
    if report.get("synthetic") is not True:
        _invalid("A marked synthetic laboratory report is required")
    version = report.get("schema_version", 1)
    if type(version) is not int or version != 1:
        _invalid()
    report_id = _identifier(report.get("report_id"))
    amends = report.get("amends")
    if amends is not None and _identifier(amends) == report_id:
        _invalid()
    collected = _timestamp(report.get("collected_at"))
    metadata = {
        "schema_version": 1,
        "synthetic": True,
        "report_id": report_id,
        "amends": amends,
        "collected_at": collected,
        "reported_timestamp": report["collected_at"],
    }
    if report.get("reported_at") is not None:
        metadata["reported_at"] = _timestamp(report["reported_at"])
        metadata["original_reported_at"] = report["reported_at"]
    for key in sorted(REPORT_TEXT):
        if (value := _text(report.get(key))) is not None:
            metadata[key] = value

    entries = report.get("observations")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_OBSERVATIONS:
        _invalid()
    rows = []
    codes = set()
    for item in entries:
        row = _shape(item, ROW_FIELDS)
        code = _identifier(row.get("code"))
        if code in codes:
            _invalid()
        codes.add(code)
        unit = _text(row.get("unit"), 24)
        kind, comparator, value, canonical_unit = _read_value(row, unit)
        observation = {
            "code": code,
            "report_id": report_id,
            "amends": amends,
            "collected_at": collected,
            "reported_timestamp": metadata["reported_timestamp"],
            "value_kind": kind,
            "original_value": row.get("value"),
            "original_unit": unit,
            "comparator": comparator,
            "value": value,
            "unit": canonical_unit,
            "flag": _text(row.get("flag"), 20),
            "reference_range": _reference(row.get("reference_range")),
        }
        for key in ("name", "comment", "specimen", "method", "code_system"):
            supplied = _text(row.get(key))
            if supplied is not None:
                observation[key] = supplied
            elif key in {"specimen", "method"} and key in metadata:
                observation[key] = metadata[key]
        rows.append(observation)
    return metadata, rows


def _pdf_groups(report: dict) -> list[tuple[str, list[str]]]:
    groups = [("SYNTHETIC LAB REPORT V1", ["SYNTHETIC LAB REPORT V1"])]
    metadata = {key: value for key, value in report.items() if key != "observations"}
    for caption, item in [
        ("Report", metadata),
        *(("Observation", row) for row in report["observations"]),
    ]:
        wrapped = textwrap.wrap(
            f"{caption}: {_canonical(item)}",
            width=96,
            subsequent_indent="  ",
            drop_whitespace=False,
            replace_whitespace=False,
            break_on_hyphens=False,
        )
        groups.append((caption, wrapped))
    if sum(len(lines) for _, lines in groups) > 57:
        _invalid("The synthetic PDF profile supports one bounded page")
    return groups


def _pdf_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_synthetic_lab_pdf(report: dict) -> bytes:
    """Build a genuine, inert one-page PDF in the accepted reproducible fixture profile."""
    _report_rows(report)
    lines = [line for _, group in _pdf_groups(report) for line in group]
    commands = ["BT", "/F1 8 Tf", "48 750 Td", "12 TL"]
    for index, line in enumerate(lines):
        if index:
            commands.append("T*")
        commands.append(f"({_pdf_literal(line)}) Tj")
    stream = "\n".join([*commands, "ET", ""]).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream",
    ]
    result = bytearray(PDF_PROFILE)
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(result)
    result.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(result)


def _extract_pdf(raw: bytes) -> tuple[dict, list[dict]]:
    if not raw.startswith(PDF_PROFILE):
        _invalid("The PDF does not use the marked synthetic laboratory profile")
    try:
        decoded = raw.decode("ascii")
    except UnicodeError:
        _invalid()
    lines = [re.sub(r"\\([\\()])", r"\1", item) for item in PDF_TEXT.findall(decoded)]
    if not 3 <= len(lines) <= 57 or lines[0] != "SYNTHETIC LAB REPORT V1":
        _invalid()
    groups: list[list[str]] = []
    for line in lines[1:]:
        if line.startswith("  ") and groups:
            groups[-1].append(line[2:])
        elif (
            line.startswith("Report: ")
            and not groups
            or line.startswith("Observation: ")
            and groups
        ):
            groups.append([line])
        else:
            _invalid()
    if len(groups) < 2 or not groups[0][0].startswith("Report: "):
        _invalid()
    report = _shape(_json_load("".join(groups[0]).removeprefix("Report: ")), REPORT_FIELDS)
    if "observations" in report:
        _invalid()
    report["observations"] = [
        _json_load("".join(observation).removeprefix("Observation: ")) for observation in groups[1:]
    ]
    if build_synthetic_lab_pdf(report) != raw:
        _invalid("The PDF contains content outside the static synthetic fixture profile")

    anchors = []
    y = 750 - 12 * (1 + len(groups[0]))
    for _, printed in _pdf_groups(report)[2:]:
        bottom = y - 12 * (len(printed) - 1)
        anchors.append(
            {
                "kind": "pdf",
                "page": 1,
                "region": [48, bottom - 3, round(48 + 4.8 * max(map(len, printed)), 1), y + 8],
                "coordinate_system": "pdf_points_bottom_left",
            }
        )
        y = bottom - 12
    return report, anchors


def import_lab_document(raw: bytes, source_format: str) -> dict:
    """Extract source-linked synthetic observations ready for individual review."""
    if not raw or len(raw) > MAX_DOCUMENT_BYTES:
        _invalid()
    if source_format == "pdf":
        report, anchors = _extract_pdf(raw)
    elif source_format == "json":
        try:
            report = _json_load(raw.decode("utf-8"))
        except UnicodeError:
            _invalid()
        anchors = None
    else:
        _invalid("Unsupported synthetic laboratory format")
    metadata, rows = _report_rows(report)
    source = {"format": source_format, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    for index, row in enumerate(rows):
        row["source_anchor"] = (
            anchors[index]
            if anchors is not None
            else {
                "kind": "json",
                "json_pointer": f"/observations/{index}",
            }
        )
        row["source_sha256"] = source["sha256"]
        row["review_id"] = hashlib.sha256(_canonical(row).encode()).hexdigest()
    return {**metadata, "source": source, "observations": rows}


def reviewed_lab_document_trends(documents: list[dict], confirmed: list[str]) -> dict:
    """Use server-produced imports to select reviewed, current numeric observations."""
    if not isinstance(documents, list) or not 1 <= len(documents) <= MAX_REPORTS:
        _invalid("Select a bounded laboratory document list")
    if (
        not isinstance(confirmed, list)
        or len(confirmed) > MAX_REPORTS * MAX_OBSERVATIONS
        or any(
            not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None
            for key in confirmed
        )
    ):
        _invalid("Invalid verification selections")
    by_id = {document["report_id"]: document for document in documents}
    if len(by_id) != len(documents):
        _invalid("Duplicate report ID")
    deleted = {}
    for report in documents:
        parent = report["amends"]
        if parent is not None:
            if parent not in by_id or parent in deleted:
                _invalid("Missing or competing amended report")
            deleted[parent] = report["report_id"]
    for start in deleted:
        seen = set()
        current = start
        while current in deleted:
            if current in seen:
                _invalid("Cyclic report amendments")
            seen.add(current)
            current = deleted[current]
    known = {row["review_id"] for report in documents for row in report["observations"]}
    verified = set(confirmed)
    if not verified <= known:
        _invalid("Some verifications do not match the source documents")

    by_series = {}
    unverified = 0
    for document in documents:
        if document["report_id"] in deleted:
            continue
        for row in document["observations"]:
            if row["review_id"] not in verified:
                unverified += 1
            elif row["value_kind"] == "numeric" and row["unit"] is not None:
                key = (
                    row["code"],
                    row["unit"],
                    row.get("code_system", ""),
                    row.get("method", ""),
                    row.get("specimen", ""),
                )
                by_series.setdefault(key, []).append(row)
    return {
        "synthetic": True,
        "series": [
            {
                "code": code,
                "unit": unit,
                "code_system": code_system or None,
                "method": method or None,
                "specimen": specimen or None,
                "observations": sorted(
                    observations,
                    key=lambda row: (datetime.fromisoformat(row["collected_at"]), row["report_id"]),
                ),
            }
            for (code, unit, code_system, method, specimen), observations in sorted(
                by_series.items()
            )
        ],
        "unverified": unverified,
        "superseded_report_ids": sorted(deleted),
    }
