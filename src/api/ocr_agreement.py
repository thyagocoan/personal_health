"""Strict agreement of a scanned-page reading with the AI model's reading (rule `scan-strict`).

A row read from a scanned page on this PC is saved only when the model's reading of the page
image gives the same test on the same page, the same value, unit, printed range, printed flag
and collection date (ADR-024, OCR_AGREEMENT section 3). Only the decimal comma or point is
normalised, and only where that cannot change the number. Nothing is inferred: no fuzzy names,
no unit conversion, no flag derived from a range, no range rebuilt from parts and no value taken
from a neighbouring row. Everything here compares two transcriptions; nothing interprets a
result.

Text is never NFKC-normalised as such: `normalise` turns footnote marks into spaces, maps only
full-width digits and number punctuation, and makes any other compatibility character unusable
(security review OCR-AGREE-02, H1). The value rule `scan_values_agree` is meant for every
document, text layer included (lead decision M3).

Pure module: no I/O, no logging. Both readings are untrusted input and are only compared.

`panel_crosscheck` is reached through its module attribute at call time only, so that module may
import this one in turn without an import cycle failing.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from . import clinical_exams, panel_crosscheck

RULE = "scan-strict"

# Overall verdict of one row.
AGREED = "agreed"
DISAGREE = "disagree"
OCR_ONLY = "ocr_only"
AI_ONLY = "ai_only"
Status = Literal["agreed", "disagree", "ocr_only", "ai_only"]
STATUSES = (AGREED, DISAGREE, OCR_ONLY, AI_ONLY)

# Field outcomes, in the order the fields are checked. The first five are
# `panel_crosscheck.OUTCOMES`, written out so this module never reads that module at import time.
VALUE_MISMATCH = "value_mismatch"
UNIT_MISMATCH = "unit_mismatch"
RANGE_MISMATCH = "range_mismatch"
FLAG_MISMATCH = "flag_mismatch"
NEW_OUTCOMES = (RANGE_MISMATCH, FLAG_MISMATCH)
STRICT_OUTCOMES = (
    "agree",
    VALUE_MISMATCH,
    UNIT_MISMATCH,
    "local_only",
    "model_only",
    *NEW_OUTCOMES,
)
# Reason codes of a row that was not agreed, besides the field outcomes above.
DATE_MISMATCH = "date_mismatch"
DUPLICATE = "duplicate"
LOCAL_ONLY = "local_only"
MODEL_ONLY = "model_only"
UNRECOGNISED = "unrecognised"
NOT_COVERED = "not_covered"
INVALID = "invalid"

# Size caps on what either reading may hold, as `openrouter_client` and the store bound them. A
# field over its cap is unusable: it never agrees, and it is never cut short to make it fit.
MAX_VALUE_CHARS = 80
MAX_UNIT_CHARS = 60
MAX_RANGE_CHARS = 240
MAX_FLAG_CHARS = 8

_SIGN = re.compile(r"<=|>=|[<>≤≥]")
# A number as printed: an optional minus sign (only ever a sign), an optional plus sign, digits
# and marks. ASCII only: digits of other scripts are never read as numbers.
_NUMBER = re.compile(r"(?P<minus>[-−]?)(?P<plus>\+?)(?P<number>\d(?:[\d.,]*\d)?)", re.ASCII)
_NUMBER_RUN = re.compile(r"(\d(?:[\d.,]*\d)?)", re.ASCII)
_NON_DIGIT = re.compile(r"\D", re.ASCII)
_ASCII_DIGIT = re.compile(r"\d", re.ASCII)
# Whitespace between two characters of a number ("0,9 1", "5 ,5", "1 250"). `\s` is left
# Unicode-wide on purpose, so a no-break space between digits is caught as well.
_SPLIT_NUMBER = re.compile(r"[0-9.,]\s+[0-9.,]")
_AROUND_SIGN = re.compile(r"\s*(<=|>=|[<>≤≥])\s*")
# The only compatibility characters accepted, mapped explicitly: full-width digits, comma, full
# stop, less-than and greater-than. Every other character that NFKC would change makes the
# field unusable (security review OCR-AGREE-02, H1).
_FULL_WIDTH = str.maketrans(
    {
        **{chr(0xFF10 + digit): str(digit) for digit in range(10)},
        "，": ",",
        "．": ".",
        "＜": "<",
        "＞": ">",
    }
)
_ENCLOSING = {"(": ")", "[": "]"}
_BRACKETS = frozenset("()[]")


class _Unusable:
    """A field that was read but can never agree: not text, over its size cap, or holding a
    character outside the accepted normalisation. It is never the same as absent."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNUSABLE"

    def __bool__(self) -> bool:
        return False


