"""Strict agreement of a scanned-page reading with the model's reading (OCR_AGREEMENT section 3).

Every value is synthetic.
"""

import ast
import random
from pathlib import Path

import pytest

from api import clinical_exams, ocr_agreement, panel_crosscheck
from api.ocr_agreement import (
    AGREED,
    AI_ONLY,
    DATE_MISMATCH,
    DISAGREE,
    DUPLICATE,
    FLAG_MISMATCH,
    INVALID,
    LOCAL_ONLY,
    MODEL_ONLY,
    NOT_COVERED,
    OCR_ONLY,
    RANGE_MISMATCH,
    UNIT_MISMATCH,
    UNRECOGNISED,
    UNUSABLE,
    VALUE_MISMATCH,
    compare_strict,
    flag_token,
    flags_agree,
    judge_strict,
    judge_value_unit,
    normalise,
    range_token,
    ranges_agree,
    scan_values_agree,
    strict_mismatches,
)

COMMA, POINT, NONE = "comma-decimal", "point-decimal", None
STYLES = (COMMA, POINT, NONE)
FULL_WIDTH = str.maketrans("0123456789,.", "０１２３４５６７８９，．")


def reading(value="5,5", unit="g/dL", reference=None, flag=None):
    return {"value": value, "unit": unit, "reference": reference, "flag": flag}


def candidate(key, value, unit="g/dL", page=1, reference=None, flag=None, **extra):
    row = {
        "exam_key": key,
        "name": clinical_exams.exam_label(key),
        "value": value,
        "unit": unit,
        "source_page": page,
    }
    if reference is not None:
        row["reference_range"] = reference
    if flag is not None:
        row["printed_flag"] = flag
    return row | extra


def model_row(name, value, unit="g/dL", page=1, reference=None, flag=None, date="13/02/2025"):
    return {
        "page": page,
        "name": name,
        "value": value,
        "unit": unit,
        "reference": reference,
        "flag": flag,
        "date": date,
        "section": None,
    }


def review(*candidates, style=COMMA, report_date="2025-02-13"):
    return {
        "extraction": "review",
        "number_style": style,
        "report_date": report_date,
        "candidates": list(candidates),
    }


def verdicts(comparison):
    return [
        (result.exam_key, result.page, result.status, result.reasons)
        for result in comparison.results
    ]


# F1: the ADR-014 rule is too loose for OCR rows; the strict rule rejects both pairs.


@pytest.mark.parametrize(("first", "second"), [("5,500", "5500"), ("4.500", "4,500")])
def test_finding_f1_loose_rule_agrees_but_the_strict_rule_never_does(first, second):
    assert panel_crosscheck.values_agree(first, second) is True
    for style in STYLES:
        assert scan_values_agree(first, second, style) is False
        assert scan_values_agree(second, first, style) is False


# Section 3.3 table, every row, then the extra cases of section 11.2.


@pytest.mark.parametrize(
    ("local", "model", "style", "same"),
    [
        ("55", "5,5", COMMA, False),  # class 1, decimal dropped
        ("21", "2,1", COMMA, False),  # class 1
        ("17", "1.7", POINT, False),  # class 1
        ("2", "2,1", COMMA, False),  # class 2, truncated
        ("5500", "5,500", COMMA, False),  # F1 fixed
        ("4,500", "4.500", COMMA, False),  # three digits after a single mark: same mark needed
        ("5.5", "5,5", COMMA, True),  # normalised mark
        ("< 0,5", "<0,5", COMMA, True),  # spacing
        ("1.250", "1.250", NONE, False),  # two readings with no style
        ("negativo", "Negativo", COMMA, True),  # wording
        ("negativo", "Negativo", POINT, True),
        ("negativo", "Negativo", NONE, True),
    ],
)
def test_design_value_table(local, model, style, same):
    assert scan_values_agree(local, model, style) is same
    assert scan_values_agree(model, local, style) is same


