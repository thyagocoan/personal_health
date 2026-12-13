"""Local owner records and a calendar reminder, encrypted with the sync profile key."""

import asyncio
import json
import re
import secrets
import sqlite3
import unicodedata
from base64 import b64decode
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, date, datetime
from functools import partial
from hashlib import sha256
from hmac import digest
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from . import clinical_exams, exam_plan, openrouter_client, panel_crosscheck
from .owner_request import (
    MAX_FIELDS_BYTES,
    calendar_date,
    clean_text,
    media_type,
    owner_only,
    parse_fields,
    read_body,
    read_fields,
)

# One cap for every stored document; the PDF extractor and the OCR script use the same value.
MAX_DOCUMENT_BYTES = clinical_exams.MAX_PDF_BYTES
DOCUMENT_CATEGORIES = {"lab", "request", "prescription", "imaging", "other"}
_FILE_TYPES = {
    "application/pdf": (b"%PDF-", "pdf"),
    "image/jpeg": (b"\xff\xd8\xff", "jpg"),
    "image/png": (b"\x89PNG\r\n\x1a\n", "png"),
}
_ID_PATTERN = re.compile(r"[a-f0-9]{32}")
FOLLOWUP_STATUSES = {"recommended", "requested", "discuss", "completed"}
_KEEP = object()
_ENTRY_QUERIES = {
    "followup": "SELECT id, data FROM followup",
    "calendar_events": "SELECT id, data FROM calendar_events",
    "exam_plan": "SELECT id, data FROM exam_plan",
}
_FREQUENCIES = {"days": "DAILY", "weeks": "WEEKLY", "months": "MONTHLY", "years": "YEARLY"}
# Calendar entries name no exam: the summary is the same generic text for every item.
_ITEM_SUMMARY = "Test checklist reminder"
# Where a document date came from; see _date_source and ClinicalStore.record_crosscheck.
DATE_OWNER = "owner"
DATE_CROSSCHECK = "crosscheck-agreed"
# A date the folder import took from the report's own printed collection date.
DATE_EXTRACTED = "extracted"
# Machine-set dates that an agreed cross-check may replace; an owner date never is.
_MACHINE_DATES = {DATE_CROSSCHECK, DATE_EXTRACTED}
# RFC 5545 section 3.1: content lines longer than 75 octets are folded.
_ICS_LINE_OCTETS = 75
_REJECTED = "Invalid clinical record fields"
# Approving a by-hand row (OCR_AGREEMENT 6, F-m11): the signed-off text, verbatim.
BY_HAND_REFUSAL = (
    "This row was read from a scanned page and was not saved by the two-reading check. Enter "
    "the value by hand from the report."
)
# Refusals of a result typed from "Enter by hand" (D1, review M1, CR7): stable `detail` codes;
# Medical records shows its own sentence for each.
# 422: no by-hand row for that exam on that page of that report.
BY_HAND_LINK_MISSING = "by_hand_link_missing"
# 409: every by-hand row for that exam and page already has a typed result.
BY_HAND_ALREADY_ENTERED = "by_hand_entered"
# 409: a result of that report already has the same name, value, unit and page.
BY_HAND_KEY_TAKEN = "by_hand_key_taken"
# 422: the typed name names another known test than the row's (HS M2a, CR3).
BY_HAND_NAME_MISMATCH = "by_hand_name_mismatch"
# The 403 detail of a cross-check refused while "Stop all sharing" holds (security M-1); the
# Blood panels page shows its own text for it.
SHARING_STOPPED_DETAIL = "sharing_stopped"
# The 403 detail of a cross-check whose retry was not sent because "Stop all sharing" was
# turned on after the first send (HS-BATCH-3 m2); the first send is in the send log.
SHARING_STOPPED_DURING_DETAIL = "sharing_stopped_during"
# The 409 detail of a cross-check whose stored review changed to another rule while it ran.
# The pages were already sent (HS-BATCH-3 m4); the page matches on the first five words.
REVIEW_CHANGED_DETAIL = (
    "This report was read again while the check ran, so nothing was saved. The pages had "
    "already been sent to OpenRouter; the send is listed under Sent off this PC. Run the check "
    "again."
)

# Exam plans (PANEL_EXAM_PLANNING.md 6.1 and 6.2, EXAMS-05). Both stores validate with
# `_exam_plan_fields` and answer with `_exam_plan_payload`, so their payloads are the same.
#: The fields of one stored exam plan, in payload order.
EXAM_PLAN_FIELDS = ("mode", "every", "unit", "interval_source", "target_date", "set_on", "evidence")
#: The closed and complete set of keys of an evidence snapshot (6.1).
EVIDENCE_FIELDS = frozenset(
    {
        "mention_id",
        "canonical_key",
        "title",
        "journal",
        "year",
        "study_type",
        "is_preprint",
        "quote",
        "interval_as_printed",
        "every_low",
        "every_high",
        "unit",
        "population",
        "population_span",
        "basis",
        "model",
        "extractor",
        "extracted_at",
    }
)
#: The AI's population categories of a mention (5.3).
EVIDENCE_POPULATIONS = frozenset(
    {
        "general_adults",
        "children_or_adolescents",
        "older_adults",
        "pregnancy",
        "people_with_a_condition",
        "people_on_a_treatment",
        "not_stated",
    }
)
EVIDENCE_BASES = frozenset({"abstract", "full_text"})
#: exam_plan_evidence_check: octet_length(evidence::text) <= 4096.
MAX_EVIDENCE_BYTES = 4096
#: A typed date lies from the day it is typed up to this many years after it (5.7).
DATE_PLAN_YEARS = 5
_EXAM_KEY = re.compile(r"[a-z0-9_]{1,64}")
# normalise.canonical_key: pmid:, doi:, or ppr:<server>:<doi> for a preprint. Trial registry
# records (nct:) are never sent for extraction (A-7), so they have no mentions.
_CANONICAL_KEY = re.compile(
    r"(?:pmid:[1-9][0-9]{0,11}|doi:10\.\S{1,250}|ppr:[a-z0-9_-]{1,32}:10\.\S{1,250})"
)
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
_EXTRACTOR = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_INTERVAL_LIMITS_TEXT = "Use 1 to 730 days, 1 to 104 weeks, 1 to 60 months or 1 to 5 years"
_OUTSIDE_MENTION = (
    "Choose a number within the interval the publication mentions, or type your own interval"
)
_DATE_WINDOW = "Type a date from today up to 5 years ahead"
_UNKNOWN_EXAM = "Unknown exam"


class ClinicalRecordRejected(HTTPException, ValueError):
    """A record that breaks a rule of the clinical record, refused before anything is written.

    Both stores raise it (the PostgreSQL store for every database CHECK it mirrors, 9.1 M2;
    both for an exam plan, 6.2). The route answers 422 with a fixed message; scripts catch it as
    a ``ValueError``. No message here includes a value.
    """

    def __init__(self, detail: str = _REJECTED):
        super().__init__(422, detail)


def _check(condition: object, detail: str = _REJECTED) -> None:
    if not condition:
        raise ClinicalRecordRejected(detail)


def _plan_day(value: object) -> date:
    day = exam_plan.as_date(value)
    _check(day is not None and day >= clinical_exams.EARLIEST_DATE)
    return day


def _snapshot_text(value: object, maximum: int, *, minimum: int = 1, optional: bool = False):
    """A string of `minimum` to `maximum` characters, without control characters, or None.

    Control characters are refused, not removed, so the snapshot both stores keep is the one
    given, and its length as PostgreSQL prints ``jsonb`` is the length worked out here.
    """
    if value is None:
        _check(optional)
        return None
    _check(isinstance(value, str) and minimum <= len(value) <= maximum)
    _check(not any(unicodedata.category(character) == "Cc" for character in value))
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ClinicalRecordRejected() from None
    return value


def _evidence_size(evidence: dict) -> int:
    """``octet_length(evidence::text)``: PostgreSQL prints jsonb with ", " and ": "."""
    text = json.dumps(evidence, ensure_ascii=False, separators=(", ", ": "))
    return len(text.encode())


def _evidence_fields(evidence: object, every: int, unit: str) -> dict:
    """Check an evidence snapshot (6.1) and the interval chosen from it; keys sorted."""
    _check(isinstance(evidence, dict) and all(isinstance(key, str) for key in evidence))
    _check(evidence.keys() == EVIDENCE_FIELDS)
    mention = _snapshot_text(evidence["mention_id"], 36, minimum=36)
    try:
        _check(str(UUID(mention)) == mention)
    except ValueError:
        raise ClinicalRecordRejected() from None
    _check(_CANONICAL_KEY.fullmatch(_snapshot_text(evidence["canonical_key"], 300)))
    _snapshot_text(evidence["title"], 300)
    _snapshot_text(evidence["journal"], 200, optional=True)
    year = evidence["year"]
    _check(year is None or (type(year) is int and 1800 <= year <= 9999))
    types = evidence["study_type"]
    _check(isinstance(types, list) and len(types) <= 16)
    for kind in types:
        _snapshot_text(kind, 64)
    _check(type(evidence["is_preprint"]) is bool)
    quote = _snapshot_text(evidence["quote"], 600, minimum=20)
    printed = _snapshot_text(evidence["interval_as_printed"], 64)
    _check(printed in quote)
    low, high, mentioned = evidence["every_low"], evidence["every_high"], evidence["unit"]
    _check(clinical_exams.valid_interval(low, mentioned))
    _check(high is None or (clinical_exams.valid_interval(high, mentioned) and high > low))
    population = evidence["population"]
    _check(population in EVIDENCE_POPULATIONS)
    # ER1: a population other than "not stated" comes with the words that name it.
    _snapshot_text(evidence["population_span"], 200, optional=population == "not_stated")
    _check(evidence["basis"] in EVIDENCE_BASES)
    _check(_MODEL_NAME.fullmatch(_snapshot_text(evidence["model"], 128)))
    _check(_EXTRACTOR.fullmatch(_snapshot_text(evidence["extractor"], 32)))
    extracted = _snapshot_text(evidence["extracted_at"], 40)
    try:
        _check(datetime.fromisoformat(extracted).utcoffset() is not None)
    except ValueError:
        raise ClinicalRecordRejected() from None
    _check(_evidence_size(evidence) <= MAX_EVIDENCE_BYTES)
    # The owner's number lies within what the publication mentions, in its unit (5.7).
    _check(unit == mentioned and low <= every <= (high or low), _OUTSIDE_MENTION)
    return json.loads(_encoded(evidence))


