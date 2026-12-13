"""Cross-check of locally extracted lab rows against a second reading, and the results view.

Two readings of one report line are only treated as the same when the test, the page, the value
and the unit all match. Everything here compares; nothing interprets a result.

Agreement rules (OCR_AGREEMENT.md 3, ADR-024). The rule follows the document's stored review,
never the environment:
- ``value-unit`` (ADR-014): test, page, value and unit, with the strict value rule of
  ``ocr_agreement.scan_values_agree`` for every document (lead decision M3).
- ``scan-strict``: also the printed range and the printed flag, for every document whose stored
  review was read by OCR, whatever the engine (L1). Only this rule gives ``range_mismatch`` and
  ``flag_mismatch``, and its readings in the record always name ``reference`` and ``flag``.
"""

import hashlib
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

# `ocr_agreement` imports this module in turn; it is only used at call time here, never at
# import time, so either module may be imported first.
from . import clinical_exams, ocr_agreement, openrouter_client

LOGGER = logging.getLogger(__name__)
# The two last outcomes occur only under `scan-strict` (OCR_AGREEMENT 3.5); a `value-unit` record
# counts them as zero. Written out: `ocr_agreement.NEW_OUTCOMES` may not exist yet at import time.
OUTCOMES = (
    "agree",
    "value_mismatch",
    "unit_mismatch",
    "local_only",
    "model_only",
    "range_mismatch",
    "flag_mismatch",
)
VALUE_UNIT = "value-unit"
SCAN_STRICT = "scan-strict"
AGREEMENT_RULES = (VALUE_UNIT, SCAN_STRICT)
# The stored limits of a reading's printed range and flag (migration 0014, the PostgreSQL store).
MAX_READING_REFERENCE = 240
MAX_READING_FLAG = 8
PROVIDER_REASONS = {
    "provider-error",
    "provider-timeout",
    "provider-invalid-response",
    "provider-rejected-key",
    "render-failed",
}
# Refusals of `run` that are not provider failures. "sharing-stopped": "Stop all sharing" is on
# (security M-1), so nothing was rendered or sent. "review-changed": the stored review now names
# another agreement rule than the one the readings were compared under (review L1), so nothing
# was saved.
SHARING_STOPPED = "sharing-stopped"
REVIEW_CHANGED = "review-changed"
# "Stop all sharing" was turned on after the first send and before its retry (HS-BATCH-3 m2):
# no retry left, the send is closed as "sharing-stopped" in the send log and nothing is saved.
SHARING_STOPPED_DURING = "sharing-stopped-during"
OTHER_GROUP = ("other", "Other results")
# The longest printed reference range a saved result holds, as for one the owner types in.
MAX_REFERENCE_CHARS = 120
_COMPARATORS = {"<": "<", ">": ">", "≤": "≤", "≥": "≥", "<=": "≤", ">=": "≥"}
_SIGN = r"(?:<=|>=|[<>≤≥])"
_DIGITS = r"\d(?:[\d.,]*\d)?"
_NUMBER = re.compile(rf"(?P<comparator>{_SIGN})?\s*\+?(?P<number>{_DIGITS})", re.ASCII)
# A thousands group never starts with zero: "0.350" is not three hundred and fifty.
_GROUPED = r"[1-9]\d{{0,2}}(?:{group}\d{{3}})+"
_THOUSANDS_POINT = re.compile(r"[1-9]\d{0,2}(?:\.\d{3})+")
# Points in the place of thousands separators, under a group that starts with zero.
_ZERO_GROUP_POINT = re.compile(r"0\d{0,2}(?:\.\d{3})+")
NUMBER_STYLES = ("comma-decimal", "point-decimal")
_PRINTED_DATE = re.compile(
    r"(?<!\d)(?:(?P<iso>\d{4}-\d{2}-\d{2})|(?P<first>\d{1,2})[/.-](?P<second>\d{1,2})[/.-]"
    r"(?P<year>\d{4}|\d{2}))(?!\d)"
)
_REFERENCE_INTERVAL = re.compile(
    rf"(?P<low>{_DIGITS})\s*(?:-|a|ate|to)\s*(?P<high>{_DIGITS})(?:\s*(?P<unit>[^\d\s].*))?"
)
_REFERENCE_LIMIT = re.compile(
    rf"(?P<comparator>{_SIGN})\s*(?P<bound>{_DIGITS})(?:\s*(?P<unit>[^\d\s].*))?"
)
# A count per microscope field ("/HPF", "p/campo"): urine sediment, never a blood count.
_FIELD_UNIT = re.compile(r"(?<![a-z])(?:hpf|lpf|campo|cga)(?![a-z])")
# Words of a printed heading or specimen line ("URINALYSIS > Dipstick", "Material: soro") that
# place a row of the second reading. A heading with words of two kinds places nothing.
_URINE_WORDS = re.compile(
    r"(?<![a-z])(?:urin\w*|uroanalise|eas|msu|mid[ -]?stream|sumario de urina|"
    # "Sedimento" and "Sedimentoscopia" head the urine sediment, as in the local extractor.
    r"sedimento(?:scopia)?)(?![a-z])"
)
# Chemistry of urine ("Bioquímica urinária", "Urinary biochemistry") is a urine section, not a
# blood one; the phrase is read as urine before the blood words are looked for.
_URINE_CHEMISTRY = re.compile(
    r"(?<![a-z])(?:bioquimica (?:urinaria|(?:da |de )?urina)|(?:urinary|urine) biochemistry|"
    r"biochemistry,? (?:of )?urine)(?![a-z])"
)
_BLOOD_WORDS = re.compile(
    r"(?<![a-z])(?:sangue|soro|plasma|blood|serum|ha?ematolog\w*|hemograma|bioquimica|"
    r"biochemistry|(?:clinical|general) chemistry|hormonios|hormones|endocrinolog\w*|"
    r"coagula\w*|sorologia|serology|imunologia|immunology)(?![a-z])"
)
_OTHER_SPECIMEN_WORDS = re.compile(
    r"(?<![a-z])(?:fezes|faeces|feces|stool|parasitolog\w*|coprolog\w*|swab|sputum|escarro|"
    r"semen|espermograma|liquor|csf|cerebrospinal)(?![a-z])"
)
_DIPSTICK_WORDS = re.compile(
    r"(?<![a-z])(?:dipstick|tira reagente|reagent strip|quimic\w*|chemical|chemistry|"
    r"elementos anormais)(?![a-z])"
)
_MICROSCOPY_WORDS = re.compile(r"(?<![a-z])(?:micro\w*|sediment\w*)(?![a-z])")
NAME_MAPPING = "name_mapping"
# A row whose printed name must never be mapped to an exam afterwards.
NAME_UNMAPPED = "none"