@pytest.mark.parametrize(
    ("local", "model", "style", "same"),
    [
        # Comparators: identical after the `_COMPARATORS` mapping only.
        ("<0,5", "<0,5", COMMA, True),
        ("<=0,5", "≤0,5", COMMA, True),
        (">= 15", "≥15", COMMA, True),
        ("<0,5", "0,5", COMMA, False),
        ("<0,5", ">0,5", COMMA, False),
        ("<0,5", "≤0,5", COMMA, False),
        ("＜0,5", "<0,5", COMMA, True),  # full-width comparator, NFKC
        # A plus sign is part of what was printed.
        ("+92", "92", POINT, False),
        ("+92", "+92", POINT, True),
        # Separators: the same positions, the same mark unless it can only be decimal.
        ("2,1", "2.1", COMMA, True),
        ("0,05", "0.05", COMMA, True),
        ("0,0001", "0.0001", POINT, True),
        ("12,3456", "12.3456", COMMA, True),
        ("0,350", "0.350", COMMA, False),
        ("1.234,5", "1,234.5", COMMA, False),
        ("1.234,5", "1.234,5", COMMA, True),
        ("1,234.5", "1,234.5", POINT, True),
        ("12,5", "1,25", COMMA, False),
        ("5,5", "5,50", COMMA, False),
        ("5,0", "5", COMMA, False),
        # Exactly one reading under the document's style, the same on both sides.
        ("1.250", "1.250", COMMA, True),
        ("1.250", "1.250", POINT, False),
        ("4,500", "4,500", COMMA, False),
        ("0,350", "0,350", COMMA, True),
        ("6200", "6200", NONE, True),
        # Only the explicit full-width map; never NFKC as such (H1).
        ("12,5".translate(FULL_WIDTH), "12,5", COMMA, True),
        ("12,5", "12.5".translate(FULL_WIDTH), COMMA, True),
        # Whitespace inside a number never agrees; at the ends it is stripped (H1).
        ("5 ,5", "5,5", COMMA, False),
        ("1 250", "1250", NONE, False),
        (" 5,5 ", "5,5", COMMA, True),
        ("5 5", "5,5", COMMA, False),
        # A footnote mark becomes a space, so it never joins a value (H1).
        ("5,5¹", "5,51", COMMA, False),
        ("5,51", "5,5¹", COMMA, False),
        ("5,5¹", "5,5¹", COMMA, True),
        ("5,5¹", "5,5", COMMA, True),
        ("½", "1/2", NONE, False),
        ("½", "½", NONE, False),
        # Worded values: folded wording, identical and non-empty.
        ("Traços", "tracos", COMMA, True),
        ("Ausentes", "Ausente", COMMA, False),
        ("Negativo", "Positivo", COMMA, False),
        ("Não reagente", "Não-reagente", COMMA, False),
        ("Não reagente", "nãoreagente", COMMA, False),
        ("Não  reagente", "não reagente", COMMA, True),
        ("Negatiﬁvo", "Negatifivo", COMMA, False),  # ligature: NFKC would change it
        ("µ", "µ", COMMA, False),  # micro sign: NFKC would change it
        ("1+", "1+", COMMA, True),
        ("1+", "2+", COMMA, False),
        ("< negativo", "<negativo", COMMA, True),
        # A number never agrees with a word, and nothing never agrees.
        ("5", "cinco", COMMA, False),
        ("5,5", "5,5 g", COMMA, False),
        ("", "", COMMA, False),
        ("   ", "   ", COMMA, False),
    ],
)
def test_value_rule_cases(local, model, style, same):
    assert scan_values_agree(local, model, style) is same
    assert scan_values_agree(model, local, style) is same


@pytest.mark.parametrize("bad", [None, 5.5, 55, ["5,5"], "9" * 81])
def test_values_that_are_not_text_or_too_long_never_agree(bad):
    for style in STYLES:
        assert scan_values_agree(bad, bad, style) is False
        assert scan_values_agree(bad, "5,5", style) is False
        assert scan_values_agree("5,5", bad, style) is False


def test_an_unknown_style_is_treated_as_no_known_style():
    assert scan_values_agree("1.250", "1.250", "comma") is False
    assert scan_values_agree("5,5", "5.5", "comma") is True


# Security review OCR-AGREE-02: H1 normalisation, L2 signs and digits in words.


@pytest.mark.parametrize(
    ("local", "model", "same"),
    [
        ("12", "12\u00b9", True),  # the footnote mark is a space: 12, never 121
        ("121", "12\u00b9", False),
        ("0,9 1", "0,91", False),  # whitespace between digits
        ("0,9\u00a01", "0,91", False),  # also a no-break space
        ("\u0665\u0665", "55", False),  # Arabic-Indic digits are never read as digits
        ("\u0665\u0665", "\u0665\u0665", False),
        ("\uff15\uff15", "55", True),  # full-width digits are mapped explicitly
        ("\uff1e 5", ">5", True),
        ("\ufe645", "<5", False),  # small less-than: NFKC would change it, not in the map
    ],
)
def test_h1_normalisation_cases(local, model, same):
    for style in STYLES:
        assert scan_values_agree(local, model, style) is same
        assert scan_values_agree(model, local, style) is same


