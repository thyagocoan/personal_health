"""EXAMS-04: change between samples (PANEL_EXAM_PLANNING.md 3.3 and 3.4). Synthetic values only."""

from __future__ import annotations

import random
import re

import pytest

from api import exam_variation

BANNED = re.compile(
    r"\b(?:overdue|due|late|missed|behind|urgent|soon|on track|up to date|normal|abnormal|"
    r"healthy|good|bad|better|worse|improving|worsening|concerning|risk|warning|alert|safe|"
    r"should|need to|recommended|higher|lower|increase|decrease|trend|average)\b",
    re.IGNORECASE,
)
NONE_LEFT_OUT = {
    "other_unit": 0,
    "unit_missing": 0,
    "not_numeric": 0,
    "value_missing": 0,
    "date_unconfirmed": 0,
}


def row(identifier, day, value, unit="mmol/L", reference="3.0-5.0", style=None):
    """A ``panels()`` result row with only the fields the variation reads."""
    return {
        "id": identifier,
        "date": day,
        "value": value,
        "unit": unit,
        "reference": reference,
        "number_style": style,
        "numeric": None,  # never read: the Decimal comes from the printed value
    }


def left_out(**counts):
    return {**NONE_LEFT_OUT, **counts}


def walk(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)
    elif isinstance(value, str):
        yield value


def check_words(result):
    for text in walk(result):
        assert not BANNED.search(text.replace("_", " ")), text
        assert "↑" not in text and "↓" not in text  # no arrows


# --------------------------------------------------------------------------- compared figures


COMPARED = [
    pytest.param(
        [row("n", "2026-03-03", "5.4"), row("r", "2025-03-03", "5.0")],
        {"absolute": "+0.4", "percent": "+8.0", "reference_result_id": "r"},
        id="same-unit",
    ),
    pytest.param(
        [row("n", "2026-03-03", "4.6"), row("r", "2025-03-03", "5.0")],
        {"absolute": "-0.4", "percent": "-8.0"},
        id="negative-change",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.40"), row("r", "2025-03-03", "5.0")],
        {"absolute": "+0.40", "percent": "+8.0"},
        id="decimals-kept-from-the-printed-strings",
    ),
    pytest.param(
        [row("n", "2026-03-03", "12"), row("r", "2025-03-03", "9.75")],
        {"absolute": "+2.25", "percent": "+23.1"},
        id="larger-number-of-decimals-of-the-two",
    ),
    pytest.param(
        [
            row("n", "2026-03-03", "5,4", style="comma-decimal"),
            row("r", "2025-03-03", "5.0", style="point-decimal"),
        ],
        {"absolute": "+0.4", "percent": "+8.0"},
        id="comma-decimal",
    ),
    pytest.param(
        [
            row("n", "2026-03-03", "6.200", unit="/mm3", style="comma-decimal"),
            row("r", "2025-03-03", "6.000", unit="/mm3", style="comma-decimal"),
        ],
        {"absolute": "+200", "percent": "+3.3"},
        id="thousands-point-in-a-comma-decimal-report",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4", unit="mmol/L"), row("r", "2025-03-03", "5.0", unit="MMOL / l")],
        {"absolute": "+0.4", "unit": "mmol/L"},
        id="unit-case-and-space-folding",
    ),
    pytest.param(
        [row("n", "2026-03-03", "0.4"), row("r", "2025-03-03", "0")],
        {"absolute": "+0.4", "percent": None, "percent_reason": "reference_zero"},
        id="zero-reference-no-percent",
    ),
    pytest.param(
        [row("n", "2026-03-03", "0"), row("r", "2025-03-03", "2.0")],
        {"absolute": "-2.0", "percent": "-100.0", "percent_reason": None},
        id="recorded-zero-is-a-number",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.0"), row("r", "2025-03-03", "5.0")],
        {"absolute": "0.0", "percent": "0.0"},
        id="equal-values-unsigned",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5"), row("r", "2025-03-03", "5")],
        {"absolute": "0", "percent": "0.0"},
        id="equal-whole-numbers",
    ),
    pytest.param(
        [row("n", "2026-03-03", "200.1"), row("r", "2025-03-03", "200")],
        {"absolute": "+0.1", "percent": "0.0"},
        id="percent-rounding-to-zero-is-unsigned",
    ),
    pytest.param(
        [row("n", "2026-03-03", "200.3"), row("r", "2025-03-03", "200")],
        {"percent": "+0.2"},
        id="half-even-0.15-to-0.2",
    ),
    pytest.param(
        [row("n", "2026-03-03", "200.5"), row("r", "2025-03-03", "200")],
        {"percent": "+0.2"},
        id="half-even-0.25-to-0.2",
    ),
    pytest.param(
        [row("a", "2026-03-03", "5.4"), row("b", "2026-03-03", "5.1")],
        {"reference_result_id": "b", "reference_date": "2026-03-03", "absolute": "+0.3"},
        id="same-date-ties-by-id",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4"), row("r", "2025-03-03", "5.0", reference="3.0 - 5.0")],
        {"ranges_differ": False},
        id="same-range-after-whitespace-folding",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4", reference="Up to 6"), row("r", "2025-03-03", "5.0", reference="up to 6")],
        {"ranges_differ": False},
        id="same-range-after-case-folding",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4", reference="3.5-5.5"), row("r", "2025-03-03", "5.0")],
        {"ranges_differ": True, "absolute": "+0.4"},
        id="ranges-differ-figure-still-given",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4", reference=None), row("r", "2025-03-03", "5.0")],
        {"ranges_differ": True},
        id="one-report-printed-no-range",
    ),
]  # fmt: skip