class CrossCheckFailure(Exception):
    """A cross-check that did not complete, described by a fixed reason class only."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _number_readings(number: str, style: str | None = None) -> set[Decimal]:
    """Every number the printed digits can stand for under comma or point decimals.

    In a document that writes a decimal comma ("comma-decimal"), a point followed by groups of
    exactly three digits and no comma is a thousands separator, so "6.200" is 6200 there. A
    group that starts with zero is never thousands: "0.350" in such a document fits neither
    convention and has no reading at all.
    """
    if number.isdecimal():
        return {Decimal(number)}
    if style == "comma-decimal" and _THOUSANDS_POINT.fullmatch(number):
        return {Decimal(number.replace(".", ""))}
    if style == "comma-decimal" and _ZERO_GROUP_POINT.fullmatch(number):
        return set()
    readings = set()
    for decimal_mark, group_mark in ((",", "."), (".", ",")):
        whole, mark, fraction = number.partition(decimal_mark)
        if mark and (not fraction.isdecimal() or not whole):
            continue
        grouped = re.fullmatch(_GROUPED.format(group=re.escape(group_mark)), whole)
        if not (whole.isdecimal() or grouped):
            continue
        digits = whole.replace(group_mark, "")
        readings.add(Decimal(f"{digits}.{fraction}" if mark else digits))
    return readings


def value_readings(value: str, style: str | None = None) -> frozenset[tuple[str, Decimal]]:
    """Read a printed value as comparator and number; empty when it is not a plain number."""
    match = _NUMBER.fullmatch(" ".join(value.split()))
    if match is None:
        return frozenset()
    comparator = _COMPARATORS.get(match["comparator"] or "", "")
    readings = _number_readings(match["number"], style)
    return frozenset((comparator, number) for number in readings)


def _wording(value: str) -> str:
    folded = clinical_exams.fold_text(value).replace("-", " ")
    return " ".join(folded.split()).strip(" .:;")


def values_agree(first: str, second: str) -> bool:
    """Compare two printed values: as numbers when both are numbers, otherwise as wording.

    Numbers agree when they print the same digits and can stand for the same amount, so a
    decimal comma equals a decimal point and "4.500" equals "4500", but "4.500" is not "4,5".
    """
    one, other = value_readings(first), value_readings(second)
    if one or other:
        return bool(one & other) and re.sub(r"\D", "", first) == re.sub(r"\D", "", second)
    return bool(_wording(first)) and _wording(first) == _wording(second)


def _unit(value: str) -> str:
    return "".join(clinical_exams.fold_text(value).split())


def units_agree(first: str, second: str) -> bool:
    return _unit(first) == _unit(second)


def numeric_value(value: str, style: str | None = None) -> float | None:
    """A number for charts, only when the printed value has no comparator and one meaning.

    `style` is the document's number style; it never changes how two readings are compared.
    """
    readings = value_readings(value, style)
    if len(readings) != 1:
        return None
    comparator, number = next(iter(readings))
    return None if comparator else float(number)


def _bound(text: str, style: str | None) -> Decimal | None:
    readings = _number_readings(text, style)
    return next(iter(readings)) if len(readings) == 1 else None


def parse_reference(reference: str | None, unit: str = "", style: str | None = None) -> dict | None:
    """Read "70 a 99", "70-99", "< 200" or "> 40"; None for anything else.

    A unit written after the range must be the unit of the result. Bounds of an interval are
    inclusive; a bound written with < or > is not.
    """
    if not isinstance(reference, str):
        return None
    text = " ".join(clinical_exams.fold_text(reference).split()).strip()
    if len(text) >= 2 and (text[0], text[-1]) in {("(", ")"), ("[", "]")}:
        text = text[1:-1].strip()
    interval = _REFERENCE_INTERVAL.fullmatch(text)
    limit = None if interval else _REFERENCE_LIMIT.fullmatch(text)
    match = interval or limit
    if match is None or (match["unit"] and _unit(match["unit"]) != _unit(unit)):
        return None
    if interval:
        low, high = _bound(interval["low"], style), _bound(interval["high"], style)
        if low is None or high is None or low > high:
            return None
        return {"low": low, "high": high, "low_inclusive": True, "high_inclusive": True}
    bound = _bound(limit["bound"], style)
    if bound is None:
        return None
    comparator = _COMPARATORS[limit["comparator"]]
    inclusive = comparator in {"≤", "≥"}
    if comparator in {"<", "≤"}:
        return {"low": None, "high": bound, "low_inclusive": True, "high_inclusive": inclusive}
    return {"low": bound, "high": None, "low_inclusive": inclusive, "high_inclusive": True}


def reference_flag(value: str, reference: dict | None, style: str | None = None) -> str | None:
    """Place a plain numeric value against parsed bounds; None when either is missing."""
    readings = value_readings(value, style)
    if reference is None or len(readings) != 1:
        return None
    comparator, number = next(iter(readings))
    if comparator:
        return None
    low, high = reference["low"], reference["high"]
    if low is not None and (number < low or (number == low and not reference["low_inclusive"])):
        return "below"
    if high is not None and (number > high or (number == high and not reference["high_inclusive"])):
        return "above"
    return "within"


def date_readings(printed: str) -> set[str]:
    """ISO dates a printed date can stand for; empty unless exactly one date is printed.

    Numeric dates are read day first (DD/MM/YYYY or DD/MM/YY), as Australian and Brazilian
    reports print them. The month-first reading is used only when the day-first one is not a
    calendar date at all (02/13/2025), so an ambiguous date never agrees through its month-first
    reading. A two-digit year stands for 2000-2099; a date outside the accepted range is unusable.
    """
    found = list(_PRINTED_DATE.finditer(printed))
    if len(found) != 1:
        return set()
    match = found[0]
    if match["iso"]:
        value = _calendar_date(*map(int, match["iso"].split("-")))
    else:
        first, second, year = int(match["first"]), int(match["second"]), int(match["year"])
        if len(match["year"]) == 2:
            year += 2000
        value = _calendar_date(year, second, first) or _calendar_date(year, first, second)
    if value is None or not clinical_exams.EARLIEST_DATE <= value <= date.today():
        return set()
    return {value.isoformat()}


def _calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def resolve_date(review: dict, rows: list[dict]) -> dict:
    """Decide the collection date for automatic import; `used` is None when there is none.

    The local date is used only when the second reading printed the same date ("agreed"). When
    the second reading printed none ("local_only") the date was not compared, so nothing is
    imported automatically and the local date waits for the owner's review with the values.
    """
    local = {row["date"] for row in review.get("candidates", []) if row.get("date")}
    if review.get("report_date"):
        local.add(review["report_date"])
    printed = list(dict.fromkeys(row["date"] for row in rows if row.get("date")))
    outcome = {"status": "missing", "local": None, "model": printed, "used": None}
    if len(local) != 1:
        return outcome
    found = next(iter(local))
    if not isinstance(found, str) or found not in date_readings(found):
        return outcome
    outcome["local"] = found
    if not printed:
        return {**outcome, "status": "local_only"}
    if all(found in date_readings(value) for value in printed):
        return {**outcome, "status": "agreed", "used": found}
    return {**outcome, "status": "mismatch"}


def agreement_rule(review: object) -> str:
    """The rule a document is judged under, from its stored review only (OCR_AGREEMENT 3.1).

    `scan-strict` when the stored review was read by OCR (`method == "ocr"`), whatever the
    engine, Windows OCR included (L1); `value-unit` for everything else.
    """
    return SCAN_STRICT if isinstance(review, dict) and review.get("method") == "ocr" else VALUE_UNIT


def by_hand_review(review: object) -> bool:
    """A stored review whose rows are agreement-only votes, never values to approve (3.1, 4.1).

    Only a review read by Tesseract: Windows OCR rows stay offered for review, as before. The
    stored review decides, so a document read by Tesseract stays protected after
    `PHI_OCR_ENGINE` changes.
    """
    return (
        isinstance(review, dict)
        and review.get("method") == "ocr"
        and review.get("ocr_engine") == "tesseract"
    )


def _text(value: object) -> str:
    """A printed field as compared text; an absent field (None) is empty, never "None"."""
    return "" if value is None else str(value)


def _reading(row: dict) -> dict:
    return {"value": _text(row.get("value")), "unit": _text(row.get("unit"))}


def result_key(row: dict) -> tuple:
    """Identify a result row by content, whatever spelling the extractor used for it."""
    value = clinical_exams.fold_text(str(row.get("value", "")))
    unit = clinical_exams.fold_text(str(row.get("unit", "")))
    return row.get("name"), "".join(value.split()), "".join(unit.split()), row.get("source_page")


def item_key(item: dict) -> tuple | None:
    """The content key of the draft row behind a cross-check item, if it has one."""
    local = item.get("local")
    if not isinstance(local, dict):
        return None
    return result_key({"name": item.get("name"), **local, "source_page": item.get("page")})


def require_rule(review: object, record: dict) -> str:
    """The record's rule, when it is still the rule of the stored review (review L1).

    The readings were compared under the rule of the review `run` read. When the stored review
    changed since then and now names another rule, nothing may be saved under the old one:
    raises CrossCheckFailure("review-changed"). A record that names no rule was compared under
    `value-unit`.
    """
    rule = record.get("agreement_rule") or VALUE_UNIT
    if rule != agreement_rule(review):
        raise CrossCheckFailure(REVIEW_CHANGED)
    return rule


def agreed_candidates(
    items: list[dict], candidates: list[dict], rule: str, *, style: str | None = None
) -> list[dict]:
    """The stored candidate rows a cross-check saves: those behind its `agree` items.

    The saved row is the stored local candidate the item names (`item_key`). Under
    `scan-strict` it is saved only when its printed range and flag are the ones the readings
    were compared with (review L1): a candidate whose range or flag, as a record holds it,
    differs from the item's `local` reading (the review changed while the check ran) is
    skipped and stays for the owner.

    `style` is the number style the readings were compared under (the `style` given to
    `compare`, `ocr_agreement.strict_number_style`). With it, a row whose value agreed only
    through the swap allowance is returned as a copy whose `value` is
    `ocr_agreement.saved_value` (OCR_AGREEMENT 3.3, security review L4): `5,5` for a local
    `5.5` and a model `5,5` in a comma-decimal report. Every other field, and every other row,
    is the stored candidate as it is. Without `style` (the default) the stored candidate is
    returned unchanged. A copy's `result_key` differs from its draft's: a caller that passes
    `style` must key the saved row by the stored candidate, not by the copy.
    """
    stored = {result_key(candidate): candidate for candidate in candidates}
    saved = []
    for item in items:
        key = item_key(item) if item.get("outcome") == "agree" else None
        candidate = stored.get(key) if key else None
        if candidate is None:
            continue
        if rule == SCAN_STRICT:
            local = item["local"]
            if _stored_reference(candidate.get("reference_range")) != local.get("reference"):
                continue
            if stored_flag(candidate.get("printed_flag")) != local.get("flag"):
                continue
        model = item.get("model")
        if style is not None and isinstance(model, dict):
            value = ocr_agreement.saved_value(candidate.get("value"), model.get("value"), style)
            if value != candidate.get("value"):
                candidate = {**candidate, "value": value}
        saved.append(candidate)
    return saved


def _same(first: dict, second: dict) -> bool:
    """The ADR-014 sameness used to place a row on a test; it never decides agreement."""
    return values_agree(first["value"], second["value"]) and units_agree(
        first["unit"], second["unit"]
    )


def stored_flag(value: object) -> str | None:
    """A printed flag as a cross-check record or a draft may hold it, or None.

    A flag that is absent, or that `ocr_agreement.flag_token` reads as unusable (over 8
    characters, not text, `openrouter_client.FLAG_UNUSABLE`, or failing the H1 normalisation),
    is stored as None: the unusable marker is never shown or saved. The comparison has already
    used the marker, so an item keeps its `flag_mismatch` outcome.
    """
    token = ocr_agreement.flag_token(value)
    if token is None or token is ocr_agreement.UNUSABLE or not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= MAX_READING_FLAG else None


def _stored_reference(value: object) -> str | None:
    """A printed range as a record holds it: text of 1 to 240 characters, else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= MAX_READING_REFERENCE else None