UNUSABLE = _Unusable()


def normalise(text: str) -> str | _Unusable:
    """The H1 normalisation of a printed value, range or flag; UNUSABLE when it may not agree.

    1. `clinical_exams._prepare`: footnote marks become spaces ("0,9¹" is 0,9, never 0,91);
       unit powers (mm³) and name subscripts become plain digits.
    2. Full-width digits, comma, full stop, `<` and `>` become their ASCII forms.
    3. Any other character NFKC would change (ligatures, fractions, micro sign, compatibility
       forms), and any digit outside ASCII, makes the field unusable. Whitespace is left to
       step 4; NFKC is never applied as such.
    4. Whitespace between two characters of a number makes the field unusable. Whitespace is
       stripped at the ends and next to a comparator; any other run becomes one space.
    """
    text = clinical_exams._prepare(text).translate(_FULL_WIDTH)
    for char in text:
        if char.isspace():
            continue
        if unicodedata.normalize("NFKC", char) != char:
            return UNUSABLE
        if unicodedata.category(char).startswith("N") and not char.isascii():
            return UNUSABLE
    if _SPLIT_NUMBER.search(text):
        return UNUSABLE
    return _AROUND_SIGN.sub(r"\1", " ".join(text.split()))


def _same_printing(first: str, second: str) -> bool:
    """Separator rule (section 3.3, steps 3a to 3c) for two runs of digits and marks.

    The digits are identical and the marks sit at the same positions. Each pair of marks is the
    same character, except where the number has exactly one mark followed by 1, 2, or 4 or more
    digits: that mark can only be a decimal mark, so `,` and `.` may differ there.
    """
    if _NON_DIGIT.sub("", first) != _NON_DIGIT.sub("", second):
        return False
    marks = [(index, char) for index, char in enumerate(first) if char in ".,"]
    other = [(index, char) for index, char in enumerate(second) if char in ".,"]
    if [index for index, _ in marks] != [index for index, _ in other]:
        return False
    if len(marks) == 1 and len(first) - marks[0][0] - 1 != 3:
        return True
    return marks == other


def _split_comparator(text: str) -> tuple[str, str]:
    found = _SIGN.match(text)
    if found is None:
        return "", text
    return panel_crosscheck._COMPARATORS[found[0]], text[found.end() :]


def _style(style: object) -> str | None:
    return style if style in panel_crosscheck.NUMBER_STYLES else None


def _value_token(value: object) -> str | _Unusable:
    if not isinstance(value, str) or len(value) > MAX_VALUE_CHARS:
        return UNUSABLE
    token = normalise(value)
    return token or UNUSABLE