@pytest.mark.parametrize(
    ("text", "token"),
    [
        ("12\u00b9", "12"),
        ("  < 0,5 ", "<0,5"),
        ("\u2264 5", "\u22645"),
        ("N\u00e3o\u00a0 reagente", "N\u00e3o reagente"),
        ("\uff11\uff12\uff0c\uff15", "12,5"),
        ("150 mil/mm\u00b3", "150 mil/mm3"),
        ("0,9 1", UNUSABLE),
        ("5 ,5", UNUSABLE),
        ("\u0665", UNUSABLE),
        ("\u00bd", UNUSABLE),
        ("\u00b5g", UNUSABLE),
        ("\ufb01", UNUSABLE),
    ],
)
def test_normalise_maps_only_what_the_review_allows(text, token):
    if token is UNUSABLE:
        assert normalise(text) is UNUSABLE
    else:
        assert normalise(text) == token


@pytest.mark.parametrize(
    ("local", "model", "same"),
    [
        ("-5", "-5", True),
        ("\u22125", "-5", True),  # U+2212 is the same sign
        ("-5", "5", False),  # a sign on one side only
        ("-5", "5-", False),
        ("5-", "5-", True),  # a non-number holding a digit agrees only when identical
        ("5-", "5 -", False),
        ("-0,5", "-0.5", True),
        ("<-5", "<-5", True),
        ("--5", "-5", False),
        ("- 5", "-5", False),
        ("1/80", "1/80", True),
        ("1/80", "1/8O", False),
        ("Positivo 1/80", "positivo 1/80", False),  # exact: no folding when a digit is held
        ("2-5", "2\u20135", False),
    ],
)
def test_l2_signs_and_digits_in_words(local, model, same):
    for style in STYLES:
        assert scan_values_agree(local, model, style) is same
        assert scan_values_agree(model, local, style) is same


@pytest.mark.parametrize(
    ("value", "token"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("H", "H"),
        (" L ", "L"),
        ("\u2191", "\u2191"),
        ("HIGHHIGH", "HIGHHIGH"),
        ("* H", "*H"),  # whitespace removed (review L6)
        ("ALTOALTOX", UNUSABLE),  # 9 characters
        (True, UNUSABLE),
        (False, UNUSABLE),
        (0, UNUSABLE),
        (["H"], UNUSABLE),
        ("\uff28", UNUSABLE),
    ],
)
def test_l1_flag_parsing_keeps_unusable_apart_from_absent(value, token):
    if token is UNUSABLE:
        assert flag_token(value) is UNUSABLE
        assert not flags_agree(value, None)
        assert not flags_agree(value, value)
    else:
        assert flag_token(value) == token
        assert flags_agree(value, value)


def test_m3_value_unit_judgement_uses_the_strict_value_rule():
    def pair(value, unit="g/dL"):
        return {"value": value, "unit": unit}

    assert judge_value_unit(pair("5,5"), pair("5.5"), COMMA) == "agree"
    assert judge_value_unit(pair("5500"), pair("5,500"), COMMA) == VALUE_MISMATCH
    assert judge_value_unit(pair("4,500"), pair("4.500"), POINT) == VALUE_MISMATCH
    assert judge_value_unit(pair("5,5"), pair("5,5", "mg/dL"), COMMA) == UNIT_MISMATCH
    # Range and flag are not part of the ADR-014 judgement.
    assert judge_value_unit(pair("5,5") | {"flag": "H"}, pair("5,5"), COMMA) == "agree"


# Section 3.4 table, every row, then extra cases.


@pytest.mark.parametrize(
    ("local", "model", "unit", "same"),
    [
        ("<130", "< 130", "", True),
        ("70 - 99", "70-99", "", True),
        ("35a5,1", "3,5 a 5,1", "", False),  # decimal dropped
        ("70 a 99", "70-99", "", False),  # connector differs
        ("(3,5 a 5,1)", "3,5 a 5,1 g/dL", "g/dL", True),
        (None, "70 a 99", "", False),  # absent on one side
    ],
)
def test_design_range_table(local, model, unit, same):
    assert ranges_agree(local, model, unit) is same
    assert ranges_agree(model, local, unit) is same