def _exam_plan_fields(exam_key: object, plan: object) -> dict:
    """Check one exam plan before it is saved and return its stored fields (6.1, 6.2).

    `plan` holds some of :data:`EXAM_PLAN_FIELDS`; a missing field is None. Dates are `date`
    values or ``YYYY-MM-DD`` text, and come back as text. Mirrors every CHECK of
    ``0012_exam_plan.sql`` and adds what a CHECK cannot: the exam is in the catalogue, a typed
    date lies from `set_on` up to five years after it, the evidence keys are the closed set of
    6.1, and the chosen interval lies within the mention's range and unit. Raises
    :class:`ClinicalRecordRejected` (422) and writes nothing otherwise.
    """
    _check(
        isinstance(exam_key, str)
        and _EXAM_KEY.fullmatch(exam_key)
        and clinical_exams.exam_label(exam_key),
        _UNKNOWN_EXAM,
    )
    _check(isinstance(plan, dict) and all(isinstance(key, str) for key in plan))
    _check(plan.keys() <= set(EXAM_PLAN_FIELDS))
    given = {field: plan.get(field) for field in EXAM_PLAN_FIELDS}
    mode = given["mode"]
    _check(isinstance(mode, str) and mode in exam_plan.MODES)
    set_on = _plan_day(given["set_on"])
    fields = dict.fromkeys(EXAM_PLAN_FIELDS)
    fields.update(mode=mode, set_on=set_on.isoformat())
    if mode == "interval":
        every, unit, source = given["every"], given["unit"], given["interval_source"]
        _check(clinical_exams.valid_interval(every, unit), _INTERVAL_LIMITS_TEXT)
        _check(isinstance(source, str) and source in exam_plan.INTERVAL_SOURCES)
        _check(given["target_date"] is None)
        if source == "evidence":
            fields["evidence"] = _evidence_fields(given["evidence"], every, unit)
        else:
            _check(given["evidence"] is None)
        fields.update(every=every, unit=unit, interval_source=source)
    else:
        unused = ("every", "unit", "interval_source", "evidence")
        _check(all(given[field] is None for field in unused))
        if mode == "date":
            target = _plan_day(given["target_date"])
            try:
                latest = exam_plan.add_interval(set_on, DATE_PLAN_YEARS, "years")
            except (OverflowError, ValueError):
                raise ClinicalRecordRejected() from None
            _check(set_on <= target <= latest, _DATE_WINDOW)
            fields["target_date"] = target.isoformat()
        else:
            _check(given["target_date"] is None)
    # The resolver reads every stored plan; one it would refuse is never stored.
    exam_plan.plan_fields(fields)
    return fields


def _exam_plan_payload(stored: dict) -> dict:
    """One exam plan as both stores return it: :data:`EXAM_PLAN_FIELDS` in that order, dates as
    ``YYYY-MM-DD`` text, and the evidence snapshot with its keys sorted, or None."""
    payload = {field: stored.get(field) for field in EXAM_PLAN_FIELDS}
    if payload["evidence"] is not None:
        payload["evidence"] = json.loads(_encoded(payload["evidence"]))
    return payload


def _planned_events(
    items: list[dict], plans: dict[str, dict], latest: dict, today: date
) -> tuple[dict[str, dict], list[dict]]:
    """The calendar entries the checklist and the exam plans ask for (sections 3.2 and 7).

    Each exam with its own source, a checklist item or an owner plan, is resolved by
    ``exam_plan.resolve``. An interval gives one repeating entry by exam key, in the stored
    event shape (`source` "owner" for an interval the owner set or chose from a publication,
    "document" for one printed on a request). A typed date gives ``{"exam_key", "date"}`` in the
    second list instead: the legacy ``calendar_events`` table holds repeating entries only. Mode
    "none", a used typed date and a missing sample give nothing, so a legacy entry is cancelled.
    An exam that only inherits from its panel gets no entry of its own; the panel's entry is it.
    With no plans this is exactly the earlier checklist rule. `today` only sets the state, which
    is not used here.
    """
    keys = {item["exam_key"] for item in items if item.get("exam_key")} | set(plans)
    wanted: dict[str, dict] = {}
    dates: list[dict] = []
    for exam_key in sorted(keys):
        found = exam_plan.resolve(exam_key, today=today, latest=latest, plans=plans, requests=items)
        if found["inherited_from"] is not None or found["date"] is None:
            continue
        if found["source"] == "date":
            dates.append({"exam_key": exam_key, "date": found["date"]})
            continue
        printed = found["source"] == "request" and not found["legacy_override"]
        event = {
            "start": found["date"],
            "every": found["every"],
            "unit": found["unit"],
            "source": "document" if printed else "owner",
        }
        # From the 31st, the next date can fall on the 28th; the series still ends each month
        # on the last day up to the 31st. Stored only when it differs, as before.
        anchor = exam_plan.as_date(found["anchor_date"])
        due = date.fromisoformat(found["date"])
        if found["unit"] in {"months", "years"} and anchor and anchor.day > due.day:
            event["anchor_day"] = anchor.day
        wanted[exam_key] = event
    return wanted, dates


def _encoded(value: dict) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


# Content keys of a result row and of the draft row behind a cross-check item. They live in
# `panel_crosscheck` since OCR-AGREE-12-FIX, so the agreement scorer (`ocr_eval`) picks the rows
# to save exactly as both stores do; the names stay for the PostgreSQL store and the tests.
_result_key = panel_crosscheck.result_key
_item_key = panel_crosscheck.item_key


def _draft_date(entry: dict) -> str | None:
    """The date an AI draft is offered under, or None when the owner must give one.

    The document date comes first, then the collection date the last cross-check agreed on, or
    the local reading's date when the second reading printed none. A date the two readings
    disagreed on is not offered.
    """
    if _iso_date(entry.get("date")):
        return entry["date"]
    resolved = (entry.get("_crosscheck") or {}).get("date")
    if not isinstance(resolved, dict):
        return None
    field = {"agreed": "used", "local_only": "local"}.get(resolved.get("status"))
    found = resolved.get(field) if field else None
    return found if _iso_date(found) else None


def _merge_model_drafts(previous: object, new: list[dict], candidates: list, approved: set):
    """The AI drafts to keep after a cross-check: approved ones as they were, then this run's.

    Drafts the owner has not approved are replaced by this run's; one row is never listed
    twice, and a row the local reading already offers is never a draft.
    """
    kept = [
        draft
        for draft in (previous if isinstance(previous, list) else [])
        if isinstance(draft, dict) and _result_key(draft) in approved
    ]
    seen = {_result_key(row) for row in [*kept, *candidates]}
    for draft in new:
        if _result_key(draft) not in seen:
            seen.add(_result_key(draft))
            kept.append(draft)
    return kept


def _stale_draft(draft: dict) -> bool:
    """An AI draft stored before drafts kept the name as printed.

    Such a draft was placed by the earlier mapping, which read a bare name ("Glucose") without
    the section it was printed under. The stored cross-check record keeps no printed name for
    it, so it cannot be placed again here: the owner runs the cross-check again instead, which
    replaces it, and it is never saved as a result.
    """
    return not isinstance(draft.get("printed_name"), str)


def _review_candidates(entry: dict, approved: set) -> list[dict]:
    """Offer draft rows only while the owner keeps the document filed as a lab report.

    The local reading's rows come first, so their indices never change; the values only the AI
    model read follow as drafts (`source` "model"). A draft the local reading now reads too, on
    the same page for the same exam, gives way to the local row unless the owner approved it.

    Rows of a review read by Tesseract (`panel_crosscheck.by_hand_review`) are by-hand rows
    unless already saved: `by_hand: true` and no value, unit, range or flag, so nothing read
    there is offered or pre-filled (OCR_AGREEMENT 4.1). There a row reads as saved only from a
    result that was not typed by hand; a by-hand row the owner typed from "Enter by hand"
    stays by hand and carries `entered: true` (D1, `_entered_ids`), even when the typed name,
    value and unit equal this PC's reading. Re-judging a row against an AI draft uses the rule
    of the stored cross-check record (L3); a record from before the rule was recorded was
    judged under `value-unit`.
    """
    if entry.get("category") != "lab":
        return []
    review = entry.get("_review") or {}
    rows = review.get("candidates", [])
    by_hand = panel_crosscheck.by_hand_review(review)
    record = entry.get("_crosscheck") or {}
    rule = record.get("agreement_rule", panel_crosscheck.VALUE_UNIT)
    if rule not in panel_crosscheck.AGREEMENT_RULES:
        rule = panel_crosscheck.SCAN_STRICT
    # Rows the last cross-check compared also say how the two readings related.
    outcomes = {
        _item_key(item): item["outcome"] for item in record.get("items", []) if _item_key(item)
    }
    read_locally: dict[tuple, list] = {}
    for row in rows:
        if exam := _result_key_of(row):
            read_locally.setdefault((row.get("source_page"), exam), []).append(row)
    offered = {_result_key(row) for row in rows}
    superseded: dict[tuple, list] = {}
    drafts = []
    draft_date = _draft_date(entry)
    # On a by-hand review a typed result never makes an AI draft read as approved (review L1).
    saved = _saved_locally(review, approved)
    for draft in entry.get("_model_drafts") or []:
        content = _result_key(draft)
        pair = (draft.get("source_page"), _result_key_of(draft))
        read_here = pair[1] is not None and pair in read_locally
        if read_here:
            superseded.setdefault(pair, []).append(draft)
        if content in offered or (read_here and content not in saved):
            continue
        offered.add(content)
        offer = {**draft, "date": draft_date, "approved": content in saved}
        if _stale_draft(draft):
            offer["stale"] = True
        drafts.append(offer)
    local = []
    # Nor this PC's reading (CR1).
    entered = _entered_ids(review, rows, approved)
    for row in rows:
        offer = {**row, "source": "local", "approved": _result_key(row) in saved}
        pair = (row.get("source_page"), _result_key_of(row))
        outcome = outcomes.get(_result_key(row))
        if pair in superseded and outcome in {None, "local_only"}:
            # The local reading now reads a value only the model had: compare the two again.
            # As in the cross-check, two different rows for one exam on one page never agree.
            models = superseded[pair]
            one_reading = all(
                panel_crosscheck.judge(models[0], other, rule) == "agree" for other in models
            )
            outcome = (
                panel_crosscheck.judge(row, models[0], rule)
                if len(read_locally[pair]) == 1 and one_reading
                else "value_mismatch"
            )
        if outcome:
            offer["outcome"] = outcome
        if by_hand and not offer["approved"]:
            offer = _by_hand_row(offer)
            # Typed from "Enter by hand" for this exam and page: done, still without values.
            if id(row) in entered:
                offer["entered"] = True
        local.append(offer)
    return local + drafts


def _by_hand_required(category: object, review: object) -> bool:
    """True exactly when `_review_candidates` turns this document's rows into by-hand rows.

    That is a lab document whose stored review was read by Tesseract
    (`panel_crosscheck.by_hand_review`); the environment never decides it (OCR_AGREEMENT 4.1).
    A Windows OCR document is checked under `scan-strict` and its rows stay offered.
    """
    return category == "lab" and panel_crosscheck.by_hand_review(review)


# What a by-hand row never carries: the values read on this PC (OCR_AGREEMENT 4.1).
_BY_HAND_HIDDEN = ("value", "unit", "reference_range", "printed_flag")


def _by_hand_row(offer: dict) -> dict:
    """A row read from a scanned page that the owner types by hand: no value is offered."""
    row = {key: value for key, value in offer.items() if key not in _BY_HAND_HIDDEN}
    row["by_hand"] = True
    return row


def _pending_count(candidates: list[dict]) -> int:
    """Rows still waiting for the owner's approval, AI drafts included.

    A by-hand row is never one: it has no value and approving it is refused (409
    `BY_HAND_REFUSAL`), so the owner types its value from the report instead (OCR-AGREE-12 D1).
    Both stores count with this function.
    """
    return sum(not row["approved"] and not row.get("by_hand") for row in candidates)


def _by_hand_count(candidates: list[dict]) -> int:
    """Rows of a scanned report the owner is still to type by hand (OCR_AGREEMENT 4.1).

    A row the owner has entered (`entered`, see :func:`_entered_ids`) no longer counts.
    """
    return sum(
        bool(row.get("by_hand")) and not row["approved"] and not row.get("entered")
        for row in candidates
    )