def scan_values_agree(local: object, model: object, style: str | None) -> bool:
    """Section 3.3: two printed values are the same only when they cannot mean different things.

    The strict value rule for every document, text layer and OCR alike (lead decision M3).
    `style` is the document's number style ("comma-decimal", "point-decimal" or None); under
    `scan-strict` pass `strict_number_style`. After `normalise`:
    - numbers agree when the comparator, the minus sign (`-` or U+2212, accepted only as a
      leading sign on both sides), the plus sign and the digits are identical, the marks sit at
      the same positions and are the same character except for a lone decimal mark, and each
      value has exactly one reading under `style`, the same one;
    - other text holding a digit ("1+", "5-", "1/80") agrees only when identical;
    - worded values ("Negativo") agree when their folded wording, whitespace collapsed, is
      identical and non-empty.
    Anything else disagrees, and an unusable value never agrees.
    """
    first, second = _value_token(local), _value_token(model)
    if first is UNUSABLE or second is UNUSABLE:
        return False
    sign, rest = _split_comparator(first)
    other_sign, other_rest = _split_comparator(second)
    if sign != other_sign:
        return False
    number, other_number = _NUMBER.fullmatch(rest), _NUMBER.fullmatch(other_rest)
    if number and other_number:
        if bool(number["minus"]) != bool(other_number["minus"]):
            return False
        if number["plus"] != other_number["plus"]:
            return False
        if not _same_printing(number["number"], other_number["number"]):
            return False
        style = _style(style)
        readings = panel_crosscheck.value_readings(f"{sign}{number['number']}", style)
        other_readings = panel_crosscheck.value_readings(f"{sign}{other_number['number']}", style)
        return len(readings) == 1 and readings == other_readings
    if number or other_number:
        return False
    if _ASCII_DIGIT.search(rest) or _ASCII_DIGIT.search(other_rest):
        return first == second
    wording = " ".join(clinical_exams.fold_text(rest).split())
    return bool(wording) and wording == " ".join(clinical_exams.fold_text(other_rest).split())


_DECIMAL_MARK = {"comma-decimal": ",", "point-decimal": "."}


def saved_value(local: object, model: object, style: str | None) -> object:
    """Section 3.3 "What is saved" (security review L4): the value string an agreed row saves.

    Normally the local candidate's string, as in ADR-014. Where the two readings agreed only
    through the swap allowance (one lone decimal mark, `,` on one side and `.` on the other)
    under an agreed `style`, the saved value is the reading whose mark is that style's decimal
    mark: `5,5` in a comma-decimal report, `5.5` in a point-decimal one. It is written as the
    local string with its one mark changed, so no other character of the model's reading (its
    spacing, a footnote mark) is ever saved. With no agreed style, when the readings do not
    agree, or when the local string does not hold exactly that one ASCII mark, the local string
    is returned unchanged.
    """
    mark = _DECIMAL_MARK.get(_style(style))
    if mark is None or not isinstance(local, str):
        return local
    if not scan_values_agree(local, model, style):
        return local
    other = "." if mark == "," else ","
    first, second = _value_token(local), _value_token(model)
    # Agreed values whose marks differ are numbers with one mark each: the swap applied.
    if other not in first or mark not in second:
        return local
    if local.count(other) != 1 or mark in local:
        return local
    return local.replace(other, mark)


def _fold_token(text: str) -> str:
    return "".join(clinical_exams.fold_text(text).split())


def range_token(text: str, unit: str) -> str | _Unusable:
    """Section 3.4: the printed range with only its layout normalised; UNUSABLE when the text
    fails `normalise`.

    Normalised, folded (case, accents, dash forms), all remaining whitespace removed, one
    enclosing pair of `()` or `[]` stripped, then a trailing unit equal to the row's folded
    unit stripped when a digit stands right before it. Connector words are kept as they are.
    """
    token = normalise(text)
    if token is UNUSABLE:
        return UNUSABLE
    token = _fold_token(token)
    if len(token) >= 2 and _ENCLOSING.get(token[0]) == token[-1]:
        inner = token[1:-1]
        if not _BRACKETS.intersection(inner):
            token = inner
    suffix = _fold_token(unit)
    if suffix and token.endswith(suffix):
        rest = token[: -len(suffix)]
        if rest[-1:] and rest[-1] in "0123456789":
            token = rest
    return token