@pytest.mark.parametrize(
    ("local", "model", "unit", "same"),
    [
        (None, None, "g/dL", True),
        ("", None, "g/dL", True),
        ("  ", "", "g/dL", True),
        ("70-99", "", "", False),
        ("[70-99]", "70-99", "", True),
        ("(70-99)", "[70-99]", "", True),
        ("((70-99))", "70-99", "", False),  # only one enclosing pair is stripped
        ("(70)-(99)", "70-99", "", False),  # not an enclosing pair
        ("70-99 mg/dL", "70-99", "g/dL", False),  # a different unit is never stripped
        ("70-99 MG/DL", "70-99", "mg/dL", True),
        ("70-99mg/dL", "70 - 99", "mg/dL", True),
        ("70 – 99", "70-99", "", True),  # dash forms fold to "-"
        ("70 to 99", "70 - 99", "", False),
        ("3,5 a 5,1", "3.5 a 5.1", "g/dL", True),  # single mark, one digit after it
        ("3,500 a 5,000", "3.500 a 5.000", "", False),
        ("70-99", "70-990", "", False),
        ("70-99", "70-99-1", "", False),
        ("<130", "<=130", "", False),  # connector and comparator words are not normalised
        ("Até 200", "ate 200", "", True),  # folding of case and accents
        ("Inferior a 5,0", "Inferior a 5", "", False),
        ("3,5 a 5,1".translate(FULL_WIDTH), "3,5 a 5,1", "", True),
        ("150 a 400 mil/mm³", "150 a 400", "mil/mm³", True),
        ("150 a 400 mil/mm3", "150 a 400 mil/mm³", "", True),
        ("0,9¹", "0,91", "", False),  # a footnote marker is not a digit
        ("0,9¹", "0,9", "", True),
        ("70 99", "70 99", "", False),  # whitespace between digits
        ("1 000 a 2 000", "1000 a 2000", "", False),
        ("70 a 99 µg/dL", "70 a 99", "µg/dL", False),  # micro sign is unusable
        (5, 5, "", False),
        ("7" * 241, "7" * 241, "", False),
    ],
)
def test_range_rule_cases(local, model, unit, same):
    assert ranges_agree(local, model, unit) is same
    assert ranges_agree(model, local, unit) is same


@pytest.mark.parametrize(
    ("text", "unit", "token"),
    [
        ("(3,5 a 5,1)", "g/dL", "3,5a5,1"),
        ("3,5 a 5,1 g/dL", "g/dL", "3,5a5,1"),
        ("< 130", "", "<130"),
        ("[70 - 99] mg/dL", "mg/dL", "[70-99]mg/dl"),  # brackets go first, as designed
        ("Até 200", "", "ate200"),
        ("mg/dL", "mg/dL", "mg/dl"),
        ("70-99 mg/d", "d", "70-99mg/d"),
    ],
)
def test_range_token_normalises_layout_only(text, unit, token):
    assert range_token(text, unit) == token


# Section 3.2 row 5: printed flags.


@pytest.mark.parametrize(
    ("local", "model", "same"),
    [
        (None, None, True),
        ("", None, True),
        ("H", "H", True),
        ("*", "*", True),
        ("↑", "↑", True),
        ("H", "h", False),  # case is kept
        ("H", "L", False),
        ("H", None, False),  # one side only
        (None, "L", False),
        (" H ", "H", True),
        ("Ｈ", "H", False),  # full-width letters are outside the explicit map (H1)
        ("Ｈ", "Ｈ", False),
        # All whitespace is removed, inner whitespace too (3.2 row 5, review L6).
        ("H*", "H *", True),
        ("* H", "*H", True),
        ("H\u00a0L", "HL", True),
        ("H¹", "H", True),  # a footnote mark is a space
        ("HIGHHIGH", "HIGHHIGH", True),
        ("ALTOALTOX", "ALTOALTOX", False),  # over 8 characters never agrees
        ("ALTOALTOX", None, False),
        ("H¹", "H1", False),
        (1, 1, False),
    ],
)
def test_flag_rule_cases(local, model, same):
    assert flags_agree(local, model) is same
    assert flags_agree(model, local) is same


# Units go through the existing `units_agree`, with no conversion or alias table.


@pytest.mark.parametrize(
    ("local", "model", "same"),
    [
        ("mg/dL", "mg/dl", True),  # class 3, case
        ("mIU/L", "mlU/L", False),  # class 3, look-alike letters
        ("µg/dL", "ug/dL", True),
        ("", "", True),
        (None, "", True),
        ("", "mg/dL", False),
        ("mg/dL", "mmol/L", False),
        ("mg / dL", "mg/dL", True),
        ("x" * 61, "x" * 61, False),
    ],
)
def test_units_follow_the_existing_folding(local, model, same):
    failed = strict_mismatches(reading(unit=local), reading(unit=model), COMMA)
    assert (UNIT_MISMATCH not in failed) is same