def _local_compared(row: dict) -> dict:
    """The four compared fields of a local candidate row, as printed (`scan-strict`)."""
    return {
        **_reading(row),
        "reference": row.get("reference_range"),
        "flag": row.get("printed_flag"),
    }


def _model_compared(row: dict) -> dict:
    """The four compared fields of a row of the second reading, as printed (`scan-strict`)."""
    return {**_reading(row), "reference": row.get("reference"), "flag": row.get("flag")}


def _recorded(reading: dict, rule: str) -> dict:
    """A reading as the cross-check record holds it.

    Under `value-unit` only the value and the unit, as before. Under `scan-strict` also the
    printed range and flag, each a string or None, never an unusable marker.
    """
    recorded = {"value": reading["value"], "unit": reading["unit"]}
    if rule == SCAN_STRICT:
        recorded["reference"] = _stored_reference(reading.get("reference"))
        recorded["flag"] = stored_flag(reading.get("flag"))
    return recorded


def _judge(local: dict, model: dict, rule: str = VALUE_UNIT, style: str | None = None) -> str:
    """The outcome of one pair under `rule`: "agree" or the first failing field's outcome.

    Values are always judged by the strict value rule (M3), with `style` the number style both
    readings show (M2)."""
    if rule == SCAN_STRICT:
        return ocr_agreement.judge_strict(local, model, style)
    return ocr_agreement.judge_value_unit(local, model, style)


