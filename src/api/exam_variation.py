"""Change between saved samples of one test (PANEL_EXAM_PLANNING.md 3.3 and 3.4, EXAMS-04).

Pure functions only. The input is one test's ``results`` as ``panel_crosscheck.panels``
returns them (saved results only); the output is codes and signed decimal strings that the
page renders with the fixed texts of 3.3. Nothing here judges a change.

Rules:

* Order: newest first by date, ties by ascending `id` (the order ``panels()`` uses, so the
  newest sample *N* is the row the page shows as the last sample). Samples without a valid date
  come last and are never *N* or a reference.
* A sample is comparable with another when both are dated plain numbers (one reading, no
  comparator, read with the document's number style) and both printed units agree after case,
  accent and space folding (``panel_crosscheck.units_agree``). Units are never converted.
* Arithmetic is `Decimal` on the printed digits. The absolute change keeps the larger number of
  printed decimals of the two values; the percent change is ``(X - R) / |R| * 100``, rounded
  half-even to one decimal, and is not worked out when *R* is 0.
* Nothing is skipped silently: every compared figure counts the samples left out between its
  reference and its subject, by reason, plus every sample without a date (whose place in the
  series is unknown).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from . import panel_crosscheck

#: Why a figure was not worked out. Each reason describes the subject sample except
#: "single_sample" (no earlier dated sample at all) and "no_earlier_comparable" (earlier dated
#: samples exist, none a plain number in the same unit).
REASONS = (
    "single_sample",
    "no_earlier_comparable",
    "value_missing",
    "not_plain_number",
    "unit_missing",
    "unit_differs",
    "date_unconfirmed",
)
#: Counts of samples left out of a figure, by why.
EXCLUDED_KEYS = ("other_unit", "unit_missing", "not_numeric", "value_missing", "date_unconfirmed")
#: Why a percent is missing from a compared figure.
PERCENT_REASONS = ("reference_zero",)

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ONE_DECIMAL = Decimal("0.1")
_EXCLUDED_BY_DEFECT = {
    "value_missing": "value_missing",
    "not_plain_number": "not_numeric",
    "unit_missing": "unit_missing",
}


@dataclass(frozen=True)
class _Sample:
    id: str
    day: date | None
    unit: str
    number: Decimal | None
    reference: str
    defect: str | None  # date_unconfirmed, value_missing, not_plain_number or unit_missing


def _day(value: object) -> date | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def plain_number(value: object, style: object = None) -> Decimal | None:
    """The printed value as a `Decimal` when it is a plain number, else None.

    Plain means exactly one reading and no comparator, the rule behind ``numeric`` in
    ``panels()``; "<5", "Negativo", "-2" and an ambiguous "6.200" without a number style are
    not plain. The `Decimal` keeps the printed decimals ("4,50" -> 4.50).
    """
    if not isinstance(value, str):
        return None
    style = style if style in panel_crosscheck.NUMBER_STYLES else None
    readings = panel_crosscheck.value_readings(value, style)
    if len(readings) != 1:
        return None
    comparator, number = next(iter(readings))
    return None if comparator else number


def _fold_range(value: object) -> str:
    """A printed range with case and all whitespace folded: "3.0 - 5.0" equals "3.0-5.0"."""
    return "".join(value.split()).casefold() if isinstance(value, str) else ""


def _sample(row: Mapping) -> _Sample:
    identifier = row.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("every sample needs its result id")
    day = _day(row.get("date"))
    value = row.get("value")
    unit = row.get("unit") if isinstance(row.get("unit"), str) else ""
    number = plain_number(value, row.get("number_style"))
    if day is None:
        defect = "date_unconfirmed"
    elif not isinstance(value, str) or not value.strip():
        defect = "value_missing"
    elif number is None:
        defect = "not_plain_number"
    elif not unit.strip():
        defect = "unit_missing"
    else:
        defect = None
    return _Sample(identifier, day, unit.strip(), number, _fold_range(row.get("reference")), defect)


def ordered(samples: Iterable[Mapping]) -> list[Mapping]:
    """Samples newest first, ties by ascending id, undated last (the ``panels()`` order)."""
    rows = sorted(samples, key=lambda row: str(row.get("id") or ""))
    rows.sort(key=lambda row: _iso(_day(row.get("date"))) or "", reverse=True)
    return rows


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def _places(number: Decimal) -> int:
    exponent = number.as_tuple().exponent
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def _signed(number: Decimal, places: int) -> str:
    """A signed decimal string with ASCII signs: "+0.4", "-1.25", and "0" or "0.0" unsigned."""
    quantised = number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    text = format(abs(quantised), "f")
    if quantised == 0:
        return text
    return ("+" if quantised > 0 else "-") + text


def _excluded(left_out: Iterable[_Sample], undated: int) -> dict:
    counts = dict.fromkeys(EXCLUDED_KEYS, 0)
    for sample in left_out:
        counts[_EXCLUDED_BY_DEFECT.get(sample.defect or "", "other_unit")] += 1
    counts["date_unconfirmed"] = undated
    return counts


def _not_compared(reason: str, excluded: dict | None = None) -> dict:
    change: dict = {"compared": False, "reason": reason}
    if excluded is not None:
        change["excluded"] = excluded
    return change


def _change(subject: _Sample, older: list[_Sample], undated: int, which: str) -> dict:
    """Compare `subject` with its previous or first comparable sample in `older`.

    `older` holds the dated samples older than `subject`, newest first.
    """
    if not older:
        return _not_compared("single_sample")
    members = [
        index
        for index, sample in enumerate(older)
        if sample.defect is None and panel_crosscheck.units_agree(sample.unit, subject.unit)
    ]
    if not members:
        return _not_compared("no_earlier_comparable", _excluded(older, undated))
    position = members[0] if which == "previous" else members[-1]
    reference = older[position]
    left_out = [older[index] for index in range(position) if index not in set(members)]
    if subject.number is None or reference.number is None:  # pragma: no cover - defect guards it
        raise ValueError("only plain numbers are compared")
    with localcontext() as context:
        context.prec = 60
        difference = subject.number - reference.number
        places = max(_places(subject.number), _places(reference.number))
        if reference.number == 0:
            percent, percent_reason = None, "reference_zero"
        else:
            ratio = difference / abs(reference.number) * 100
            percent = _signed(ratio.quantize(_ONE_DECIMAL, rounding=ROUND_HALF_EVEN), 1)
            percent_reason = None
        absolute = _signed(difference, places)
    return {
        "compared": True,
        "reference_result_id": reference.id,
        "reference_date": _iso(reference.day),
        "absolute": absolute,
        "unit": subject.unit,
        "percent": percent,
        "percent_reason": percent_reason,
        "ranges_differ": subject.reference != reference.reference,
        "excluded": _excluded(left_out, undated),
    }


def variation(samples: Iterable[Mapping]) -> dict:
    """Change figures for one test.

    `samples` are the test's ``results`` rows from ``panels()`` (each with `id`, `date`,
    `value`, `unit`, `reference` and `number_style`), in any order. Returns::

        {"from_previous": Change, "from_first": Change, "changes": {result_id: Change}}

    where a compared ``Change`` is ``{"compared": true, "reference_result_id",
    "reference_date", "absolute", "unit", "percent", "percent_reason", "ranges_differ",
    "excluded": {"other_unit", "unit_missing", "not_numeric", "value_missing",
    "date_unconfirmed"}}`` and one not worked out is ``{"compared": false, "reason"}``
    (``"excluded"`` is added for "no_earlier_comparable"). `absolute` and `percent` are signed
    decimal strings with ASCII signs; the page prints U+2212 for the minus sign.

    `from_previous` and `from_first` compare the newest dated sample *N* with the newest and the
    oldest earlier sample comparable with it. Each history entry is compared with the previous
    comparable sample in its own unit; an entry in a unit other than *N*'s printed unit is
    "unit_differs" and gets no figure. Raises ValueError for an empty list or a row without id.
    """
    rows = [_sample(row) for row in ordered(samples)]
    if not rows:
        raise ValueError("a test has at least one sample")
    if len({row.id for row in rows}) != len(rows):
        raise ValueError("sample ids must be unique")
    dated = [row for row in rows if row.day is not None]
    undated = len(rows) - len(dated)
    changes: dict[str, dict] = {}
    newest = dated[0] if dated else None
    series_unit = newest.unit if newest is not None else ""
    for index, row in enumerate(dated):
        if row.defect is not None:
            changes[row.id] = _not_compared(row.defect)
        elif series_unit and not panel_crosscheck.units_agree(row.unit, series_unit):
            changes[row.id] = _not_compared("unit_differs")
        else:
            changes[row.id] = _change(row, dated[index + 1 :], undated, "previous")
    for row in rows:
        if row.day is None:
            changes[row.id] = _not_compared("date_unconfirmed")
    if newest is None:
        summary = _not_compared("date_unconfirmed")
        return {"from_previous": summary, "from_first": dict(summary), "changes": changes}
    if newest.defect is not None:
        return {
            "from_previous": _not_compared(newest.defect),
            "from_first": _not_compared(newest.defect),
            "changes": changes,
        }
    return {
        "from_previous": dict(changes[newest.id]),
        "from_first": _change(newest, dated[1:], undated, "first"),
        "changes": changes,
    }