def test_fields_are_judged_in_order_and_every_failure_is_listed():
    base = reading("5,5", "g/dL", "3,5 a 5,1", "H")
    assert judge_strict(base, dict(base), COMMA) == "agree"
    assert strict_mismatches(base, dict(base), COMMA) == ()
    everything = reading("55", "mg/dL", "35a5,1", None)
    assert strict_mismatches(base, everything, COMMA) == (
        VALUE_MISMATCH,
        UNIT_MISMATCH,
        RANGE_MISMATCH,
        FLAG_MISMATCH,
    )
    assert judge_strict(base, everything, COMMA) == VALUE_MISMATCH
    assert judge_strict(base, reading("5,5", "mg/dL", "3,5 a 5,1", None), COMMA) == UNIT_MISMATCH
    assert judge_strict(base, reading("5.5", "g/dl", "35a5,1", None), COMMA) == RANGE_MISMATCH
    assert judge_strict(base, reading("5.5", "g/dl", "3,5 a 5,1", "L"), COMMA) == FLAG_MISMATCH


def test_outcome_names_extend_the_cross_check_outcomes():
    assert ocr_agreement.STRICT_OUTCOMES[: len(panel_crosscheck.OUTCOMES)] == (
        panel_crosscheck.OUTCOMES
    )
    assert ocr_agreement.NEW_OUTCOMES == ("range_mismatch", "flag_mismatch")


# Per-row comparison of a stored review with the model's rows.


def test_compare_strict_gives_one_typed_result_per_row():
    stored = review(
        candidate("glucose", "92", "mg/dL", reference="70 a 99"),
        candidate("albumin", "4,1", "g/dL", reference="3,5 a 5,2"),
        candidate("potassium", "45", "mmol/L", reference="3,5 a 5,1"),
        candidate("tsh", "2,10", "mUI/L"),
        candidate("haemoglobin", "13,5", "g/dL", page=2),
        {"name": "Not a catalogue test", "value": "7", "unit": "", "source_page": 1},
    )
    rows = [
        model_row("Glicose", "92", "mg/dl", reference="70 a 99"),
        model_row("Albumina", "4,1", "g/dL", reference="3,5 a 5,2", flag="H"),
        model_row("Potássio", "4,5", "mmol/L", reference="3,5 a 5,1"),
        model_row("Ferritina", "80", "ng/mL"),
        model_row("Unheard-of marker", "12", "U/L"),
    ]
    comparison = compare_strict(stored, rows, [1])
    assert comparison.style == COMMA
    assert comparison.date["status"] == "agreed"
    assert verdicts(comparison) == [
        ("glucose", 1, AGREED, ()),
        ("albumin", 1, DISAGREE, (FLAG_MISMATCH,)),
        ("potassium", 1, DISAGREE, (VALUE_MISMATCH,)),
        ("tsh", 1, OCR_ONLY, (LOCAL_ONLY,)),
        (None, 1, OCR_ONLY, (UNRECOGNISED,)),
        ("ferritin", 1, AI_ONLY, (MODEL_ONLY,)),
        (None, 1, AI_ONLY, (UNRECOGNISED,)),
        ("haemoglobin", 2, OCR_ONLY, (NOT_COVERED,)),
    ]
    agreed = comparison.results[0]
    assert (agreed.local, agreed.model, agreed.outcome) == ((0,), (0,), "agree")
    assert comparison.counts() == {AGREED: 1, DISAGREE: 2, OCR_ONLY: 3, AI_ONLY: 2}
    # Every row of both readings is accounted for exactly once.
    locals_seen = sorted(index for result in comparison.results for index in result.local)
    models_seen = sorted(index for result in comparison.results for index in result.model)
    assert locals_seen == list(range(6))
    assert models_seen == list(range(5))


@pytest.mark.parametrize(
    ("local", "model", "reasons"),
    [
        # CONT-12 failure classes, as one row each.
        (("55", "g/dL", None, None), ("5,5", "g/dL", None, None), (VALUE_MISMATCH,)),
        (("2", "g/dL", None, None), ("2,1", "g/dL", None, None), (VALUE_MISMATCH,)),
        (("5,5", "mg/dl", None, None), ("5,5", "mg/dL", None, None), ()),
        (("5,5", "mlU/L", None, None), ("5,5", "mIU/L", None, None), (UNIT_MISMATCH,)),
        (("5,5", "g/dL", "3,5a5,1", None), ("5,5", "g/dL", "3,5 a 5,1", None), ()),
        (("5,5", "g/dL", "35a5,1", None), ("5,5", "g/dL", "3,5 a 5,1", None), (RANGE_MISMATCH,)),
        (("5,5", "g/dL", "3,5 a 5,1", None), ("5,5", "g/dL", "3,5 a 5,1", "H"), (FLAG_MISMATCH,)),
        (("5,5", "g/dL", None, None), ("5,5", "g/dL", "3,5 a 5,1", None), (RANGE_MISMATCH,)),
    ],
)
def test_cont12_failure_classes_row_by_row(local, model, reasons):
    value, unit, reference, flag = local
    stored = review(candidate("albumin", value, unit, reference=reference, flag=flag))
    value, unit, reference, flag = model
    rows = [model_row("Albumina", value, unit, reference=reference, flag=flag)]
    (result,) = compare_strict(stored, rows, [1]).results
    assert result.reasons == reasons
    assert result.status == (DISAGREE if reasons else AGREED)


