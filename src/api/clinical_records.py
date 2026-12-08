"""Validate synthetic lab document snapshots and original bytes."""

import base64
import binascii
import json

from .imaging import import_dicom, review_dicom
from .lab_documents import build_synthetic_lab_pdf, import_lab_document

MAX_CLINICAL_BYTES = 80 * 1024


def decode_clinical_source(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > 4 * ((MAX_CLINICAL_BYTES + 2) // 3):
        raise ValueError("Synthetic source exceeds its limit")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid synthetic source encoding") from None
    if not 0 < len(raw) <= MAX_CLINICAL_BYTES or base64.b64encode(raw).decode() != value:
        raise ValueError("Invalid synthetic source encoding")
    return raw


def lab_example(source_format: str) -> bytes:
    report = {
        "synthetic": True,
        "report_id": "synthetic-lab-example",
        "collected_at": "2026-12-08T08:30:00+11:00",
        "issuer": "Synthetic lab",
        "observations": [
            {
                "code": "fixture-marker",
                "value": "1500",
                "unit": "mg/L",
                "flag": "H",
                "reference_range": {"low": "800", "high": "1200", "unit": "mg/L"},
            }
        ],
    }
    if source_format == "pdf":
        return build_synthetic_lab_pdf(report)
    if source_format == "json":
        return json.dumps(report, indent=2).encode()
    raise ValueError("Unknown synthetic report format")


def lab_snapshot(payload: dict) -> dict:
    if set(payload) != {"synthetic", "revision", "format", "data_base64", "confirmed"}:
        raise ValueError("Invalid synthetic lab record fields")
    document = import_lab_document(
        decode_clinical_source(payload["data_base64"]), payload["format"]
    )
    confirmed = payload["confirmed"]
    known = {observation["review_id"] for observation in document["observations"]}
    if (
        not isinstance(confirmed, list)
        or len(confirmed) > len(known)
        or any(not isinstance(review, str) or review not in known for review in confirmed)
        or len(set(confirmed)) != len(confirmed)
    ):
        raise ValueError("Review selections must match the source")
    return {
        "synthetic": True,
        "format": payload["format"],
        "data_base64": payload["data_base64"],
        "document": document,
        "confirmed": sorted(confirmed),
    }


def imaging_snapshot(payload: dict) -> dict:
    if set(payload) - {"synthetic", "revision", "data_base64", "review", "report"}:
        raise ValueError("Invalid synthetic imaging record fields")
    source = payload.get("data_base64")
    imported = import_dicom(decode_clinical_source(source))
    review = review_dicom(imported, payload["review"]) if payload.get("review") else None
    report = payload.get("report")
    if report is not None and (
        not isinstance(report, dict)
        or set(report) != {"synthetic", "title", "status"}
        or report["synthetic"] is not True
        or not isinstance(report["title"], str)
        or not 1 <= len(report["title"]) <= 100
        or report["status"] != "fixture"
    ):
        raise ValueError("Invalid associated synthetic report")
    return {
        "synthetic": True,
        "data_base64": source,
        "imported": imported,
        "review": review,
        "report": report,
    }