def _range_field(value: object) -> str | _Unusable | None:
    """None when no range was printed, the text when it may be compared, else UNUSABLE."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or len(value) > MAX_RANGE_CHARS:
        return UNUSABLE
    return value


def ranges_agree(local: object, model: object, unit: object) -> bool:
    """Both ranges absent agrees; one absent disagrees; otherwise the tokens of `range_token`
    agree when their runs of other characters are identical and their numbers pair up under the
    separator rule of section 3.3 (no single-reading requirement: a bound is never charted from
    this rule). An unusable range never agrees."""
    first, second = _range_field(local), _range_field(model)
    if first is None and second is None:
        return True
    if first is None or second is None or UNUSABLE in (first, second):
        return False
    unit = unit if isinstance(unit, str) else ""
    first, second = range_token(first, unit), range_token(second, unit)
    if first is UNUSABLE or second is UNUSABLE:
        return False
    parts, other = _NUMBER_RUN.split(first), _NUMBER_RUN.split(second)
    if len(parts) != len(other):
        return False
    for index, (one, two) in enumerate(zip(parts, other, strict=True)):
        if index % 2 == 0 and one != two:
            return False
        if index % 2 == 1 and not _same_printing(one, two):
            return False
    return True


def flag_token(value: object) -> str | _Unusable | None:
    """A printed flag as compared: None when none was printed (null or blank), the normalised
    text with all whitespace removed and case kept (section 3.2 row 5: "* H" is "*H"), or
    UNUSABLE (not text, a boolean, over 8 characters, or failing `normalise`). UNUSABLE is never
    treated as absent (security review L1)."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_FLAG_CHARS:
        return UNUSABLE
    token = normalise(value)
    if token is UNUSABLE:
        return UNUSABLE
    return "".join(token.split()) or None


def flags_agree(local: object, model: object) -> bool:
    """Section 3.2 row 5: identical after `normalise` with all whitespace removed, case kept.

    Both absent agrees; a flag on one side only disagrees; an unusable flag never agrees, not
    even with itself. No flag is ever derived from a value and a range.
    """
    first, second = flag_token(local), flag_token(model)
    if first is UNUSABLE or second is UNUSABLE:
        return False
    return first == second


def _unit_field(value: object) -> str | None:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_UNIT_CHARS:
        return None
    return value


def local_reading(candidate: dict) -> dict:
    """The compared fields of a local (OCR) candidate row."""
    return {
        "value": candidate.get("value"),
        "unit": candidate.get("unit"),
        "reference": candidate.get("reference_range"),
        "flag": candidate.get("printed_flag"),
    }


def model_reading(row: dict) -> dict:
    """The compared fields of a row of the model's transcription."""
    return {
        "value": row.get("value"),
        "unit": row.get("unit"),
        "reference": row.get("reference"),
        "flag": row.get("flag"),
    }


def strict_mismatches(local: dict, model: dict, style: str | None) -> tuple[str, ...]:
    """Every field outcome that fails for one pair of readings, in the order value, unit,
    range, flag; empty when all four agree. Both dicts hold `value`, `unit`, `reference` and
    `flag` (see `local_reading` and `model_reading`)."""
    failed = []
    if not scan_values_agree(local.get("value"), model.get("value"), style):
        failed.append(VALUE_MISMATCH)
    unit, other_unit = _unit_field(local.get("unit")), _unit_field(model.get("unit"))
    if unit is None or other_unit is None or not panel_crosscheck.units_agree(unit, other_unit):
        failed.append(UNIT_MISMATCH)
    if not ranges_agree(local.get("reference"), model.get("reference"), unit or ""):
        failed.append(RANGE_MISMATCH)
    if not flags_agree(local.get("flag"), model.get("flag")):
        failed.append(FLAG_MISMATCH)
    return tuple(failed)


def judge_strict(local: dict, model: dict, style: str | None) -> str:
    """The outcome of one pair under `scan-strict`: "agree" or the first failing field's
    outcome, as `panel_crosscheck` judges a pair under the ADR-014 rule."""
    failed = strict_mismatches(local, model, style)
    return failed[0] if failed else "agree"


def judge_value_unit(local: dict, model: dict, style: str | None) -> str:
    """The ADR-014 pair judgement (value, then unit) with the strict value rule, for documents
    of any kind (lead decision M3): "agree", "value_mismatch" or "unit_mismatch"."""
    if not scan_values_agree(local.get("value"), model.get("value"), style):
        return VALUE_MISMATCH
    unit, other_unit = _unit_field(local.get("unit")), _unit_field(model.get("unit"))
    if unit is None or other_unit is None or not panel_crosscheck.units_agree(unit, other_unit):
        return UNIT_MISMATCH
    return "agree"