def test_two_different_rows_for_one_test_on_one_page_never_agree():
    stored = review(candidate("glucose", "92", "mg/dL"), candidate("glucose", "93", "mg/dL"))
    rows = [model_row("Glicose", "92", "mg/dL")]
    results = compare_strict(stored, rows, [1]).results
    assert [(r.status, r.reasons, r.duplicate, r.model) for r in results] == [
        (DISAGREE, (DUPLICATE,), True, (0,)),
        (DISAGREE, (DUPLICATE,), True, (0,)),
    ]
    stored = review(candidate("glucose", "92", "mg/dL"))
    for second in (
        model_row("Glicose", "93", "mg/dL"),
        model_row("Glicose", "92", "mg/dL", flag="H"),
        model_row("Glucose", "92", "mg/dL", reference="70 a 99"),
    ):
        results = compare_strict(stored, [model_row("Glicose", "92", "mg/dL"), second], [1])
        assert [(r.status, r.reasons) for r in results.results] == [(DISAGREE, (DUPLICATE,))]
    # Two model rows for one test with no local row are both AI-only, marked duplicate.
    results = compare_strict(
        review(), [model_row("Glicose", "92", "mg/dL"), model_row("Glicose", "93", "mg/dL")], [1]
    ).results
    assert [(r.status, r.reasons) for r in results] == [(AI_ONLY, (MODEL_ONLY, DUPLICATE))] * 2


def test_identical_readings_on_one_side_are_one_reading():
    stored = review(candidate("glucose", "92", "mg/dL"), candidate("glucose", "92", "mg/dL"))
    rows = [model_row("Glicose", "92", "mg/dL"), model_row("Glucose", "92", "mg/dL")]
    (result,) = compare_strict(stored, rows, [1]).results
    assert (result.status, result.local, result.model) == (AGREED, (0, 1), (0, 1))


def test_the_same_test_on_another_page_is_never_paired():
    stored = review(candidate("glucose", "92", "mg/dL", page=1))
    rows = [model_row("Glicose", "92", "mg/dL", page=2)]
    assert verdicts(compare_strict(stored, rows, [1, 2])) == [
        ("glucose", 1, OCR_ONLY, (LOCAL_ONLY,)),
        ("glucose", 2, AI_ONLY, (MODEL_ONLY,)),
    ]


def test_the_number_style_is_used_only_when_both_readings_show_it():
    # M2: the model's own marks must show the style the stored review records.
    cases = [
        (COMMA, "4,1", AGREED, COMMA),  # both comma-decimal: "1.250" is 1250 in both
        (COMMA, "4.1", DISAGREE, None),  # the model shows point decimals: no style
        (COMMA, None, DISAGREE, None),  # the model shows no style of its own
        (POINT, "4.1", DISAGREE, POINT),  # "1.250" reads two ways even under point decimals
        (None, "4,1", DISAGREE, None),
    ]
    for style, albumin, status, used in cases:
        stored = review(candidate("glucose", "1.250", "mg/dL"), style=style)
        rows = [model_row("Glicose", "1.250", "mg/dL")]
        if albumin:
            rows.append(model_row("Albumina", albumin, "g/dL", page=2))
        comparison = compare_strict(stored, rows, [1, 2])
        assert comparison.results[0].exam_key == "glucose"
        assert comparison.results[0].status == status
        assert comparison.style == used


def test_english_report_with_ocr_commas_and_model_points_is_never_agreed():
    # M2: OCR misread the decimal points as commas, so the stored review says comma-decimal;
    # the model read points. Under the OCR style alone "1.250" would be 1250 and agree.
    stored = review(
        candidate("glucose", "1.250", "mg/dL"),
        candidate("albumin", "4,1", "g/dL"),
        style=COMMA,
    )
    stored["language"] = "en"
    rows = [model_row("Glicose", "1.250", "mg/dL"), model_row("Albumina", "4.1", "g/dL")]
    comparison = compare_strict(stored, rows, [1])
    assert comparison.style is None
    glucose = comparison.results[0]
    assert (glucose.exam_key, glucose.status, glucose.reasons) == (
        "glucose",
        DISAGREE,
        (VALUE_MISMATCH,),
    )
    assert scan_values_agree("1.250", "1.250", COMMA) is True
    assert scan_values_agree("1.250", "1.250", comparison.style) is False