def _one_reading(first: dict, second: dict, rule: str, style: str | None) -> bool:
    """Two rows of one reading for one test on one page that are the same line read twice.

    Under `scan-strict` only an identical reading of all four fields, as
    `ocr_agreement.compare_strict` groups them; under `value-unit` an identical value and unit,
    or a value and unit that agree under the strict value rule.
    """
    if rule == SCAN_STRICT:
        return first == second
    return first == second or _judge(first, second, VALUE_UNIT, style) == "agree"


def _item(key, name, page, outcome, local, model, duplicate=False) -> dict:
    return {
        "exam_key": key,
        "name": name,
        "page": page,
        "outcome": outcome,
        "local": local,
        "model": model,
        "duplicate": duplicate,
    }


def _printed(row: dict) -> dict:
    """The name, and the section when one was given, as the second reading printed a row."""
    printed = {"printed_name": row["name"]}
    if isinstance(row.get("section"), str) and row["section"]:
        printed["printed_section"] = row["section"]
    return printed


@lru_cache(maxsize=2048)
def _name_keys(name: str) -> tuple[str | None, str | None, str | None]:
    """The exam a printed name stands for anywhere, inside a urine section, and under a
    dipstick heading; the last two are only ever urine tests."""
    return (
        clinical_exams.exam_key_for_name(name),
        clinical_exams.exam_key_for_name(name, "urine"),
        clinical_exams.exam_key_for_name(name, "dipstick"),
    )


def _is_urine(key: str | None) -> bool:
    return key is not None and clinical_exams.exam_group(key) == "urine"


def _urine_like(row: dict) -> bool:
    """A worded result ("Negative", "Trace", "2-5") or a count per microscope field.

    The blood tests that share a bare name with a urine test ("Glucose", "Leucócitos",
    "Hemoglobina") print a number, never such a result.
    """
    return not value_readings(row["value"]) or _per_field(row)


def _per_field(row: dict) -> bool:
    return bool(_FIELD_UNIT.search(clinical_exams.fold_text(row["unit"])))


def placement(section: object) -> str | None:
    """Where a printed heading or specimen line puts a row.

    One of "urine", "dipstick", "microscopy" (parts of a urine section), "blood" or "other"
    (another specimen, such as stool); None when the text is missing or does not say, or names
    more than one kind of specimen.
    """
    if not isinstance(section, str) or not section.strip():
        return None
    text = " ".join(clinical_exams.fold_text(section).split())
    # Urine chemistry is urine: its "biochemistry" is not a blood heading.
    rest = _URINE_CHEMISTRY.sub(" urine ", text)
    urine, blood, other = (
        bool(words.search(rest)) for words in (_URINE_WORDS, _BLOOD_WORDS, _OTHER_SPECIMEN_WORDS)
    )
    if urine + blood + other != 1:
        return None
    if not urine:
        return "blood" if blood else "other"
    dipstick, microscopy = bool(_DIPSTICK_WORDS.search(text)), bool(_MICROSCOPY_WORDS.search(text))
    if dipstick != microscopy:
        return "dipstick" if dipstick else "microscopy"
    return "urine"


def _placed_key(row: dict, names: tuple, where: str) -> str | None:
    """The exam a row names under a heading that placed it; None when it names none there."""
    anywhere, in_urine, dipstick = names
    bare = bool(in_urine or dipstick) and not _is_urine(anywhere)
    if where == "blood":
        # No blood test that shares a bare name with a urine test prints such a result.
        return None if bare and _urine_like(row) else anywhere
    if where == "other":
        return None if bare else anywhere
    if where == "urine" and in_urine != dipstick and in_urine and dipstick:
        # Before a dipstick or microscopy heading "Leucocytes" may be the pad or the count.
        return in_urine if _per_field(row) else None
    return clinical_exams.exam_key_for_name(row["name"], where)


