"""Clinical records over PostgreSQL (ADR-015, LOCAL_STORAGE.md 2.3, 2.4, 4.2, 9.1, STORAGE-07).

:class:`ClinicalStore` has the public methods of :class:`api.personal_clinical.ClinicalStore`,
the SQLite store, and returns the same payloads for the same input. The checklist, the review
candidates, the document summary, the cross-check bookkeeping and the calendar text are built by
the SQLite module's own helpers, so both stores share one implementation of those rules; this
module only maps the JSON shapes onto the typed tables of ``0003`` and ``0004`` (with the
``printed_flag`` columns of ``0010`` and the OCR agreement columns of ``0014``) and back.

OCR agreement (``0014``, OCR_AGREEMENT.md 5.1, ADR-024): a cross-check record may name its
``agreement_rule`` (``value-unit`` or ``scan-strict``) and carry the ``range_mismatch`` and
``flag_mismatch`` counts; its readings may carry the printed ``reference`` and ``flag``; a result
saved from a ``scan-strict`` record is marked ``agreement: "scan-strict"``; a send may list the
SHA-256 of each page image (``page_sha256``, security C5). Each of these keys is optional, and a
record, reading, result or send without it reads back without it, exactly as the SQLite store
keeps it (a record saved before 0014 has no rule and was judged under the ADR-014 rule). A
key given as None is stored as absent. A ``scan-strict`` record's readings always read back with
both ``reference`` and ``flag`` (None when not printed).

Reading back:

* Everything read from the database is passed through the SQLite store's canonical JSON encoding,
  so dictionaries come back with their keys sorted at every level, exactly as the SQLite store's
  encrypted JSON does. Values a method builds in memory (a new document's summary, a saved
  result, the stored cross-check record) keep the caller's order, as with SQLite.
* A key the SQLite store would not have written is left out: an optional column that is NULL is
  an absent key. Rules that cannot be told from the columns alone: ``date_source`` is written to
  the raw entry unless it is ``owner`` with a date (the SQLite store has no key there until the
  owner changes the date); ``report_markers`` is shown for an extracted review or when true (a
  manual review has none); ``_model_drafts`` is present once the document has a cross-check.
* Identifiers are the API's 32 hexadecimal characters, stored as ``uuid``. Derived identifiers
  (checklist items from a request, calendar entries) are the keyed digest of the same reference
  the SQLite store uses, with the ``pg clinical identity v1`` key.
* Insertion order, which the SQLite store gets from ``rowid``, is ``created_at``: each write
  stamps its rows after the newest existing one, a microsecond apart, under the clinical lock.

Writing:

* Every database CHECK is mirrored here and answered with :class:`ClinicalRecordRejected`, an
  ``HTTPException`` 422 that is also a ``ValueError`` (the folder import catches that), before
  anything is written (9.1 M2). NUL characters are removed from every string first. A shape the
  tables cannot hold without loss (an unknown key on a candidate, a request exam, a cross-check
  row or an AI draft) is refused the same way rather than silently dropped.
* The send log is insert-only (9.1 L1): :meth:`ClinicalStore.finish_egress` inserts the one
  ``egress_completion`` row of a send and never changes it. Its status is a short reason code;
  anything else is recorded as ``failed`` so a send is always closed (M2).
* The document file is sealed with AES-256-GCM under the ``pg clinical content v1`` key and the
  associated data ``content:<id>``; its keyed digest under ``pg clinical identity v1`` finds a
  repeated upload.

Every public method is one transaction: reads use one ``REPEATABLE READ`` snapshot, writes take
the ``clinical`` advisory lock first. Extraction runs outside any transaction, as with SQLite.
``psycopg`` errors leave through the pool as storage errors carrying the SQLSTATE and constraint
name only (M1); no exception text here includes a value.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from .. import clinical_exams, ocr_agreement, panel_crosscheck
from ..personal_clinical import (
    _EXAM_KEY,
    _KEEP,
    BY_HAND_KEY_TAKEN,
    DATE_CROSSCHECK,
    DATE_EXTRACTED,
    DATE_OWNER,
    DOCUMENT_CATEGORIES,
    FOLLOWUP_STATUSES,
    ClinicalRecordRejected,
    _agreed_document_date,
    _alarm,
    _derived_item,
    _document_keys,
    _document_summary,
    _DocumentKeys,
    _encoded,
    _entered_ids,
    _exam_plan_fields,
    _exam_plan_payload,
    _item_event,
    _item_key,
    _keeps_typed_review,
    _last_result,
    _latest_results,
    _merge_model_drafts,
    _pending_count,
    _planned_events,
    _replaces,
    _require_by_hand_link,
    _result_key,
    _review_candidates,
    _review_is_stale,
    _saved_keys,
    _style_neutral,
    _typed_place,
    _with_entered,
    _with_printed_flags,
    calendar_data,
    fold_line,
)
from .config import derive_key
from .import_refusals import Refused, dropped_key, refuse, step
from .pool import LocalPool

CONTENT_PURPOSE = "pg clinical content v1"
IDENTITY_PURPOSE = "pg clinical identity v1"
#: clinical_document_byte_size_check
MAX_CONTENT_BYTES = 10_485_760
MEDIA_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png"})
EXTRACTIONS = frozenset({"review", "manual"})
DATE_STATUSES = frozenset({"missing", "local_only", "agreed", "mismatch"})
#: The ADR-014 outcomes, in the column order of 0004's counts.
_BASE_OUTCOMES = ("agree", "value_mismatch", "unit_mismatch", "local_only", "model_only")
#: range_mismatch and flag_mismatch (0014): only a ``scan-strict`` record has them.
STRICT_ONLY_OUTCOMES = ocr_agreement.NEW_OUTCOMES
ITEM_OUTCOMES = frozenset((*_BASE_OUTCOMES, *STRICT_ONLY_OUTCOMES))
#: Outcomes whose item holds both readings (crosscheck_item_outcome_shape_check).
_BOTH_READINGS = frozenset({"agree", "value_mismatch", "unit_mismatch", *STRICT_ONLY_OUTCOMES})
#: document_crosscheck.agreement_rule and lab_result.agreement (0014).
SCAN_STRICT = ocr_agreement.RULE
AGREEMENT_RULES = frozenset({"value-unit", SCAN_STRICT})
#: crosscheck_item_{local,model}_reference_check and _flag_check (0014).
MAX_READING_REFERENCE = 240
MAX_READING_FLAG = 8
_SHA256 = re.compile(r"[0-9a-f]{64}")
DRAFT_OUTCOMES = frozenset({"model_only", "unrecognised"})
INTERVAL_SCOPES = frozenset({"exam", "request"})
MAX_PRINTED_DATES = 400
#: The flag printed after a result's range, kept verbatim (HEALTH-03C, migration 0010).
MAX_PRINTED_FLAG = clinical_exams.MAX_PRINTED_FLAG
#: The cross-check's and the send log's "at": seconds, UTC, as panel_crosscheck.run writes it.
AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
#: iCalendar DTSTAMP, as personal_clinical writes it.
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
FAILED = "failed"
_MACHINE_DATES = frozenset({DATE_CROSSCHECK, DATE_EXTRACTED})
_NONCE_BYTES = 12
_ID = re.compile(r"[a-f0-9]{32}")
_KIND = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_STATUS_CODE = re.compile(r"[a-z][a-z-]{0,39}")
_REJECTED = "Invalid clinical record fields"
_TOO_LONG = "A selected result is longer than a saved result can hold"


_DOCUMENT_FIELDS = frozenset(
    {"category", "title", "date", "filename", "media_type", "note", "date_source", "_review"}
)
_REVIEW_HEADER = (
    "kind",
    "extraction",
    "version",
    "method",
    "reason",
    "report_markers",
    "report_date",
)
_REVIEW_ROWS = ("candidates", "request_exams")
_CANDIDATE_FIELDS = frozenset(
    {
        "exam_key",
        "name",
        "value",
        "unit",
        "reference_range",
        "source_page",
        "date",
        "printed_flag",
    }
)
_REQUEST_EXAM_FIELDS = frozenset({"key", "name", "source_page", "interval"})
_INTERVAL_FIELDS = frozenset({"every", "unit", "source_text", "source_page", "scope"})
_RECORD_FIELDS = frozenset(
    {
        "at",
        "model",
        "model_requested",
        "provider",
        "pages_sent",
        "pages_total",
        "items",
        "unrecognised",
        "date",
        "imported",
        "pending",
        "model_pending",
        "counts",
    }
)
_ITEM_FIELDS = frozenset(
    {
        "exam_key",
        "name",
        "page",
        "outcome",
        "local",
        "model",
        "duplicate",
        "date_mismatch",
        "saved",
        "printed_name",
        "printed_section",
    }
)
_UNRECOGNISED_FIELDS = frozenset(
    {"page", "name", "value", "unit", "printed_name", "printed_section"}
)
_READING_FIELDS = frozenset({"value", "unit"})
#: Optional on a reading (0014): the printed range and flag as that reading gave them.
_READING_EXTRA = frozenset({"reference", "flag"})
_DATE_FIELDS = frozenset({"status", "local", "model", "used"})
#: The 0004 count columns, in their order; the two 0014 counts follow when the record has them.
_COUNT_FIELDS = (*_BASE_OUTCOMES, "unrecognised", "not_covered")
_STRICT_COUNT_FIELDS = STRICT_ONLY_OUTCOMES
_DRAFT_FIELDS = frozenset(
    {
        "exam_key",
        "name",
        "printed_name",
        "printed_section",
        "value",
        "unit",
        "reference_range",
        "source_page",
        "source",
        "outcome",
        "printed_flag",
        panel_crosscheck.NAME_MAPPING,
    }
)
_RESULT_FIELDS = frozenset(
    {
        "date",
        "document_id",
        "exam_key",
        "name",
        "value",
        "unit",
        "reference_range",
        "source_page",
        "printed_name",
        "printed_section",
        "printed_flag",
        "verification",
        "agreement",
        panel_crosscheck.NAME_MAPPING,
    }
)
_MANUAL_RESULT_FIELDS = frozenset({"date", "name", "value", "unit", "reference_range"})
# A result typed from "Enter by hand" also names its by-hand row (OCR-AGREE-12 D1).
_BY_HAND_LINK_FIELDS = frozenset({"document_id", "source_page", "exam_key"})
_FOLLOWUP_FIELDS = frozenset({"label", "note", "status"})
_REMINDER_FIELDS = frozenset({"next_date", "interval_days"})
_EGRESS_FIELDS = frozenset(
    {
        "document_id",
        "title",
        "at",
        "model",
        "pages",
        "page_count",
        "provider",
        "status",
        "requests",
        "page_sha256",
    }
)

_STAMP_QUERIES = {
    "clinical_document": "SELECT greatest(clock_timestamp(), max(created_at) + "
    "interval '1 microsecond') FROM health.clinical_document",
    "lab_result": "SELECT greatest(clock_timestamp(), max(created_at) + "
    "interval '1 microsecond') FROM health.lab_result",
    "followup_item": "SELECT greatest(clock_timestamp(), max(created_at) + "
    "interval '1 microsecond') FROM health.followup_item",
}


# ClinicalRecordRejected, a 422 that is also a ValueError, lives in personal_clinical since
# EXAMS-05, so both stores refuse an exam plan with the same class; it is imported above and
# keeps its name here.


#: What a CONT-13b import counts as a refused row (never a crash).
_IMPORT_REFUSALS = (ClinicalRecordRejected, ValueError, TypeError, KeyError, AttributeError)


def _require(condition: object, detail: str = _REJECTED) -> None:
    if not condition:
        raise ClinicalRecordRejected(detail)


# --------------------------------------------------------------------------- values


def _without_nul(value):
    """The value with NUL removed from every string, keys included (PostgreSQL holds none)."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_without_nul(key): _without_nul(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_without_nul(item) for item in value]
    return value


def _stored(value):
    """The value as the SQLite store reads it back: canonical JSON, keys sorted at every level."""
    return json.loads(_encoded(value))


def _json(value) -> Jsonb:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ClinicalRecordRejected() from None
    return Jsonb(value)