@pytest.mark.parametrize(
    ("dates", "report_date", "status"),
    [
        (["13/02/2025"], "2025-02-13", "agreed"),
        (["14/02/2025"], "2025-02-13", "mismatch"),
        ([None], "2025-02-13", "local_only"),
        (["13/02/2025"], None, "missing"),
        ([12], "2025-02-13", "mismatch"),
    ],
)
def test_no_row_is_agreed_unless_the_collection_date_agreed(dates, report_date, status):
    stored = review(
        candidate("glucose", "92", "mg/dL"),
        candidate("tsh", "2,10", "mUI/L"),
        report_date=report_date,
    )
    rows = [model_row("Glicose", "92", "mg/dL", date=dates[0]), model_row("Ferritina", "80", "")]
    rows[1]["date"] = None
    comparison = compare_strict(stored, rows, [1])
    assert comparison.date["status"] == status
    if status == "agreed":
        assert [r.status for r in comparison.results] == [AGREED, OCR_ONLY, AI_ONLY]
        assert not any(r.date_mismatch for r in comparison.results)
        return
    assert [(r.status, r.outcome, r.reasons) for r in comparison.results] == [
        (DISAGREE, "agree", (DATE_MISMATCH,)),
        (OCR_ONLY, "local_only", (LOCAL_ONLY, DATE_MISMATCH)),
        (AI_ONLY, "model_only", (MODEL_ONLY, DATE_MISMATCH)),
    ]
    assert all(r.date_mismatch for r in comparison.results)


@pytest.mark.parametrize(
    "bad",
    [
        "not a row",
        {"page": "1", "name": "Glicose", "value": "92", "unit": "mg/dL"},
        {"page": 1, "name": None, "value": "92", "unit": "mg/dL"},
        {"page": 1, "name": "Glicose", "value": 92, "unit": "mg/dL"},
        {"page": 1, "name": "Glicose", "value": "92", "unit": 5},
    ],
)
def test_malformed_model_rows_are_never_paired(bad):
    stored = review(candidate("glucose", "92", "mg/dL"))
    # No usable model row printed a date, so the date did not agree either.
    assert verdicts(compare_strict(stored, [bad], [1])) == [
        (None, None, AI_ONLY, (INVALID, DATE_MISMATCH)),
        ("glucose", 1, OCR_ONLY, (LOCAL_ONLY, DATE_MISMATCH)),
    ]


def test_untrusted_field_types_never_agree_and_never_raise():
    stored = review(
        candidate("glucose", "92", "mg/dL", reference=["70", "99"]),
        candidate("albumin", "4,1", "g/dL", page=[1]),
        "not a candidate",
    )
    rows = [
        model_row("Glicose", "92", "mg/dL", reference=["70", "99"]),
        model_row("Glicose", "92", "mg/dL", flag={"H": 1}),
    ]
    assert verdicts(compare_strict(stored, rows, [1])) == [
        ("albumin", None, OCR_ONLY, (NOT_COVERED,)),
        ("glucose", 1, DISAGREE, (DUPLICATE,)),
    ]
    assert compare_strict("not a review", "not rows", [1]).results == ()


def test_model_rows_on_pages_that_were_not_sent_are_one_sided():
    stored = review(candidate("glucose", "92", "mg/dL"))
    rows = [model_row("Glicose", "92", "mg/dL"), model_row("Glicose", "92", "mg/dL", page=3)]
    assert verdicts(compare_strict(stored, rows, [1])) == [
        ("glucose", 1, AGREED, ()),
        (None, 3, AI_ONLY, (NOT_COVERED,)),
    ]


def test_a_worded_urine_result_is_compared_as_wording():
    stored = review(candidate("urine_nitrite", "Negativo", ""))
    for printed, status in (("negativo", AGREED), ("Positivo", DISAGREE)):
        rows = [model_row("Nitrito", printed, "")]
        (result,) = compare_strict(stored, rows, [1]).results
        assert (result.exam_key, result.status) == ("urine_nitrite", status)


# Property: one changed digit is never agreed, whatever the marks and the style.


def _printed_numbers(generator: random.Random) -> list[str]:
    numbers = []
    for _ in range(150):
        whole = str(generator.randint(0, 99999))
        kind = generator.randrange(4)
        if kind == 0:
            numbers.append(whole)
        elif kind == 1:
            fraction = "".join(str(generator.randrange(10)) for _ in range(generator.randint(1, 5)))
            numbers.append(f"{whole}{generator.choice(',.')}{fraction}")
        elif kind == 2:
            numbers.append(f"{generator.randint(1, 999)}.{generator.randint(0, 999):03d}")
        else:
            group, decimal = generator.choice([(".", ","), (",", ".")])
            head = f"{generator.randint(1, 999)}{group}{generator.randint(0, 999):03d}"
            numbers.append(f"{head}{decimal}{generator.randint(0, 99):02d}")
    return numbers