def _model_keys(local: dict[tuple, list[dict]], rows: list[dict]) -> list[str | None]:
    """The exam each row of the second reading names, read as the local reader reads names.

    A row the second reading printed under a heading or specimen line that places it is read
    as the local reader reads names there: under a urine heading a bare name ("Glucose") is
    the urine test and a test outside the urine group is nothing; under a blood or serum
    heading names keep their ordinary meaning, except a bare urine name with a worded or
    per-field result; under another specimen a bare urine name is nothing.

    A row without such a heading is placed by what the two readings found on its page.
    Urinalysis results the local reader read, rows naming a urinalysis test outright
    ("Nitrite", "Urine glucose") and rows under a urine heading show a urine section on the
    page; local rows of any other test, rows naming one that never prints in a urine section
    ("TSH") and rows under a blood heading show a part outside it. A bare name ("Glucose",
    "Hemoglobina", "Leucócitos") is then:
    - on a page with no urine section: the test it names anywhere, unless its result is worded
      or counted per field, which no blood test of that name is;
    - on a page with a urine section: never a test outside the urine group. It is a urine test
      only when placed there with confidence: the local reader read the identical reading for
      exactly one of the urine tests it may be, or the page shows no other part and the name
      has one urine meaning and either no other meaning or a worded or per-field result. A
      name that differs under a dipstick heading ("Leucocytes") is the microscopy count when
      counted per field. Two different readings placed on one urine test by the page alone
      are both ambiguous.
    On a page with a urine section, another test outside the urine group ("Creatinine") may
    be the urine measurement of it, so it too needs the local reader's identical reading.
    Ambiguous rows name nothing: they are unrecognised, never a blood test.
    """
    names = [_name_keys(row["name"]) for row in rows]
    places = [placement(row.get("section")) for row in rows]
    urinalysis = set(clinical_exams.PANEL_MEMBERS["urinalysis"])
    urine_pages = {page for page, key, _ in local if key in urinalysis}
    other_pages = {page for page, key, _ in local if key and not _is_urine(key)}
    for row, (anywhere, in_urine, dipstick), where in zip(rows, names, places, strict=True):
        if where in clinical_exams.URINE_SECTIONS or anywhere in urinalysis:
            urine_pages.add(row["page"])
        elif where == "blood" or (
            where is None and anywhere and not _is_urine(anywhere) and not (in_urine or dipstick)
        ):
            other_pages.add(row["page"])

    def agreed(page: int, options: set[str], row: dict) -> str | None:
        found = [
            key
            for key in options
            if any(_same(_reading(row), seen) for seen in local.get((page, key, None), []))
        ]
        return found[0] if len(found) == 1 else None

    keys: list[str | None] = []
    placed: dict[tuple, list[int]] = {}
    for index, (row, (anywhere, in_urine, dipstick)) in enumerate(zip(rows, names, strict=True)):
        if places[index] is not None:
            keys.append(_placed_key(row, names[index], places[index]))
            continue
        page = row["page"]
        bare = bool(in_urine or dipstick) and not _is_urine(anywhere)
        if not bare:
            if anywhere is None or _is_urine(anywhere) or page not in urine_pages:
                keys.append(anywhere)
            else:
                keys.append(agreed(page, {anywhere}, row))
            continue
        if page not in urine_pages:
            keys.append(None if _urine_like(row) else anywhere)
            continue
        # On a page with a urine section a bare name is never read as the blood test: it is the
        # urine test when it can be placed there with confidence, and otherwise nothing.
        options = {key for key in (in_urine, dipstick) if key}
        if len(options) > 1 and in_urine and _per_field(row):
            options = {in_urine}
        key = agreed(page, options, row)
        if (
            key is None
            and page not in other_pages
            and len(options) == 1
            and (anywhere is None or _urine_like(row))
        ):
            key = next(iter(options))
            placed.setdefault((page, key), []).append(index)
        keys.append(key)
    # Two different readings placed on one urine test by the page alone may be a blood row
    # read as urine on a page whose other part neither reading recognised.
    for indices in placed.values():
        readings = [_reading(rows[index]) for index in indices]
        if any(not _same(readings[0], other) for other in readings[1:]):
            for index in indices:
                keys[index] = None
    return keys


def compare(
    candidates: list[dict],
    rows: list[dict],
    pages: list[int],
    rule: str = VALUE_UNIT,
    style: str | None = None,
) -> tuple[list, list]:
    """Pair local draft rows with the second reading, per exam and page, under `rule`.

    Returns the compared items and the second reading's rows that name no known exam. Draft
    rows on pages that were not sent are left out: nothing was checked for them. A row of the
    second reading is placed in or out of a urine section as `_model_keys` describes.

    `style` is the number style both readings show (`ocr_agreement.strict_number_style`); with
    None a value that reads two ways ("1.250") never agrees (M2). Under `scan-strict` two rows
    of one reading are one only when all four compared fields are identical, and each item's
    readings also name the printed `reference` and `flag` (None when not printed or unusable).
    """
    if rule not in AGREEMENT_RULES:
        raise ValueError("unknown agreement rule")
    covered = set(pages)
    local: dict[tuple, list[dict]] = {}
    for row in candidates:
        page = row.get("source_page")
        if page not in covered:
            continue
        key = row.get("exam_key")
        if clinical_exams.exam_label(key if isinstance(key, str) else "") is None:
            key = clinical_exams.exam_key_for_name(str(row.get("name", "")))
        # Rows without a known exam can only ever wait for the owner.
        group = local.setdefault((page, key, None if key else row.get("name")), [])
        entry = {"name": row.get("name"), **_reading(row)}
        if rule == SCAN_STRICT:
            # Rows that differ only in their printed range or flag are two readings.
            entry |= {"reference": row.get("reference_range"), "flag": row.get("printed_flag")}
        if entry not in group:
            group.append(entry)
    model: dict[tuple, list[dict]] = {}
    # How the second reading printed each of its readings, for the owner to find the line.
    printed: dict[tuple, list[dict]] = {}
    unrecognised = []
    for row, key in zip(rows, _model_keys(local, rows), strict=True):
        if key is None:
            unrecognised.append(
                {"page": row["page"], "name": row["name"], **_reading(row), **_printed(row)}
            )
            continue
        group = model.setdefault((row["page"], key, None), [])
        reading = _model_compared(row)
        # The same line read twice is one reading; different readings are a conflict.
        if not any(_one_reading(reading, seen, rule, style) for seen in group):
            group.append(reading)
            printed.setdefault((row["page"], key, None), []).append(_printed(row))
    items = []
    for (page, key, _), drafts in local.items():
        seen = model.pop((page, key, None), []) if key else []
        # Two different rows for one exam on one page never count as agreement.
        conflict = len(drafts) > 1 or len(seen) > 1
        for draft in drafts:
            reading = {
                **_reading(draft),
                "reference": draft.get("reference"),
                "flag": draft.get("flag"),
            }
            local_reading = _recorded(reading, rule)
            # The draft's own name identifies the saved result, so it is kept as it is.
            name = draft["name"] if isinstance(draft["name"], str) else None
            name = name or clinical_exams.exam_label(key)
            if not seen:
                items.append(_item(key, name, page, "local_only", local_reading, None, conflict))
                continue
            if conflict:
                other = next(
                    (item for item in seen if _judge(reading, item, rule, style) != "agree"),
                    seen[0],
                )
                outcome, duplicate = "value_mismatch", True
            else:
                other, duplicate = seen[0], False
                outcome = _judge(reading, other, rule, style)
            items.append(
                _item(key, name, page, outcome, local_reading, _recorded(other, rule), duplicate)
            )
    for (page, key, _), seen in model.items():
        for reading, as_printed in zip(seen, printed[(page, key, None)], strict=True):
            name = clinical_exams.exam_label(key)
            item = _item(
                key, name, page, "model_only", None, _recorded(reading, rule), len(seen) > 1
            )
            items.append({**item, **as_printed})
    items.sort(key=lambda item: item["page"])
    return items, unrecognised