# ----- By-hand rows the owner has entered (OCR-AGREE-12 D1, code review M1 option a) -----
# A result typed from "Enter by hand" is saved with the row's document, page and exam
# (`document_id`, `source_page`, `exam_key`: existing result fields in both stores). No stored
# field is set only by that path, so such a result is told apart by its shape: an owner result
# of a document with an exam and a page and none of the fields an approved AI draft keeps
# (`printed_name`, `printed_section`, `name_mapping`). On a review read by Tesseract the owner
# cannot approve a local row (409 `BY_HAND_REFUSAL`), so there that shape comes from the link
# only, or from an approval made before the document was read again by Tesseract. Known limit
# (code review L2, accepted): an AI draft approved before drafts kept `printed_name` also
# reads as typed by hand for its exam and page.
_TYPED_EXCLUDED = ("printed_name", "printed_section", panel_crosscheck.NAME_MAPPING)


def _typed_place(result: dict) -> tuple[str, int] | None:
    """The (exam, page) of a result typed from "Enter by hand", or None for any other result."""
    if not result.get("document_id") or panel_crosscheck.verification(result) != "owner":
        return None
    if any(result.get(field) is not None for field in _TYPED_EXCLUDED):
        return None
    exam, page = result.get("exam_key"), result.get("source_page")
    if not isinstance(exam, str) or clinical_exams.exam_label(exam) is None:
        return None
    return (exam, page) if type(page) is int else None


def _folded(value: object) -> str:
    """A value or unit folded as `_result_key` folds it."""
    return "".join(clinical_exams.fold_text(str(value if value is not None else "")).split())


class _DocumentKeys(set):
    """The content keys of one document's saved results (`_result_key`), as the stores have
    always passed them around as `approved`, plus:

    - `read`: the content keys of the results that are not typed by hand (machine-checked
      results and approved AI drafts). On a by-hand review only these make a local row read
      as saved, so a typed result never makes the Tesseract reading look saved (review CR1);
    - `typed`: per (exam, page), the folded (value, unit) of each result typed by hand.
    """

    def __init__(self, keys=()):
        super().__init__(keys)
        self.read: set = set()
        self.typed: dict[tuple, list[tuple[str, str]]] = {}


def _document_keys(results: Iterable[dict]) -> dict[str, _DocumentKeys]:
    """Every document's :class:`_DocumentKeys`, from its saved results (both stores)."""
    found: dict[str, _DocumentKeys] = {}
    for result in results:
        if not result.get("document_id"):
            continue
        keys = found.setdefault(result["document_id"], _DocumentKeys())
        key = _result_key(result)
        keys.add(key)
        if place := _typed_place(result):
            keys.typed.setdefault(place, []).append(
                (_folded(result.get("value")), _folded(result.get("unit")))
            )
        else:
            keys.read.add(key)
    return found


def _read_keys(approved: set) -> set:
    return getattr(approved, "read", approved)


def _typed(approved: set) -> dict:
    return getattr(approved, "typed", {})


def _saved_locally(review: object, approved: set) -> set:
    """The content keys that make a local row read as saved: on a by-hand review only the
    results not typed by hand (CR1), on any other review every saved result, as before."""
    return _read_keys(approved) if panel_crosscheck.by_hand_review(review) else approved


def _entered_ids(review: object, candidates: list[dict], approved: set) -> set[int]:
    """`id()` of the by-hand rows the owner has entered (HS M2b, CR6).

    For one exam on one page, the first k by-hand rows in page order are entered, k being the
    number of results typed for that exam and page. Only on a review read by Tesseract.
    """
    if not panel_crosscheck.by_hand_review(review):
        return set()
    typed = _typed(approved)
    saved = _read_keys(approved)
    seen: Counter = Counter()
    found = set()
    for row in candidates:
        if _result_key(row) in saved:
            continue
        place = (_result_key_of(row), row.get("source_page"))
        if place in typed:
            seen[place] += 1
            if seen[place] <= len(typed[place]):
                found.add(id(row))
    return found


def _saved_keys(review: object, approved: set, before: set) -> set:
    """After a check saved rows: the content keys of local rows that read as saved."""
    if not panel_crosscheck.by_hand_review(review):
        return approved
    return _read_keys(approved) | (set(approved) - before)


def _with_entered(
    review: object, stored: dict, approved: set, candidates: list[dict], entered: set[int]
) -> dict:
    """The record a check returns, with `entered: true` on each compared row the check left
    because the owner had entered it by hand, and their number (`entered`).

    `entered_differs` is true when a reading of that row (this PC's or the AI model's) differs
    in value or unit from every result typed for its exam and page (HS M1). Not stored: the
    review shows those rows as entered from the saved results. Other reviews are unchanged.
    """
    if not panel_crosscheck.by_hand_review(review):
        return stored
    by_key = {_result_key(candidate): candidate for candidate in candidates}
    typed = _typed(approved)
    marked = 0
    items = []
    for item in stored.get("items", []):
        key = _item_key(item)
        candidate = by_key.get(key) if key is not None else None
        if not item.get("saved") and candidate is not None and id(candidate) in entered:
            place = (_result_key_of(candidate), candidate.get("source_page"))
            readings = [found for found in (item.get("local"), item.get("model")) if found]
            differs = any(
                (_folded(found.get("value")), _folded(found.get("unit")))
                not in typed.get(place, [])
                for found in readings
                if isinstance(found, dict)
            )
            item = {**item, "entered": True, "entered_differs": differs}
            marked += 1
        items.append(item)
    return {**stored, "items": items, "entered": marked}


def by_hand_link_target(review: object, exam_key: object, page: object) -> str | None:
    """Why a typed result cannot be linked to this by-hand row, or None when it can.

    `review` holds the offered `candidates`. The row must be a by-hand row of the document
    with this exam on this page ("missing"), with one such row not yet entered ("entered").
    """
    if not isinstance(review, dict):
        return "missing"
    rows = [
        row
        for row in review.get("candidates", [])
        if row.get("by_hand") and row.get("exam_key") == exam_key and row.get("source_page") == page
    ]
    if not rows:
        return "missing"
    if all(row.get("entered") or row.get("approved") for row in rows):
        return "entered"
    return None


def _link_fields(fields: dict) -> bool:
    return any(fields.get(name) is not None for name in ("document_id", "source_page", "exam_key"))


def _require_by_hand_link(entry: dict | None, keys: set, fields: dict) -> None:
    """Refuse a typed result whose link names no open by-hand row (CR2, CR4).

    Both stores call it inside the write transaction that saves the result, on the document
    as stored then. A result whose content key a result of the document already has is
    refused too, so both stores keep one result per content key and document.
    """
    review = (entry or {}).get("_review")
    if (
        entry is None
        or entry.get("category") != "lab"
        or not panel_crosscheck.by_hand_review(review)
    ):
        raise HTTPException(422, BY_HAND_LINK_MISSING)
    offered = {"candidates": _review_candidates(entry, keys)}
    refused = by_hand_link_target(offered, fields.get("exam_key"), fields.get("source_page"))
    if refused == "entered":
        raise HTTPException(409, BY_HAND_ALREADY_ENTERED)
    if refused:
        raise HTTPException(422, BY_HAND_LINK_MISSING)
    if _result_key(fields) in keys:
        raise HTTPException(409, BY_HAND_KEY_TAKEN)


def _style_neutral(results: list[dict], entries: dict[str, dict]) -> set[str]:
    """Ids of results typed by hand on a by-hand review: read without the report's number
    style, like any result typed on its own (CR5)."""
    return {
        result["id"]
        for result in results
        if _typed_place(result)
        and panel_crosscheck.by_hand_review(
            (entries.get(result["document_id"]) or {}).get("_review")
        )
    }


def _exam_names(review: dict) -> list[str]:
    names = []
    for exam in review.get("exams", []):
        for name in (exam.get("name"), *exam.get("aliases", [])):
            if isinstance(name, str) and name.casefold() not in {item.casefold() for item in names}:
                names.append(name)
    return names


def _review_is_stale(review: object) -> bool:
    """Reviews from an older extractor, or without any extraction, are worth another attempt."""
    return (
        not isinstance(review, dict)
        or type(review.get("version")) is not int
        or review["version"] < clinical_exams.EXTRACTOR_VERSION
        or review.get("extraction") == "manual"
    )


def _keeps_typed_review(previous: object, review: object, keys: object) -> bool:
    """True when a refresh must keep a review read by Tesseract (code review L3): the new one
    is not, and the document has results typed from its "Enter by hand" rows, which only a
    by-hand review shows as entered. Checked before `_replaces` by both stores."""
    return (
        panel_crosscheck.by_hand_review(previous)
        and not panel_crosscheck.by_hand_review(review)
        and bool(_typed(keys if keys is not None else set()))
    )


def _replaces(previous: object, review: dict) -> bool:
    """Take a newer review unless it would swap extracted content for a manual placeholder."""
    downgrade = (
        review.get("extraction") == "manual"
        and isinstance(previous, dict)
        and previous.get("extraction") == "review"
    )
    return _review_is_stale(previous) and not downgrade


# Calendar arithmetic: a month after 31 January is the last day of February. One
# implementation for both stores and the resolver (PANEL_EXAM_PLANNING.md 6.2); kept as an alias.
add_interval = exam_plan.add_interval


def _iso_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _interval_fields(value: object) -> dict | None:
    """The every/unit pair of a stored interval, or None when it is missing or invalid."""
    if not isinstance(value, dict):
        return None
    if not clinical_exams.valid_interval(value.get("every"), value.get("unit")):
        return None
    return {"every": value["every"], "unit": value["unit"]}


def _result_key_of(result: dict) -> str | None:
    """The exam of a saved result or draft row: its own key, else the exam its name names.

    A row from a value the AI model read where it named no exam is never given one from its
    name (`panel_crosscheck.name_unmapped`).
    """
    key = result.get("exam_key")
    if isinstance(key, str) and clinical_exams.exam_label(key):
        return key
    if panel_crosscheck.name_unmapped(result):
        return None
    return clinical_exams.exam_key_for_name(str(result.get("name") or ""))


def _latest_results(results: list[dict]) -> dict[str, date]:
    """The newest saved result date of every exam."""
    latest: dict[str, date] = {}
    for result in results:
        key, day = _result_key_of(result), _iso_date(result.get("date"))
        if key and day and (key not in latest or day > latest[key]):
            latest[key] = day
    return latest


def _last_result(latest: dict[str, date], exam_key: str) -> date | None:
    keys = (exam_key, *clinical_exams.PANEL_MEMBERS.get(exam_key, ()))
    days = [latest[key] for key in keys if key in latest]
    return max(days) if days else None


def _date_source(entry: dict) -> str | None:
    """Who set the document date: the owner, a cross-check whose two readings agreed, or the
    folder import from the report's printed date ("extracted").

    Dates saved before the marker existed were all entered by the owner.
    """
    if not entry.get("date"):
        return None
    source = entry.get("date_source")
    return source if source in _MACHINE_DATES else DATE_OWNER


def _due_anchor(*days: date | str | None) -> date | None:
    """The day a repeat interval counts from: the later of the request date and newest result."""
    found = [day if isinstance(day, date) else _iso_date(day) for day in days]
    found = [day for day in found if day]
    return max(found) if found else None