def _swapped_marks(text: str) -> str:
    return text.translate(str.maketrans(",.", ".,"))


def test_a_single_changed_digit_is_never_agreed():
    generator = random.Random(20261212)  # noqa: S311, RUF100 - synthetic data, not security
    checked = 0
    for printed in _printed_numbers(generator):
        for position, char in enumerate(printed):
            if not char.isdigit():
                continue
            for digit in "0123456789":
                if digit == char:
                    continue
                changed = f"{printed[:position]}{digit}{printed[position + 1 :]}"
                for other in (changed, _swapped_marks(changed)):
                    for prefix in ("", "<", "≤ "):
                        for style in STYLES:
                            first, second = prefix + printed, prefix + other
                            assert not scan_values_agree(first, second, style)
                            assert not scan_values_agree(second, first, style)
                            checked += 1
                range_one, range_two = f"{printed} a 99", f"{changed} a 99"
                assert not ranges_agree(range_one, range_two, "")
                assert not ranges_agree(f"<{printed}", f"<{_swapped_marks(changed)}", "")
    assert checked > 10_000


def test_a_single_changed_digit_is_never_an_agreed_row():
    generator = random.Random(7)  # noqa: S311, RUF100 - synthetic data, not security
    for printed in _printed_numbers(generator)[:40]:
        position = next(index for index, char in enumerate(printed) if char.isdigit())
        changed = (
            f"{printed[:position]}{(int(printed[position]) + 1) % 10}{printed[position + 1 :]}"
        )
        for style in STYLES:
            stored = review(candidate("glucose", printed, "mg/dL"), style=style)
            rows = [model_row("Glicose", changed, "mg/dL")]
            results = compare_strict(stored, rows, [1]).results
            # A value with no reading at all ("086.684,09") does not even place the model's
            # row on the test, so the pair can also end up one-sided; it is never agreed.
            assert AGREED not in [result.status for result in results]
            if len(results) == 1:
                assert VALUE_MISMATCH in results[0].reasons


# What is saved (section 3.3, security review L4).


@pytest.mark.parametrize(
    ("local", "model", "style", "saved"),
    [
        # The swap allowance applied: the reading whose mark is the agreed style's is saved.
        ("5.5", "5,5", COMMA, "5,5"),
        ("5,5", "5.5", POINT, "5.5"),
        ("< 0.5", "<0,5", COMMA, "< 0,5"),
        ("0,25", "0.25", POINT, "0.25"),
        ("1.2345", "1,2345", COMMA, "1,2345"),
        # The local mark already is the style's: the local string, as it is.
        ("5,5", "5.5", COMMA, "5,5"),
        ("5.5", "5,5", POINT, "5.5"),
        ("< 0,5", "<0.5", COMMA, "< 0,5"),
        # No agreed style: the local string.
        ("5.5", "5,5", NONE, "5.5"),
        ("5,5", "5.5", NONE, "5,5"),
        # No swap, or no agreement: the local string.
        ("5,5", "5,5", COMMA, "5,5"),
        ("12", "12", POINT, "12"),
        ("4,500", "4.500", COMMA, "4,500"),
        ("55", "5,5", COMMA, "55"),
        ("Negativo", "negativo", COMMA, "Negativo"),
        # Only the mark changes: nothing else of the model's reading is saved.
        ("5.5", "5,5¹", COMMA, "5,5"),
        # A local string whose mark is not the ASCII one is left as it is.
        ("５．５", "5,5", COMMA, "５．５"),
    ],
)
def test_saved_value_takes_the_mark_of_the_agreed_style(local, model, style, saved):
    assert ocr_agreement.saved_value(local, model, style) == saved


def test_saved_value_returns_a_non_text_local_value_unchanged():
    assert ocr_agreement.saved_value(None, "5,5", COMMA) is None
    assert ocr_agreement.saved_value("5.5", None, COMMA) == "5.5"
    assert ocr_agreement.saved_value("5.5", "5,5", "unknown-style") == "5.5"


# The module is pure: no I/O, process, network or clock modules.


def test_the_module_imports_nothing_that_does_io():
    source = Path(ocr_agreement.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module.split(".")[0] if node.module and not node.level else ".")
    assert imported <= {"re", "unicodedata", "collections", "dataclasses", "typing", "."}
    assert "open(" not in source
