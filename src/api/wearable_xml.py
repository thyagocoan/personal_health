"""Shared bounds and scalar decoding for synthetic wearable parser profiles."""

import math
import re
from datetime import UTC, datetime
from typing import Any, NoReturn
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 10_000
MAX_ELEMENTS = 100_000
MAX_TEXT = 512
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
ISO_AWARE = re.compile(
    r"(?P<clock>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?)"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])"
)


def invalid() -> NoReturn:
    from .wearables import InvalidWearable

    raise InvalidWearable("invalid wearable fixture") from None


def unmarked() -> NoReturn:
    from .wearables import NonSyntheticWearable

    raise NonSyntheticWearable("synthetic wearable fixture required")


def _reject_xml_feature(*_: object) -> NoReturn:
    invalid()


def _qualified(expat_name: str) -> str:
    return f"{{{expat_name}" if "}" in expat_name else expat_name


def parse_xml(raw: bytes, roots: set[str]) -> Element:
    """Validate structure and marking while Expat reads a bounded UTF-8 document."""
    if not raw or len(raw) > MAX_INPUT_BYTES:
        invalid()
    builder = TreeBuilder()
    parser = expat.ParserCreate("UTF-8", "}")
    parser.StartDoctypeDeclHandler = _reject_xml_feature
    parser.EntityDeclHandler = _reject_xml_feature
    parser.ExternalEntityRefHandler = _reject_xml_feature
    parser.SkippedEntityHandler = _reject_xml_feature
    depth = 0
    elements = 0

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, elements
        depth += 1
        elements += 1
        if (
            depth > 32
            or elements > MAX_ELEMENTS
            or len(name) > MAX_TEXT
            or len(attrs) > 64
            or any(len(key) > MAX_TEXT or len(value) > MAX_TEXT for key, value in attrs.items())
        ):
            invalid()
        tag = _qualified(name)
        if depth == 1:
            if tag not in roots:
                invalid()
            if attrs.get("synthetic") != "true":
                unmarked()
        builder.start(tag, {_qualified(key): value for key, value in attrs.items()})

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(_qualified(name))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    try:
        parser.Parse(raw, True)
        return builder.close()
    except (expat.ExpatError, LookupError):
        invalid()


def namespace(root: Element) -> str:
    return root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""


def child(element: Element, path: str) -> Element | None:
    matches = element.findall(path)
    if len(matches) > 1:
        invalid()
    return matches[0] if matches else None


def child_text(element: Element, path: str) -> str | None:
    match = child(element, path)
    if match is None:
        return None
    value = (match.text or "").strip()
    if len(match) or not value or len(value) > MAX_TEXT:
        invalid()
    return value


def numeric(value: str, minimum: float | None = None, maximum: float | None = None) -> float:
    if len(value) > 80 or NUMBER.fullmatch(value) is None:
        invalid()
    result = float(value)
    if not math.isfinite(result):
        invalid()
    if minimum is not None and result < minimum or maximum is not None and result > maximum:
        invalid()
    return result


def times(start: str | None, end: str | None = None) -> dict[str, str]:
    result = {}
    for label, value in (("start", start), ("end", end)):
        if value is None:
            continue
        parsed = ISO_AWARE.fullmatch(value)
        if parsed is None:
            invalid()
        offset = parsed["offset"]
        if offset == "Z":
            offset = "+00:00"
        elif len(offset) == 5:
            offset = offset[:3] + ":" + offset[3:]
        try:
            utc = datetime.fromisoformat(parsed["clock"] + offset).astimezone(UTC)
        except (ValueError, OverflowError):
            invalid()
        result[f"{label}_at"] = utc.isoformat(timespec="microseconds").replace("+00:00", "Z")
        result[f"original_{label}_offset"] = offset
    if end is not None and ("start_at" not in result or result["end_at"] < result["start_at"]):
        invalid()
    return {
        key: value.replace(".000000Z", "Z") if key in {"start_at", "end_at"} else value
        for key, value in result.items()
    }


def append_record(records: list[dict[str, Any]], record: dict[str, Any]) -> None:
    if len(records) >= MAX_RECORDS:
        invalid()
    records.append(record)


def measurement(
    metric: str,
    unit: str,
    raw: str,
    value: float,
    observed_at: dict[str, str],
    source: dict[str, Any],
) -> dict[str, Any]:
    return {
        "metric": metric,
        "value": value,
        "unit": unit,
        "original_value": raw,
        "original_unit": unit,
        **observed_at,
        "source": source,
    }