@pytest.mark.parametrize(("samples", "expected"), COMPARED)
def test_from_previous(samples, expected):
    result = exam_variation.variation(samples)
    change = result["from_previous"]
    assert change["compared"] is True
    assert {key: change[key] for key in expected} == expected
    assert change == result["changes"][change_subject(samples)]
    check_words(result)


def change_subject(samples):
    return exam_variation.ordered(samples)[0]["id"]


def test_compared_change_has_the_full_shape():
    change = exam_variation.variation(
        [row("n", "2026-03-03", "5.4"), row("r", "2025-03-03", "5.0")]
    )["from_previous"]
    assert change == {
        "compared": True,
        "reference_result_id": "r",
        "reference_date": "2025-03-03",
        "absolute": "+0.4",
        "unit": "mmol/L",
        "percent": "+8.0",
        "percent_reason": None,
        "ranges_differ": False,
        "excluded": NONE_LEFT_OUT,
    }


# --------------------------------------------------------------------------- previous, first, excluded


def test_previous_and_first_skip_other_samples_and_count_them():
    samples = [
        row("n", "2026-06-01", "5.6"),
        row("m1", "2026-01-01", "<0.5"),
        row("m2", "2025-09-01", "98", unit="mg/dL"),
        row("p", "2025-06-01", "5.2"),
        row("m3", "2025-01-01", "", unit="mmol/L"),
        row("m4", "2024-09-01", "5.1", unit=""),
        row("f", "2024-01-01", "4.8"),
        row("o", "2023-01-01", "90", unit="mg/dL"),  # older than the first: not between
        row("u", None, "5.0"),
    ]
    result = exam_variation.variation(samples)
    previous, first = result["from_previous"], result["from_first"]
    assert (previous["reference_result_id"], previous["absolute"]) == ("p", "+0.4")
    assert previous["excluded"] == left_out(other_unit=1, not_numeric=1, date_unconfirmed=1)
    assert (first["reference_result_id"], first["reference_date"]) == ("f", "2024-01-01")
    assert (first["absolute"], first["percent"]) == ("+0.8", "+16.7")
    assert first["excluded"] == left_out(
        other_unit=1, not_numeric=1, value_missing=1, unit_missing=1, date_unconfirmed=1
    )
    changes = result["changes"]
    assert changes["p"]["reference_result_id"] == "f"
    assert changes["p"]["excluded"] == left_out(value_missing=1, unit_missing=1, date_unconfirmed=1)
    assert changes["f"] == {"compared": False, "reason": "no_earlier_comparable",
                            "excluded": left_out(other_unit=1, date_unconfirmed=1)}  # fmt: skip
    assert changes["m1"] == {"compared": False, "reason": "not_plain_number"}
    assert changes["m2"] == {"compared": False, "reason": "unit_differs"}
    assert changes["m3"] == {"compared": False, "reason": "value_missing"}
    assert changes["m4"] == {"compared": False, "reason": "unit_missing"}
    assert changes["o"] == {"compared": False, "reason": "unit_differs"}
    assert changes["u"] == {"compared": False, "reason": "date_unconfirmed"}
    assert set(changes) == {row["id"] for row in samples}
    check_words(result)


def test_entries_in_another_unit_are_never_compared_even_with_each_other():
    samples = [
        row("n", "2026-03-03", "5.4"),
        row("a", "2025-03-03", "99", unit="mg/dL"),
        row("b", "2024-03-03", "90", unit="mg/dL"),
    ]
    result = exam_variation.variation(samples)
    assert result["from_previous"] == {
        "compared": False,
        "reason": "no_earlier_comparable",
        "excluded": left_out(other_unit=2),
    }
    assert (
        result["changes"]["a"]
        == result["changes"]["b"]
        == {
            "compared": False,
            "reason": "unit_differs",
        }
    )


# --------------------------------------------------------------------------- not compared