def _document_summary(entry: dict, approved: set | None = None) -> dict:
    summary = {key: value for key, value in entry.items() if not key.startswith("_")}
    summary["date_source"] = _date_source(entry)
    review = entry.get("_review", {})
    summary["number_style"] = clinical_exams.review_number_style(review)
    if entry.get("_crosscheck"):
        record = entry["_crosscheck"]
        summary["crosscheck"] = {field: record.get(field) for field in ("at", "model", "counts")}
        # Read from the stored review, so a record from before the field existed has it too.
        summary["crosscheck"]["by_hand_required"] = _by_hand_required(entry.get("category"), review)
    if review.get("exam_groups"):
        summary["exam_groups"] = review["exam_groups"]
    if review or entry.get("_model_drafts"):
        candidates = _review_candidates(entry, approved or set())
        if review:
            summary["extraction"] = review["extraction"]
            for field in ("method", "reason"):
                if review.get(field):
                    summary["extraction_" + field] = review[field]
            summary["exam_names"] = _exam_names(review)
        # Values read on this PC; the AI model's own drafts are counted apart.
        summary["candidate_count"] = sum(row["source"] == "local" for row in candidates)
        # Of those, the rows of a scanned report to type by hand: never pending (OCR-AGREE-12 D1).
        summary["by_hand_count"] = _by_hand_count(candidates)
        # By-hand rows the owner has typed from "Enter by hand" (one typed result each).
        summary["entered_count"] = sum(bool(row.get("entered")) for row in candidates)
        summary["model_draft_count"] = sum(row["source"] == "model" for row in candidates)
        # AI drafts the owner has not approved yet (HEALTH-03, HEALTH_PAGE_AND_CHAT 2.1).
        # Placed before `pending_count` so that key stays last.
        summary["pending_model_count"] = sum(
            row["source"] == "model" and not row["approved"] for row in candidates
        )
        # Everything still waiting for the owner's approval, AI drafts included; by-hand rows
        # are counted apart in `by_hand_count`.
        summary["pending_count"] = _pending_count(candidates)
    return summary


def _with_printed_flags(view: dict, results: list[dict]) -> dict:
    """Add `printed_flag` to every panels row (HEALTH-03B, HEALTH_PAGE_AND_CHAT 2.2, HP-1).

    It is the flag the report printed beside the value, as saved and verbatim, or None when
    none was saved. It is never derived from `flag`, which this PC places against the printed
    range. Since HEALTH-03C the local reader keeps the marker printed after a range as the
    review row's `printed_flag`, and approving or importing that row saves it with the result.
    Results saved before then, typed in by the owner, or approved from an AI draft (the
    cross-check reading asks for no flag) have none and read None; nothing is backfilled.
    """
    printed = {row.get("id"): row.get("printed_flag") for row in results}
    for group in view["groups"]:
        for test in group["tests"]:
            for row in test["results"]:
                flag = printed.get(row["id"])
                row["printed_flag"] = flag if isinstance(flag, str) and flag.strip() else None
    return view


def _derived_item(
    identifier: str,
    stored: dict,
    label: str,
    source: dict,
    exam: dict | None = None,
    last_result: date | None = None,
) -> dict:
    status = stored.get("status", "recommended")
    recurrence = None
    if exam is not None and (written := _interval_fields(exam.get("interval"))):
        interval = exam["interval"]
        recurrence = {
            **written,
            "source_text": interval.get("source_text"),
            "source_page": interval.get("source_page"),
            "scope": interval.get("scope"),
            "document_id": source["id"],
            "document_date": source["date"],
        }
    override = _interval_fields(stored.get("override")) if exam is not None else None
    effective = override or recurrence
    next_due = None
    anchor = _due_anchor(source["date"], last_result)
    if effective and anchor:
        next_due = add_interval(anchor, effective["every"], effective["unit"]).isoformat()
    return {
        "id": identifier,
        "label": label,
        # Items saved before recommendations existed read "requested"; both mean open.
        "status": "recommended" if status == "requested" else status,
        "document_id": source["id"],
        "exam_key": exam["key"] if exam is not None else None,
        "source_document": source,
        "also_requested_in": [],
        "recurrence": recurrence,
        "override": override,
        "recurrence_source": "owner" if override else "document" if recurrence else None,
        "next_due": next_due,
        "last_result_date": last_result.isoformat() if last_result else None,
    }


def _agreed_document_date(entry: dict, resolved: object) -> str | None:
    """The collection date both readings agreed on, when it may become the document date.

    Only an "agreed" date is used, and only for a document without a date or with one an
    earlier cross-check or the folder import set. A date the owner entered, changed or
    cleared is never replaced.
    """
    if not isinstance(resolved, dict) or resolved.get("status") != "agreed":
        return None
    used = resolved.get("used")
    if _iso_date(used) is None:
        return None
    if entry.get("date_source") == DATE_OWNER:
        return None
    if entry.get("date") and entry.get("date_source") not in _MACHINE_DATES:
        return None
    return used