def strict_number_style(review: object, rows: object) -> str | None:
    """The number style both readings show, or None (security review M2).

    The local style is the stored review's. The model's is read from its own printed values and
    ranges only, with no language fallback, so it must rest on marks the model itself printed.
    The style is used only when both are the same and not None; otherwise a value that reads
    two ways ("1.250") has no single reading and goes to entry by hand.
    """
    local = _style(clinical_exams.review_number_style(review))
    printed = [
        row[field]
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        for field in ("value", "reference")
        if isinstance(row.get(field), str)
    ]
    model = _style(clinical_exams.number_style(None, printed))
    return local if local is not None and local == model else None


@dataclass(frozen=True, slots=True)
class RowResult:
    """The verdict on one test on one page.

    `local` and `model` are indices into the candidates and the model rows. Rows that read
    identically on all compared fields are one reading and share one result. `reasons` is
    empty only for an agreed row. `outcome` is the field outcome as the cross-check record
    names it; `date_mismatch` is set on every row when the collection date did not agree.
    """

    status: Status
    exam_key: str | None
    page: int | None
    outcome: str
    reasons: tuple[str, ...]
    local: tuple[int, ...]
    model: tuple[int, ...]
    duplicate: bool = False
    date_mismatch: bool = False


@dataclass(frozen=True, slots=True)
class StrictComparison:
    results: tuple[RowResult, ...]
    date: dict
    style: str | None

    def counts(self) -> dict[str, int]:
        found = dict.fromkeys(STATUSES, 0)
        for result in self.results:
            found[result.status] += 1
        return found


def _valid_model_row(row: object) -> bool:
    return (
        isinstance(row, dict)
        and type(row.get("page")) is int
        and isinstance(row.get("name"), str)
        and isinstance(row.get("value"), str)
        and isinstance(row.get("unit", ""), str | None)
    )


def _placement_row(row: dict) -> dict:
    """The fields `panel_crosscheck` places a model row by, with an absent unit as empty."""
    return {
        "page": row["page"],
        "name": row["name"],
        "value": row["value"],
        "unit": row.get("unit") or "",
        "section": row.get("section"),
        "date": row.get("date"),
    }


def _identity(reading: dict) -> tuple:
    """Exact identity of the compared fields; `repr` keeps it hashable for untrusted types."""
    return tuple(repr(reading[field]) for field in ("value", "unit", "reference", "flag"))


def _distinct(indices: list[int], readings: dict[int, dict]) -> list[tuple[int, ...]]:
    """Indices grouped by identical readings, in first-seen order."""
    groups: dict[tuple, list[int]] = {}
    for index in indices:
        groups.setdefault(_identity(readings[index]), []).append(index)
    return [tuple(group) for group in groups.values()]