def _key_text(key: tuple) -> str:
    try:
        return json.dumps(list(key), ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raise ClinicalRecordRejected() from None


def _match_key(row: dict) -> str:
    """``_result_key`` as text: the content key shared by candidates, drafts, items and results."""
    return _key_text(_result_key(row))


def _text(value: object, maximum: int | None = None, *, optional: bool = False) -> str | None:
    """A non-empty string of at most ``maximum`` characters (``char_length``), or None."""
    if value is None:
        _require(optional)
        return None
    _require(isinstance(value, str) and len(value) >= 1)
    _require(maximum is None or len(value) <= maximum)
    return value


def _string(value: object) -> str:
    """Any string, the empty one included."""
    _require(isinstance(value, str))
    return value


def _whole(value: object, minimum: int = 0, *, optional: bool = False) -> int | None:
    if value is None:
        _require(optional)
        return None
    _require(type(value) is int and value >= minimum)
    return value


def _flag(value: object) -> bool:
    _require(type(value) is bool)
    return value


def _day(value: object, *, optional: bool = True) -> date | None:
    """An ISO calendar date from 1900 that reads back as the same text."""
    if value is None:
        _require(optional)
        return None
    _require(isinstance(value, str))
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ClinicalRecordRejected() from None
    _require(parsed.isoformat() == value and parsed >= clinical_exams.EARLIEST_DATE)
    return parsed


def _instant(value: object) -> datetime:
    """``YYYY-MM-DDTHH:MM:SSZ``, the only form that reads back as the same text."""
    _require(isinstance(value, str))
    try:
        parsed = datetime.strptime(value, AT_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        raise ClinicalRecordRejected() from None
    _require(parsed.strftime(AT_FORMAT) == value)
    return parsed


def _known(row: object, allowed: frozenset) -> dict:
    _require(isinstance(row, dict) and all(isinstance(key, str) for key in row))
    _require(row.keys() <= allowed)
    return row


def _interval_row(value: object) -> tuple:
    """The five interval columns of a request exam: all set or all NULL."""
    if value is None:
        return (None,) * 5
    interval = _known(value, _INTERVAL_FIELDS)
    _require(interval.keys() == _INTERVAL_FIELDS)
    _require(clinical_exams.valid_interval(interval["every"], interval["unit"]))
    _require(interval["scope"] in INTERVAL_SCOPES)
    return (
        interval["every"],
        interval["unit"],
        interval["scope"],
        _text(interval["source_text"]),
        _whole(interval["source_page"], 1),
    )


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _derived_numbers(value: str, unit: str, reference: str | None, style: str | None) -> tuple:
    """``value_num``, ``reference_low`` and ``reference_high``, from the printed text."""
    bounds = panel_crosscheck.parse_reference(reference, unit, style)
    low = _optional_float(bounds["low"]) if bounds else None
    high = _optional_float(bounds["high"]) if bounds else None
    if low is not None and high is not None and low > high:
        low = high = None
    return _optional_float(panel_crosscheck.numeric_value(value, style)), low, high


def _uuid(identifier: object) -> UUID | None:
    if not isinstance(identifier, str) or _ID.fullmatch(identifier) is None:
        return None
    return UUID(hex=identifier)


def _iso(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime(STAMP_FORMAT)


def _date_source_column(entry: dict) -> str | None:
    """``clinical_document.date_source`` for an entry, within ``date_source_pair_check``."""
    source = entry.get("date_source")
    if entry.get("date"):
        return source if source in _MACHINE_DATES else DATE_OWNER
    return DATE_OWNER if source == DATE_OWNER else None


# --------------------------------------------------------------------------- shapes


def _review_rows(review: object) -> tuple[tuple, dict, list[tuple], list[tuple]]:
    """Validate an extractor review and split it into its header, detail and rows."""
    _require(isinstance(review, dict) and all(isinstance(key, str) for key in review))
    review = _without_nul(review)
    kind = review.get("kind")
    _require(isinstance(kind, str) and _KIND.fullmatch(kind))
    _require(review.get("extraction") in EXTRACTIONS)
    version = _whole(review.get("version"))
    report_markers = review.get("report_markers", False)
    _require(type(report_markers) is bool)
    header = (
        version,
        review["extraction"],
        _text(review.get("method"), 200, optional=True),
        _text(review.get("reason"), 200, optional=True),
        kind,
        report_markers,
        _day(review.get("report_date")),
    )
    detail = {
        key: value
        for key, value in review.items()
        if key not in _REVIEW_HEADER and key not in _REVIEW_ROWS
    }
    candidates = review.get("candidates", [])
    exams = review.get("request_exams", [])
    _require(isinstance(candidates, list) and isinstance(exams, list))
    candidate_rows = []
    for ordinal, row in enumerate(candidates):
        row = _known(row, _CANDIDATE_FIELDS)
        candidate_rows.append(
            (
                ordinal,
                _text(row.get("exam_key"), optional=True),
                _text(row.get("name")),
                _string(row.get("value")),
                _string(row.get("unit", "")),
                None if row.get("reference_range") is None else _string(row["reference_range"]),
                _whole(row.get("source_page"), 1, optional=True),
                _day(row.get("date")),
                _text(row.get("printed_flag"), MAX_PRINTED_FLAG, optional=True),
                _match_key(row),
            )
        )
    exam_rows, listed = [], set()
    for ordinal, exam in enumerate(exams):
        exam = _known(exam, _REQUEST_EXAM_FIELDS)
        key = _text(exam.get("key"))
        _require(key not in listed)
        listed.add(key)
        exam_rows.append(
            (
                ordinal,
                key,
                _text(exam.get("name")),
                _whole(exam.get("source_page"), 1, optional=True),
                *_interval_row(exam.get("interval")),
            )
        )
    _json(detail)
    return header, detail, candidate_rows, exam_rows


def _document_row(fields: object, content: bytes) -> dict:
    """Validate a new document's metadata against the ``clinical_document`` CHECKs."""
    fields = _known(fields, _DOCUMENT_FIELDS)
    _require(isinstance(content, bytes | bytearray) and 1 <= len(content) <= MAX_CONTENT_BYTES)
    clean = _without_nul({key: value for key, value in fields.items() if key != "_review"})
    _require(clean.get("category") in DOCUMENT_CATEGORIES)
    _require(clean.get("media_type") in MEDIA_TYPES)
    _require(clean.get("date_source") in {None, DATE_OWNER, *_MACHINE_DATES})
    return {
        "category": clean["category"],
        "title": _text(clean.get("title"), 160),
        "date": _day(clean.get("date")),
        "filename": _text(clean.get("filename"), 150),
        "media_type": clean["media_type"],
        "note": _text(clean.get("note"), 600, optional=True),
        "date_source": _date_source_column(clean),
    }


def _reading(value: object) -> tuple[str | None, str | None, str | None, str | None]:
    """(value, unit, printed range, printed flag) of one reading; all None without one."""
    if value is None:
        return None, None, None, None
    reading = _known(value, _READING_FIELDS | _READING_EXTRA)
    _require(reading.keys() >= _READING_FIELDS)
    return (
        _string(reading["value"]),
        _string(reading["unit"]),
        _text(reading.get("reference"), MAX_READING_REFERENCE, optional=True),
        _text(reading.get("flag"), MAX_READING_FLAG, optional=True),
    )


def _page_hashes(value: object, count: int) -> list[str] | None:
    """``egress_log.page_sha256`` (0014, security C5): one lower-case hex SHA-256 per page sent,
    in the order of ``pages``; None for a send that lists none (every send before 0014)."""
    if value is None:
        return None
    _require(isinstance(value, list) and len(value) == count)
    for found in value:
        _require(isinstance(found, str) and _SHA256.fullmatch(found))
    return value


def _rule(record: dict) -> str | None:
    """The record's ``agreement_rule``, or None for a record that names none (before 0014)."""
    rule = record.get("agreement_rule")
    _require(rule is None or rule in AGREEMENT_RULES)
    return rule


def _item_rows(items: object, unrecognised: object, rule: str | None = None) -> list[tuple]:
    """``crosscheck_item`` rows: the items in order, then the unrecognised readings."""
    _require(isinstance(items, list) and isinstance(unrecognised, list))
    rows = []
    for item in items:
        item = _known(item, _ITEM_FIELDS)
        outcome = item.get("outcome")
        _require(outcome in ITEM_OUTCOMES)
        # A range or flag is compared only under the full rule (OCR_AGREEMENT 3.5).
        _require(outcome not in STRICT_ONLY_OUTCOMES or rule == SCAN_STRICT)
        local_value, local_unit, local_reference, local_flag = _reading(item.get("local"))
        model_value, model_unit, model_reference, model_flag = _reading(item.get("model"))
        both = outcome in _BOTH_READINGS
        _require(not both or (local_value is not None and model_value is not None))
        _require(outcome != "local_only" or (local_value is not None and model_value is None))
        _require(outcome != "model_only" or (local_value is None and model_value is not None))
        printed_name = _text(item.get("printed_name"), 160, optional=True)
        printed_section = _text(item.get("printed_section"), 300, optional=True)
        _require((outcome == "model_only") == (printed_name is not None))
        _require(printed_section is None or printed_name is not None)
        exam_key = _text(item.get("exam_key"), optional=True)
        _require(outcome != "model_only" or exam_key is not None)
        key = _item_key(item)
        rows.append(
            (
                outcome,
                exam_key,
                _text(item.get("name"), optional=True),
                _whole(item.get("page"), 1),
                local_value,
                local_unit,
                model_value,
                model_unit,
                None if key is None else _key_text(key),
                _flag(item.get("duplicate")),
                _flag(item.get("date_mismatch")),
                _flag(item.get("saved")),
                printed_name,
                printed_section,
                local_reference,
                local_flag,
                model_reference,
                model_flag,
            )
        )
    for entry in unrecognised:
        entry = _known(entry, _UNRECOGNISED_FIELDS)
        printed_section = _text(entry.get("printed_section"), 300, optional=True)
        rows.append(
            (
                "unrecognised",
                None,
                _text(entry.get("name")),
                _whole(entry.get("page"), 1),
                None,
                None,
                _string(entry.get("value")),
                _string(entry.get("unit")),
                None,
                False,
                False,
                False,
                _text(entry.get("printed_name"), 160),
                printed_section,
                None,
                None,
                None,
                None,
            )
        )
    return rows


def _record_row(record: dict) -> tuple:
    """Validate a stored cross-check record against the ``document_crosscheck`` CHECKs."""
    record = _known(record, _RECORD_FIELDS | {"agreement_rule"})
    _require(record.keys() >= _RECORD_FIELDS)
    rule = _rule(record)
    pages_total = _whole(record["pages_total"], 1)
    pages = record["pages_sent"]
    _require(isinstance(pages, list) and pages)
    for page in pages:
        _require(type(page) is int and 1 <= page <= pages_total)
    resolved = _known(record["date"], _DATE_FIELDS)
    _require(resolved.keys() == _DATE_FIELDS)
    status = resolved["status"]
    _require(status in DATE_STATUSES)
    local, used = _day(resolved["local"]), _day(resolved["used"])
    printed = resolved["model"]
    _require(isinstance(printed, list) and len(printed) <= MAX_PRINTED_DATES)
    for value in printed:
        _string(value)
    _require(
        (status == "missing" and local is None and used is None)
        or (status == "local_only" and local is not None and used is None and not printed)
        or (status == "agreed" and local is not None and used == local and printed)
        or (status == "mismatch" and local is not None and used is None and printed)
    )
    counts = _known(record["counts"], frozenset((*_COUNT_FIELDS, *_STRICT_COUNT_FIELDS)))
    # The two 0014 counts come together or not at all (document_crosscheck_rule_counts_check):
    # a scan-strict record has them; any other record has none or zeros.
    strict = counts.keys() - set(_COUNT_FIELDS)
    _require(counts.keys() >= set(_COUNT_FIELDS) and strict in (set(), set(_STRICT_COUNT_FIELDS)))
    strict_counts = tuple(
        _whole(counts[field]) if strict else None for field in _STRICT_COUNT_FIELDS
    )
    _require(strict or rule != SCAN_STRICT)
    _require(rule == SCAN_STRICT or not any(strict_counts))
    provider = record["provider"]
    _require(isinstance(provider, dict))
    return (
        _instant(record["at"]),
        local,
        used,
        pages_total,
        _whole(record["imported"]),
        _whole(record["pending"]),
        _whole(record["model_pending"]),
        *(_whole(counts[field]) for field in _COUNT_FIELDS),
        pages,
        printed,
        _text(record["model"], 200),
        _text(record["model_requested"], 200),
        status,
        _json(provider),
        rule,
        *strict_counts,
    )


def _draft_rows(drafts: list) -> list[tuple]:
    """``model_draft`` rows, validated against its CHECKs."""
    rows, seen = [], set()
    for ordinal, draft in enumerate(drafts):
        draft = _known(_without_nul(draft), _DRAFT_FIELDS)
        outcome = draft.get("outcome")
        _require(outcome in DRAFT_OUTCOMES and draft.get("source") == "model")
        exam_key = _text(draft.get("exam_key"), optional=True)
        mapping = draft.get(panel_crosscheck.NAME_MAPPING)
        _require(mapping in {None, panel_crosscheck.NAME_UNMAPPED})
        _require(
            (outcome == "model_only" and exam_key is not None and mapping is None)
            or (outcome == "unrecognised" and exam_key is None and mapping is not None)
        )
        printed_name = _text(draft.get("printed_name"), 160, optional=True)
        printed_section = _text(draft.get("printed_section"), 300, optional=True)
        _require(printed_section is None or printed_name is not None)
        unit = _string(draft.get("unit", ""))
        _require(len(unit) <= 60)
        match_key = _match_key(draft)
        _require(match_key not in seen)
        seen.add(match_key)
        rows.append(
            (
                ordinal,
                _whole(draft.get("source_page"), 1),
                outcome,
                exam_key,
                _text(draft.get("name"), 160),
                _text(draft.get("value"), 80),
                unit,
                _text(draft.get("reference_range"), 120, optional=True),
                printed_name,
                printed_section,
                mapping,
                _text(draft.get("printed_flag"), MAX_PRINTED_FLAG, optional=True),
                match_key,
            )
        )
    return rows


#: Why the move from SQLite leaves out one AI draft (CUTOVER-FIX-2): the first check it fails.
DRAFT_DROP_REASONS = (
    "list_invalid", "type_invalid", "unknown_key", "source_invalid", "outcome_invalid",
    "exam_key_invalid", "mapping_invalid", "outcome_shape_invalid", "name_invalid",
    "name_too_long", "value_invalid", "value_too_long", "unit_invalid", "unit_too_long",
    "reference_invalid", "reference_too_long", "printed_name_invalid", "printed_name_too_long",
    "printed_section_invalid", "printed_section_too_long", "printed_pair_invalid",
    "page_invalid", "flag_invalid", "match_key_duplicate", "invalid",
)  # fmt: skip
#: Draft fields the PostgreSQL read always gives, with the value their absence reads as.
_DRAFT_DEFAULTS = (("exam_key", None), ("unit", ""), ("source", "model"))
#: Optional draft fields the PostgreSQL read leaves out when null (absent and None read alike).
_DRAFT_OPTIONAL = (
    "reference_range", "printed_section", "printed_flag", "printed_name",
    panel_crosscheck.NAME_MAPPING,
)  # fmt: skip
#: Of those, the texts an empty string also stands for absent in.
_DRAFT_EMPTY_ABSENT = ("reference_range", "printed_section", "printed_flag")


@dataclasses.dataclass
class ImportedDrafts:
    """A legacy ``_model_drafts`` list as the move from SQLite keeps it (CUTOVER-FIX-2).

    ``rows`` are the ``model_draft`` rows (ordinals renumbered), ``kept`` the drafts as this
    store reads them back, ``dropped`` the reason of each draft left out, ``converted`` how many
    kept drafts were brought to the current shape without changing a value.
    """

    rows: list[tuple] = dataclasses.field(default_factory=list)
    kept: list[dict] = dataclasses.field(default_factory=list)
    dropped: Counter = dataclasses.field(default_factory=Counter)
    converted: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.dropped or self.converted)


def _text_reason(value: object, maximum: int, name: str, *, optional: bool) -> str | None:
    if value is None:
        return None if optional else f"{name}_invalid"
    if not isinstance(value, str) or not value:
        return f"{name}_invalid"
    return f"{name}_too_long" if len(value) > maximum else None


def _draft_reason(draft: dict) -> str | None:
    """The first check of ``_draft_rows`` one converted draft fails, as a fixed code."""
    outcome, exam_key = draft.get("outcome"), draft.get("exam_key")
    mapping = draft.get(panel_crosscheck.NAME_MAPPING)
    if draft.get("source") != "model":
        return "source_invalid"
    if not isinstance(outcome, str) or outcome not in DRAFT_OUTCOMES:
        return "outcome_invalid"
    if exam_key is not None and (not isinstance(exam_key, str) or not exam_key):
        return "exam_key_invalid"
    if mapping is not None and mapping != panel_crosscheck.NAME_UNMAPPED:
        return "mapping_invalid"
    if not (
        (outcome == "model_only" and exam_key is not None and mapping is None)
        or (outcome == "unrecognised" and exam_key is None and mapping is not None)
    ):
        return "outcome_shape_invalid"
    for name, key, maximum, optional in (
        ("name", "name", 160, False),
        ("value", "value", 80, False),
        ("reference", "reference_range", 120, True),
        ("printed_name", "printed_name", 160, True),
        ("printed_section", "printed_section", 300, True),
    ):
        reason = _text_reason(draft.get(key), maximum, name, optional=optional)
        if reason:
            return reason
    unit = draft.get("unit", "")
    if not isinstance(unit, str):
        return "unit_invalid"
    if len(unit) > 60:
        return "unit_too_long"
    if draft.get("printed_section") is not None and draft.get("printed_name") is None:
        return "printed_pair_invalid"
    page = draft.get("source_page")
    if type(page) is not int or page < 1:
        return "page_invalid"
    if _text_reason(draft.get("printed_flag"), MAX_PRINTED_FLAG, "flag", optional=True):
        return "flag_invalid"
    return None


def _import_drafts(drafts: object) -> ImportedDrafts:
    """A legacy document's AI drafts for the move from SQLite (CUTOVER-FIX-2).

    Drafts are AI suggestions the owner can ask for again; one the owner approved is also a
    saved result, which is imported on its own. So a draft that breaks a ``model_draft`` rule
    is left out and counted by reason, never the whole document. A draft keyed like an earlier
    one is left out too (``match_key_duplicate``; the first stays). Kept as converted, never
    with a value or unit changed, so it reads back here as the legacy store reads it: the name
    mapping ``"none"`` on an unrecognised model draft without one (SQLite reads and approves
    such a draft as unmapped already, ``panel_crosscheck.name_unmapped``); a missing
    ``exam_key`` (None), ``unit`` ("", the column default) or ``source`` (every draft comes
    from the model); a missing ``outcome`` on a draft that names an exam and no name mapping
    (``model_only``, the only outcome that names one); an optional field held as None, or an
    empty reference range, printed section or flag (absent). Each draft then goes through
    ``_draft_rows``, the rule of a cross-check save, unchanged.
    """
    imported = ImportedDrafts()
    if not isinstance(drafts, list):
        imported.dropped["list_invalid"] += 1
        return imported
    seen: set[str] = set()
    for draft in drafts:
        if not isinstance(draft, dict) or not all(isinstance(key, str) for key in draft):
            imported.dropped["type_invalid"] += 1
            continue
        kept = _without_nul(draft)
        if kept.keys() - _DRAFT_FIELDS:
            imported.dropped["unknown_key"] += 1
            continue
        converted = False
        if (
            draft.get("source") == "model"
            and draft.get("outcome") == "unrecognised"
            and draft.get("exam_key") is None
            and draft.get(panel_crosscheck.NAME_MAPPING) is None
        ):
            # A draft stored before the marker: SQLite reads and approves it as unmapped
            # already (panel_crosscheck.name_unmapped), so the marker changes no read.
            kept[panel_crosscheck.NAME_MAPPING] = panel_crosscheck.NAME_UNMAPPED
            converted = True
        for key, absent in _DRAFT_DEFAULTS:
            if key not in kept:
                kept[key] = absent
                converted = True
        if (
            "outcome" not in kept
            and isinstance(kept.get("exam_key"), str)
            and kept["exam_key"]
            and kept.get(panel_crosscheck.NAME_MAPPING) is None
        ):
            kept["outcome"] = "model_only"
            converted = True
        for key in _DRAFT_OPTIONAL:
            if key in kept and (
                kept[key] is None or (kept[key] == "" and key in _DRAFT_EMPTY_ABSENT)
            ):
                del kept[key]
                converted = True
        reason = _draft_reason(kept)
        if reason is None:
            try:
                (row,) = _draft_rows([kept])
            except _IMPORT_REFUSALS:
                reason = "invalid"  # a rule the checks above do not name (none is known)
        if reason is None and row[-1] in seen:
            reason = "match_key_duplicate"
        if reason is not None:
            imported.dropped[reason] += 1
            continue
        seen.add(row[-1])
        imported.rows.append((len(imported.rows), *row[1:]))
        imported.kept.append(kept)
        imported.converted += converted
    return imported


def _result_row(fields: dict, style: str | None, detail: str = _REJECTED) -> tuple:
    """``lab_result`` columns for a result's fields, validated against its CHECKs."""
    try:
        fields = _known(_without_nul(fields), _RESULT_FIELDS)
        document = fields.get("document_id")
        document_id = None if document is None else _uuid(document)
        _require(document is None or document_id is not None)
        value = _text(fields.get("value"), 80)
        unit = _string(fields.get("unit", ""))
        _require(len(unit) <= 60)
        reference = _text(fields.get("reference_range"), 120, optional=True)
        exam_key = _text(fields.get("exam_key"), optional=True)
        mapping = fields.get(panel_crosscheck.NAME_MAPPING)
        _require(mapping in {None, panel_crosscheck.NAME_UNMAPPED})
        _require(mapping is None or exam_key is None)
        printed_name = _text(fields.get("printed_name"), 160, optional=True)
        printed_section = _text(fields.get("printed_section"), 300, optional=True)
        _require(printed_section is None or printed_name is not None)
        _require(document_id is not None or (mapping, printed_name) == (None, None))
        verification = fields.get("verification", "owner")
        _require(verification in {"owner", "machine-checked"})
        _require(verification == "owner" or document_id is not None)
        # lab_result_agreement_check and _verification_check (0014): only a machine-checked
        # result saved under the full rule is marked.
        agreement = fields.get("agreement")
        _require(agreement is None or agreement == SCAN_STRICT)
        _require(agreement is None or verification == "machine-checked")
        value_num, low, high = _derived_numbers(value, unit, reference, style)
        return (
            _day(fields.get("date"), optional=False),
            _text(fields.get("name"), 160),
            exam_key,
            value,
            unit,
            reference,
            value_num,
            low,
            high,
            document_id,
            _whole(fields.get("source_page"), 1, optional=True),
            None if document_id is None else _match_key(fields),
            verification,
            mapping,
            printed_name,
            printed_section,
            _text(fields.get("printed_flag"), MAX_PRINTED_FLAG, optional=True),
            agreement,
        )
    except ClinicalRecordRejected:
        raise ClinicalRecordRejected(detail) from None


# --------------------------------------------------------------------------- reading


def _entry(row: tuple) -> dict:
    _, category, title, document_date, filename, media_type, note, date_source = row
    entry = {
        "category": category,
        "title": title,
        "date": _iso(document_date),
        "filename": filename,
        "media_type": media_type,
    }
    if note is not None:
        entry["note"] = note
    if date_source is not None and not (date_source == DATE_OWNER and document_date is not None):
        entry["date_source"] = date_source
    return entry


def _review(row: tuple) -> dict:
    _, version, extraction, method, reason, kind, report_markers, report_date, detail = row
    review = {**detail, "kind": kind, "extraction": extraction, "version": version}
    if method is not None:
        review["method"] = method
    if reason is not None:
        review["reason"] = reason
    if report_date is not None:
        review["report_date"] = report_date.isoformat()
    if extraction == "review" or report_markers:
        review["report_markers"] = report_markers
    review["candidates"] = []
    review["request_exams"] = []
    return review


def _candidate(row: tuple) -> dict:
    _, exam_key, name, value, unit, reference, page, collected, printed_flag = row
    candidate = {"name": name, "value": value, "unit": unit}
    for key, found in (
        ("exam_key", exam_key),
        ("reference_range", reference),
        ("source_page", page),
        ("date", _iso(collected)),
        ("printed_flag", printed_flag),
    ):
        if found is not None:
            candidate[key] = found
    return candidate


def _request_exam(row: tuple) -> dict:
    _, key, name, page, every, unit, scope, source_text, source_page = row
    interval = None
    if every is not None:
        interval = {
            "every": every,
            "unit": unit,
            "source_text": source_text,
            "source_page": source_page,
            "scope": scope,
        }
    return {"key": key, "name": name, "source_page": page, "interval": interval}


def _crosscheck(row: tuple) -> dict:
    (
        _,
        checked_at,
        model,
        model_requested,
        provider,
        pages_sent,
        pages_total,
        date_status,
        date_local,
        date_model,
        date_used,
        imported,
        pending,
        model_pending,
        *counts,
    ) = row
    counts, (rule, *strict_counts) = counts[: len(_COUNT_FIELDS)], counts[len(_COUNT_FIELDS) :]
    found = dict(zip(_COUNT_FIELDS, counts, strict=True))
    # The 0014 counts are both set or both NULL (document_crosscheck_rule_counts_check).
    if strict_counts[0] is not None:
        found.update(zip(_STRICT_COUNT_FIELDS, strict_counts, strict=True))
    record = {
        "at": checked_at.astimezone(UTC).strftime(AT_FORMAT),
        "model": model,
        "model_requested": model_requested,
        "provider": provider,
        "pages_sent": list(pages_sent),
        "pages_total": pages_total,
        "items": [],
        "unrecognised": [],
        "date": {
            "status": date_status,
            "local": _iso(date_local),
            "model": list(date_model),
            "used": _iso(date_used),
        },
        "imported": imported,
        "pending": pending,
        "model_pending": model_pending,
        "counts": found,
    }
    if rule is not None:
        record["agreement_rule"] = rule
    return record


def _reading_entry(
    value: str | None, unit: str | None, reference: str | None, flag: str | None, strict: bool
) -> dict | None:
    """A reading as the record holds it: a scan-strict reading always names its range and flag
    (None when it printed none); any other names them only when it has them."""
    if value is None:
        return None
    reading: dict = {"value": value, "unit": unit}
    for key, found in (("reference", reference), ("flag", flag)):
        if strict or found is not None:
            reading[key] = found
    return reading


def _crosscheck_entry(row: tuple, rule: str | None = None) -> tuple[str, dict]:
    """("items" or "unrecognised", the row as the cross-check record holds it)."""
    (
        _,
        outcome,
        exam_key,
        name,
        page,
        local_value,
        local_unit,
        model_value,
        model_unit,
        duplicate,
        date_mismatch,
        saved,
        printed_name,
        printed_section,
        local_reference,
        local_flag,
        model_reference,
        model_flag,
    ) = row
    strict = rule == SCAN_STRICT
    if outcome == "unrecognised":
        entry = {"page": page, "name": name, "value": model_value, "unit": model_unit}
        section = "unrecognised"
    else:
        entry = {
            "exam_key": exam_key,
            "name": name,
            "page": page,
            "outcome": outcome,
            "local": _reading_entry(local_value, local_unit, local_reference, local_flag, strict),
            "model": _reading_entry(model_value, model_unit, model_reference, model_flag, strict),
            "duplicate": duplicate,
            "date_mismatch": date_mismatch,
            "saved": saved,
        }
        section = "items"
    if printed_name is not None:
        entry["printed_name"] = printed_name
    if printed_section is not None:
        entry["printed_section"] = printed_section
    return section, entry


def _draft(row: tuple) -> dict:
    (
        _,
        exam_key,
        name,
        value,
        unit,
        reference,
        page,
        source,
        outcome,
        printed_name,
        printed_section,
        mapping,
        printed_flag,
    ) = row
    draft = {
        "exam_key": exam_key,
        "name": name,
        "value": value,
        "unit": unit,
        "source_page": page,
        "source": source,
        "outcome": outcome,
    }
    for key, found in (
        ("printed_name", printed_name),
        ("printed_section", printed_section),
        ("reference_range", reference),
        ("printed_flag", printed_flag),
        (panel_crosscheck.NAME_MAPPING, mapping),
    ):
        if found is not None:
            draft[key] = found
    return draft


def _result(row: tuple) -> dict:
    (
        result_id,
        result_date,
        name,
        exam_key,
        value,
        unit,
        reference,
        document_id,
        page,
        verification,
        mapping,
        printed_name,
        printed_section,
        printed_flag,
        agreement,
    ) = row
    fields = {"date": result_date.isoformat(), "name": name, "value": value, "unit": unit}
    for key, found in (
        ("document_id", None if document_id is None else document_id.hex),
        ("exam_key", exam_key),
        ("reference_range", reference),
        ("source_page", page),
        ("printed_name", printed_name),
        ("printed_section", printed_section),
        ("printed_flag", printed_flag),
        (panel_crosscheck.NAME_MAPPING, mapping),
        # Saved under the full OCR agreement rule (0014).
        ("agreement", agreement),
    ):
        if found is not None:
            fields[key] = found
    # Owner approvals carry no label, as with SQLite; status() adds it for every result.
    if verification == "machine-checked":
        fields["verification"] = verification
    return {"id": result_id.hex, **_stored(fields)}


_DOCUMENTS = (
    "SELECT document_id, category, title, document_date, filename, media_type, note, date_source "
    "FROM health.clinical_document WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s)) "
    "ORDER BY created_at, document_id"
)
_REVIEWS = (
    "SELECT document_id, extractor_version, extraction, method, reason, detected_kind, "
    "report_markers, report_date, detail FROM health.document_review "
    "WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s))"
)
_CANDIDATES = (
    "SELECT document_id, exam_key, name, value_text, unit, reference_range, source_page, "
    "collection_date, printed_flag FROM health.review_candidate "
    "WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s)) ORDER BY document_id, ordinal"
)
_REQUEST_EXAMS = (
    "SELECT document_id, exam_key, name, source_page, interval_every, interval_unit, "
    "interval_scope, interval_source_text, interval_source_page FROM health.review_request_exam "
    "WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s)) ORDER BY document_id, ordinal"
)
_CROSSCHECKS = (
    "SELECT document_id, checked_at, model, model_requested, provider_policy, pages_sent, "
    "pages_total, date_status, date_local, date_model, date_used, imported, pending, "
    "model_pending, agree_count, value_mismatch_count, unit_mismatch_count, local_only_count, "
    "model_only_count, unrecognised_count, not_covered_count, agreement_rule, "
    "range_mismatch_count, flag_mismatch_count FROM health.document_crosscheck "
    "WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s))"
)
_ITEMS = (
    "SELECT document_id, outcome, exam_key, name, page, local_value, local_unit, model_value, "
    "model_unit, duplicate, date_mismatch, saved, printed_name, printed_section, "
    "local_reference, local_flag, model_reference, model_flag "
    "FROM health.crosscheck_item WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s)) "
    "ORDER BY document_id, ordinal"
)
_DRAFTS = (
    "SELECT document_id, exam_key, name, value_text, unit, reference_range, source_page, source, "
    "outcome, printed_name, printed_section, name_mapping, printed_flag FROM health.model_draft "
    "WHERE (%(ids)s::uuid[] IS NULL OR document_id = ANY(%(ids)s)) ORDER BY document_id, ordinal"
)
_RESULTS = (
    "SELECT result_id, result_date, name, exam_key, value_text, unit, reference_range, "
    "document_id, source_page, verification, name_mapping, printed_name, printed_section, "
    "printed_flag, agreement FROM health.lab_result "
    "WHERE (%(document)s::uuid IS NULL OR document_id = %(document)s) "
    "ORDER BY created_at, result_id"
)
_INSERT_RESULT = (
    "INSERT INTO health.lab_result (result_id, result_date, name, exam_key, value_text, unit, "
    "reference_range, value_num, reference_low, reference_high, document_id, source_page, "
    "match_key, verification, name_mapping, printed_name, printed_section, printed_flag, "
    "agreement, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)


class ClinicalStore:
    """The clinical store of :class:`api.personal_clinical.ClinicalStore`, over PostgreSQL."""

    def __init__(
        self,
        pool: LocalPool,
        *,
        home: Path,
        root_key: bytes,
        clock: Callable[[], datetime] | None = None,
    ):
        self._pool = pool
        self._home = Path(home)
        # Plaintext extraction copies must not outlive a crash (9.1 L6).
        clinical_exams.sweep_transient_copies(self._home)
        self._cipher = AESGCM(derive_key(root_key, CONTENT_PURPOSE))
        self._identity_key = derive_key(root_key, IDENTITY_PURPOSE)
        self._now = clock or (lambda: datetime.now(UTC))

    # ----------------------------------------------------------------- keys and sealing

    def _digest(self, reference: bytes) -> bytes:
        return digest(self._identity_key, reference, "sha256")

    def _content_key(self, content: bytes) -> bytes:
        # The keyed digest of the file bytes alone (4.4); maintenance's restore drill checks it.
        # Other digests under this key are of JSON, which no stored file type starts like.
        return self._digest(bytes(content))

    def _followup_id(self, document_id: str, exam_key: str) -> str:
        return self._digest(_encoded({"document": document_id, "exam": exam_key})).hex()[:32]

    def _calendar_uid(self, exam_key: str) -> str:
        return self._digest(_encoded({"calendar": exam_key})).hex()[:32]

    def _seal(self, content: bytes, identifier: str) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, bytes(content), f"content:{identifier}".encode())

    def _open(self, sealed: bytes, identifier: str) -> bytes:
        sealed = bytes(sealed)
        associated = f"content:{identifier}".encode()
        return self._cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], associated)

    @staticmethod
    def _stamps(connection: psycopg.Connection, table: str, count: int) -> list[datetime]:
        """Insertion times after every existing row, one microsecond apart (rowid order)."""
        base = connection.execute(_STAMP_QUERIES[table]).fetchone()[0]
        return [base + timedelta(microseconds=index) for index in range(count)]

    # ----------------------------------------------------------------- reading

    def _documents(
        self, connection: psycopg.Connection, identifiers: Iterable[UUID] | None = None
    ) -> dict[str, dict]:
        """Every document (or the ones named) as the SQLite store's decrypted metadata."""
        params = {"ids": None if identifiers is None else list(identifiers)}
        entries = {row[0]: _entry(row) for row in connection.execute(_DOCUMENTS, params)}
        if not entries:
            return {}
        for row in connection.execute(_REVIEWS, params):
            entries[row[0]]["_review"] = _review(row)
        for row in connection.execute(_CANDIDATES, params):
            entries[row[0]]["_review"]["candidates"].append(_candidate(row))
        for row in connection.execute(_REQUEST_EXAMS, params):
            entries[row[0]]["_review"]["request_exams"].append(_request_exam(row))
        for row in connection.execute(_CROSSCHECKS, params):
            entries[row[0]]["_crosscheck"] = _crosscheck(row)
            # The SQLite store writes the drafts list with every cross-check record.
            entries[row[0]]["_model_drafts"] = []
        for row in connection.execute(_ITEMS, params):
            record = entries[row[0]]["_crosscheck"]
            section, item = _crosscheck_entry(row, record.get("agreement_rule"))
            record[section].append(item)
        for row in connection.execute(_DRAFTS, params):
            entries[row[0]].setdefault("_model_drafts", []).append(_draft(row))
        return {identifier.hex: _stored(entry) for identifier, entry in entries.items()}

    def _document(self, connection: psycopg.Connection, identifier: UUID | None) -> dict | None:
        if identifier is None:
            return None
        return self._documents(connection, [identifier]).get(identifier.hex)

    @staticmethod
    def _results(connection: psycopg.Connection, document: UUID | None = None) -> list[dict]:
        return [_result(row) for row in connection.execute(_RESULTS, {"document": document})]

    def _approved(self, connection: psycopg.Connection, document: UUID) -> set | None:
        """The content keys of the results already saved from one document, or None, with the
        results typed from "Enter by hand" apart (``_DocumentKeys``), as the SQLite store."""
        return _document_keys(self._results(connection, document)).get(document.hex)

    @staticmethod
    def _reminder(connection: psycopg.Connection) -> dict | None:
        row = connection.execute(
            "SELECT next_date, interval_days, sequence, uid, stamped_at FROM health.reminder"
        ).fetchone()
        if row is None:
            return None
        next_date, interval_days, sequence, uid, stamped_at = row
        return {
            "next_date": next_date.isoformat(),
            "interval_days": interval_days,
            "timestamp": _stamp(stamped_at),
            "sequence": sequence,
            "uid": uid.hex,
        }

    @staticmethod
    def _followup_entries(connection: psycopg.Connection) -> dict[str, dict]:
        """The stored checklist rows as the SQLite store's decrypted ``followup`` data."""
        entries = {}
        for item_id, origin, label, note, status, every, unit in connection.execute(
            "SELECT item_id, origin, label, note, status, override_every, override_unit "
            "FROM health.followup_item ORDER BY created_at, item_id"
        ):
            if origin == "owner":
                entry = {"label": label, "status": status}
                if note is not None:
                    entry["note"] = note
            else:
                entry = {"status": status}
                if every is not None:
                    entry["override"] = {"every": every, "unit": unit}
            entries[item_id.hex] = _stored(entry)
        return entries

    def _plan(
        self, connection: psycopg.Connection, documents: list[dict], results: list[dict]
    ) -> list[dict]:
        """The checklist, built exactly as ``personal_clinical.ClinicalStore._read_followup``."""
        entries = self._followup_entries(connection)
        latest = _latest_results(results)
        plan = [
            {
                "id": identifier,
                **entry,
                "exam_key": None,
                "source_document": None,
                "also_requested_in": [],
                "recurrence": None,
                "override": None,
                "recurrence_source": None,
                "next_due": None,
                "last_result_date": None,
            }
            for identifier, entry in entries.items()
            if "label" in entry
        ]
        requests = sorted(
            (document for document in documents if document.get("category") == "request"),
            key=lambda document: (document.get("date") or "", document["id"]),
            reverse=True,
        )
        by_exam: dict[str, dict] = {}
        for document in requests:
            review = document.get("_review") or {}
            detected = [
                exam
                for exam in review.get("request_exams") or []
                if isinstance(exam, dict) and isinstance(exam.get("key"), str)
            ]
            source = {
                "id": document["id"],
                "title": document.get("title"),
                "date": document.get("date"),
            }
            if not detected and not review.get("report_markers"):
                identifier = self._followup_id(document["id"], "review-request")
                plan.append(
                    _derived_item(
                        identifier, entries.get(identifier, {}), "Review this test request", source
                    )
                )
                continue
            for exam in {item["key"]: item for item in detected}.values():
                if exam["key"] in by_exam:
                    by_exam[exam["key"]]["also_requested_in"].append(document["id"])
                    continue
                identifier = self._followup_id(document["id"], exam["key"])
                item = _derived_item(
                    identifier,
                    entries.get(identifier, {}),
                    exam.get("name") or exam["key"],
                    source,
                    exam,
                    _last_result(latest, exam["key"]),
                )
                by_exam[exam["key"]] = item
                plan.append(item)
        return plan

    def _full_plan(self, connection: psycopg.Connection) -> list[dict]:
        documents = [
            {"id": identifier, **entry} for identifier, entry in self._documents(connection).items()
        ]
        return self._plan(connection, documents, self._results(connection))

    def _followup_item(self, connection: psycopg.Connection, identifier: str) -> dict | None:
        return next((row for row in self._full_plan(connection) if row["id"] == identifier), None)

    # ----------------------------------------------------------------- documents

    def find_document(self, fields: dict, content: bytes) -> dict | None:
        """Return the saved summary for this exact file, so a retry never repeats extraction."""
        content_key = self._content_key(content)
        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(
                "SELECT document_id FROM health.clinical_document WHERE content_key = %s",
                (content_key,),
            ).fetchone()
            if row is None:
                return None
            saved = self._document(connection, row[0])
            approved = self._approved(connection, row[0])
        return _document_summary({"id": row[0].hex, **saved}, approved)

    def capture_document(self, fields: dict, content: bytes) -> tuple[dict, bool]:
        identifier = uuid4().hex
        content_key = self._content_key(content)
        with self._pool.transaction(write=True, lock="clinical") as connection:
            row = connection.execute(
                "SELECT document_id FROM health.clinical_document WHERE content_key = %s",
                (content_key,),
            ).fetchone()
            if row is not None:
                saved_id = row[0]
                saved = self._document(connection, saved_id)
                keys = self._approved(connection, saved_id)
                refreshed = (
                    "_review" in fields
                    and not _keeps_typed_review(saved.get("_review"), fields["_review"], keys)
                    and _replaces(saved.get("_review"), fields["_review"])
                )
                if refreshed:
                    self._write_review(connection, saved_id, fields["_review"])
                    saved["_review"] = fields["_review"]
                approved = self._approved(connection, saved_id)
                return _document_summary({"id": saved_id.hex, **saved}, approved), False
            document = _document_row(fields, content)
            review = _review_rows(fields["_review"]) if "_review" in fields else None
            (stamp,) = self._stamps(connection, "clinical_document", 1)
            connection.execute(
                "INSERT INTO health.clinical_document (document_id, category, title, "
                "document_date, filename, media_type, note, date_source, byte_size, content_key, "
                "created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    UUID(hex=identifier),
                    document["category"],
                    document["title"],
                    document["date"],
                    document["filename"],
                    document["media_type"],
                    document["note"],
                    document["date_source"],
                    len(content),
                    content_key,
                    stamp,
                    stamp,
                ),
            )
            connection.execute(
                "INSERT INTO health.clinical_document_content (document_id, content_enc) "
                "VALUES (%s, %s)",
                (UUID(hex=identifier), self._seal(content, identifier)),
            )
            if review is not None:
                self._insert_review(connection, UUID(hex=identifier), review)
        return _document_summary({"id": identifier, **fields}), True

    def _write_review(self, connection: psycopg.Connection, document: UUID, review: dict) -> None:
        rows = _review_rows(review)
        connection.execute("DELETE FROM health.document_review WHERE document_id = %s", (document,))
        self._insert_review(connection, document, rows)

    @staticmethod
    def _insert_review(connection: psycopg.Connection, document: UUID, rows: tuple) -> None:
        header, detail, candidates, exams = rows
        connection.execute(
            "INSERT INTO health.document_review (document_id, extractor_version, extraction, "
            "method, reason, detected_kind, report_markers, report_date, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (document, *header, Jsonb(detail)),
        )
        with connection.cursor() as cursor:
            if candidates:
                cursor.executemany(
                    "INSERT INTO health.review_candidate (document_id, ordinal, exam_key, name, "
                    "value_text, unit, reference_range, source_page, collection_date, "
                    "printed_flag, match_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [(document, *row) for row in candidates],
                )
            if exams:
                cursor.executemany(
                    "INSERT INTO health.review_request_exam (document_id, ordinal, exam_key, name, "
                    "source_page, interval_every, interval_unit, interval_scope, "
                    "interval_source_text, interval_source_page) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [(document, *row) for row in exams],
                )

    def refresh_reviews(self, inspect: Callable[..., dict] | None = None) -> Counter:
        """Re-run extraction for stored PDFs whose review predates the current extractor.

        Only the stored review changes. The category, title and date the owner keeps, approved
        results and manually added checklist items stay as they are; checklist items derived
        from a request follow the refreshed review and keep their status where the exam remains.
        """
        inspect = inspect or clinical_exams.inspect_pdf
        outcome = Counter()
        stale = []
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT d.document_id, r.extractor_version, r.extraction "
                "FROM health.clinical_document d LEFT JOIN health.document_review r "
                "USING (document_id) WHERE d.media_type = 'application/pdf' "
                "ORDER BY d.created_at, d.document_id"
            ).fetchall()
        for identifier, version, extraction in rows:
            outcome["pdfs"] += 1
            review = None if version is None else {"version": version, "extraction": extraction}
            if _review_is_stale(review):
                stale.append(identifier.hex)
            else:
                outcome["current"] += 1
        for identifier in stale:
            saved = self.document(identifier)
            if saved is None:
                continue
            # Extraction is slow, so it runs on the decrypted original outside any transaction.
            review = inspect(saved[1], private_directory=self._home)
            outcome.update(self._replace_review(identifier, review))
        return outcome

    def _replace_review(self, identifier: str, review: dict) -> list[str]:
        document = UUID(hex=identifier)
        with self._pool.transaction(write=True, lock="clinical") as connection:
            entry = self._document(connection, document)
            if entry is None:
                return []
            previous = entry.get("_review")
            keys = self._approved(connection, document)
            if _keeps_typed_review(previous, review, keys) or not _replaces(previous, review):
                return ["kept"]
            self._write_review(connection, document, review)
            # Drop the saved status of derived checklist items whose exam is no longer listed,
            # counting the owner's repeat intervals that go with them.
            listed = {exam["key"] for exam in review.get("request_exams", [])}
            dropped = 0
            for exam in (previous or {}).get("request_exams", []):
                if exam["key"] not in listed:
                    item = UUID(hex=self._followup_id(identifier, exam["key"]))
                    row = connection.execute(
                        "DELETE FROM health.followup_item WHERE item_id = %s "
                        "RETURNING override_every",
                        (item,),
                    ).fetchone()
                    dropped += row is not None and row[0] is not None
        labels = ["still_manual" if review.get("extraction") == "manual" else "refreshed"]
        labels += ["override_dropped"] * dropped
        if review.get("kind") in DOCUMENT_CATEGORIES and review["kind"] != entry.get("category"):
            labels.append("category_differs")
        return labels

    def document(self, identifier: str) -> tuple[dict, bytes] | None:
        document = _uuid(identifier)
        if document is None:
            return None
        with self._pool.transaction(snapshot=True) as connection:
            entry = self._document(connection, document)
            row = connection.execute(
                "SELECT content_enc FROM health.clinical_document_content WHERE document_id = %s",
                (document,),
            ).fetchone()
        if entry is None or row is None:
            return None
        return entry, self._open(row[0], identifier)

    def update_document(
        self, identifier: str, category: str, document_date: str | None
    ) -> dict | None:
        document = _uuid(identifier)
        with self._pool.transaction(write=True, lock="clinical") as connection:
            entry = self._document(connection, document)
            if entry is None:
                return None
            _require(category in DOCUMENT_CATEGORIES)
            day = _day(document_date)
            # A changed date, a cleared one included, is the owner's from now on and no
            # cross-check replaces it. Sending the date back unchanged keeps its source.
            if document_date != entry.get("date"):
                entry["date_source"] = DATE_OWNER
            entry.update(category=category, date=document_date)
            connection.execute(
                "UPDATE health.clinical_document SET category = %s, document_date = %s, "
                "date_source = %s, updated_at = now() WHERE document_id = %s",
                (category, day, _date_source_column(entry), document),
            )
            approved = self._approved(connection, document)
        return _document_summary({"id": identifier, **entry}, approved)

    def delete_entry(self, identifier: str, *, document: bool) -> bool:
        target = _uuid(identifier)
        if target is None:
            return False
        with self._pool.transaction(write=True, lock="clinical") as connection:
            if document:
                linked = connection.execute(
                    "SELECT 1 FROM health.lab_result WHERE document_id = %s LIMIT 1", (target,)
                ).fetchone()
                if linked:
                    raise HTTPException(409, "This document is linked to a reviewed result")
                query = "DELETE FROM health.clinical_document WHERE document_id = %s"
            else:
                query = "DELETE FROM health.lab_result WHERE result_id = %s"
            return connection.execute(query, (target,)).rowcount == 1

    # ----------------------------------------------------------------- status and review

    def status(self) -> dict:
        with self._pool.transaction(snapshot=True) as connection:
            documents = [
                {"id": identifier, **entry}
                for identifier, entry in self._documents(connection).items()
            ]
            results = self._results(connection)
            reminder = self._reminder(connection)
            followup = self._plan(connection, documents, results)
        approved = _document_keys(results)
        for result in results:
            # Results saved before the cross-check existed were all approved by the owner.
            result["verification"] = panel_crosscheck.verification(result)
        return {
            "documents": [
                _document_summary(entry, approved.get(entry["id"]))
                for entry in sorted(documents, key=lambda entry: entry["date"] or "", reverse=True)
            ],
            "results": sorted(results, key=lambda entry: entry["date"], reverse=True),
            "followup": followup,
            "reminder": None
            if reminder is None
            else {field: reminder[field] for field in ("next_date", "interval_days")},
        }

    def review(self, identifier: str) -> dict | None:
        document = _uuid(identifier)
        with self._pool.transaction(snapshot=True) as connection:
            entry = self._document(connection, document)
            if entry is None:
                return None
            approved = self._approved(connection, document) or _DocumentKeys()
        candidates = _review_candidates(entry, approved)
        return {
            "exam_groups": [],
            "exams": [],
            "extraction": "manual",
            **entry.get("_review", {}),
            "category": entry.get("category"),
            "candidates": candidates,
            "pending_count": _pending_count(candidates),
            "crosscheck": entry.get("_crosscheck"),
        }

    # ----------------------------------------------------------------- results

    def save_entry(self, fields: dict, content: bytes | None = None) -> dict:
        """Save a result the owner typed in; an identical one returns the saved identifier.

        A result typed from "Enter by hand" carries its by-hand row's ``document_id``,
        ``source_page`` and ``exam_key`` (all three) and is stored in the existing
        ``lab_result`` columns, as the SQLite store keeps them in the entry. The row is checked
        under the clinical lock, in the transaction that saves the result
        (``_require_by_hand_link``, CR2, CR4). Like a result typed on its own its derived
        numbers use no number style (``_result_row(fields, None)``), and Blood panels reads it
        without the report's style (``_style_neutral``, CR5).
        Documents are saved with :meth:`capture_document`; ``content`` is refused here.
        """
        identifier = uuid4().hex
        _require(content is None)
        _require(
            isinstance(fields, dict)
            and fields.keys() <= _MANUAL_RESULT_FIELDS | _BY_HAND_LINK_FIELDS
            and len(fields.keys() & _BY_HAND_LINK_FIELDS) in {0, len(_BY_HAND_LINK_FIELDS)}
        )
        row = _result_row(fields, None)
        linked = row[9] is not None
        with self._pool.transaction(write=True, lock="clinical") as connection:
            if linked:
                document = row[9]
                keys = self._approved(connection, document) or _DocumentKeys()
                _require_by_hand_link(self._document(connection, document), keys, fields)
            (stamp,) = self._stamps(connection, "lab_result", 1)
            inserted = connection.execute(
                _INSERT_RESULT, (UUID(hex=identifier), *row, stamp)
            ).rowcount
            if linked and inserted == 0:
                # Kept by a unique index: the row check above already refuses every such case,
                # so this never hands back another result (code review I3).
                raise HTTPException(409, BY_HAND_KEY_TAKEN)
            saved = connection.execute(
                "SELECT result_id FROM health.lab_result WHERE document_id IS NOT DISTINCT FROM %s "
                "AND result_date = %s AND name = %s AND value_text = %s AND unit = %s "
                "AND reference_range IS NOT DISTINCT FROM %s "
                "AND source_page IS NOT DISTINCT FROM %s",
                (row[9], row[0], row[1], row[3], row[4], row[5], row[10]),
            ).fetchone()
        return {"id": saved[0].hex, **fields}

    def save_review(self, identifier: str, candidates: list[dict], result_date: str) -> int:
        document = _uuid(identifier)
        with self._pool.transaction(write=True, lock="clinical") as connection:
            entry = self._document(connection, document)
            if entry is None:
                raise HTTPException(404, "Clinical record not found")
            # The owner's category decides, also when it changed after the review was opened.
            if entry.get("category") != "lab":
                raise HTTPException(422, "Select valid results from a lab report")
            approved = self._approved(connection, document) or _DocumentKeys()
            return self._insert_results(
                connection, entry, identifier, candidates, result_date, approved
            )

    def _insert_results(
        self,
        connection: psycopg.Connection,
        entry: dict,
        identifier: str,
        candidates: list[dict],
        result_date: str,
        approved: set,
        verification: str | None = None,
        agreement: str | None = None,
    ) -> int:
        """Save draft rows that are not approved yet; `approved` gains the keys it saves.

        Owner approvals carry no label and read as "owner", like every earlier result. A row
        longer than a saved result may hold is refused (422) when the owner approves it, and
        left waiting for the owner when the cross-check would have imported it. `agreement`
        ("scan-strict") marks rows the cross-check saves under the full OCR agreement rule.
        """
        style = clinical_exams.review_number_style(entry.get("_review"))
        rows = []
        for candidate in candidates:
            key = _result_key(candidate)
            if key in approved:
                continue
            fields = {
                "date": result_date,
                "document_id": identifier,
                **{
                    field: candidate[field]
                    for field in (
                        "exam_key",
                        "name",
                        "value",
                        "unit",
                        "reference_range",
                        "source_page",
                        # How the AI model printed an AI draft's name and section.
                        "printed_name",
                        "printed_section",
                        # The flag the report printed after the range, verbatim (HEALTH-03C).
                        "printed_flag",
                    )
                    # A row with no known exam is saved without a key, like one typed in.
                    if candidate.get(field) is not None
                },
            }
            if verification:
                fields["verification"] = verification
            if agreement:
                fields["agreement"] = agreement
            if panel_crosscheck.name_unmapped(candidate):
                # Its name is kept as printed and never mapped to an exam afterwards.
                fields[panel_crosscheck.NAME_MAPPING] = panel_crosscheck.NAME_UNMAPPED
            try:
                row = _result_row(fields, style, _TOO_LONG)
            except ClinicalRecordRejected:
                if verification:
                    continue
                raise
            approved.add(key)
            rows.append((uuid4(), *row))
        if not rows:
            return 0
        stamps = self._stamps(connection, "lab_result", len(rows))
        inserted = 0
        for row, stamp in zip(rows, stamps, strict=True):
            inserted += connection.execute(_INSERT_RESULT, (*row, stamp)).rowcount
        return inserted

    def results(self) -> list[dict]:
        """Every saved result, with its identifier."""
        with self._pool.transaction(snapshot=True) as connection:
            return self._results(connection)

    def panels(self) -> dict:
        """Saved results by group and test, read with each source document's number style."""
        with self._pool.transaction(snapshot=True) as connection:
            results = self._results(connection)
            documents = self._documents(connection)
        styles = {
            identifier: clinical_exams.review_number_style(entry.get("_review"))
            for identifier, entry in documents.items()
        }
        # Results typed from "Enter by hand" are read without the report's style (CR5).
        neutral = _style_neutral(results, documents)
        # The report's printed flag, as saved (HEALTH-03B/03C); None for rows without one.
        return _with_printed_flags(
            panel_crosscheck.panels(results, styles, neutral=neutral), results
        )

    # ----------------------------------------------------------------- cross-check

    def sharing_state(self) -> dict:
        """A fresh read of ``health.sharing_state`` (0013), exactly as
        ``AskMeStore.sharing_state`` reads it: ``{"stopped", "changed_at", "revision"}``.

        The cross-check reads it before any page is rendered or sent ("Stop all sharing",
        security M-1) through Ask me's ``SharingGate``, which treats a missing or odd row
        (``SharingStateUnreadable``) or a storage error as stopped (N3). Read-only.
        """
        # The Ask me store's own query and row check; imported here so loading the clinical
        # store never loads the Ask me module.
        from .askme_store import _SHARING, _sharing_payload

        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(_SHARING).fetchone()
        return _sharing_payload(row)

    def record_crosscheck(
        self,
        identifier: str,
        record: dict,
        result_date: str | None,
        model_drafts: list[dict] | None = None,
    ) -> dict | None:
        """Save agreed rows as machine-checked results and replace the cross-check record.

        Same rules as the SQLite store: rows already approved are left alone, nothing is saved
        unless the collection date is "agreed", and `model_drafts` replace the earlier run's
        drafts the owner has not approved. Returns the stored record, or None when the document
        is gone or is no longer filed as a lab report.

        A record whose ``agreement_rule`` is ``scan-strict`` (OCR_AGREEMENT 3, migration 0014)
        saves its agreed rows with ``agreement: "scan-strict"`` and counts the range and flag
        mismatches; the comparison itself is the caller's. As in the SQLite store, the rule must
        still be the stored review's (else CrossCheckFailure("review-changed") and nothing is
        written), and under ``scan-strict`` a candidate is saved only when its printed range and
        flag are the compared ones (``panel_crosscheck.agreed_candidates``, review L1).
        """
        document = _uuid(identifier)
        rule = _rule(_known(record, _RECORD_FIELDS | {"agreement_rule"}))
        outcomes = list(panel_crosscheck.OUTCOMES)
        if rule == SCAN_STRICT:
            outcomes += [outcome for outcome in STRICT_ONLY_OUTCOMES if outcome not in outcomes]
        with self._pool.transaction(write=True, lock="clinical") as connection:
            entry = self._document(connection, document)
            if entry is None or entry.get("category") != "lab":
                return None
            # The rule is the stored review's as it is now, never only the caller's (review L1).
            compared = panel_crosscheck.require_rule(entry.get("_review"), record)
            approved = self._approved(connection, document) or _DocumentKeys()
            review = entry.get("_review")
            candidates = (review or {}).get("candidates", [])
            agreed = panel_crosscheck.agreed_candidates(record["items"], candidates, compared)
            # A row the owner already entered by hand is not saved a second time (D1).
            entered = _entered_ids(review, candidates, approved)
            agreed = [row for row in agreed if id(row) not in entered]
            before = set(approved)
            imported = 0
            if result_date and (record.get("date") or {}).get("status") == "agreed":
                _day(result_date, optional=False)
                imported = self._insert_results(
                    connection,
                    entry,
                    identifier,
                    agreed,
                    result_date,
                    approved,
                    "machine-checked",
                    SCAN_STRICT if rule == SCAN_STRICT else None,
                )
            # On a by-hand review a typed result never reads as this check's saved row (CR1).
            saved = _saved_keys(review, approved, before)
            for item in record["items"]:
                item["saved"] = _item_key(item) in saved
            # Values only the AI model read wait for the owner as drafts and are never imported.
            # A typed result is not an approval of an AI draft (review L1).
            entry["_model_drafts"] = _merge_model_drafts(
                entry.get("_model_drafts"), model_drafts or [], candidates, saved
            )
            counts = Counter(item["outcome"] for item in record["items"])
            pages = set(record["pages_sent"])
            stored = {
                **record,
                "imported": imported,
                "pending": sum(
                    _result_key(candidate) not in saved and id(candidate) not in entered
                    for candidate in candidates
                ),
                "model_pending": sum(
                    _result_key(draft) not in saved for draft in entry["_model_drafts"]
                ),
                "counts": {
                    **{outcome: counts[outcome] for outcome in outcomes},
                    "unrecognised": len(record["unrecognised"]),
                    "not_covered": sum(
                        candidate.get("source_page") not in pages for candidate in candidates
                    ),
                },
            }
            clean = _without_nul(stored)
            header = _record_row(clean)
            items = _item_rows(clean["items"], clean["unrecognised"], rule)
            draft_rows = _draft_rows(entry["_model_drafts"])
            self._write_crosscheck(connection, document, header, items, draft_rows)
            agreed_date = _agreed_document_date(entry, record.get("date"))
            if agreed_date:
                connection.execute(
                    "UPDATE health.clinical_document SET document_date = %s, date_source = %s, "
                    "updated_at = now() WHERE document_id = %s",
                    (_day(agreed_date), DATE_CROSSCHECK, document),
                )
        # Rows left because the owner already entered them by hand are reported, not stored.
        return _with_entered(review, stored, approved, candidates, entered)

    @staticmethod
    def _write_crosscheck(
        connection: psycopg.Connection,
        document: UUID,
        header: tuple,
        items: list[tuple],
        drafts: list[tuple],
    ) -> None:
        connection.execute(
            "DELETE FROM health.document_crosscheck WHERE document_id = %s", (document,)
        )
        connection.execute(
            "INSERT INTO health.document_crosscheck (document_id, checked_at, date_local, "
            "date_used, pages_total, imported, pending, model_pending, agree_count, "
            "value_mismatch_count, unit_mismatch_count, local_only_count, model_only_count, "
            "unrecognised_count, not_covered_count, pages_sent, date_model, model, "
            "model_requested, date_status, provider_policy, agreement_rule, "
            "range_mismatch_count, flag_mismatch_count) VALUES (%s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s, %s::integer[], %s::text[], %s, %s, %s, %s, %s, %s, "
            "%s)",
            (document, *header),
        )
        connection.execute("DELETE FROM health.model_draft WHERE document_id = %s", (document,))
        with connection.cursor() as cursor:
            if items:
                cursor.executemany(
                    "INSERT INTO health.crosscheck_item (document_id, ordinal, outcome, exam_key, "
                    "name, page, local_value, local_unit, model_value, model_unit, match_key, "
                    "duplicate, date_mismatch, saved, printed_name, printed_section, "
                    "local_reference, local_flag, model_reference, model_flag) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s)",
                    [(document, ordinal, *row) for ordinal, row in enumerate(items)],
                )
            if drafts:
                cursor.executemany(
                    "INSERT INTO health.model_draft (document_id, ordinal, source_page, outcome, "
                    "exam_key, name, value_text, unit, reference_range, printed_name, "
                    "printed_section, name_mapping, printed_flag, match_key) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [(document, *row) for row in drafts],
                )

    def crosscheck_queue(self, *, force: bool = False) -> list[str]:
        """Saved lab PDFs without a cross-check record, or all of them with `force`."""
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT d.document_id FROM health.clinical_document d "
                "WHERE d.category = 'lab' AND d.media_type = 'application/pdf' "
                "AND (%s OR NOT EXISTS (SELECT 1 FROM health.document_crosscheck c "
                "WHERE c.document_id = d.document_id)) ORDER BY d.created_at, d.document_id",
                (force,),
            ).fetchall()
        return [row[0].hex for row in rows]

    # ----------------------------------------------------------------- the send log

    def log_egress(self, fields: dict) -> str:
        """Record that pages are about to leave this computer, before they do."""
        identifier = uuid4().hex
        fields = _without_nul(_known(fields, _EGRESS_FIELDS))
        _require(fields.get("status", "started") == "started")
        _require(fields.get("requests", 0) == 0 and type(fields.get("requests", 0)) is int)
        document = _uuid(fields.get("document_id"))
        _require(document is not None)
        pages = fields.get("pages")
        _require(isinstance(pages, list) and pages)
        for page in pages:
            _require(type(page) is int and page >= 1)
        _require(fields.get("page_count") == len(pages))
        provider = fields.get("provider")
        _require(isinstance(provider, dict))
        title = fields.get("title", "")
        _require(isinstance(title, str) and len(title) <= 160)
        hashes = _page_hashes(fields.get("page_sha256"), len(pages))
        with self._pool.transaction(write=True, lock="clinical") as connection:
            connection.execute(
                "INSERT INTO health.egress_log (egress_id, started_at, document_id, page_count, "
                "pages, document_title, model, provider_policy, page_sha256) "
                "VALUES (%s, %s, %s, %s, %s::integer[], %s, %s, %s, %s::text[])",
                (
                    UUID(hex=identifier),
                    _instant(fields.get("at")),
                    document,
                    len(pages),
                    pages,
                    title or None,
                    _text(fields.get("model"), 200),
                    _json(provider),
                    hashes,
                ),
            )
        return identifier

    def finish_egress(self, identifier: str, fields: dict) -> None:
        """Insert the outcome of one send. A send has one outcome; a second one is ignored.

        The status is a short reason code; any other value is recorded as "failed", so a send
        whose pages may have left is always closed. Counts are kept for a completed send only.
        """
        send = _uuid(identifier)
        if send is None or not isinstance(fields, dict):
            return
        fields = _without_nul(fields)
        status = fields.get("status")
        if not isinstance(status, str) or not _STATUS_CODE.fullmatch(status) or status == "started":
            status = FAILED
        requests = fields.get("requests", 0)
        if type(requests) is not int or requests < 0:
            requests = 0
        model = fields.get("model")
        if not isinstance(model, str) or not 1 <= len(model) <= 200:
            model = None
        counts = fields.get("counts")
        if status != "completed" or not isinstance(counts, dict):
            counts = None
        with self._pool.transaction(write=True, lock="clinical") as connection:
            found = connection.execute(
                "SELECT 1 FROM health.egress_log WHERE egress_id = %s", (send,)
            ).fetchone()
            if found is None:
                return
            connection.execute(
                "INSERT INTO health.egress_completion (egress_id, finished_at, requests, status, "
                "model, counts) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (egress_id) DO NOTHING",
                (
                    send,
                    self._now(),
                    requests,
                    status,
                    model,
                    None if counts is None else _json(counts),
                ),
            )

    def egress(self) -> list[dict]:
        """Every send, newest first."""
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT l.egress_id, l.started_at, l.document_id, l.document_title, l.model, "
                "l.pages, l.page_count, l.provider_policy, c.status, c.requests, c.model, c.counts, "
                "l.page_sha256 FROM health.egress_log l "
                "LEFT JOIN health.egress_completion c USING (egress_id) ORDER BY l.sequence DESC"
            ).fetchall()
        sends = []
        for (
            egress_id,
            started_at,
            document_id,
            title,
            model,
            pages,
            page_count,
            provider,
            status,
            requests,
            answered,
            counts,
            hashes,
        ) in rows:
            send = {
                "at": started_at.astimezone(UTC).strftime(AT_FORMAT),
                "document_id": document_id.hex,
                # A title blanked by a reset (decision D4) reads as empty text.
                "title": title or "",
                "model": answered or model,
                "pages": list(pages),
                "page_count": page_count,
                "provider": provider,
                "status": status or "started",
                "requests": requests or 0,
            }
            if counts is not None:
                send["counts"] = counts
            # The page images' SHA-256 (0014, C5); sends logged without them have no key.
            if hashes is not None:
                send["page_sha256"] = list(hashes)
            sends.append({"id": egress_id.hex, **_stored(send)})
        return sends

    # ----------------------------------------------------------------- checklist

    def add_followup(self, fields: dict) -> dict:
        identifier = uuid4().hex
        _require(isinstance(fields, dict) and fields.keys() <= _FOLLOWUP_FIELDS)
        clean = _without_nul(fields)
        _require(clean.get("status") in FOLLOWUP_STATUSES)
        row = (
            _text(clean.get("label"), 160),
            _text(clean.get("note"), 600, optional=True),
            clean["status"],
        )
        with self._pool.transaction(write=True, lock="clinical") as connection:
            (stamp,) = self._stamps(connection, "followup_item", 1)
            connection.execute(
                "INSERT INTO health.followup_item (item_id, origin, label, note, status, "
                "created_at, updated_at) VALUES (%s, 'owner', %s, %s, %s, %s, %s)",
                (UUID(hex=identifier), *row, stamp, stamp),
            )
        return {"id": identifier, **fields}

    def update_followup(
        self, identifier: str, status: str | None = None, *, override: object = _KEEP
    ) -> dict | None:
        """Change the status and, for an item from a request, the owner's repeat interval.

        `override` is {"every", "unit"} to set the owner's interval or None to clear it; the
        interval quoted from the request is never changed. Returns the updated item, or None
        when there is no such item.
        """
        if _uuid(identifier) is None:
            return None
        with self._pool.transaction(write=True, lock="clinical") as connection:
            item = self._followup_item(connection, identifier)
            if item is None:
                return None
            if override is not _KEEP and not item["exam_key"]:
                raise HTTPException(422, "Only a requested exam can repeat")
            fields = self._followup_entries(connection).get(identifier, {})
            if status is not None:
                fields["status"] = status
            if override is None:
                fields.pop("override", None)
            elif override is not _KEEP:
                fields["override"] = override
            self._save_followup(connection, identifier, item, fields)
            return self._followup_item(connection, identifier)

    def _save_followup(
        self, connection: psycopg.Connection, identifier: str, item: dict, fields: dict
    ) -> None:
        # Items saved before recommendations existed read "requested"; both mean open.
        status = fields.get("status", "recommended")
        _require(status in FOLLOWUP_STATUSES)
        every = unit = None
        if fields.get("override") is not None:
            interval = fields["override"]
            _require(isinstance(interval, dict) and interval.keys() == {"every", "unit"})
            _require(clinical_exams.valid_interval(interval["every"], interval["unit"]))
            every, unit = interval["every"], interval["unit"]
        if "document_id" not in item:
            # The owner's own item: its label and note stay as they are.
            connection.execute(
                "UPDATE health.followup_item SET status = %s, updated_at = now() "
                "WHERE item_id = %s",
                (status, UUID(hex=identifier)),
            )
            return
        # The one "Review this test request" item of a request lists no exam.
        origin = "request" if item["exam_key"] else "review-request"
        document, exam_key = UUID(hex=item["document_id"]), item["exam_key"]
        (stamp,) = self._stamps(connection, "followup_item", 1)
        connection.execute(
            "INSERT INTO health.followup_item (item_id, origin, document_id, exam_key, status, "
            "override_every, override_unit, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (item_id) DO UPDATE SET "
            "status = excluded.status, override_every = excluded.override_every, "
            "override_unit = excluded.override_unit, updated_at = now()",
            (UUID(hex=identifier), origin, document, exam_key, status, every, unit, stamp, stamp),
        )

    def delete_followup(self, identifier: str) -> bool | None:
        """Remove an item the owner added; None when missing, False for request-derived items."""
        if _uuid(identifier) is None:
            return None
        with self._pool.transaction(write=True, lock="clinical") as connection:
            item = self._followup_item(connection, identifier)
            if item is None:
                return None
            if "document_id" in item:
                return False
            connection.execute(
                "DELETE FROM health.followup_item WHERE item_id = %s", (UUID(hex=identifier),)
            )
        return True

    # ----------------------------------------------------------------- reminder and calendar

    def save_reminder(self, fields: dict) -> dict:
        _require(isinstance(fields, dict) and fields.keys() == _REMINDER_FIELDS)
        next_date = _day(fields["next_date"], optional=False)
        interval = _whole(fields["interval_days"], 1, optional=True)
        _require(interval is None or interval <= 3660)
        with self._pool.transaction(write=True, lock="clinical") as connection:
            prior = self._reminder(connection)
            if prior and all(prior[field] == value for field, value in fields.items()):
                return fields
            stamp = _stamp(self._now())
            data = {
                **fields,
                "timestamp": stamp,
                "sequence": prior["sequence"] + 1 if prior else 0,
                "uid": prior["uid"] if prior else uuid4().hex,
            }
            connection.execute(
                "INSERT INTO health.reminder (slot, next_date, interval_days, sequence, uid, "
                "stamped_at) VALUES (true, %s, %s, %s, %s, %s) ON CONFLICT (slot) DO UPDATE SET "
                "next_date = excluded.next_date, interval_days = excluded.interval_days, "
                "sequence = excluded.sequence, uid = excluded.uid, "
                "stamped_at = excluded.stamped_at",
                (
                    next_date,
                    interval,
                    data["sequence"],
                    UUID(hex=data["uid"]),
                    datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=UTC),
                ),
            )
        return fields

    def delete_reminder(self) -> None:
        with self._pool.transaction(write=True, lock="clinical") as connection:
            connection.execute("DELETE FROM health.reminder")

    # ----------------------------------------------------------------- exam plans (EXAMS-05)

    @staticmethod
    def _exam_plans(connection: psycopg.Connection) -> dict[str, dict]:
        """``health.exam_plan`` (0012) as the SQLite store's payloads, by exam key in key order.

        Sorted here rather than by the database, whose collation may order ``_`` differently.
        """
        plans = {}
        for exam_key, mode, every, unit, source, target, set_on, evidence in connection.execute(
            "SELECT exam_key, mode, every, unit, interval_source, target_date, set_on, evidence "
            "FROM health.exam_plan"
        ):
            plans[exam_key] = _exam_plan_payload(
                {
                    "mode": mode,
                    "every": every,
                    "unit": unit,
                    "interval_source": source,
                    "target_date": _iso(target),
                    "set_on": set_on.isoformat(),
                    "evidence": evidence,
                }
            )
        return dict(sorted(plans.items()))

    def exam_plans(self) -> dict[str, dict]:
        """Every exam plan the owner saved, as ``personal_clinical.ClinicalStore.exam_plans``."""
        with self._pool.transaction(snapshot=True) as connection:
            return self._exam_plans(connection)

    def save_exam_plan(self, exam_key: str, plan: dict) -> dict:
        """Check and upsert one exam plan, as the SQLite store (6.2).

        The shared validator mirrors every CHECK of 0012 and answers 422 before anything is
        written (9.1 M2). A replaced plan keeps its ``created_at``; ``updated_at`` moves.
        """
        fields = _exam_plan_fields(exam_key, plan)
        target = fields["target_date"]
        evidence = fields["evidence"]
        with self._pool.transaction(write=True, lock="clinical") as connection:
            connection.execute(
                "INSERT INTO health.exam_plan (exam_key, mode, every, unit, interval_source, "
                "target_date, set_on, evidence) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (exam_key) DO UPDATE SET mode = excluded.mode, "
                "every = excluded.every, unit = excluded.unit, "
                "interval_source = excluded.interval_source, "
                "target_date = excluded.target_date, set_on = excluded.set_on, "
                "evidence = excluded.evidence, updated_at = now()",
                (
                    exam_key,
                    fields["mode"],
                    fields["every"],
                    fields["unit"],
                    fields["interval_source"],
                    None if target is None else date.fromisoformat(target),
                    date.fromisoformat(fields["set_on"]),
                    None if evidence is None else _json(evidence),
                ),
            )
        return _exam_plan_payload(fields)

    def delete_exam_plan(self, exam_key: str) -> bool:
        """Remove the owner's plan for one exam; False when there was none (6.2)."""
        if not isinstance(exam_key, str) or _EXAM_KEY.fullmatch(exam_key) is None:
            return False
        with self._pool.transaction(write=True, lock="clinical") as connection:
            deleted = connection.execute(
                "DELETE FROM health.exam_plan WHERE exam_key = %s", (exam_key,)
            )
            return deleted.rowcount == 1

    @staticmethod
    def _saved_events(connection: psycopg.Connection) -> dict[str, dict]:
        saved = {}
        for (
            uid,
            start,
            every,
            unit,
            source,
            anchor_day,
            cancelled,
            sequence,
            stamped_at,
        ) in connection.execute(
            "SELECT uid, start_date, every, unit, source, anchor_day, cancelled, sequence, "
            "stamped_at FROM health.calendar_event"
        ):
            event = {"start": start.isoformat(), "every": every, "unit": unit, "source": source}
            if anchor_day is not None:
                event["anchor_day"] = anchor_day
            if cancelled:
                event["cancelled"] = True
            saved[uid.hex] = _stored(
                {"event": event, "sequence": sequence, "timestamp": _stamp(stamped_at)}
            )
        return saved

    def _calendar_events(
        self,
        connection: psycopg.Connection,
        exam_keys: dict | None = None,
        dates: list | None = None,
    ) -> list[dict]:
        """Keep one calendar entry per exam with a repeat interval, and bump it when it changes.

        As ``personal_clinical.ClinicalStore._calendar_events``: the precedence of
        PANEL_EXAM_PLANNING.md 3.2 through the shared ``_planned_events``. `exam_keys`, when
        given, is filled with the exam key of each wanted entry by uid (CAL-01), and `dates`
        with the typed dates (EXAMS-05); neither changes anything else.
        """
        now = self._now()
        documents = [
            {"id": identifier, **entry} for identifier, entry in self._documents(connection).items()
        ]
        results = self._results(connection)
        plan = self._plan(connection, documents, results)
        planned, typed = _planned_events(
            plan, self._exam_plans(connection), _latest_results(results), now.date()
        )
        wanted = {}
        for exam_key, event in planned.items():
            uid = self._calendar_uid(exam_key)
            if exam_keys is not None:
                exam_keys[uid] = exam_key
            wanted[uid] = event
        if dates is not None:
            dates.extend(typed)
        saved = self._saved_events(connection)
        stamp = _stamp(now)
        events = []
        for uid in sorted(wanted.keys() | saved.keys()):
            prior = saved.get(uid)
            event = wanted.get(uid) or (prior and {**prior["event"], "cancelled": True})
            if prior is None or prior["event"] != event:
                state = {
                    "event": event,
                    "sequence": prior["sequence"] + 1 if prior else 0,
                    "timestamp": stamp,
                }
                self._save_event(connection, uid, state)
            else:
                state = prior
            events.append({"uid": uid, **state})
        return events

    @staticmethod
    def _save_event(connection: psycopg.Connection, uid: str, state: dict) -> None:
        event = state["event"]
        _require(clinical_exams.valid_interval(event["every"], event["unit"]))
        _require(event["source"] in {"owner", "document"})
        start = _day(event["start"], optional=False)
        anchor = event.get("anchor_day")
        if anchor is not None:
            _require(event["unit"] in {"months", "years"} and type(anchor) is int)
            _require(29 <= anchor <= 31 and anchor > start.day)
        connection.execute(
            "INSERT INTO health.calendar_event (uid, start_date, every, unit, source, anchor_day, "
            "cancelled, sequence, stamped_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (uid) DO UPDATE SET start_date = excluded.start_date, "
            "every = excluded.every, unit = excluded.unit, source = excluded.source, "
            "anchor_day = excluded.anchor_day, cancelled = excluded.cancelled, "
            "sequence = excluded.sequence, stamped_at = excluded.stamped_at",
            (
                UUID(hex=uid),
                start,
                event["every"],
                event["unit"],
                event["source"],
                anchor,
                bool(event.get("cancelled")),
                state["sequence"],
                datetime.strptime(state["timestamp"], STAMP_FORMAT).replace(tzinfo=UTC),
            ),
        )

    def calendar_events(self) -> dict:
        """Today's reminder and checklist calendar entries as data, as the SQLite store (CAL-01).

        Read and stamped exactly as `calendar` does, in the same transaction.
        """
        exam_keys: dict[str, str] = {}
        dates: list[dict] = []
        with self._pool.transaction(write=True, lock="clinical") as connection:
            reminder = self._reminder(connection)
            events = self._calendar_events(connection, exam_keys, dates)
        return calendar_data(reminder, events, exam_keys, dates)

    def calendar(self) -> str | None:
        """The appointment reminder and every repeating checklist exam, as one calendar file."""
        with self._pool.transaction(write=True, lock="clinical") as connection:
            reminder = self._reminder(connection)
            events = self._calendar_events(connection)
        if reminder is None and not events:
            return None
        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Personal Health//Appointment Reminder//EN",
            "CALSCALE:GREGORIAN",
        ]
        if reminder is not None:
            start = reminder["next_date"].replace("-", "")
            lines += [
                "BEGIN:VEVENT",
                f"UID:{reminder['uid']}@personal-health",
                f"DTSTAMP:{reminder['timestamp']}",
                f"SEQUENCE:{reminder['sequence']}",
                f"DTSTART;VALUE=DATE:{start}",
                "SUMMARY:Appointment reminder",
                "CLASS:PRIVATE",
                "TRANSP:TRANSPARENT",
            ]
            if reminder["interval_days"] is not None:
                lines.append(f"RRULE:FREQ=DAILY;INTERVAL={reminder['interval_days']}")
            lines += _alarm("Appointment reminder")
        for event in events:
            lines += _item_event(event)
        lines += ["END:VCALENDAR", ""]
        return "\r\n".join(map(fold_line, lines))

    # ----------------------------------------------------------------- migration (CONT-13b)

    def import_all(self, export: dict, *, dry_run: bool = False) -> dict[str, int]:
        """Write the SQLite store's ``export_all()`` into an empty store (CONTAINER_PLATFORM 9.1).

        One transaction under the clinical lock. Kept as they were: document, result, send and
        reminder identifiers; insertion order (``created_at`` a microsecond apart in the SQLite
        ``rowid`` order); the document bytes, re-sealed under this store's key; reviews,
        cross-check records, AI drafts, checklist statuses and intervals, the send log with its
        outcomes, the reminder's uid, sequence and stamp, the calendar entries' sequences and
        stamps, and the exam plans. Re-issued, as every write of this store would: the derived
        identifiers of checklist items and calendar entries (keyed under this store's identity
        key). Not carried: derived rows no stored document or known exam produces any more
        (``followup_orphans``, ``calendar_orphans``; no read shows them). A send already in the
        log (kept by a reset, D4) is left as it is (``egress_kept``).

        Every row is checked first with the store's own validators. An AI draft that breaks a
        ``model_draft`` rule is left out and counted (``drafts_dropped``, ``dropped_draft_*``)
        without refusing its document; an older-shaped one is converted (``drafts_converted``,
        :func:`_import_drafts`). With ``dry_run`` nothing is written and the counts, ``refused``
        included, are returned. Otherwise raises
        ``ValueError("records_refused")`` when any row is refused and
        ``ValueError("target_not_empty")`` when a clinical table already holds a row. Returns
        counts only; no exception text holds a value.
        """
        prepared, counts = self._import_rows(export)
        if dry_run:
            return dict(counts)
        if counts["refused"]:
            raise ValueError("records_refused")
        from .maintenance import remaining_rows

        with self._pool.transaction(write=True, lock="clinical") as connection:
            if remaining_rows(connection, ["clinical"]):
                raise ValueError("target_not_empty")
            self._write_import(connection, prepared, counts)
        return dict(counts)

    def _import_rows(self, export: dict) -> tuple[dict[str, list], Counter]:
        """Validate every exported row and build its table rows; refusals are counted.

        Each refusal also counts its reason (``import_refusals``): the check that failed, as
        ``refused_<table>_<reason>``. Codes only, never a value.
        """
        counts: Counter = Counter(refused=0)
        prepared: dict[str, list] = {
            "documents": [], "results": [], "followup": [], "egress": [], "reminder": [],
            "calendar": [], "plans": [],
        }  # fmt: skip
        refusals = _IMPORT_REFUSALS
        styles: dict[str, str | None] = {}
        # Documents read by Tesseract: their typed results are read with no style (review I1).
        by_hand: set[str] = set()
        content_keys: set[bytes] = set()
        for row in export.get("documents", []):
            try:
                built = self._import_document(row)
                with step("content_duplicate", refusals):
                    _require(built["content_key"] not in content_keys)
            except Refused as refused:
                refuse(counts, "document", refused.reason)
                continue
            except refusals:
                refuse(counts, "document", "row_invalid")
                continue
            content_keys.add(built["content_key"])
            styles[row["id"]] = clinical_exams.review_number_style(row["fields"].get("_review"))
            if panel_crosscheck.by_hand_review(row["fields"].get("_review")):
                by_hand.add(row["id"])
            prepared["documents"].append(built)
            counts["clinical_document"] += 1
            counts["content_bytes"] += len(row["content"])
            counts["document_review"] += built["review"] is not None
            if built["crosscheck"] is not None:
                counts["document_crosscheck"] += 1
                counts["crosscheck_item"] += len(built["crosscheck"][1])
            counts["model_draft"] += len(built["drafts"])
            dropped = built.get("dropped_drafts") or {}
            counts["drafts_dropped"] += sum(dropped.values())
            counts["drafts_converted"] += built.get("converted_drafts", 0)
            for reason, number in dropped.items():
                counts[dropped_key("draft", reason)] += number
        matches: set[tuple] = set()
        for row in export.get("results", []):
            try:
                with step("id_invalid", refusals):
                    identifier = _uuid(row["id"])
                    _require(identifier is not None)
                with step("fields_invalid", refusals):
                    fields = row["fields"]
                    document = fields.get("document_id")
                # A result of a refused (or unknown) document goes with it.
                with step("document_refused", refusals):
                    _require(document is None or document in styles)
                with step("fields_invalid", refusals):
                    # A result typed from "Enter by hand" keeps the derived numbers `save_entry`
                    # gives it: no number style, as `_style_neutral` reads it (review I1).
                    neutral = document in by_hand and _typed_place(fields) is not None
                    values = _result_row(fields, None if neutral else styles.get(document))
                    # lab_result_identity and lab_result_document_match, before any write.
                    identity = ("identity", values[9], *values[:2], *values[3:6], values[10])
                    match = None if values[9] is None else ("match", values[9], values[11])
                    keys = {identity} if match is None else {identity, match}
                with step("identity_duplicate", refusals):
                    _require(identity not in matches)
                with step("match_duplicate", refusals):
                    _require(match is None or match not in matches)
            except Refused as refused:
                refuse(counts, "result", refused.reason)
                continue
            except refusals:
                refuse(counts, "result", "row_invalid")
                continue
            matches |= keys
            prepared["results"].append((identifier, *values))
            counts["lab_result"] += 1
        derived: set[tuple] = set()
        for row in export.get("followup", []):
            try:
                built = self._import_followup(row, styles)
            except Refused as refused:
                refuse(counts, "followup", refused.reason)
                continue
            except refusals:
                refuse(counts, "followup", "row_invalid")
                continue
            if built is None:
                counts["followup_orphans"] += 1
                continue
            if built[1] != "owner":
                # followup_item_document_exam_key: one row per document and exam.
                pair = (built[2], built[3])
                if pair in derived:
                    refuse(counts, "followup", "document_exam_duplicate")
                    continue
                derived.add(pair)
            prepared["followup"].append(built)
            counts["followup_item"] += 1
        for row in export.get("egress", []):
            try:
                log, completion = self._import_egress(row)
            except Refused as refused:
                refuse(counts, "egress", refused.reason)
                continue
            except refusals:
                refuse(counts, "egress", "row_invalid")
                continue
            prepared["egress"].append((log, completion))
            counts["egress_log"] += 1
            counts["egress_completion"] += completion is not None
        for row in export.get("reminder", [])[:1]:
            try:
                prepared["reminder"].append(self._import_reminder(row))
            except Refused as refused:
                refuse(counts, "reminder", refused.reason)
                continue
            except refusals:
                refuse(counts, "reminder", "row_invalid")
                continue
            counts["reminder"] += 1
        # One reminder at most (the slot); SQLite never keeps two.
        for _ in range(max(0, len(export.get("reminder", [])) - 1)):
            refuse(counts, "reminder", "extra_row")
        uids: set[str] = set()
        for row in export.get("calendar_events", []):
            exam_key = row.get("exam_key")
            if not isinstance(exam_key, str):
                counts["calendar_orphans"] += 1
                continue
            uid = self._calendar_uid(exam_key)
            try:
                with step("uid_duplicate", refusals):
                    _require(uid not in uids)
                with step("state_invalid", refusals):
                    state = row["state"]
                    _require(isinstance(state, dict) and isinstance(state.get("event"), dict))
                    _require(type(state.get("sequence")) is int and state["sequence"] >= 0)
                    _require(isinstance(state.get("timestamp"), str))
                    datetime.strptime(state["timestamp"], STAMP_FORMAT)
                with step("event_invalid", refusals):
                    event = state["event"]
                    _require(
                        event.keys()
                        <= {"start", "every", "unit", "source", "anchor_day", "cancelled"}
                    )
                    _require(event.get("cancelled", True) is True)
                    # The checks of _save_event, so a dry run finds what the write would refuse.
                    _require(clinical_exams.valid_interval(event["every"], event["unit"]))
                    _require(event["source"] in {"owner", "document"})
                    start = _day(event["start"], optional=False)
                    anchor = event.get("anchor_day")
                    if anchor is not None:
                        _require(event["unit"] in {"months", "years"} and type(anchor) is int)
                        _require(29 <= anchor <= 31 and anchor > start.day)
            except Refused as refused:
                refuse(counts, "calendar", refused.reason)
                continue
            except refusals:
                refuse(counts, "calendar", "row_invalid")
                continue
            uids.add(uid)
            prepared["calendar"].append((uid, state))
            counts["calendar_event"] += 1
        for row in export.get("exam_plan", []):
            try:
                with step("fields_invalid", refusals):
                    exam_key = row["exam_key"]
                    fields = {
                        key: value for key, value in row["fields"].items() if key != "exam_key"
                    }
                with step("plan_invalid", refusals):
                    plan = _exam_plan_fields(exam_key, fields)
            except Refused as refused:
                refuse(counts, "exam_plan", refused.reason)
                continue
            except refusals:
                refuse(counts, "exam_plan", "row_invalid")
                continue
            prepared["plans"].append((exam_key, plan))
            counts["exam_plan"] += 1
        return prepared, counts

    def _import_document(self, row: dict) -> dict:
        refusals = _IMPORT_REFUSALS
        with step("id_invalid", refusals):
            identifier = _uuid(row["id"])
            _require(identifier is not None)
        with step("fields_invalid", refusals):
            content = row["content"]
            fields = row["fields"]
            _require(isinstance(fields, dict))
            stored = {
                key: value
                for key, value in fields.items()
                if key not in ("_crosscheck", "_model_drafts")
            }
        with step("document_row_invalid", refusals):
            document = _document_row(stored, content)
            content_key = self._content_key(content)
        with step("review_invalid", refusals):
            review = _review_rows(fields["_review"]) if "_review" in fields else None
        built = {
            "id": identifier,
            "document": document,
            "review": review,
            "crosscheck": None,
            "drafts": [],
            "content": bytes(content),
            "content_key": content_key,
        }
        if fields.get("_crosscheck") is not None:
            with step("crosscheck_invalid", refusals):
                record = _without_nul(fields["_crosscheck"])
                built["crosscheck"] = (
                    _record_row(record),
                    _item_rows(record["items"], record["unrecognised"], _rule(record)),
                )
        if fields.get("_model_drafts"):
            # A draft that breaks a rule is left out and counted, not the document (CUTOVER-FIX-2).
            drafts = _import_drafts(fields["_model_drafts"])
            built["drafts"], built["dropped_drafts"] = drafts.rows, drafts.dropped
            built["converted_drafts"] = drafts.converted
        return built

    def _import_followup(self, row: dict, documents: dict) -> tuple | None:
        refusals = _IMPORT_REFUSALS
        with step("fields_invalid", refusals):
            fields = _without_nul(row["fields"])
            _require(isinstance(fields, dict))
        with step("id_invalid", refusals):
            identifier = _uuid(row["id"])
        if row.get("origin") == "owner":
            with step("id_invalid", refusals):
                _require(identifier is not None)
            with step("fields_invalid", refusals):
                _require(fields.keys() <= _FOLLOWUP_FIELDS)
            with step("status_invalid", refusals):
                _require(fields.get("status") in FOLLOWUP_STATUSES)
            with step("text_invalid", refusals):
                label = _text(fields.get("label"), 160)
                note = _text(fields.get("note"), 600, optional=True)
            return (identifier, "owner", None, None, fields["status"], None, None, label, note)
        if row.get("origin") not in ("request", "review-request"):
            return None
        document = row.get("document_id")
        with step("document_invalid", refusals):
            known = document in documents
        if not known:
            return None
        exam_key = row.get("exam_key")
        with step("exam_key_invalid", refusals):
            _require((row["origin"] == "request") == isinstance(exam_key, str))
        with step("fields_invalid", refusals):
            _require(fields.keys() <= {"status", "override"})
        with step("status_invalid", refusals):
            status = fields.get("status", "recommended")
            _require(status in FOLLOWUP_STATUSES)
        every = unit = None
        if fields.get("override") is not None:
            with step("override_invalid", refusals):
                interval = fields["override"]
                _require(exam_key is not None)
                _require(isinstance(interval, dict) and interval.keys() == {"every", "unit"})
                _require(clinical_exams.valid_interval(interval["every"], interval["unit"]))
                every, unit = interval["every"], interval["unit"]
        with step("document_invalid", refusals):
            item = UUID(hex=self._followup_id(document, exam_key or "review-request"))
            owner = UUID(hex=document)
        return (item, row["origin"], owner, exam_key, status, every, unit, None, None)

    @staticmethod
    def _import_egress(row: dict) -> tuple:
        refusals = _IMPORT_REFUSALS
        with step("id_invalid", refusals):
            identifier = _uuid(row["id"])
            _require(identifier is not None)
        with step("fields_invalid", refusals):
            fields = _without_nul(row["fields"])
            _require(isinstance(fields, dict))
        with step("document_invalid", refusals):
            document = _uuid(fields.get("document_id"))
            _require(document is not None)
        with step("pages_invalid", refusals):
            pages = fields.get("pages")
            _require(isinstance(pages, list) and pages)
            for page in pages:
                _require(type(page) is int and page >= 1)
            _require(fields.get("page_count") == len(pages))
        with step("provider_invalid", refusals):
            provider = fields.get("provider")
            _require(isinstance(provider, dict))
            policy = _json(provider)
        with step("title_invalid", refusals):
            title = fields.get("title", "")
            _require(isinstance(title, str) and len(title) <= 160)
        with step("at_invalid", refusals):
            started = _instant(fields.get("at"))
        with step("model_invalid", refusals):
            model = _text(fields.get("model"), 200)
        with step("page_hashes_invalid", refusals):
            hashes = _page_hashes(fields.get("page_sha256"), len(pages))
        log = (
            identifier,
            started,
            document,
            len(pages),
            pages,
            title or None,
            model,
            policy,
            hashes,
        )
        status = fields.get("status", "started")
        if status == "started":
            return log, None
        with step("completion_invalid", refusals):
            # As finish_egress: a status that is not a reason code is closed as "failed".
            if not isinstance(status, str) or not _STATUS_CODE.fullmatch(status):
                status = FAILED
            requests = fields.get("requests", 0)
            if type(requests) is not int or requests < 0:
                requests = 0
            counts = fields.get("counts")
            if status != "completed" or not isinstance(counts, dict):
                counts = None
            outcomes = None if counts is None else _json(counts)
        # The SQLite log kept no finishing time; the send's start stands in for it.
        return log, (identifier, started, requests, status, model, outcomes)

    @staticmethod
    def _import_reminder(row: dict) -> tuple:
        refusals = _IMPORT_REFUSALS
        with step("fields_invalid", refusals):
            fields = row["fields"]
            _require(isinstance(fields, dict))
            _require(fields.keys() == {*_REMINDER_FIELDS, "timestamp", "sequence", "uid"})
        with step("interval_invalid", refusals):
            interval = _whole(fields["interval_days"], 1, optional=True)
            _require(interval is None or interval <= 3660)
        with step("uid_invalid", refusals):
            uid = _uuid(fields["uid"])
            _require(uid is not None)
        with step("timestamp_invalid", refusals):
            stamped = datetime.strptime(fields["timestamp"], STAMP_FORMAT).replace(tzinfo=UTC)
            _require(_stamp(stamped) == fields["timestamp"])
        with step("next_date_invalid", refusals):
            next_date = _day(fields["next_date"], optional=False)
        with step("sequence_invalid", refusals):
            sequence = _whole(fields["sequence"])
        return (next_date, interval, sequence, uid, stamped)

    def _write_import(
        self, connection: psycopg.Connection, prepared: dict, counts: Counter
    ) -> None:
        documents = prepared["documents"]
        stamps = self._stamps(connection, "clinical_document", len(documents))
        for built, stamp in zip(documents, stamps, strict=True):
            document, identifier = built["document"], built["id"]
            connection.execute(
                "INSERT INTO health.clinical_document (document_id, category, title, "
                "document_date, filename, media_type, note, date_source, byte_size, content_key, "
                "created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    identifier,
                    document["category"],
                    document["title"],
                    document["date"],
                    document["filename"],
                    document["media_type"],
                    document["note"],
                    document["date_source"],
                    len(built["content"]),
                    built["content_key"],
                    stamp,
                    stamp,
                ),
            )
            connection.execute(
                "INSERT INTO health.clinical_document_content (document_id, content_enc) "
                "VALUES (%s, %s)",
                (identifier, self._seal(built["content"], identifier.hex)),
            )
            if built["review"] is not None:
                self._insert_review(connection, identifier, built["review"])
            if built["crosscheck"] is not None:
                header, items = built["crosscheck"]
                self._write_crosscheck(connection, identifier, header, items, built["drafts"])
            elif built["drafts"]:
                self._write_drafts(connection, identifier, built["drafts"])
        results = prepared["results"]
        stamps = self._stamps(connection, "lab_result", len(results))
        for row, stamp in zip(results, stamps, strict=True):
            if connection.execute(_INSERT_RESULT, (*row, stamp)).rowcount != 1:
                raise ValueError("records_refused")
        followup = prepared["followup"]
        stamps = self._stamps(connection, "followup_item", len(followup))
        for row, stamp in zip(followup, stamps, strict=True):
            item, origin, document, exam_key, status, every, unit, label, note = row
            connection.execute(
                "INSERT INTO health.followup_item (item_id, origin, document_id, exam_key, "
                "status, override_every, override_unit, label, note, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (item, origin, document, exam_key, status, every, unit, label, note, stamp, stamp),
            )
        for log, completion in prepared["egress"]:
            inserted = connection.execute(
                "INSERT INTO health.egress_log (egress_id, started_at, document_id, page_count, "
                "pages, document_title, model, provider_policy, page_sha256) "
                "VALUES (%s, %s, %s, %s, %s::integer[], %s, %s, %s, %s::text[]) "
                "ON CONFLICT (egress_id) DO NOTHING",
                log,
            ).rowcount
            if not inserted:
                counts["egress_kept"] += 1
                counts["egress_log"] -= 1
                counts["egress_completion"] -= completion is not None
                continue
            if completion is not None:
                connection.execute(
                    "INSERT INTO health.egress_completion (egress_id, finished_at, requests, "
                    "status, model, counts) VALUES (%s, %s, %s, %s, %s, %s)",
                    completion,
                )
        for next_date, interval, sequence, uid, stamped in prepared["reminder"]:
            connection.execute(
                "INSERT INTO health.reminder (slot, next_date, interval_days, sequence, uid, "
                "stamped_at) VALUES (true, %s, %s, %s, %s, %s)",
                (next_date, interval, sequence, uid, stamped),
            )
        for uid, state in prepared["calendar"]:
            self._save_event(connection, uid, state)
        for exam_key, fields in prepared["plans"]:
            target, evidence = fields["target_date"], fields["evidence"]
            connection.execute(
                "INSERT INTO health.exam_plan (exam_key, mode, every, unit, interval_source, "
                "target_date, set_on, evidence) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    exam_key,
                    fields["mode"],
                    fields["every"],
                    fields["unit"],
                    fields["interval_source"],
                    None if target is None else date.fromisoformat(target),
                    date.fromisoformat(fields["set_on"]),
                    None if evidence is None else _json(evidence),
                ),
            )

    @staticmethod
    def _write_drafts(connection: psycopg.Connection, document: UUID, drafts: list[tuple]) -> None:
        """AI drafts of a document without a cross-check record (not written by this store)."""
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO health.model_draft (document_id, ordinal, source_page, outcome, "
                "exam_key, name, value_text, unit, reference_range, printed_name, "
                "printed_section, name_mapping, printed_flag, match_key) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(document, *row) for row in drafts],
            )