def judge(local: dict, model: dict, rule: str = VALUE_UNIT, style: str | None = None) -> str:
    """How one local row relates to one second reading of the same test on the same page.

    Both are rows as a review offers them (`reference_range`, `printed_flag`). `rule` must be
    the rule of the stored cross-check record (L3), never a default chosen here.
    """
    if rule not in AGREEMENT_RULES:
        raise ValueError("unknown agreement rule")
    return _judge(_local_compared(local), _local_compared(model), rule, style)


def _printed_rows(rows: list[dict], page: int, reading: dict, key: str | None, name: str):
    """The second reading's rows behind one draft, in the order the reading gave them.

    A recognised row is found by an exam its name may stand for, in or out of a urine section,
    and an unrecognised one by its printed name.
    """
    return [
        row
        for row in rows
        if row["page"] == page
        and _reading(row) == reading
        and (key in _name_keys(row["name"]) if key else row["name"] == name)
    ]


def _printed_reference(printed: list[dict]) -> str | None:
    """The reference range the second reading printed for this row, or None."""
    for row in printed:
        reference = row.get("reference")
        # A range longer than a saved result may hold is left out rather than cut short.
        if isinstance(reference, str) and 0 < len(reference) <= MAX_REFERENCE_CHARS:
            return reference
    return None


def model_drafts(items: list[dict], unrecognised: list[dict], rows: list[dict]) -> list[dict]:
    """Rows only the second reading has, as drafts for the owner to check one by one.

    Nothing here saves anything: a value only the model read never becomes a result unless the
    owner approves it. Each draft keeps the printed value and unit, the test name as the
    reading printed it (`printed_name`, shown with `source_page` so the owner can find the
    line), and the printed reference range and section heading when the reading gave them.
    Rows with no known exam keep their printed name as `name`, no exam key, and the marker
    `name_mapping: "none"`: their name is never mapped to an exam later, so an unplaced urine
    "Glucose" never joins the blood glucose results.
    """
    found = [
        (item["exam_key"], item["name"], item["page"], _reading(item["model"]), "model_only", item)
        for item in items
        if item["outcome"] == "model_only"
    ]
    found += [
        (None, entry["name"], entry["page"], _reading(entry), "unrecognised", entry)
        for entry in unrecognised
    ]
    drafts = []
    for key, name, page, reading, outcome, source in found:
        printed = _printed_rows(rows, page, reading, key, name)
        if isinstance(source.get("printed_name"), str):
            # The item names the very row it came from, with that row's section if any.
            as_printed = {
                field: source[field]
                for field in ("printed_name", "printed_section")
                if isinstance(source.get(field), str)
            }
        else:
            as_printed = {"printed_name": printed[0]["name"] if printed else name}
            section = next((row["section"] for row in printed if row.get("section")), None)
            if isinstance(section, str):
                as_printed["printed_section"] = section
        draft = {
            "exam_key": key,
            "name": name,
            "printed_name": as_printed["printed_name"],
            **reading,
            "source_page": page,
            "source": "model",
            "outcome": outcome,
        }
        if key is None:
            draft[NAME_MAPPING] = NAME_UNMAPPED
        reference = _printed_reference(printed)
        if reference:
            draft["reference_range"] = reference
        if "printed_section" in as_printed:
            draft["printed_section"] = as_printed["printed_section"]
        flag = _draft_flag(source, rows, page, reading, key, name)
        if flag:
            # The flag as the AI model read it (OCR_AGREEMENT 4.2); the owner checks it with
            # the rest of the draft before it is saved.
            draft["printed_flag"] = flag
        drafts.append(draft)
    return drafts


def _draft_flag(
    source: dict, rows: list[dict], page: int, reading: dict, key: str | None, name: str
) -> str | None:
    """The printed flag an AI draft carries, or None when absent, unusable or not one flag.

    Under `scan-strict` it is the item's own, since rows with different flags are different
    readings there. Otherwise it is the one flag of every row that may stand behind the draft:
    the same test (or printed name) on the page with a value and unit that agree in the
    ADR-014 sense, a superset of the rows `compare` took as one reading.
    """
    recorded = source.get("model")
    if isinstance(recorded, dict) and "flag" in recorded:
        return stored_flag(recorded["flag"])
    behind = [
        row
        for row in rows
        if row["page"] == page
        and (key in _name_keys(row["name"]) if key else row["name"] == name)
        and _same(_reading(row), reading)
    ]
    flags = {row.get("flag") for row in behind}
    return stored_flag(next(iter(flags))) if len(flags) == 1 else None


def name_unmapped(row: dict) -> bool:
    """A row whose printed name must not be mapped to an exam: a saved result or a pending
    draft from a row the second reading read that named no exam where it was printed.

    Drafts stored before the marker existed are recognised by their source and outcome.
    Results saved without the marker keep the earlier reading of their name.
    """
    if row.get(NAME_MAPPING) == NAME_UNMAPPED:
        return True
    return row.get("source") == "model" and row.get("outcome") == "unrecognised"