def compare_strict(review: dict, rows: list, pages: Iterable[int]) -> StrictComparison:
    """Pair the stored review's OCR candidates with the model's rows under `scan-strict`.

    A pair is formed only for the same catalogue exam on the same page, with exactly one
    distinct reading on each side; the exam of a model row is found exactly as
    `panel_crosscheck.compare` finds it. Candidates on pages that were not sent, and rows of
    either side that name no catalogue exam, are one-sided. The number style is
    `strict_number_style` and the collection date comes from `panel_crosscheck.resolve_date`:
    unless the date agreed, no row is agreed.
    """
    review = review if isinstance(review, dict) else {}
    listed = review.get("candidates")
    listed = listed if isinstance(listed, list) else []
    style = strict_number_style(review, rows)
    covered = set(pages)
    results: list[RowResult] = []

    local_readings: dict[int, dict] = {}
    local_groups: dict[tuple, list[int]] = {}
    placement: dict[tuple, list[dict]] = {}
    for index, row in enumerate(listed):
        if not isinstance(row, dict):
            continue
        page = row.get("source_page")
        key = row.get("exam_key")
        if clinical_exams.exam_label(key if isinstance(key, str) else "") is None:
            key = clinical_exams.exam_key_for_name(str(row.get("name", "")))
        if type(page) is not int or page not in covered:
            page = page if type(page) is int else None
            results.append(
                RowResult(OCR_ONLY, key, page, NOT_COVERED, (NOT_COVERED,), (index,), ())
            )
            continue
        if key is None:
            results.append(
                RowResult(OCR_ONLY, None, page, LOCAL_ONLY, (UNRECOGNISED,), (index,), ())
            )
            continue
        local_readings[index] = local_reading(row)
        local_groups.setdefault((page, key), []).append(index)
        # The placement of bare urine names looks at what this PC read on the page, built as
        # `panel_crosscheck.compare` builds it; it decides the exam only, never agreement.
        entry = {"name": row.get("name"), **panel_crosscheck._reading(row)}
        group = placement.setdefault((page, key, None), [])
        if entry not in group:
            group.append(entry)

    valid: list[tuple[int, dict]] = []
    for index, row in enumerate(rows if isinstance(rows, list) else []):
        if not _valid_model_row(row):
            results.append(RowResult(AI_ONLY, None, None, INVALID, (INVALID,), (), (index,)))
        elif row["page"] not in covered:
            results.append(
                RowResult(AI_ONLY, None, row["page"], NOT_COVERED, (NOT_COVERED,), (), (index,))
            )
        else:
            valid.append((index, row))
    placed = [_placement_row(row) for _, row in valid]
    model_readings: dict[int, dict] = {}
    model_groups: dict[tuple, list[int]] = {}
    for (index, row), key in zip(
        valid, panel_crosscheck._model_keys(placement, placed), strict=True
    ):
        if key is None:
            results.append(
                RowResult(AI_ONLY, None, row["page"], UNRECOGNISED, (UNRECOGNISED,), (), (index,))
            )
            continue
        model_readings[index] = model_reading(row)
        model_groups.setdefault((row["page"], key), []).append(index)

    # Every date the model printed counts, as in `panel_crosscheck.run`; one it printed in an
    # unusable form is kept as text, so it can only stop the date from agreeing.
    printed = [
        {"date": row["date"] if isinstance(row["date"], str) else repr(row["date"])}
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("date")
    ]
    date = panel_crosscheck.resolve_date(
        {**review, "candidates": [row for row in listed if isinstance(row, dict)]}, printed
    )
    for (page, key), indices in local_groups.items():
        drafts = _distinct(indices, local_readings)
        seen = _distinct(model_groups.pop((page, key), []), model_readings)
        conflict = len(drafts) > 1 or len(seen) > 1
        every_model = tuple(index for group in seen for index in group)
        for draft in drafts:
            if not seen:
                reasons = (LOCAL_ONLY, DUPLICATE) if conflict else (LOCAL_ONLY,)
                results.append(
                    RowResult(OCR_ONLY, key, page, LOCAL_ONLY, reasons, draft, (), conflict)
                )
            elif conflict:
                results.append(
                    RowResult(
                        DISAGREE, key, page, VALUE_MISMATCH, (DUPLICATE,), draft, every_model, True
                    )
                )
            else:
                failed = strict_mismatches(
                    local_readings[draft[0]], model_readings[seen[0][0]], style
                )
                status = DISAGREE if failed else AGREED
                outcome = failed[0] if failed else "agree"
                results.append(RowResult(status, key, page, outcome, failed, draft, seen[0]))
    for (page, key), indices in model_groups.items():
        seen = _distinct(indices, model_readings)
        for group in seen:
            reasons = (MODEL_ONLY, DUPLICATE) if len(seen) > 1 else (MODEL_ONLY,)
            results.append(
                RowResult(AI_ONLY, key, page, MODEL_ONLY, reasons, (), group, len(seen) > 1)
            )

    agreed_date = date.get("used") is not None
    final = []
    for result in results:
        if agreed_date:
            final.append(result)
            continue
        status = DISAGREE if result.status == AGREED else result.status
        final.append(
            RowResult(
                status,
                result.exam_key,
                result.page,
                result.outcome,
                (*result.reasons, DATE_MISMATCH),
                result.local,
                result.model,
                result.duplicate,
                True,
            )
        )
    final.sort(key=_order)
    return StrictComparison(tuple(final), date, style)


def _order(result: RowResult) -> tuple:
    """By page, then local rows in candidate order, then model-only rows in model order."""
    page = result.page if isinstance(result.page, int) else -1
    if result.local:
        return (page, 0, result.local[0])
    return (page, 1, result.model[0])