class ClinicalStore:
    def __init__(self, home: Path):
        self._home = home
        self._path = home / "clinical.sqlite3"
        # Plaintext extraction copies must not outlive a crash; see clinical_exams.inspect_pdf.
        clinical_exams.sweep_transient_copies(home)
        key = (home / "store-key").read_bytes()
        self._cipher = AESGCM(digest(key, b"personal clinical encryption v1", "sha256"))
        self._fingerprint_key = digest(key, b"personal clinical record identity v1", "sha256")
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS entries (
                    id TEXT PRIMARY KEY,
                    fingerprint BLOB UNIQUE NOT NULL,
                    metadata BLOB NOT NULL,
                    content BLOB
                );
                CREATE TABLE IF NOT EXISTS reminder (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS followup (
                    id TEXT PRIMARY KEY,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS egress (
                    id TEXT PRIMARY KEY,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS calendar_events (
                    id TEXT PRIMARY KEY,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS exam_plan (
                    id TEXT PRIMARY KEY,
                    data BLOB NOT NULL
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _seal(self, data: bytes, associated: str) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self._cipher.encrypt(nonce, data, associated.encode())

    def _open(self, data: bytes, associated: str) -> bytes:
        return self._cipher.decrypt(data[:12], data[12:], associated.encode())

    def save_entry(self, fields: dict, content: bytes | None = None) -> dict:
        """Save a result the owner typed in; an identical one returns the saved identifier.

        A result typed from "Enter by hand" carries its by-hand row's `document_id`,
        `source_page` and `exam_key`; the row is checked in the same write transaction
        (`_require_by_hand_link`). Like a result typed on its own it is read without the
        report's number style (`_style_neutral`, CR5).
        """
        identifier = uuid4().hex
        data = _encoded(fields)
        content_hash = digest(self._fingerprint_key, content or b"", "sha256")
        fingerprint = digest(self._fingerprint_key, content_hash + data, "sha256")
        metadata = self._seal(data, f"metadata:{identifier}")
        attachment = self._seal(content, f"content:{identifier}") if content is not None else None
        with closing(self._connect()) as connection, connection:
            if content is None and _link_fields(fields):
                # Typed from "Enter by hand": the row is checked and the result saved in one
                # write transaction, on the document as stored then (CR2, CR4).
                connection.execute("BEGIN IMMEDIATE")
                document = fields.get("document_id")
                row = connection.execute(
                    "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL",
                    (document,),
                ).fetchone()
                entry = (
                    None if row is None else json.loads(self._open(row[0], f"metadata:{document}"))
                )
                keys = self._approved(connection).get(document) or _DocumentKeys()
                _require_by_hand_link(entry, keys, fields)
            connection.execute(
                "INSERT INTO entries VALUES (?, ?, ?, ?) ON CONFLICT(fingerprint) DO NOTHING",
                (identifier, fingerprint, metadata, attachment),
            )
            saved = connection.execute(
                "SELECT id FROM entries WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        return {"id": saved[0], **fields}

    def _document_fingerprints(self, fields: dict, content: bytes) -> tuple[bytes, bytes]:
        fingerprint = digest(self._fingerprint_key, b"document:" + content, "sha256")
        old_fields = {key: value for key, value in fields.items() if key != "_review"}
        content_hash = digest(self._fingerprint_key, content, "sha256")
        legacy = digest(self._fingerprint_key, content_hash + _encoded(old_fields), "sha256")
        return fingerprint, legacy

    def _read_documents(self, connection: sqlite3.Connection) -> list[dict]:
        return [
            {"id": identifier, **json.loads(self._open(data, f"metadata:{identifier}"))}
            for identifier, data in connection.execute(
                "SELECT id, metadata FROM entries WHERE content IS NOT NULL"
            )
        ]

    def _approved(self, connection: sqlite3.Connection) -> dict[str, "_DocumentKeys"]:
        """Map each document to the content keys of the results already saved from it, with the
        results typed from "Enter by hand" apart (:class:`_DocumentKeys`)."""
        return _document_keys(
            json.loads(self._open(data, f"metadata:{identifier}"))
            for identifier, data in connection.execute(
                "SELECT id, metadata FROM entries WHERE content IS NULL"
            )
        )

    def find_document(self, fields: dict, content: bytes) -> dict | None:
        """Return the saved summary for this exact file, so a retry never repeats extraction."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            existing = connection.execute(
                "SELECT id, metadata FROM entries WHERE fingerprint IN (?, ?)",
                self._document_fingerprints(fields, content),
            ).fetchone()
            if existing is None:
                return None
            saved_id, saved_data = existing
            saved = json.loads(self._open(saved_data, f"metadata:{saved_id}"))
            approved = self._approved(connection).get(saved_id)
        return _document_summary({"id": saved_id, **saved}, approved)

    def capture_document(self, fields: dict, content: bytes) -> tuple[dict, bool]:
        identifier = uuid4().hex
        fingerprint, legacy = self._document_fingerprints(fields, content)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT id, metadata, fingerprint FROM entries WHERE fingerprint IN (?, ?)",
                (fingerprint, legacy),
            ).fetchone()
            if existing:
                saved_id, saved_data, saved_fingerprint = existing
                saved = json.loads(self._open(saved_data, f"metadata:{saved_id}"))
                keys = self._approved(connection).get(saved_id)
                refreshed = (
                    "_review" in fields
                    and not _keeps_typed_review(saved.get("_review"), fields["_review"], keys)
                    and _replaces(saved.get("_review"), fields["_review"])
                )
                if refreshed:
                    saved["_review"] = fields["_review"]
                if refreshed or saved_fingerprint != fingerprint:
                    connection.execute(
                        "UPDATE entries SET metadata = ?, fingerprint = ? WHERE id = ?",
                        (
                            self._seal(_encoded(saved), f"metadata:{saved_id}"),
                            fingerprint,
                            saved_id,
                        ),
                    )
                approved = self._approved(connection).get(saved_id)
                return _document_summary({"id": saved_id, **saved}, approved), False
            connection.execute(
                "INSERT INTO entries VALUES (?, ?, ?, ?)",
                (
                    identifier,
                    fingerprint,
                    self._seal(_encoded(fields), f"metadata:{identifier}"),
                    self._seal(content, f"content:{identifier}"),
                ),
            )
        return _document_summary({"id": identifier, **fields}), True

    def refresh_reviews(self, inspect: Callable[..., dict] | None = None) -> Counter:
        """Re-run extraction for stored PDFs whose review predates the current extractor.

        Only the stored review changes. The category, title and date the owner keeps, approved
        results and manually added checklist items stay as they are; checklist items derived
        from a request follow the refreshed review and keep their status where the exam remains.
        """
        inspect = inspect or clinical_exams.inspect_pdf
        outcome = Counter()
        stale = []
        with closing(self._connect()) as connection:
            for document in self._read_documents(connection):
                if document.get("media_type") != "application/pdf":
                    continue
                outcome["pdfs"] += 1
                if _review_is_stale(document.get("_review")):
                    stale.append(document["id"])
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
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL", (identifier,)
            ).fetchone()
            if row is None:
                return []
            entry = json.loads(self._open(row[0], f"metadata:{identifier}"))
            previous = entry.get("_review")
            keys = self._approved(connection).get(identifier)
            if _keeps_typed_review(previous, review, keys) or not _replaces(previous, review):
                return ["kept"]
            entry["_review"] = review
            connection.execute(
                "UPDATE entries SET metadata = ? WHERE id = ?",
                (self._seal(_encoded(entry), f"metadata:{identifier}"), identifier),
            )
            # Drop the saved status of derived checklist items whose exam is no longer listed,
            # counting the owner's repeat intervals that go with them.
            listed = {exam["key"] for exam in review.get("request_exams", [])}
            dropped = 0
            for exam in (previous or {}).get("request_exams", []):
                if exam["key"] not in listed:
                    item = self._followup_id(identifier, exam["key"])
                    stored = connection.execute(
                        "SELECT data FROM followup WHERE id = ?", (item,)
                    ).fetchone()
                    if stored is not None:
                        fields = json.loads(self._open(stored[0], f"followup:{item}"))
                        dropped += fields.get("override") is not None
                    connection.execute("DELETE FROM followup WHERE id = ?", (item,))
        labels = ["still_manual" if review.get("extraction") == "manual" else "refreshed"]
        labels += ["override_dropped"] * dropped
        if review.get("kind") in DOCUMENT_CATEGORIES and review["kind"] != entry.get("category"):
            labels.append("category_differs")
        return labels

    def _followup_id(self, document_id: str, exam_key: str) -> str:
        reference = _encoded({"document": document_id, "exam": exam_key})
        return digest(self._fingerprint_key, reference, "sha256").hex()[:32]

    def _read_entries(self, connection: sqlite3.Connection, table: str) -> dict[str, dict]:
        return {
            identifier: json.loads(self._open(data, f"{table}:{identifier}"))
            for identifier, data in connection.execute(_ENTRY_QUERIES[table])
        }

    def _read_followup(
        self,
        connection: sqlite3.Connection,
        documents: list[dict],
        results: list[dict] | None = None,
    ) -> list[dict]:
        """The checklist: the owner's own items, then one item per exam a request lists.

        An exam listed in several requests is one item, which follows the newest request; the
        others are named in `also_requested_in`. The next due date is derived on every read
        from the request date and the newest saved result, so removing a result reverts it.
        """
        entries = self._read_entries(connection, "followup")
        if results is None:
            results = self.results(connection)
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
            # Without listed exams the owner gets one reminder to read the request, unless the
            # extractor saw lab report wording and the file is therefore not a request at all.
            if not detected and not review.get("report_markers"):
                identifier = self._followup_id(document["id"], "review-request")
                plan.append(
                    self._derived_item(
                        identifier, entries.get(identifier, {}), "Review this test request", source
                    )
                )
                continue
            for exam in {item["key"]: item for item in detected}.values():
                if exam["key"] in by_exam:
                    by_exam[exam["key"]]["also_requested_in"].append(document["id"])
                    continue
                identifier = self._followup_id(document["id"], exam["key"])
                item = self._derived_item(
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

    # Module-level since STORAGE-10, shared with the PostgreSQL store; kept as an alias.
    _derived_item = staticmethod(_derived_item)

    def status(self) -> dict:
        documents, results = [], []
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            for identifier, ciphertext in connection.execute("SELECT id, metadata FROM entries"):
                entry = {
                    "id": identifier,
                    **json.loads(self._open(ciphertext, f"metadata:{identifier}")),
                }
                (documents if "category" in entry else results).append(entry)
            reminder = self._read_reminder(connection)
            followup = self._read_followup(connection, documents, results)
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
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL", (identifier,)
            ).fetchone()
            if row is None:
                return None
            entry = json.loads(self._open(row[0], f"metadata:{identifier}"))
            approved = self._approved(connection).get(identifier) or _DocumentKeys()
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

    def update_document(
        self, identifier: str, category: str, document_date: str | None
    ) -> dict | None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL", (identifier,)
            ).fetchone()
            if row is None:
                return None
            entry = json.loads(self._open(row[0], f"metadata:{identifier}"))
            # A changed date, a cleared one included, is the owner's from now on and no
            # cross-check replaces it. Sending the date back unchanged keeps its source.
            if document_date != entry.get("date"):
                entry["date_source"] = DATE_OWNER
            entry.update(category=category, date=document_date)
            connection.execute(
                "UPDATE entries SET metadata = ? WHERE id = ?",
                (self._seal(_encoded(entry), f"metadata:{identifier}"), identifier),
            )
            approved = self._approved(connection).get(identifier)
        return _document_summary({"id": identifier, **entry}, approved)

    def save_review(self, identifier: str, candidates: list[dict], result_date: str) -> int:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL", (identifier,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Clinical record not found")
            # The owner's category decides, also when it changed after the review was opened.
            if json.loads(self._open(row[0], f"metadata:{identifier}")).get("category") != "lab":
                raise HTTPException(422, "Select valid results from a lab report")
            approved = self._approved(connection).get(identifier) or _DocumentKeys()
            return self._insert_results(connection, identifier, candidates, result_date, approved)

    def _insert_results(
        self,
        connection: sqlite3.Connection,
        identifier: str,
        candidates: list[dict],
        result_date: str,
        approved: set,
        verification: str | None = None,
        agreement: str | None = None,
    ) -> int:
        """Save draft rows that are not approved yet; `approved` gains the keys it saves.

        Owner approvals carry no label and read as "owner", like every earlier result.
        `agreement` ("scan-strict") marks rows the cross-check saves under the full OCR
        agreement rule, as the PostgreSQL store does.
        """
        rows = []
        for candidate in candidates:
            key = _result_key(candidate)
            if key in approved:
                continue
            approved.add(key)
            result_id = uuid4().hex
            fields = {
                "date": result_date,
                "document_id": identifier,
                **{
                    key: candidate[key]
                    for key in (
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
                    if candidate.get(key) is not None
                },
            }
            if verification:
                fields["verification"] = verification
            if agreement:
                fields["agreement"] = agreement
            if panel_crosscheck.name_unmapped(candidate):
                # Its name is kept as printed and never mapped to an exam afterwards.
                fields[panel_crosscheck.NAME_MAPPING] = panel_crosscheck.NAME_UNMAPPED
            data = _encoded(fields)
            fingerprint = digest(self._fingerprint_key, b"review:" + data, "sha256")
            rows.append((result_id, fingerprint, self._seal(data, f"metadata:{result_id}")))
        if not rows:
            return 0
        return connection.executemany(
            "INSERT INTO entries VALUES (?, ?, ?, NULL) ON CONFLICT(fingerprint) DO NOTHING",
            rows,
        ).rowcount

    def results(self, connection: sqlite3.Connection | None = None) -> list[dict]:
        """Every saved result, with its identifier."""
        if connection is None:
            with closing(self._connect()) as own:
                return self.results(own)
        return [
            {"id": identifier, **json.loads(self._open(data, f"metadata:{identifier}"))}
            for identifier, data in connection.execute(
                "SELECT id, metadata FROM entries WHERE content IS NULL"
            )
        ]

    def panels(self) -> dict:
        """Saved results by group and test, read with each source document's number style."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            results = self.results(connection)
            documents = {document["id"]: document for document in self._read_documents(connection)}
        styles = {
            identifier: clinical_exams.review_number_style(document.get("_review"))
            for identifier, document in documents.items()
        }
        # Results typed from "Enter by hand" are read without the report's style (CR5).
        neutral = _style_neutral(results, documents)
        return _with_printed_flags(
            panel_crosscheck.panels(results, styles, neutral=neutral), results
        )

    def record_crosscheck(
        self,
        identifier: str,
        record: dict,
        result_date: str | None,
        model_drafts: list[dict] | None = None,
    ) -> dict | None:
        """Save agreed rows as machine-checked results and replace the cross-check record.

        Rows already approved are left alone, and no saved result is changed or removed. With
        no `result_date`, or a collection date the two readings did not both print ("agreed"),
        nothing is saved. `model_drafts` are the rows only the second reading had; they replace
        the earlier run's drafts the owner has not approved and are never saved as results.
        Returns the stored record, or None when the document is gone or is no longer filed as a
        lab report.

        A record whose `agreement_rule` is "scan-strict" (OCR_AGREEMENT 3) saves its agreed rows
        with `agreement: "scan-strict"`. The saved row is always the local candidate the item's
        reading names (`_item_key`, L4), and under "scan-strict" only when its printed range and
        flag are the ones compared (`panel_crosscheck.agreed_candidates`, review L1); the
        comparison itself is the caller's. A record whose rule is no longer the stored review's
        raises CrossCheckFailure("review-changed") and writes nothing.
        """
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT metadata FROM entries WHERE id = ? AND content IS NOT NULL", (identifier,)
            ).fetchone()
            if row is None:
                return None
            entry = json.loads(self._open(row[0], f"metadata:{identifier}"))
            if entry.get("category") != "lab":
                return None
            # The rule is the stored review's as it is now, never only the caller's (review L1).
            rule = panel_crosscheck.require_rule(entry.get("_review"), record)
            strict = rule == panel_crosscheck.SCAN_STRICT
            approved = self._approved(connection).get(identifier) or _DocumentKeys()
            review = entry.get("_review")
            candidates = (review or {}).get("candidates", [])
            agreed = panel_crosscheck.agreed_candidates(record["items"], candidates, rule)
            # A row the owner already entered by hand is not saved a second time (D1).
            entered = _entered_ids(review, candidates, approved)
            agreed = [row for row in agreed if id(row) not in entered]
            before = set(approved)
            imported = 0
            if result_date and (record.get("date") or {}).get("status") == "agreed":
                imported = self._insert_results(
                    connection,
                    identifier,
                    agreed,
                    result_date,
                    approved,
                    "machine-checked",
                    panel_crosscheck.SCAN_STRICT if strict else None,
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
                    **{outcome: counts[outcome] for outcome in panel_crosscheck.OUTCOMES},
                    "unrecognised": len(record["unrecognised"]),
                    "not_covered": sum(
                        candidate.get("source_page") not in pages for candidate in candidates
                    ),
                },
            }
            entry["_crosscheck"] = stored
            agreed_date = self._agreed_document_date(entry, record.get("date"))
            if agreed_date:
                entry.update(date=agreed_date, date_source=DATE_CROSSCHECK)
            connection.execute(
                "UPDATE entries SET metadata = ? WHERE id = ?",
                (self._seal(_encoded(entry), f"metadata:{identifier}"), identifier),
            )
        # Rows left because the owner already entered them by hand are reported, not stored.
        return _with_entered(review, stored, approved, candidates, entered)

    # Module-level since STORAGE-10, shared with the PostgreSQL store; kept as an alias.
    _agreed_document_date = staticmethod(_agreed_document_date)

    def crosscheck_queue(self, *, force: bool = False) -> list[str]:
        """Saved lab PDFs without a cross-check record, or all of them with `force`."""
        with closing(self._connect()) as connection:
            return [
                document["id"]
                for document in self._read_documents(connection)
                if document.get("category") == "lab"
                and document.get("media_type") == "application/pdf"
                and (force or not document.get("_crosscheck"))
            ]

    def log_egress(self, fields: dict) -> str:
        """Record that pages are about to leave this computer, before they do."""
        identifier = uuid4().hex
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO egress VALUES (?, ?)",
                (identifier, self._seal(_encoded(fields), f"egress:{identifier}")),
            )
        return identifier

    def finish_egress(self, identifier: str, fields: dict) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT data FROM egress WHERE id = ?", (identifier,)
            ).fetchone()
            if row is None:
                return
            entry = {**json.loads(self._open(row[0], f"egress:{identifier}")), **fields}
            connection.execute(
                "UPDATE egress SET data = ? WHERE id = ?",
                (self._seal(_encoded(entry), f"egress:{identifier}"), identifier),
            )

    def egress(self) -> list[dict]:
        """Every send, newest first."""
        with closing(self._connect()) as connection:
            return [
                {"id": identifier, **json.loads(self._open(data, f"egress:{identifier}"))}
                for identifier, data in connection.execute(
                    "SELECT id, data FROM egress ORDER BY rowid DESC"
                )
            ]

    def add_followup(self, fields: dict) -> dict:
        identifier = uuid4().hex
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO followup VALUES (?, ?)",
                (identifier, self._seal(_encoded(fields), f"followup:{identifier}")),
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
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            item = self._followup_item(connection, identifier)
            if item is None:
                return None
            if override is not _KEEP and not item["exam_key"]:
                raise HTTPException(422, "Only a requested exam can repeat")
            row = connection.execute(
                "SELECT data FROM followup WHERE id = ?", (identifier,)
            ).fetchone()
            fields = json.loads(self._open(row[0], f"followup:{identifier}")) if row else {}
            if status is not None:
                fields["status"] = status
            if override is None:
                fields.pop("override", None)
            elif override is not _KEEP:
                fields["override"] = override
            connection.execute(
                "INSERT INTO followup VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (identifier, self._seal(_encoded(fields), f"followup:{identifier}")),
            )
            return self._followup_item(connection, identifier)

    def _followup_item(self, connection: sqlite3.Connection, identifier: str) -> dict | None:
        plan = self._read_followup(connection, self._read_documents(connection))
        return next((row for row in plan if row["id"] == identifier), None)

    def delete_followup(self, identifier: str) -> bool | None:
        """Remove an item the owner added; None when missing, False for request-derived items."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            item = self._followup_item(connection, identifier)
            if item is None:
                return None
            if "document_id" in item:
                return False
            connection.execute("DELETE FROM followup WHERE id = ?", (identifier,))
        return True

    def document(self, identifier: str) -> tuple[dict, bytes] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT metadata, content FROM entries WHERE id = ? AND content IS NOT NULL",
                (identifier,),
            ).fetchone()
        if row is None:
            return None
        metadata, content = row
        return (
            json.loads(self._open(metadata, f"metadata:{identifier}")),
            self._open(content, f"content:{identifier}"),
        )

    def delete_entry(self, identifier: str, *, document: bool) -> bool:
        with closing(self._connect()) as connection, connection:
            if document:
                connection.execute("BEGIN IMMEDIATE")
                for record_id, ciphertext in connection.execute(
                    "SELECT id, metadata FROM entries WHERE content IS NULL"
                ):
                    fields = json.loads(self._open(ciphertext, f"metadata:{record_id}"))
                    if fields.get("document_id") == identifier:
                        raise HTTPException(409, "This document is linked to a reviewed result")
                query = "DELETE FROM entries WHERE id = ? AND content IS NOT NULL"
            else:
                query = "DELETE FROM entries WHERE id = ? AND content IS NULL"
            return connection.execute(query, (identifier,)).rowcount == 1

    def _read_reminder(self, connection: sqlite3.Connection) -> dict | None:
        row = connection.execute("SELECT data FROM reminder WHERE slot = 1").fetchone()
        return json.loads(self._open(row[0], "reminder")) if row else None

    def save_reminder(self, fields: dict) -> dict:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = self._read_reminder(connection)
            if prior and all(prior[field] == value for field, value in fields.items()):
                return fields
            data = {
                **fields,
                "timestamp": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
                "sequence": prior["sequence"] + 1 if prior else 0,
                "uid": prior["uid"] if prior else uuid4().hex,
            }
            connection.execute(
                "INSERT INTO reminder VALUES (1, ?) ON CONFLICT(slot) DO UPDATE SET data=excluded.data",
                (self._seal(_encoded(data), "reminder"),),
            )
        return fields

    def delete_reminder(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM reminder WHERE slot = 1")

    # ----------------------------------------------------------------- exam plans (EXAMS-05)

    def _exam_plan_id(self, exam_key: str) -> str:
        """The row of an exam's plan: a keyed fingerprint, so the file never names the exam."""
        reference = _encoded({"exam_plan": exam_key})
        return digest(self._fingerprint_key, reference, "sha256").hex()[:32]

    def _read_exam_plans(self, connection: sqlite3.Connection) -> dict[str, dict]:
        plans = {}
        for stored in self._read_entries(connection, "exam_plan").values():
            plans[stored["exam_key"]] = _exam_plan_payload(stored)
        return dict(sorted(plans.items()))

    def exam_plans(self) -> dict[str, dict]:
        """Every exam plan the owner saved, by exam key in key order (6.2).

        Each is ``{"mode", "every", "unit", "interval_source", "target_date", "set_on",
        "evidence"}`` with unused fields None (:data:`EXAM_PLAN_FIELDS`).
        """
        with closing(self._connect()) as connection:
            return self._read_exam_plans(connection)

    def save_exam_plan(self, exam_key: str, plan: dict) -> dict:
        """Check and save the owner's plan for one exam, replacing an earlier one (6.2).

        Raises :class:`ClinicalRecordRejected` (422) and writes nothing for an exam outside the
        catalogue or a plan :func:`_exam_plan_fields` refuses. Checklist items, the owner's
        intervals on them and the calendar rows are not touched (6.3). Returns the saved plan.
        """
        fields = _exam_plan_fields(exam_key, plan)
        identifier = self._exam_plan_id(exam_key)
        sealed = self._seal(_encoded({"exam_key": exam_key, **fields}), f"exam_plan:{identifier}")
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO exam_plan VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (identifier, sealed),
            )
        return _exam_plan_payload(fields)

    def delete_exam_plan(self, exam_key: str) -> bool:
        """Remove the owner's plan for one exam; False when there was none (6.2)."""
        if not isinstance(exam_key, str):
            return False
        with closing(self._connect()) as connection, connection:
            deleted = connection.execute(
                "DELETE FROM exam_plan WHERE id = ?", (self._exam_plan_id(exam_key),)
            )
            return deleted.rowcount == 1

    def _calendar_events(
        self,
        connection: sqlite3.Connection,
        exam_keys: dict | None = None,
        dates: list | None = None,
    ) -> list[dict]:
        """Keep one calendar entry per exam with a repeat interval, and bump it when it changes.

        Which exams repeat, from when and how often follows the precedence of
        PANEL_EXAM_PLANNING.md 3.2 (:func:`_planned_events`): the owner's exam plan, then the
        owner's interval on the newest request, then the interval printed on it. The entry's
        identity follows the exam, not the request or the plan, so a newer request or a changed
        plan updates the same calendar entry. An entry whose exam no longer repeats is
        cancelled. `exam_keys`, when given, is filled with the exam key of each wanted entry by
        uid (calendar_events, CAL-01), and `dates` with the typed dates (EXAMS-05); neither
        changes anything else.
        """
        now = datetime.now(UTC)
        results = self.results(connection)
        plan = self._read_followup(connection, self._read_documents(connection), results)
        planned, typed = _planned_events(
            plan, self._read_exam_plans(connection), _latest_results(results), now.date()
        )
        wanted = {}
        for exam_key, event in planned.items():
            reference = _encoded({"calendar": exam_key})
            uid = digest(self._fingerprint_key, reference, "sha256").hex()[:32]
            if exam_keys is not None:
                exam_keys[uid] = exam_key
            wanted[uid] = event
        if dates is not None:
            dates.extend(typed)
        saved = self._read_entries(connection, "calendar_events")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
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
                connection.execute(
                    "INSERT INTO calendar_events VALUES (?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (uid, self._seal(_encoded(state), f"calendar_events:{uid}")),
                )
            else:
                state = prior
            events.append({"uid": uid, **state})
        return events

    def calendar_events(self) -> dict:
        """Today's reminder and checklist calendar entries as data (CAL-01, NUTRITION 6.4).

        The same entries, sequences and stamps that `calendar` writes, read in the same
        transaction and stamped the same way, so calling either first changes nothing for the
        other. See :func:`calendar_data` for the shape.
        """
        exam_keys: dict[str, str] = {}
        dates: list[dict] = []
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            reminder = self._read_reminder(connection)
            events = self._calendar_events(connection, exam_keys, dates)
        return calendar_data(reminder, events, exam_keys, dates)

    def calendar(self) -> str | None:
        """The appointment reminder and every repeating checklist exam, as one calendar file."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            reminder = self._read_reminder(connection)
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

    def export_all(self) -> dict[str, list[dict]]:
        """Every stored row, decrypted, for the move to PostgreSQL (CONTAINER_PLATFORM.md 9.1).

        Read-only, in one transaction; each list is in ``rowid`` (insertion) order:

        * ``documents``: ``{"id", "fields", "content"}``, the metadata exactly as stored
          (``_review``, ``_crosscheck`` and ``_model_drafts`` included) and the file bytes;
        * ``results``: ``{"id", "fields"}``;
        * ``reminder``: zero or one ``{"fields"}`` (with its ``uid``, ``sequence``, ``timestamp``);
        * ``followup``: ``{"id", "fields", "origin", "document_id", "exam_key"}``. A row the
          owner added has origin ``owner``; a request-derived row's identifier is a keyed digest,
          resolved here to its document and exam (``review-request`` for the item of a request
          without listed exams). A derived row no stored document produces any more has origin
          None: no read ever shows it;
        * ``egress``: ``{"id", "fields"}``, each send as started and finished;
        * ``calendar_events``: ``{"id", "exam_key", "state"}``, the uid resolved to its exam the
          same way, or None when no known exam key produces it;
        * ``exam_plan``: ``{"id", "exam_key", "fields"}``.

        A row that does not decrypt raises ``InvalidTag``; nothing is logged.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            documents, results = [], []
            for identifier, metadata, content in connection.execute(
                "SELECT id, metadata, content FROM entries ORDER BY rowid"
            ):
                fields = json.loads(self._open(metadata, f"metadata:{identifier}"))
                if content is None:
                    results.append({"id": identifier, "fields": fields})
                else:
                    documents.append(
                        {
                            "id": identifier,
                            "fields": fields,
                            "content": self._open(content, f"content:{identifier}"),
                        }
                    )
            row = connection.execute("SELECT data FROM reminder WHERE slot = 1").fetchone()
            reminder = (
                [] if row is None else [{"fields": json.loads(self._open(row[0], "reminder"))}]
            )
            tables = {}
            for table in ("followup", "egress", "calendar_events", "exam_plan"):
                tables[table] = [
                    (identifier, json.loads(self._open(data, f"{table}:{identifier}")))
                    for identifier, data in connection.execute(
                        f"SELECT id, data FROM {table} ORDER BY rowid"  # noqa: S608, RUF100 - fixed names
                    )
                ]
        derived: dict[str, tuple[str, str | None]] = {}
        exam_keys = set(clinical_exams._ALIASES)
        for document in documents:
            review = document["fields"].get("_review") or {}
            listed = [
                exam["key"]
                for exam in review.get("request_exams") or []
                if isinstance(exam, dict) and isinstance(exam.get("key"), str)
            ]
            exam_keys.update(listed)
            derived[self._followup_id(document["id"], "review-request")] = (document["id"], None)
            for key in listed:
                derived[self._followup_id(document["id"], key)] = (document["id"], key)
        exam_keys.update(
            result["fields"]["exam_key"]
            for result in results
            if isinstance(result["fields"].get("exam_key"), str)
        )
        exam_keys.update(
            fields["exam_key"]
            for _, fields in tables["exam_plan"]
            if isinstance(fields.get("exam_key"), str)
        )
        calendar = {
            digest(self._fingerprint_key, _encoded({"calendar": key}), "sha256").hex()[:32]: key
            for key in exam_keys
        }
        followup = []
        for identifier, fields in tables["followup"]:
            document_id, exam_key, origin = None, None, None
            if "label" in fields:
                origin = "owner"
            elif identifier in derived:
                document_id, exam_key = derived[identifier]
                origin = "request" if exam_key is not None else "review-request"
            followup.append(
                {
                    "id": identifier,
                    "fields": fields,
                    "origin": origin,
                    "document_id": document_id,
                    "exam_key": exam_key,
                }
            )
        return {
            "documents": documents,
            "results": results,
            "reminder": reminder,
            "followup": followup,
            "egress": [
                {"id": identifier, "fields": fields} for identifier, fields in tables["egress"]
            ],
            "calendar_events": [
                {"id": identifier, "exam_key": calendar.get(identifier), "state": state}
                for identifier, state in tables["calendar_events"]
            ],
            "exam_plan": [
                {"id": identifier, "exam_key": fields.get("exam_key"), "fields": fields}
                for identifier, fields in tables["exam_plan"]
            ],
        }


def calendar_data(
    reminder: dict | None, events: list[dict], exam_keys: dict, dates: list[dict] | None = None
) -> dict:
    """The payload of `ClinicalStore.calendar_events` on both backends (CAL-01, EXAMS-05).

    ``{"reminder": None | {"uid", "next_date", "interval_days", "sequence", "timestamp"},
    "tests": [{"uid", "exam_key", "start", "every", "unit", "anchor_day", "source",
    "cancelled", "sequence", "timestamp"}], "dates": [{"exam_key", "date"}]}``. `uid` is the
    entry's current (legacy) 32-hex identifier, `timestamp` its DTSTAMP text, and `exam_key`
    None for a cancelled entry, whose exam is no longer known. Tests are in uid order, as
    `calendar` writes them, and follow the precedence of PANEL_EXAM_PLANNING.md 3.2. `dates`
    (additive, 6.2) holds each date the owner typed and has not used up, in exam key order; it
    has no legacy entry, so `calendar` (``reminder.ics``) leaves it out (section 7).
    """
    return {
        "reminder": None
        if reminder is None
        else {
            "uid": reminder["uid"],
            "next_date": reminder["next_date"],
            "interval_days": reminder["interval_days"],
            "sequence": reminder["sequence"],
            "timestamp": reminder["timestamp"],
        },
        "tests": [
            {
                "uid": event["uid"],
                "exam_key": None
                if event["event"].get("cancelled")
                else exam_keys.get(event["uid"]),
                "start": event["event"]["start"],
                "every": event["event"]["every"],
                "unit": event["event"]["unit"],
                "anchor_day": event["event"].get("anchor_day"),
                "source": event["event"]["source"],
                "cancelled": bool(event["event"].get("cancelled")),
                "sequence": event["sequence"],
                "timestamp": event["timestamp"],
            }
            for event in events
        ],
        "dates": [{"exam_key": entry["exam_key"], "date": entry["date"]} for entry in dates or []],
    }


def fold_line(line: str) -> str:
    """Fold one content line at 75 octets (RFC 5545 section 3.1).

    Each continuation starts with CRLF and one space, which counts toward its 75 octets, and a
    fold never falls inside a UTF-8 sequence.
    """
    encoded = line.encode()
    parts = []
    limit = _ICS_LINE_OCTETS
    while len(encoded) > limit:
        cut = limit
        # Step back over continuation bytes so the fold lands between two characters.
        while cut > 0 and encoded[cut] & 0xC0 == 0x80:
            cut -= 1
        parts.append(encoded[:cut])
        encoded = encoded[cut:]
        limit = _ICS_LINE_OCTETS - 1
    parts.append(encoded)
    return b"\r\n ".join(parts).decode()


def _alarm(description: str) -> list[str]:
    return [
        "BEGIN:VALARM",
        "TRIGGER:-P1D",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{description}",
        "END:VALARM",
        "END:VEVENT",
    ]


def repeat_rule(start: date, every: int, unit: str, anchor_day: int | None = None) -> str:
    """An RRULE that repeats like `add_interval`, also from the 29th to the 31st of a month.

    A plain monthly rule skips months without that day; picking the last of the days up to the
    anchor day keeps the occurrence on the last day of shorter months instead. `anchor_day` is
    the day of the month the interval counts from; a 31 January anchor gives a start on
    28 February and month-end dates after it.
    """
    rule = f"RRULE:FREQ={_FREQUENCIES[unit]};INTERVAL={every}"
    day = max(start.day, anchor_day or 0)
    if unit in {"months", "years"} and day > 28:
        days = ",".join(str(value) for value in range(28, day + 1))
        month = f";BYMONTH={start.month}" if unit == "years" else ""
        rule += f"{month};BYMONTHDAY={days};BYSETPOS=-1"
    return rule


def _item_event(event: dict) -> list[str]:
    details = event["event"]
    start = date.fromisoformat(details["start"])
    lines = [
        "BEGIN:VEVENT",
        f"UID:{event['uid']}@personal-health",
        f"DTSTAMP:{event['timestamp']}",
        f"SEQUENCE:{event['sequence']}",
        f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
        f"SUMMARY:{_ITEM_SUMMARY}",
        "CLASS:PRIVATE",
        "TRANSP:TRANSPARENT",
    ]
    if details.get("cancelled"):
        return [*lines, "STATUS:CANCELLED", "END:VEVENT"]
    origin = "you set" if details["source"] == "owner" else "taken from a saved test request"
    lines += [
        (
            f"DESCRIPTION:Repeat interval {origin}. When to test is your clinician's decision."
            " Open Personal Health for the details."
        ),
        repeat_rule(start, details["every"], details["unit"], details.get("anchor_day")),
    ]
    return lines + _alarm(_ITEM_SUMMARY)


def _document_fields(request: Request) -> dict:
    values = request.headers.getlist("x-clinical-metadata")
    maximum = (MAX_FIELDS_BYTES + 2) // 3 * 4
    if len(values) != 1 or not values[0].isascii() or len(values[0]) > maximum:
        raise HTTPException(422, "Invalid document metadata")
    try:
        decoded = b64decode(values[0], validate=True)
    except ValueError:
        raise HTTPException(422, "Invalid document metadata") from None
    if len(decoded) > MAX_FIELDS_BYTES or request.scope["query_string"]:
        raise HTTPException(422, "Invalid document metadata")
    return parse_fields(decoded, {"category", "title", "date", "filename", "note"})


def _override(fields: dict) -> dict | None:
    """The owner's repeat interval from a request body; None clears it."""
    every, unit = fields.get("every"), fields.get("unit")
    if every is None:
        if unit is not None:
            raise HTTPException(422, "Give the repeat interval with its unit")
        return None
    if not clinical_exams.valid_interval(every, unit):
        raise HTTPException(
            422, "Use 1 to 730 days, 1 to 104 weeks, 1 to 60 months or 1 to 5 years"
        )
    return {"every": every, "unit": unit}


def _identifier(value: str) -> str:
    if _ID_PATTERN.fullmatch(value) is None:
        raise HTTPException(404, "Clinical record not found")
    return value


def _names_link_exam(name: str, exam_key: str) -> bool:
    """False when the typed name names a known test other than the row's (HS M2a, CR3).

    A name no exam is known by is allowed. A row from a urine section may carry its bare
    printed name ("Glucose"), read as the extractor reads it inside that section.
    """
    named = clinical_exams.exam_key_for_name(name)
    if named is None or named == exam_key:
        return True
    return any(
        clinical_exams.exam_key_for_name(name, section) == exam_key
        for section in clinical_exams.URINE_SECTIONS
    )


# The by-hand row a typed result is entered for: all three fields, or none (D1).
_BY_HAND_LINK = ("document_id", "source_page", "exam_key")


def _by_hand_link(fields: dict) -> dict | None:
    """The `document_id`, `source_page` and `exam_key` of a result typed from "Enter by hand",
    checked for shape only, or None for a result typed on its own; the row is checked against
    the stored review by the caller."""
    given = [name for name in _BY_HAND_LINK if fields.get(name) is not None]
    if not given:
        return None
    document, page, exam = (fields.get(name) for name in _BY_HAND_LINK)
    if (
        len(given) != len(_BY_HAND_LINK)
        or not isinstance(document, str)
        or _ID_PATTERN.fullmatch(document) is None
        or type(page) is not int
        or not 1 <= page <= 10_000
        or not isinstance(exam, str)
        or clinical_exams.exam_label(exam) is None
    ):
        raise HTTPException(422, BY_HAND_LINK_MISSING)
    return {"document_id": document, "source_page": page, "exam_key": exam}


def create_clinical_router(
    home: Path,
    *,
    store=None,
    env_file: Path | None = None,
    crosscheck_transport: openrouter_client.Transport | None = None,
    render_pages: Callable | None = None,
) -> APIRouter:
    """Serve the owner's clinical records.

    `store` is the clinical store to serve; by default the SQLite store in `home`. `home` is
    still the private directory for extraction and page rendering. `env_file` holds the
    cross-check configuration and defaults to `.env` in the checkout; the transport and the
    page renderer can be replaced, which the tests do.
    """
    if store is None:
        store = ClinicalStore(home)
    router = APIRouter(prefix="/v1/clinical", dependencies=[Depends(owner_only)])
    # Documents with a cross-check under way; a second request for one of them is refused.
    crosschecks: set[str] = set()
    # Uploads of the same file wait for each other, so a retry sent while the first attempt is
    # still extracting finds the saved document instead of starting a second extraction.
    uploads: dict[bytes, list] = {}

    @router.get("/status")
    async def status():
        return await run_in_threadpool(store.status)

    @router.post("/documents", status_code=201)
    async def add_document(request: Request, response: Response):
        fields = _document_fields(request)
        category = fields.get("category")
        if not isinstance(category, str) or category not in DOCUMENT_CATEGORIES:
            raise HTTPException(422, "Choose a document category")
        media = media_type(request)
        if media not in _FILE_TYPES:
            raise HTTPException(415, "Choose a PDF, JPEG or PNG document")
        signature, extension = _FILE_TYPES[media]
        filename = clean_text(fields.get("filename"), 150)
        if any(char in filename for char in "/\\:"):
            raise HTTPException(422, "Use a document filename without a path")
        allowed_suffixes = {".jpg", ".jpeg"} if extension == "jpg" else {"." + extension}
        if Path(filename).suffix.casefold() not in allowed_suffixes:
            raise HTTPException(422, "The document extension does not match the declared format")
        metadata = {
            "category": category,
            "title": clean_text(fields.get("title"), 160),
            "date": calendar_date(fields["date"]) if fields.get("date") else None,
            "filename": filename,
            "media_type": media,
        }
        note = clean_text(fields.get("note"), 600, optional=True)
        if note:
            metadata["note"] = note
        raw = await read_body(request, MAX_DOCUMENT_BYTES)
        if len(raw) <= len(signature) or not raw.startswith(signature):
            raise HTTPException(422, "The document does not match the declared format")
        content_key = sha256(raw).digest()
        upload = uploads.setdefault(content_key, [asyncio.Lock(), 0])
        upload[1] += 1
        try:
            async with upload[0]:
                # Look for the file before the slow extraction: a duplicate returns at once.
                saved = await run_in_threadpool(store.find_document, metadata, raw)
                created = False
                if saved is None:
                    if media == "application/pdf":
                        metadata["_review"] = await run_in_threadpool(
                            clinical_exams.inspect_pdf, raw, private_directory=home
                        )
                    saved, created = await run_in_threadpool(store.capture_document, metadata, raw)
        finally:
            upload[1] -= 1
            if not upload[1]:
                uploads.pop(content_key, None)
        if not created:
            response.status_code = 200
        return {**saved, "created": created}

    @router.get("/documents/{identifier}")
    async def get_document(identifier: str):
        result = await run_in_threadpool(store.document, _identifier(identifier))
        if result is None:
            raise HTTPException(404, "Clinical record not found")
        metadata, content = result
        media = metadata["media_type"]
        extension = _FILE_TYPES[media][1]
        return Response(
            content,
            media_type=media,
            headers={
                "Content-Disposition": f'attachment; filename="document.{extension}"; '
                f"filename*=UTF-8''{quote(metadata['filename'], safe='')}",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/documents/{identifier}", status_code=204)
    async def delete_document(identifier: str):
        if not await run_in_threadpool(store.delete_entry, _identifier(identifier), document=True):
            raise HTTPException(404, "Clinical record not found")
        return Response(status_code=204)

    @router.patch("/documents/{identifier}")
    async def correct_document(identifier: str, request: Request):
        fields = await read_fields(request, {"category", "date"})
        category = fields.get("category")
        if not isinstance(category, str) or category not in DOCUMENT_CATEGORIES:
            raise HTTPException(422, "Choose a document category")
        document_date = calendar_date(fields["date"]) if fields.get("date") else None
        saved = await run_in_threadpool(
            store.update_document, _identifier(identifier), category, document_date
        )
        if saved is None:
            raise HTTPException(404, "Clinical record not found")
        return saved

    @router.get("/documents/{identifier}/review")
    async def get_review(identifier: str):
        review = await run_in_threadpool(store.review, _identifier(identifier))
        if review is None:
            raise HTTPException(404, "Clinical record not found")
        # The rule a cross-check of this document is judged under, from its stored review
        # (OCR_AGREEMENT 3.1, 5.3); the page counts come with the stored review when read.
        return {
            **review,
            "agreement_rule": panel_crosscheck.agreement_rule(review),
            # True exactly when the rows of this review are by-hand rows (OCR_AGREEMENT 4.1).
            "by_hand_required": _by_hand_required(review.get("category"), review),
        }

    @router.post("/documents/{identifier}/review")
    async def accept_review(identifier: str, request: Request):
        identifier = _identifier(identifier)
        fields = await read_fields(request, {"date", "indices"})
        result_date = calendar_date(fields.get("date"))
        selection = fields.get("indices")
        if not isinstance(selection, list) or not 1 <= len(selection) <= 250:
            raise HTTPException(422, "Select the results you checked against the report")
        review = await run_in_threadpool(store.review, identifier)
        if review is None:
            raise HTTPException(404, "Clinical record not found")
        # Candidates are only offered while the owner's category for the document is "lab".
        rows = review["candidates"]
        if review["category"] != "lab" or any(
            type(index) is not int or not 0 <= index < len(rows) for index in selection
        ):
            raise HTTPException(422, "Select valid results from a lab report")
        candidates = [rows[index] for index in sorted(set(selection))]
        if any(row.get("by_hand") for row in candidates):
            # A value read only on this PC from a scanned page is never approved from here,
            # whatever the request says (OCR_AGREEMENT 4.1, F-m11).
            raise HTTPException(409, BY_HAND_REFUSAL)
        if any(row.get("stale") and not row.get("approved") for row in candidates):
            # An AI draft from before drafts kept the printed name and section may have been
            # placed on the wrong test; only a new cross-check can place it again.
            raise HTTPException(
                409,
                "An AI draft you selected was made by an earlier version of the cross-check. "
                "Run the cross-check again, then review its drafts",
            )
        if any(row.get("date") and row["date"] != result_date for row in candidates):
            raise HTTPException(422, "Review results separately by their reported collection date")
        saved = await run_in_threadpool(store.save_review, identifier, candidates, result_date)
        return {"saved": saved}

    @router.get("/crosscheck/config")
    async def crosscheck_config():
        config, problem = await run_in_threadpool(openrouter_client.config_status, env_file)
        return {
            "configured": config is not None,
            "model": config.model if config else None,
            "reason": problem,
            "renderer": clinical_exams.can_render_pdf_pages(),
            "max_pages": clinical_exams.RENDER_MAX_PAGES,
        }

    @router.post("/documents/{identifier}/crosscheck")
    async def crosscheck_document(identifier: str, request: Request):
        identifier = _identifier(identifier)
        fields = await read_fields(request, {"consent"})
        # Full pages leave this computer, so each request has to say so itself.
        if fields.get("consent") is not True:
            raise HTTPException(422, "Confirm that the full pages may be sent")
        if identifier in crosschecks:
            raise HTTPException(409, "A cross-check of this document is already running")
        crosschecks.add(identifier)
        try:
            return await run_in_threadpool(
                panel_crosscheck.run,
                store,
                home,
                identifier,
                env_file=env_file,
                transport=crosscheck_transport,
                render=render_pages,
            )
        except panel_crosscheck.CrossCheckFailure as failure:
            if failure.reason == panel_crosscheck.SHARING_STOPPED:
                # "Stop all sharing" holds: nothing was rendered or sent (security M-1).
                raise HTTPException(403, SHARING_STOPPED_DETAIL) from None
            if failure.reason == panel_crosscheck.SHARING_STOPPED_DURING:
                # The first send may have reached OpenRouter; no retry, nothing saved.
                raise HTTPException(403, SHARING_STOPPED_DURING_DETAIL) from None
            if failure.reason == panel_crosscheck.REVIEW_CHANGED:
                raise HTTPException(409, REVIEW_CHANGED_DETAIL) from None
            if failure.reason == "not-found":
                raise HTTPException(404, "Clinical record not found") from None
            if failure.reason == "not-lab":
                raise HTTPException(422, "Only a lab report can be cross-checked") from None
            if failure.reason == "not-configured":
                raise HTTPException(503, "Cross-check is not set up") from None
            raise HTTPException(502, failure.reason) from None
        finally:
            crosschecks.discard(identifier)

    @router.get("/egress")
    async def egress():
        sends = await run_in_threadpool(store.egress)
        # Sends logged before the page hashes existed read null (security C5).
        return {"sends": [{**send, "page_sha256": send.get("page_sha256")} for send in sends]}

    @router.get("/panels")
    async def panels():
        return await run_in_threadpool(store.panels)

    @router.post("/followup", status_code=201)
    async def add_followup(request: Request):
        fields = await read_fields(request, {"label", "note"})
        plan = {"label": clean_text(fields.get("label"), 160), "status": "discuss"}
        if note := clean_text(fields.get("note"), 600, optional=True):
            plan["note"] = note
        return await run_in_threadpool(store.add_followup, plan)

    @router.patch("/followup/{identifier}")
    async def update_followup(identifier: str, request: Request):
        fields = await read_fields(request, {"status", "every", "unit"})
        if not fields:
            raise HTTPException(422, "Choose a follow-up status or repeat interval")
        status = fields.get("status")
        if "status" in fields and (not isinstance(status, str) or status not in FOLLOWUP_STATUSES):
            raise HTTPException(422, "Choose a follow-up status")
        override = _KEEP
        if "every" in fields:
            override = _override(fields)
        elif "unit" in fields:
            raise HTTPException(422, "Give the repeat interval with its unit")
        saved = await run_in_threadpool(
            partial(store.update_followup, override=override), _identifier(identifier), status
        )
        if saved is None:
            raise HTTPException(404, "Follow-up item not found")
        return saved

    @router.delete("/followup/{identifier}", status_code=204)
    async def delete_followup(identifier: str):
        deleted = await run_in_threadpool(store.delete_followup, _identifier(identifier))
        if deleted is None:
            raise HTTPException(404, "Follow-up item not found")
        if not deleted:
            raise HTTPException(409, "This item comes from a saved test request")
        return Response(status_code=204)

    @router.post("/results", status_code=201)
    async def add_result(request: Request):
        fields = await read_fields(
            request,
            {"date", "name", "value", "unit", "reference_range", *_BY_HAND_LINK},
        )
        record = {
            "date": calendar_date(fields.get("date")),
            "name": clean_text(fields.get("name"), 160),
            "value": clean_text(fields.get("value"), 80),
            "unit": clean_text(fields.get("unit"), 60, optional=True),
        }
        reference = clean_text(fields.get("reference_range"), 120, optional=True)
        if reference:
            record["reference_range"] = reference
        if link := _by_hand_link(fields):
            # Typed from "Enter by hand": saved with the row's report, page and exam, so the
            # row counts as entered and a later check does not save it again (D1). A name that
            # names another known test is refused (HS M2a, CR3); the store checks the row in
            # the transaction that saves the result (CR2, CR4).
            if not _names_link_exam(record["name"], link["exam_key"]):
                raise HTTPException(422, BY_HAND_NAME_MISMATCH)
            record.update(link)
        saved = await run_in_threadpool(store.save_entry, record)
        return {**saved, "verification": "owner"}

    @router.delete("/results/{identifier}", status_code=204)
    async def delete_result(identifier: str):
        if not await run_in_threadpool(store.delete_entry, _identifier(identifier), document=False):
            raise HTTPException(404, "Clinical record not found")
        return Response(status_code=204)

    @router.put("/reminder")
    async def save_reminder(request: Request):
        fields = await read_fields(request, {"next_date", "interval_days"})
        interval = fields.get("interval_days")
        if interval is not None and (type(interval) is not int or not 1 <= interval <= 3660):
            raise HTTPException(422, "Use a whole number of days from 1 to 3660")
        # A reminder is the one date that may lie in the future.
        next_date = calendar_date(fields.get("next_date"), allow_future=True)
        reminder = {"next_date": next_date, "interval_days": interval}
        return await run_in_threadpool(store.save_reminder, reminder)

    @router.get("/reminder.ics")
    async def calendar():
        export = await run_in_threadpool(store.calendar)
        if export is None:
            raise HTTPException(404, "No reminder or repeating checklist item is saved")
        return Response(
            export,
            media_type="text/calendar",
            headers={"Content-Disposition": 'attachment; filename="appointment-reminder.ics"'},
        )

    @router.delete("/reminder", status_code=204)
    async def delete_reminder():
        await run_in_threadpool(store.delete_reminder)
        return Response(status_code=204)

    return router