def verification(row: dict) -> str:
    """Results saved before the cross-check existed, and all owner approvals, are "owner"."""
    return "machine-checked" if row.get("verification") == "machine-checked" else "owner"


def _result(row: dict, style: str | None) -> dict:
    unit = str(row.get("unit") or "")
    # A saved 0 stays "0"; only a missing value reads as blank.
    value = "" if row.get("value") is None else str(row["value"])
    reference = row.get("reference_range") if isinstance(row.get("reference_range"), str) else None
    bounds = parse_reference(reference, unit, style)
    return {
        "id": row["id"],
        "date": row.get("date"),
        "value": value,
        "unit": unit,
        "numeric": numeric_value(value, style),
        "reference": reference,
        "reference_low": float(bounds["low"]) if bounds and bounds["low"] is not None else None,
        "reference_high": float(bounds["high"]) if bounds and bounds["high"] is not None else None,
        "flag": reference_flag(value, bounds, style),
        "verification": verification(row),
        # "scan-strict" for a result the cross-check saved under the full OCR agreement rule
        # (OCR_AGREEMENT 5.3); None for every other result.
        "agreement": SCAN_STRICT if row.get("agreement") == SCAN_STRICT else None,
        "document_id": row.get("document_id"),
        "source_page": row.get("source_page"),
        "number_style": style,
    }


def panels(
    results: list[dict],
    styles: dict[str, str | None] | None = None,
    *,
    neutral: Collection[str] = (),
) -> dict:
    """Group saved results by exam group and test, newest result first.

    `styles` maps a source document to its number style; results entered by hand, or from a
    document without one, keep the rule that a lone thousands point has no single meaning.
    `neutral` names results typed by hand from a report's "Enter by hand" row: they carry the
    report's id but are read without its style too (OCR-AGREE-12 D1, review CR5).
    """
    styles = styles or {}
    tests: dict[tuple, dict] = {}
    for row in results:
        key = row.get("exam_key")
        name = str(row.get("name") or "")
        if clinical_exams.exam_label(key if isinstance(key, str) else "") is None:
            # A result from a row the second reading could not place stays under its name.
            key = None if name_unmapped(row) else clinical_exams.exam_key_for_name(name)
        group = clinical_exams.exam_group(key) if key else OTHER_GROUP[0]
        section = row.get("printed_section") if not key else None
        section = section.strip() if isinstance(section, str) and section.strip() else None
        # A result with no exam stays apart from one of the same name printed under another
        # section, so a urine "Glucose" never joins a blood one in "Other results".
        identity = (
            group,
            key or " ".join(clinical_exams.fold_text(name).split()),
            " ".join(clinical_exams.fold_text(section).split()) if section else "",
        )
        test = tests.setdefault(
            identity,
            {"exam_key": key, "name": clinical_exams.exam_label(key) if key else name, "rows": []},
        )
        if section and "printed_section" not in test:
            test["printed_section"] = section
        document = row.get("document_id")
        style = styles.get(document) if isinstance(document, str) else None
        if row.get("id") in neutral:
            style = None
        test["rows"].append(_result(row, style if style in NUMBER_STYLES else None))
    order = {key: index for index, key in enumerate(clinical_exams.EXAM_GROUPS)}
    exams = [key for _, listed in clinical_exams.EXAM_GROUPS.values() for key in listed]
    groups: dict[str, list] = {}
    for (group, *_), test in tests.items():
        rows = sorted(test["rows"], key=lambda row: row["id"])
        rows.sort(key=lambda row: row["date"] or "", reverse=True)
        entry = {
            "exam_key": test["exam_key"],
            "name": test["name"],
            "unit": rows[0]["unit"],
            "results": rows,
        }
        if "printed_section" in test:
            # Only for a test with no exam, read from the report section it was printed under.
            entry["printed_section"] = test["printed_section"]
        groups.setdefault(group, []).append(entry)
    listed = []
    for group in sorted(groups, key=lambda key: order.get(key, len(order))):
        label = clinical_exams.EXAM_GROUPS[group][0] if group in order else OTHER_GROUP[1]
        entries = sorted(
            groups[group],
            key=lambda test: (
                exams.index(test["exam_key"]) if test["exam_key"] else len(exams),
                clinical_exams.fold_text(test["name"]),
                clinical_exams.fold_text(test.get("printed_section", "")),
            ),
        )
        listed.append({"key": group, "label": label, "tests": entries})
    checked = Counter(verification(row) for row in results)
    return {
        "groups": listed,
        "counts": {
            "groups": len(listed),
            "tests": len(tests),
            "results": len(results),
            "owner": checked["owner"],
            "machine_checked": checked["machine-checked"],
        },
    }


def _without_nul(rows: list[dict]) -> list[dict]:
    """The second reading's rows with NUL removed from every string; rows left with no name
    or no value are dropped, as the transcription parser drops them.

    The parser already removes control characters; this keeps NUL out of the stored record
    whatever the parser does, because PostgreSQL text cannot hold it (ADR-015).
    """
    cleaned = []
    for row in rows:
        row = {
            key: value.replace("\x00", "") if isinstance(value, str) else value
            for key, value in row.items()
        }
        if row.get("name") and row.get("value"):
            cleaned.append(row)
    return cleaned


def _close_send(store, send: str, fields: dict) -> None:
    """Close the send record; a failure to do so is logged without content and never raised.

    After a failure the earlier error is the one to raise. After a success the results are
    already committed, so the owner still gets them; the send record stays "started".
    """
    try:
        store.finish_egress(send, fields)
    except Exception:  # noqa: BLE001 - see the docstring.
        LOGGER.warning("Cross-check send record could not be closed")


def sharing_stopped(store) -> bool:
    """True while "Stop all sharing" holds for the cross-check (security M-1, ASK_ME N3).

    Stopped when the process's `share_switch.LATCH` is set, or when a fresh read of the
    persisted `health.sharing_state` says stopped or cannot be read: the read is Ask me's
    `SharingGate`, over `store.sharing_state()` (the PostgreSQL clinical store). A store without
    that read (the SQLite store: sharing state is only ever persisted in PostgreSQL) leaves the
    latch as the only stop. Read at call time, so a stop made by another process holds on the
    next check.
    """
    from .askme.settings import SharingGate
    from .research import share_switch

    latch = share_switch.LATCH
    if latch.stopped:
        return True
    if not callable(getattr(store, "sharing_state", None)):
        return False
    return SharingGate(latch, store).stopped()