NOT_COMPARED = [
    pytest.param([row("n", "2026-03-03", "5.4")], "single_sample", id="one-sample"),
    pytest.param(
        [row("n", "2026-03-03", "<5"), row("r", "2025-03-03", "5.0")],
        "not_plain_number",
        id="comparator",
    ),
    pytest.param(
        [row("n", "2026-03-03", "Negativo", unit=""), row("r", "2025-03-03", "5.0")],
        "not_plain_number",
        id="worded",
    ),
    pytest.param(
        [row("n", "2026-03-03", "6.200"), row("r", "2025-03-03", "5.0")],
        "not_plain_number",
        id="ambiguous-without-a-number-style",
    ),
    pytest.param(
        [row("n", "2026-03-03", "-2.0"), row("r", "2025-03-03", "-1.0")],
        "not_plain_number",
        id="negative-printed-value-is-not-plain-as-in-panels",
    ),
    pytest.param(
        [row("n", "2026-03-03", "5.4", unit=""), row("r", "2025-03-03", "5.0")],
        "unit_missing",
        id="no-unit-printed",
    ),
    pytest.param(
        [row("n", "2026-03-03", "  "), row("r", "2025-03-03", "5.0")],
        "value_missing",
        id="missing-value",
    ),
    pytest.param(
        [row("n", "2026-03-03", None), row("r", "2025-03-03", "5.0")],
        "value_missing",
        id="null-value",
    ),
    pytest.param(
        [row("n", None, "5.4"), row("r", "not a date", "5.0")],
        "date_unconfirmed",
        id="no-dated-sample",
    ),
]


@pytest.mark.parametrize(("samples", "reason"), NOT_COMPARED)
def test_not_compared(samples, reason):
    result = exam_variation.variation(samples)
    assert result["from_previous"] == {"compared": False, "reason": reason}
    assert result["from_first"] == {"compared": False, "reason": reason}
    assert result["from_previous"]["reason"] in exam_variation.REASONS
    check_words(result)


def test_missing_zero_and_worded_values_stay_distinct():
    samples = [
        row("zero", "2026-03-03", "0"),
        row("missing", "2026-02-03", ""),
        row("worded", "2026-01-03", "Negativo"),
        row("base", "2025-03-03", "1.0"),
    ]
    changes = exam_variation.variation(samples)["changes"]
    assert changes["zero"]["compared"] is True
    assert (changes["zero"]["absolute"], changes["zero"]["percent"]) == ("-1.0", "-100.0")
    assert changes["zero"]["excluded"] == left_out(value_missing=1, not_numeric=1)
    assert changes["missing"] == {"compared": False, "reason": "value_missing"}
    assert changes["worded"] == {"compared": False, "reason": "not_plain_number"}


def test_undated_samples_are_never_newest_or_reference():
    samples = [row("u", None, "9.9"), row("n", "2026-03-03", "5.4"), row("r", "2025-03-03", "5.0")]
    result = exam_variation.variation(samples)
    assert result["from_previous"]["reference_result_id"] == "r"
    assert result["from_previous"]["excluded"]["date_unconfirmed"] == 1
    assert [row["id"] for row in exam_variation.ordered(samples)] == ["n", "r", "u"]


def test_newest_without_a_unit_leaves_older_entries_in_their_own_unit():
    samples = [
        row("n", "2026-03-03", "5.4", unit=""),
        row("a", "2025-03-03", "5.2"),
        row("b", "2024-03-03", "5.0"),
    ]
    result = exam_variation.variation(samples)
    assert result["from_previous"] == {"compared": False, "reason": "unit_missing"}
    assert result["changes"]["a"]["absolute"] == "+0.2"


def test_input_order_does_not_matter():
    samples = [row(f"s{i}", f"202{i}-01-0{i + 1}", f"{5 + i / 10:.1f}") for i in range(6)]
    samples.append(row("u", None, "4.0"))
    expected = exam_variation.variation(samples)
    shuffled = samples[:]
    random.Random(7).shuffle(shuffled)
    assert exam_variation.variation(shuffled) == expected


def test_returned_figures_are_copies():
    result = exam_variation.variation([row("n", "2026-03-03", "5.4"), row("r", "2025-03-03", "5")])
    result["from_previous"]["absolute"] = "changed"
    assert result["changes"]["n"]["absolute"] == "+0.4"


@pytest.mark.parametrize(
    "samples",
    [
        [],
        [{"date": "2026-01-01", "value": "1"}],
        [row("a", "2026-01-01", "1"), row("a", None, "2")],
    ],
)
def test_bad_input_is_refused(samples):
    with pytest.raises(ValueError):
        exam_variation.variation(samples)


@pytest.mark.parametrize(
    ("value", "style", "expected"),
    [
        ("4,50", "comma-decimal", "4.50"),
        ("4.50", None, "4.50"),
        ("1.234,5", "comma-decimal", "1234.5"),
        ("<5", None, None),
        ("Negativo", None, None),
        ("6.200", None, None),
        ("6.200", "unknown-style", None),
        (5, None, None),
    ],
)
def test_plain_number(value, style, expected):
    result = exam_variation.plain_number(value, style)
    assert (str(result) if result is not None else None) == expected