def _pages(entry: dict, content: bytes, home: Path, render: Callable | None, timeout: float):
    """Page images to send: rendered PDF pages, or a stored image as it is."""
    media = entry.get("media_type")
    if media == "application/pdf":
        render = render or clinical_exams.render_pdf_pages
        rendered = render(content, private_directory=home, timeout=timeout)
        if not rendered or not rendered[0]:
            raise CrossCheckFailure("render-failed")
        return rendered
    if media in {"image/png", "image/jpeg"} and len(content) <= clinical_exams.RENDER_TOTAL_BYTES:
        return [clinical_exams.PageImage(1, media, content)], 1
    raise CrossCheckFailure("render-failed")


def run(
    store,
    home: Path,
    identifier: str,
    *,
    env_file: Path | None = None,
    transport: openrouter_client.Transport | None = None,
    render: Callable | None = None,
) -> dict:
    """Cross-check one saved lab report and save the rows both readings agree on.

    Rows only the second reading has are kept as unapproved drafts for the owner; none is
    saved as a result here, whatever the date status. Raises CrossCheckFailure with
    "not-found", "not-lab", "not-configured", "sharing-stopped", "sharing-stopped-during",
    "review-changed" or a provider reason. Nothing is sent before the category and the configuration have been checked, and
    nothing is saved unless the second reading arrived and was valid.

    "Stop all sharing" (`sharing_stopped`) is read before anything is rendered and again just
    before the send is logged and the pages leave, so a stop made while pages were being drawn
    still holds (security M-1). It is read once more before a retry of the send: a stop then
    ends the send ("sharing-stopped" in the send log) and raises "sharing-stopped-during"
    (HS-BATCH-3 m2).
    """
    deadline = time.monotonic() + openrouter_client.TOTAL_SECONDS
    if sharing_stopped(store):
        raise CrossCheckFailure(SHARING_STOPPED)
    source = store.document(identifier)
    if source is None:
        raise CrossCheckFailure("not-found")
    entry, content = source
    if entry.get("category") != "lab":
        raise CrossCheckFailure("not-lab")
    config = openrouter_client.read_config(env_file)
    if config is None:
        raise CrossCheckFailure("not-configured")
    review = entry.get("_review") or {}
    # The rule follows the stored review, never the environment (OCR_AGREEMENT 3.1).
    rule = agreement_rule(review)
    images, total = _pages(entry, content, home, render, clinical_exams.RENDER_SECONDS)
    if sharing_stopped(store):
        raise CrossCheckFailure(SHARING_STOPPED)
    sent = [image.number for image in images]
    started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    send = store.log_egress(
        {
            "document_id": identifier,
            "title": entry.get("title", ""),
            "at": started,
            "model": config.model,
            "pages": sent,
            "page_count": len(sent),
            "provider": dict(openrouter_client.PROVIDER_POLICY),
            "status": "started",
            "requests": 0,
            # The SHA-256 of the exact bytes of each page image sent, in page order, written
            # before the send (security C5). The hashes stay on this computer.
            "page_sha256": [hashlib.sha256(image.data).hexdigest() for image in images],
        }
    )
    reading = None
    try:
        reading = openrouter_client.transcribe(
            config,
            images,
            deadline=deadline,
            transport=transport,
            may_continue=lambda: not sharing_stopped(store),
        )
        rows = _without_nul(reading.rows)
        candidates = review.get("candidates", [])
        # The number style both readings show, or None (security review M2).
        style = ocr_agreement.strict_number_style(review, rows)
        items, unrecognised = compare(candidates, rows, sent, rule, style)
        resolved = resolve_date(review, rows)
        for item in items:
            item["date_mismatch"] = resolved["used"] is None
        record = {
            "at": started,
            "model": reading.model,
            "model_requested": config.model,
            "provider": dict(openrouter_client.PROVIDER_POLICY),
            "pages_sent": sent,
            "pages_total": total,
            "items": items,
            "unrecognised": unrecognised,
            "date": resolved,
            "agreement_rule": rule,
        }
        drafts = model_drafts(items, unrecognised, rows)
        saved = store.record_crosscheck(identifier, record, resolved["used"], drafts)
    except openrouter_client.ProviderFailure as failure:
        _close_send(store, send, {"status": failure.reason, "requests": failure.requests})
        LOGGER.warning(
            "Cross-check failed: %s after %d request(s)", failure.reason, failure.requests
        )
        if failure.reason == openrouter_client.STOPPED:
            raise CrossCheckFailure(SHARING_STOPPED_DURING) from None
        raise CrossCheckFailure(failure.reason) from None
    except Exception as error:
        # The pages may have left this computer, so the send is closed as failed before the
        # error goes on; the caller decides what the owner sees. A review read again while the
        # check ran is closed as "review-changed" (HS-BATCH-3 m-E), not as a failed save.
        failed = {"status": "save-failed" if reading else "failed"}
        if isinstance(error, CrossCheckFailure) and error.reason == REVIEW_CHANGED:
            failed["status"] = REVIEW_CHANGED
        if reading is not None:
            failed |= {"requests": reading.requests, "model": reading.model}
        _close_send(store, send, failed)
        LOGGER.warning("Cross-check failed: %s", failed["status"])
        raise
    counts = saved["counts"] if saved else {}
    _close_send(
        store,
        send,
        {"status": "completed", "requests": reading.requests, "model": reading.model}
        | ({"counts": counts} if saved else {}),
    )
    if saved is None:
        # The document was removed or filed as something else while the reading was under way.
        raise CrossCheckFailure("not-lab")
    LOGGER.info(
        "Cross-check completed: %d page(s), %d imported, %d pending",
        len(sent),
        saved["imported"],
        saved["pending"],
    )
    # Whether this document's rows are typed by hand (Tesseract), from the stored review only.
    return {"status": "completed", **saved, "by_hand_required": by_hand_review(review)}
