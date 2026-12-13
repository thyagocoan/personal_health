"""Comparison of two readings of a lab report, reference ranges and the results view."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from api import clinical_exams, ocr_agreement, openrouter_client, panel_crosscheck
from api.panel_crosscheck import (
    NUMBER_STYLES,
    compare,
    date_readings,
    numeric_value,
    parse_reference,
    reference_flag,
    resolve_date,
    units_agree,
    values_agree,
)


def local(key, value, unit, page=1, **extra):
    name = clinical_exams.exam_label(key)
    return {
        "exam_key": key,
        "name": name,
        "value": value,
        "unit": unit,
        "source_page": page,
    } | extra


def read(name, value, unit="", page=1, printed_date=None):
    return {
        "page": page,
        "name": name,
        "value": value,
        "unit": unit,
        "reference": None,
        "date": printed_date,
    }


def outcomes(items):
    return [(item["exam_key"], item["page"], item["outcome"]) for item in items]


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("12,5", "12.5", True),
        ("4.500", "4500", True),
        ("1.234,56", "1,234.56", True),
        ("1,234", "1.234", True),
        (" 92 ", "92", True),
        ("+92", "92", True),
        ("< 0,01", "<0.01", True),
        ("≤0,60", "<= 0.60", True),
        ("≥ 15", ">=15", True),
        ("<0,01", "0,01", False),
        ("<0,01", ">0,01", False),
        ("≤0,60", "<0,60", False),
        ("13,7", "13,1", False),
        ("1.5", "15", False),
        ("12,5", "1,25", False),
        # The same amount under mixed conventions is not the same printed number.
        ("4.500", "4,5", False),
        ("0,90", "0,9", False),
        ("Não reagente", "NAO REAGENTE", True),
        ("non-reactive", "Non reactive", True),
        ("Negativo.", "negativo", True),
        ("Reagente", "Não reagente", False),
        ("12", "Reagente", False),
        ("1.2.3", "1.2.3", True),
        ("", "", False),
    ],
)
def test_values_agree_across_printed_number_forms_and_wording(first, second, same):
    assert values_agree(first, second) is same
    assert values_agree(second, first) is same


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("µg/dL", "ug/dl", True),
        ("μg/dL", "µg/dL", True),
        ("mg/dL", "mg / dL", True),
        ("milhões/mm³", "milhoes/mm3", True),
        ("mL/min/1,73 m²", "ml/min/1,73 m2", True),
        ("", "", True),
        ("mg/dL", "g/dL", False),
        ("", "%", False),
        ("mUI/L", "µUI/mL", False),
    ],
)
def test_units_agree_only_when_they_fold_to_the_same_spelling(first, second, same):
    assert units_agree(first, second) is same


def test_each_outcome_is_reported_per_exam_and_page():
    candidates = [
        local("ferritin", "222", "ng/mL"),
        local("tsh", "3,3", "mUI/L"),
        local("zinc", "111,0", "µg/dL"),
        local("glucose", "88", "mg/dL"),
        local("ttg_iga", "Não reagente", ""),
        local("hdl", "33", "mg/dL"),
    ]
    rows = [
        read("Ferritina", "222", "ng/ml"),
        read("TSH (Hormônio tireoestimulante)", "3,9", "mUI/L"),
        read("Zinco", "111.0", "mg/dL"),
        read("Antitransglutaminase IgA", "NAO REAGENTE"),
        read("Colesterol HDL", "33", "mg/dL", page=2),
        read("Creatinina", "1,3", "mg/dL"),
        read("Frutosamina", "333", "µmol/L"),
    ]
    items, unrecognised = compare(candidates, rows, [1, 2])
    assert outcomes(items) == [
        ("ferritin", 1, "agree"),
        ("tsh", 1, "value_mismatch"),
        ("zinc", 1, "unit_mismatch"),
        ("glucose", 1, "local_only"),
        ("ttg_iga", 1, "agree"),
        ("hdl", 1, "local_only"),
        ("creatinine", 1, "model_only"),
        ("hdl", 2, "model_only"),
    ]
    by_key = {(item["exam_key"], item["page"]): item for item in items}
    # Both readings are kept as printed; the local one is the one that may be saved.
    assert by_key["tsh", 1]["local"] == {"value": "3,3", "unit": "mUI/L"}
    assert by_key["tsh", 1]["model"] == {"value": "3,9", "unit": "mUI/L"}
    assert by_key["ttg_iga", 1]["local"] == {"value": "Não reagente", "unit": ""}
    assert by_key["ttg_iga", 1]["model"] == {"value": "NAO REAGENTE", "unit": ""}
    assert by_key["glucose", 1]["model"] is None and by_key["creatinine", 1]["local"] is None
    assert by_key["creatinine", 1]["name"] == "Creatinine"
    assert not any(item["duplicate"] for item in items)
    # Changed deliberately (CROSSCHECK-URINE-3): the Blood panels summary shows the printed name.
    assert by_key["creatinine", 1]["printed_name"] == "Creatinina"
    assert "printed_name" not in by_key["tsh", 1]
    assert unrecognised == [
        {
            "page": 1,
            "name": "Frutosamina",
            "value": "333",
            "unit": "µmol/L",
            "printed_name": "Frutosamina",
        }
    ]


def test_rows_read_twice_with_different_values_never_agree():
    candidates = [local("ferritin", "222", "ng/mL")]
    twice = [read("Ferritina", "222", "ng/mL"), read("Ferritina", "225", "ng/mL")]
    items, _ = compare(candidates, twice, [1])
    assert outcomes(items) == [("ferritin", 1, "value_mismatch")]
    assert items[0]["duplicate"] is True and items[0]["model"]["value"] == "225"
    # The same line returned twice is one reading.
    repeated = [read("Ferritina", "222", "ng/mL"), read("Ferritin", "222", "ng/ml")]
    items, _ = compare(candidates, repeated, [1])
    assert outcomes(items) == [("ferritin", 1, "agree")] and items[0]["duplicate"] is False

    drafts = [local("ferritin", "222", "ng/mL"), local("ferritin", "225", "ng/mL")]
    items, _ = compare(drafts, [read("Ferritina", "222", "ng/mL")], [1])
    assert outcomes(items) == [("ferritin", 1, "value_mismatch")] * 2
    assert all(item["duplicate"] for item in items)
    items, _ = compare(drafts, [], [1])
    assert outcomes(items) == [("ferritin", 1, "local_only")] * 2
    items, _ = compare([], twice, [1])
    assert outcomes(items) == [("ferritin", 1, "model_only")] * 2
    assert all(item["duplicate"] for item in items)
    # A draft row listed twice is still one row.
    items, _ = compare(candidates * 2, [read("Ferritina", "222", "ng/mL")], [1])
    assert outcomes(items) == [("ferritin", 1, "agree")]


def test_a_second_reading_only_counts_for_the_exact_exam_it_names():
    candidates = [local("ferritin", "225", "ng/mL"), local("creatinine", "1,3", "mg/dL")]
    rows = [
        read("Ferritina sérica", "225", "ng/mL"),
        read("Creatinina urinária", "1,3", "mg/dL"),
        read("Índice de saturação de transferrina", "33", "%"),
    ]
    items, unrecognised = compare(candidates, rows, [1])
    assert outcomes(items) == [("ferritin", 1, "local_only"), ("creatinine", 1, "local_only")]
    assert [row["name"] for row in unrecognised] == [row["name"] for row in rows]


def test_rows_on_pages_that_were_not_sent_and_rows_without_an_exam():
    candidates = [
        local("ferritin", "222", "ng/mL", page=1),
        local("tsh", "3,3", "mUI/L", page=3),
        {"name": "Synthetic marker", "value": "1", "unit": "unit", "source_page": 1},
        # An earlier review stored the name without an exam key.
        {"name": "Zinc", "value": "111,0", "unit": "µg/dL", "source_page": 1},
    ]
    rows = [read("Ferritina", "222", "ng/mL"), read("Zinco", "111,0", "ug/dL")]
    items, _ = compare(candidates, rows, [1, 2])
    assert outcomes(items) == [
        ("ferritin", 1, "agree"),
        (None, 1, "local_only"),
        ("zinc", 1, "agree"),
    ]
    assert items[1]["name"] == "Synthetic marker"


def test_only_rows_the_model_alone_read_become_drafts_with_their_printed_range():
    candidates = [
        local("ferritin", "222", "ng/mL"),
        local("glucose", "88", "mg/dL"),
        # A local row with no known exam is compared as "local_only" with no exam key.
        {"name": "Synthetic marker", "value": "1", "unit": "unit", "source_page": 1},
    ]
    long_range = "9" * (panel_crosscheck.MAX_REFERENCE_CHARS + 1)
    rows = [
        {**read("Ferritina", "222", "ng/mL"), "reference": "22 a 444"},
        {**read("Creatinina", "1,3", "mg/dL"), "reference": "0,5 a 1,5"},
        {**read("Ácido úrico", "5,5", "mg/dL"), "reference": long_range},
        {**read("Frutosamina", "333", "µmol/L"), "reference": "111 a 444"},
        read("Frutosamina", "333", "µmol/L", page=2),
    ]
    items, unrecognised = compare(candidates, rows, [1, 2])
    drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
    by_name = {(draft["name"], draft["source_page"]): draft for draft in drafts}
    assert by_name["Creatinine", 1] == {
        "exam_key": "creatinine",
        "name": "Creatinine",
        # Added deliberately (CROSSCHECK-URINE): the name as the model printed it.
        "printed_name": "Creatinina",
        "value": "1,3",
        "unit": "mg/dL",
        "source_page": 1,
        "source": "model",
        "outcome": "model_only",
        "reference_range": "0,5 a 1,5",
    }
    assert by_name["Frutosamina", 1] == {
        "exam_key": None,
        "name": "Frutosamina",
        "printed_name": "Frutosamina",
        # Added deliberately (CROSSCHECK-URINE-2): its name is never mapped to an exam later.
        "name_mapping": "none",
        "value": "333",
        "unit": "µmol/L",
        "source_page": 1,
        "source": "model",
        "outcome": "unrecognised",
        "reference_range": "111 a 444",
    }
    # No range printed, or one too long for a saved result, is left out rather than cut short.
    assert "reference_range" not in by_name["Frutosamina", 2]
    assert all("reference_range" not in draft for draft in drafts if draft["value"] == "5,5")
    # Rows both readings have, and rows only this PC read, are never AI drafts.
    assert {draft["outcome"] for draft in drafts} <= {"model_only", "unrecognised"}
    assert not {"Ferritin", "Glucose", "Synthetic marker"} & {draft["name"] for draft in drafts}
    assert all(draft["source"] == "model" for draft in drafts)


@pytest.mark.parametrize(
    ("local_reading", "model_reading", "outcome"),
    [
        (("0,9", "mg/dL"), ("0.9", "mg/dl"), "agree"),
        (("0,9", "mg/dL"), ("1,1", "mg/dL"), "value_mismatch"),
        (("0,9", "mg/dL"), ("0,9", "g/L"), "unit_mismatch"),
    ],
)
def test_judge_relates_one_local_row_to_one_second_reading(local_reading, model_reading, outcome):
    value, unit = local_reading
    other_value, other_unit = model_reading
    first = local("creatinine", value, unit)
    second = {"value": other_value, "unit": other_unit, "source": "model"}
    assert panel_crosscheck.judge(first, second) == outcome


def test_printed_dates_are_read_without_guessing():
    assert date_readings("13/02/2011") == {"2011-02-13"}
    # Changed deliberately (CLIN-DATE-FIX): an ambiguous date is read day first only; the
    # month-first reading is used only when the day-first one is not a calendar date.
    assert date_readings("11/02/2011") == {"2011-02-11"}
    assert date_readings("02/13/2011") == {"2011-02-13"}
    assert date_readings("2011-02-13") == {"2011-02-13"}
    assert date_readings("Coleta: 13.02.2011 06:06") == {"2011-02-13"}
    tomorrow = date.today() + timedelta(days=1)
    for unusable in (
        "31/12/1899",
        f"{tomorrow:%d/%m/%Y}",
        f"{tomorrow:%d/%m/%y}",
        "31/12/99",
        "31/02/11",
        "30/02/2011",
        "13 de fevereiro de 2011",
        "13/02/2011 e 14/02/2011",
        "",
    ):
        assert date_readings(unusable) == set()


def test_two_digit_years_are_read_day_first_in_this_century():
    # Regression (CLIN-DATE-FIX): "13/02/11" used to have no reading, so a model that printed a
    # two-digit year turned an agreeing date into "mismatch".
    assert date_readings("13/02/11") == {"2011-02-13"}
    assert date_readings("08/09/12") == {"2012-09-08"}
    assert date_readings("08.09.12 06:07") == {"2012-09-08"}
    assert date_readings("17/02/2009 06:08") == {"2009-02-17"}
    assert date_readings("02/13/11") == {"2011-02-13"}


def test_two_and_four_digit_years_for_the_same_day_agree():
    review = {"report_date": "2012-09-08", "candidates": [{"date": "2012-09-08"}]}

    def decide(*printed):
        rows = [read("Ferritina", "222", printed_date=value) for value in printed]
        return resolve_date(review, rows)

    for printed in (
        ("08/09/12", "08/09/2012"),
        ("08/09/12",),
        ("08/09/2012 06:08", "2012-09-08", "08.09.12"),
    ):
        agreed = decide(*printed)
        assert (agreed["status"], agreed["used"]) == ("agreed", "2012-09-08")
        assert agreed["model"] == list(printed)
    for printed in (
        ("08/09/12", "09/09/2012"),
        ("08/09/12", "07/09/12"),
        ("09/08/12",),
        ("08/09/11", "08/09/2012"),
        ("08/09/12", "08/09/12 e 09/09/12"),
    ):
        mismatch = decide(*printed)
        assert (mismatch["status"], mismatch["used"]) == ("mismatch", None), printed
        assert mismatch["local"] == "2012-09-08"


def test_an_ambiguous_date_agrees_only_through_its_day_first_reading():
    review = {"report_date": "2011-11-02", "candidates": [{"date": "2011-11-02"}]}
    rows = [read("Ferritina", "222", printed_date="11/02/2011")]
    assert resolve_date(review, rows)["status"] == "mismatch"
    rows = [read("Ferritina", "222", printed_date="02/11/2011")]
    assert resolve_date(review, rows)["status"] == "agreed"


def test_collection_date_is_only_used_when_the_readings_do_not_disagree():
    review = {"report_date": "2011-02-13", "candidates": [{"date": "2011-02-13"}, {}]}

    def decide(*printed, source=review):
        rows = [read("Ferritina", "222", printed_date=value) for value in printed]
        return resolve_date(source, rows)

    agreed = decide("13/02/2011", "02/13/2011", None)
    assert agreed == {
        "status": "agreed",
        "local": "2011-02-13",
        "model": ["13/02/2011", "02/13/2011"],
        "used": "2011-02-13",
    }
    # Changed deliberately (CLIN-FIX-BE M3): a date the second reading did not print was not
    # compared, so it is not used for automatic import; it stays in "local" for the review.
    local_only = decide(None)
    assert (local_only["status"], local_only["local"], local_only["used"]) == (
        "local_only",
        "2011-02-13",
        None,
    )
    for printed in (("14/02/2011",), ("13/02/2011", "14/02/2011"), ("13 de fevereiro de 2011",)):
        mismatch = decide(*printed)
        assert (mismatch["status"], mismatch["used"]) == ("mismatch", None)
        assert mismatch["local"] == "2011-02-13"
    for source in (
        {"candidates": [{}]},
        {"report_date": "2011-02-13", "candidates": [{"date": "2011-02-14"}]},
        {"report_date": "1899-12-31"},
        {"report_date": (date.today() + timedelta(days=1)).isoformat()},
    ):
        missing = decide("13/02/2011", source=source)
        assert (missing["status"], missing["used"]) == ("missing", None)


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("13,7", 13.7),
        ("250", 250.0),
        ("0.80", 0.8),
        ("1.234,56", 1234.56),
        ("4.500", None),
        ("1,234", None),
        ("< 0,01", None),
        ("Não reagente", None),
        ("", None),
    ],
)
def test_numeric_value_is_only_given_when_the_printed_number_has_one_meaning(value, number):
    assert numeric_value(value) == number


@pytest.mark.parametrize(
    ("reference", "unit", "low", "high"),
    [
        ("70 a 99", "mg/dL", 70, 99),
        ("70-99", "mg/dL", 70, 99),
        ("70 – 99", "mg/dL", 70, 99),
        ("12,0 a 16,0", "g/dL", 12, 16),
        ("1,1 até 4,4", "mUI/L", 1.1, 4.4),
        ("3.5 to 5.1", "mmol/L", 3.5, 5.1),
        ("[12,0 a 16,0]", "g/dL", 12, 16),
        ("70 a 99 mg/dL", "mg/dl", 70, 99),
        ("< 200", "mg/dL", None, 200),
        ("≤ 5,0", "mg/L", None, 5),
        ("> 40", "mg/dL", 40, None),
        (">= 60 mL/min", "ml/min", 60, None),
    ],
)
def test_reference_ranges_are_parsed_in_the_plain_forms(reference, unit, low, high):
    bounds = parse_reference(reference, unit)
    found = [None if bounds[side] is None else float(bounds[side]) for side in ("low", "high")]
    assert found == [low, high]


@pytest.mark.parametrize(
    "reference",
    [
        None,
        "",
        "Synthetic reference",
        "3.500 a 10.000",
        "99 a 70",
        "70 a 99 a 120",
        "70 a 99 g/dL",
        "até 99",
        "70",
        "Homens: 70 a 99",
        "< 1.000",
    ],
)
def test_reference_ranges_that_are_not_plain_are_left_unparsed(reference):
    assert parse_reference(reference, "mg/dL") is None


@pytest.mark.parametrize(
    ("value", "reference", "flag"),
    [
        ("85", "70 a 99", "within"),
        ("70", "70 a 99", "within"),
        ("99,0", "70 a 99", "within"),
        ("69,9", "70 a 99", "below"),
        ("100", "70 a 99", "above"),
        ("199", "< 200", "within"),
        ("200", "< 200", "above"),
        ("200", "≤ 200", "within"),
        ("40", "> 40", "below"),
        ("41", "> 40", "within"),
        ("< 0,01", "< 4,0", None),
        ("4.500", "70 a 99", None),
        ("Não reagente", "70 a 99", None),
        ("85", "Synthetic reference", None),
        ("85", None, None),
    ],
)
def test_flag_needs_a_plain_number_and_parsed_bounds(value, reference, flag):
    assert reference_flag(value, parse_reference(reference, "mg/dL")) == flag


def saved(identifier, name, value, unit, day, **extra):
    return {"id": identifier, "name": name, "value": value, "unit": unit, "date": day} | extra


def test_panels_group_results_by_exam_group_and_test_newest_first():
    results = [
        saved("a1", "Ferritin", "222", "ng/mL", "2011-02-13", exam_key="ferritin"),
        saved(
            "a2",
            "Ferritin",
            "11",
            "ng/mL",
            "2012-01-10",
            exam_key="ferritin",
            reference_range="22 a 444",
            verification="machine-checked",
            document_id="d" * 32,
            source_page=2,
        ),
        # Saved before results carried an exam key: the name decides.
        saved("a3", "Haemoglobin", "15,5", "g/dL", "2011-02-13", reference_range="11,1 a 19,9"),
        saved("a4", "Hemoglobina", "14,4", "g/dL", "2011-02-13"),
        saved("a5", "Leucócitos", "5.500", "/mm³", "2011-02-13", reference_range="1.100 a 11.000"),
        saved("a6", "Total cholesterol", "222", "mg/dL", "2011-02-13", reference_range="< 200"),
        saved("a7", "Synthetic marker", "Not detected", "", "2010-05-01", verification="unknown"),
        saved("a8", "synthetic  MARKER", "1", "", "2011-05-01"),
    ]
    view = panel_crosscheck.panels(results)
    assert [(group["key"], group["label"]) for group in view["groups"]] == [
        ("blood_count", "Blood count"),
        ("lipids", "Lipids"),
        ("iron", "Iron studies and vitamins"),
        ("other", "Other results"),
    ]
    tests = {test["name"]: test for group in view["groups"] for test in group["tests"]}
    # Tests follow the order of the exam catalogue inside their group.
    assert [test["name"] for test in view["groups"][0]["tests"]] == [
        "Haemoglobin",
        "White blood cells",
    ]
    ferritin = tests["Ferritin"]
    assert ferritin["exam_key"] == "ferritin" and ferritin["unit"] == "ng/mL"
    assert ferritin["results"] == [
        {
            "id": "a2",
            "date": "2012-01-10",
            "value": "11",
            "unit": "ng/mL",
            "numeric": 11.0,
            "reference": "22 a 444",
            "reference_low": 22.0,
            "reference_high": 444.0,
            "flag": "below",
            "verification": "machine-checked",
            "agreement": None,
            "document_id": "d" * 32,
            "source_page": 2,
            "number_style": None,
        },
        {
            "id": "a1",
            "date": "2011-02-13",
            "value": "222",
            "unit": "ng/mL",
            "numeric": 222.0,
            "reference": None,
            "reference_low": None,
            "reference_high": None,
            "flag": None,
            "verification": "owner",
            "agreement": None,
            "document_id": None,
            "source_page": None,
            "number_style": None,
        },
    ]
    haemoglobin = tests["Haemoglobin"]["results"]
    assert [row["id"] for row in haemoglobin] == ["a3", "a4"]
    assert haemoglobin[0]["flag"] == "within" and haemoglobin[0]["numeric"] == 15.5
    # A thousands point is ambiguous, so no number, bounds or flag are derived from it.
    leucocytes = tests["White blood cells"]["results"][0]
    assert leucocytes["numeric"] is None and leucocytes["flag"] is None
    assert leucocytes["reference"] == "1.100 a 11.000" and leucocytes["reference_low"] is None
    cholesterol = tests["Total cholesterol"]["results"][0]
    assert (cholesterol["reference_low"], cholesterol["reference_high"]) == (None, 200.0)
    assert cholesterol["flag"] == "above"
    # Names that match no exam are grouped by their own spelling, whatever the case or spacing.
    other = view["groups"][-1]["tests"]
    assert [(test["exam_key"], test["name"]) for test in other] == [(None, "Synthetic marker")]
    assert [row["id"] for row in other[0]["results"]] == ["a8", "a7"]
    assert other[0]["results"][1]["verification"] == "owner"
    assert view["counts"] == {
        "groups": 4,
        "tests": 5,
        "results": 8,
        "owner": 7,
        "machine_checked": 1,
    }
    assert panel_crosscheck.panels([]) == {
        "groups": [],
        "counts": {"groups": 0, "tests": 0, "results": 0, "owner": 0, "machine_checked": 0},
    }


# ---------------------------------------------------------------- leading-zero groups


@pytest.mark.parametrize(
    ("value", "style", "number"),
    [
        # A group that starts with zero is never thousands, so "0.350" is never 350.
        ("0.350", "comma-decimal", None),
        ("00.350", "comma-decimal", None),
        ("012.345", "comma-decimal", None),
        ("0.350.000", "comma-decimal", None),
        ("0.350", "point-decimal", 0.35),
        # Without a document style only the decimal point fits, so the reading is one number.
        ("0.350", None, 0.35),
        ("0,350", None, 0.35),
        # Unchanged: a real thousands point in a comma-decimal document.
        ("6.200", "comma-decimal", 6200.0),
        ("1.250.000", "comma-decimal", 1250000.0),
        ("0.80", "comma-decimal", 0.8),
    ],
)
def test_a_leading_zero_group_is_never_read_as_thousands(value, style, number):
    assert numeric_value(value, style) == number
    assert 350.0 not in {numeric_value(value, option) for option in (None, *NUMBER_STYLES)}


def test_a_leading_zero_value_gets_no_flag_in_a_comma_decimal_report():
    bounds = parse_reference("0,10 a 0,50", "mg/dL", "comma-decimal")
    assert (bounds["low"], bounds["high"]) == (Decimal("0.10"), Decimal("0.50"))
    # Before the fix "0.350" read as 350 here and was flagged "above".
    assert reference_flag("0.350", bounds, "comma-decimal") is None
    assert parse_reference("0.350 a 1.000", "", "comma-decimal") is None
    assert reference_flag("0,35", bounds, "comma-decimal") == "within"
    # Comparing two readings never takes "0.350" for 350.
    assert not values_agree("0.350", "350")
    assert values_agree("0.350", "0,350")


@pytest.mark.parametrize(
    ("language", "printed", "style"),
    [
        # "0.350" can only be a decimal point, so it is evidence of point decimals.
        (None, ["0.350"], "point-decimal"),
        ("pt", ["0.350"], None),
        ("pt", ["0.350", "13,7"], None),
        # A real thousands point still fits both conventions and decides nothing.
        ("pt", ["6.200"], "comma-decimal"),
    ],
)
def test_a_leading_zero_group_is_point_decimal_evidence(language, printed, style):
    assert clinical_exams.number_style(language, printed) == style


# ------------------------------------------------------- agreement rules (OCR-AGREE-07)

STRICT = panel_crosscheck.SCAN_STRICT
COMMA = "comma-decimal"


def flagged(name, value, unit="", page=1, reference=None, flag=None):
    """A row of the second reading with its printed range and flag, as the parser gives it."""
    return {**read(name, value, unit, page), "reference": reference, "flag": flag}


def test_the_rule_follows_the_stored_review_only():
    assert panel_crosscheck.agreement_rule({"method": "ocr", "ocr_engine": "windows"}) == STRICT
    assert panel_crosscheck.agreement_rule({"method": "ocr", "ocr_engine": "tesseract"}) == STRICT
    for review in ({"method": "text"}, {}, None, {"method": "OCR"}, "ocr"):
        assert panel_crosscheck.agreement_rule(review) == "value-unit"
    # Only a Tesseract reading makes agreement-only (by-hand) rows; Windows OCR rows stay offered.
    assert panel_crosscheck.by_hand_review({"method": "ocr", "ocr_engine": "tesseract"})
    assert not panel_crosscheck.by_hand_review({"method": "ocr", "ocr_engine": "windows"})
    assert not panel_crosscheck.by_hand_review({"method": "text", "ocr_engine": "tesseract"})
    assert panel_crosscheck.OUTCOMES[-2:] == ("range_mismatch", "flag_mismatch")


@pytest.mark.parametrize(
    ("local_value", "model_value", "style", "outcome"),
    [
        # F1 fixed for every document (M3): a dropped or swapped mark never agrees.
        ("5500", "5,500", COMMA, "value_mismatch"),
        ("4,500", "4.500", COMMA, "value_mismatch"),
        ("55", "5,5", COMMA, "value_mismatch"),
        ("5.5", "5,5", COMMA, "agree"),
        ("< 0,5", "<0,5", COMMA, "agree"),
        # M2: a value that reads two ways agrees only under a style both readings show.
        ("1.250", "1.250", None, "value_mismatch"),
        ("1.250", "1.250", COMMA, "agree"),
        ("Não reagente", "NAO REAGENTE", None, "agree"),
    ],
)
def test_value_unit_judges_values_by_the_strict_rule(local_value, model_value, style, outcome):
    items, _ = compare(
        [local("ferritin", local_value, "ng/mL")],
        [read("Ferritina", model_value, "ng/mL")],
        [1],
        "value-unit",
        style,
    )
    assert outcomes(items) == [("ferritin", 1, outcome)]
    # A value-unit record keeps its readings as before: value and unit only.
    assert set(items[0]["local"]) == set(items[0]["model"]) == {"value", "unit"}


def test_value_unit_never_compares_range_or_flag():
    candidates = [local("ferritin", "222", "ng/mL", reference_range="22 a 444", printed_flag="H")]
    rows = [flagged("Ferritina", "222", "ng/mL", reference="11 - 111", flag=None)]
    items, _ = compare(candidates, rows, [1])
    assert outcomes(items) == [("ferritin", 1, "agree")]


def test_scan_strict_checks_value_unit_range_and_flag_in_that_order():
    candidates = [
        local("ferritin", "222", "ng/mL", reference_range="22 a 444", printed_flag="H"),
        local("tsh", "3,3", "mUI/L", reference_range="1,1 a 4,4"),
        local("glucose", "88", "mg/dL", reference_range="70 a 99"),
        local("zinc", "111,0", "µg/dL", reference_range="55 a 155"),
        local("hdl", "33", "mg/dL", reference_range="> 44", printed_flag="L"),
        local("ldl", "111", "mg/dL", reference_range="< 155"),
    ]
    rows = [
        # Everything the same, the spacing of the range aside.
        flagged("Ferritina", "222", "ng/mL", reference="22 a 444", flag="H"),
        # Value and range differ: the value is named first.
        flagged("TSH", "3,9", "mUI/L", reference="1,1 a 4,9"),
        # Unit and flag differ: the unit is named first.
        flagged("Glicose", "88", "g/L", reference="70 a 99", flag="H"),
        # Only the range differs; a range on one side only is a disagreement too.
        flagged("Zinco", "111,0", "µg/dL", reference=None),
        # Only the flag differs: printed on this PC's reading only.
        flagged("Colesterol HDL", "33", "mg/dL", reference=">44", flag=None),
        flagged("Colesterol LDL", "111", "mg/dL", reference="<155"),
    ]
    items, _ = compare(candidates, rows, [1], STRICT, COMMA)
    assert outcomes(items) == [
        ("ferritin", 1, "agree"),
        ("tsh", 1, "value_mismatch"),
        ("glucose", 1, "unit_mismatch"),
        ("zinc", 1, "range_mismatch"),
        ("hdl", 1, "flag_mismatch"),
        ("ldl", 1, "agree"),
    ]
    by_key = {item["exam_key"]: item for item in items}
    # Every reading of a scan-strict record names its range and flag, None when not printed.
    assert by_key["ferritin"]["local"] == {
        "value": "222",
        "unit": "ng/mL",
        "reference": "22 a 444",
        "flag": "H",
    }
    assert by_key["zinc"]["model"] == {
        "value": "111,0",
        "unit": "µg/dL",
        "reference": None,
        "flag": None,
    }
    for item in items:
        assert set(item["local"]) == set(item["model"]) == {"value", "unit", "reference", "flag"}


@pytest.mark.parametrize(
    "model_flag",
    [openrouter_client.FLAG_UNUSABLE, "HIGH HIGH", "ﬁ", 7, True],
)
def test_an_unusable_model_flag_never_agrees_and_is_stored_as_null(model_flag):
    candidates = [local("ferritin", "222", "ng/mL")]
    rows = [flagged("Ferritina", "222", "ng/mL", flag=model_flag)]
    items, _ = compare(candidates, rows, [1], STRICT, COMMA)
    # Absent on this PC and unusable from the model: never the same as both absent (L1).
    assert outcomes(items) == [("ferritin", 1, "flag_mismatch")]
    assert items[0]["model"]["flag"] is None
    # Two unusable markers never agree either.
    items, _ = compare(
        [local("ferritin", "222", "ng/mL", printed_flag="ﬁ")], rows, [1], STRICT, COMMA
    )
    assert outcomes(items) == [("ferritin", 1, "flag_mismatch")]
    assert items[0]["local"]["flag"] is None and items[0]["model"]["flag"] is None


def test_stored_readings_fit_the_record_limits():
    long_range = "1" * (panel_crosscheck.MAX_READING_REFERENCE + 1)
    candidates = [local("ferritin", "222", "ng/mL", reference_range=long_range)]
    rows = [flagged("Ferritina", "222", "ng/mL", reference=long_range, flag=" H ")]
    items, _ = compare(candidates, rows, [1], STRICT, COMMA)
    # An over-long range is unusable: it never agrees and is stored as null, not cut short.
    assert outcomes(items) == [("ferritin", 1, "range_mismatch")]
    assert items[0]["local"]["reference"] is None and items[0]["model"]["reference"] is None
    assert items[0]["model"]["flag"] == "H"
    assert panel_crosscheck.stored_flag("12345678") == "12345678"
    assert panel_crosscheck.stored_flag("123456789") is None
    assert panel_crosscheck.stored_flag("  ") is None


def test_under_scan_strict_rows_that_differ_in_range_or_flag_are_two_readings():
    candidates = [local("ferritin", "222", "ng/mL", printed_flag="H")]
    twice = [
        flagged("Ferritina", "222", "ng/mL", flag="H"),
        flagged("Ferritina", "222", "ng/mL", flag=None),
    ]
    items, _ = compare(candidates, twice, [1], STRICT, COMMA)
    # Never agreed through the first of two readings (as ocr_agreement.compare_strict).
    assert outcomes(items) == [("ferritin", 1, "value_mismatch")] and items[0]["duplicate"]
    # The same line read twice, identically, is one reading.
    items, _ = compare(candidates, twice[:1] * 2, [1], STRICT, COMMA)
    assert outcomes(items) == [("ferritin", 1, "agree")] and not items[0]["duplicate"]
    # Under value-unit the flag is not compared, so the two rows are one reading.
    items, _ = compare(candidates, twice, [1], "value-unit", COMMA)
    assert outcomes(items) == [("ferritin", 1, "agree")]
    # Two local rows that differ only in their flag are two readings as well.
    drafts = [
        local("ferritin", "222", "ng/mL", printed_flag="H"),
        local("ferritin", "222", "ng/mL"),
    ]
    items, _ = compare(drafts, twice[:1], [1], STRICT, COMMA)
    assert [item["outcome"] for item in items] == ["value_mismatch"] * 2


def test_scan_strict_gives_the_same_verdicts_as_the_shared_rule():
    """One rule for the product and the scorer: compare() agrees with compare_strict()."""
    candidates = [
        local("ferritin", "222", "ng/mL", reference_range="22 a 444", printed_flag="H"),
        local("tsh", "3,3", "mUI/L"),
        local("glucose", "88", "mg/dL", reference_range="70 a 99"),
        local("hdl", "33", "mg/dL", printed_flag="L"),
        local("creatinine", "1,3", "mg/dL", page=2),
    ]
    rows = [
        flagged("Ferritina", "222", "ng/mL", reference="22 - 444", flag="H"),
        flagged("TSH", "33", "mUI/L"),
        flagged(
            "Glicose", "92", "mg/dL", reference="70 a 99", flag=openrouter_client.FLAG_UNUSABLE
        ),
        flagged("Colesterol HDL", "33", "mg/dL", flag="L"),
        flagged("Colesterol HDL", "33", "mg/dL", flag="H"),
        flagged("Albumina", "4,4", "g/dL"),
    ]
    review = {"candidates": candidates, "report_date": "2011-02-13"}
    shared = ocr_agreement.compare_strict(review, rows, [1])
    items, _ = compare(candidates, rows, [1], STRICT, shared.style)
    verdicts = {(item["exam_key"], item["outcome"]) for item in items}
    expected = {(result.exam_key, result.outcome) for result in shared.results}
    # compare_strict also lists the page that was not sent; compare() leaves it out.
    assert verdicts == expected - {("creatinine", "not_covered")}


def test_ai_drafts_carry_the_flag_the_model_read():
    rows = [
        flagged("Creatinina", "1,3", "mg/dL", flag="H"),
        flagged("Albumina", "4,4", "g/dL", flag=openrouter_client.FLAG_UNUSABLE),
        flagged("Frutosamina", "333", "µmol/L", flag="↑"),
        flagged("Ureia", "33", "mg/dL"),
    ]
    for rule in (STRICT, "value-unit"):
        items, unrecognised = compare([], rows, [1], rule, COMMA)
        drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
        flags = {draft["value"]: draft.get("printed_flag") for draft in drafts}
        # An unusable marker is never kept; a draft without a printed flag has no key.
        assert flags == {"1,3": "H", "4,4": None, "333": "↑", "33": None}, rule
        assert all(
            "printed_flag" not in draft for draft in drafts if draft["value"] in {"4,4", "33"}
        )
    # Under value-unit two rows behind one draft with different flags give it none.
    rows = [
        flagged("Creatinina", "1,3", "mg/dL", flag="H"),
        flagged("Creatinine", "1.3", "mg/dL", flag=None),
    ]
    items, unrecognised = compare([], rows, [1], "value-unit", COMMA)
    (draft,) = panel_crosscheck.model_drafts(items, unrecognised, rows)
    assert "printed_flag" not in draft


def test_judge_takes_the_stored_rule():
    first = local("ferritin", "222", "ng/mL", printed_flag="H")
    second = {"value": "222", "unit": "ng/mL", "source": "model"}
    assert panel_crosscheck.judge(first, second) == "agree"
    assert panel_crosscheck.judge(first, second, "value-unit") == "agree"
    assert panel_crosscheck.judge(first, second, STRICT) == "flag_mismatch"
    with pytest.raises(ValueError):
        panel_crosscheck.judge(first, second, "loose")
    with pytest.raises(ValueError):
        compare([first], [], [1], "loose")


def test_a_saved_zero_stays_zero_and_a_missing_value_reads_blank():
    results = [
        saved("z1", "Synthetic count", 0, "", "2011-02-13"),
        saved("z2", "Synthetic count", 0.0, "", "2011-02-12"),
        saved("z3", "Synthetic count", None, "", "2011-02-11"),
        saved("z4", "Synthetic count", "0", "", "2011-02-10"),
    ]
    rows = panel_crosscheck.panels(results)["groups"][0]["tests"][0]["results"]
    assert [(row["id"], row["value"], row["numeric"]) for row in rows] == [
        ("z1", "0", 0.0),
        ("z2", "0.0", 0.0),
        ("z3", "", None),
        ("z4", "0", 0.0),
    ]


def test_panels_mark_results_saved_under_the_full_rule():
    results = [
        saved("s1", "Ferritin", "222", "ng/mL", "2011-02-13", exam_key="ferritin",
              verification="machine-checked", document_id="d" * 32, agreement=STRICT),
        saved("s2", "Ferritin", "200", "ng/mL", "2011-01-13", exam_key="ferritin",
              verification="machine-checked", document_id="d" * 32),
        saved("s3", "Ferritin", "180", "ng/mL", "2010-12-13", exam_key="ferritin",
              agreement="something else"),
    ]  # fmt: skip
    rows = panel_crosscheck.panels(results)["groups"][0]["tests"][0]["results"]
    assert [(row["id"], row["agreement"]) for row in rows] == [
        ("s1", STRICT),
        ("s2", None),
        ("s3", None),
    ]


# ------------------------------------------------------------- OCR-AGREE-12-FIX


def test_an_absent_value_is_empty_text_and_never_agrees_with_the_word_none():
    """Review L2: `_reading` turned None into "None", which agreed as a worded value."""
    assert panel_crosscheck._reading({"value": None, "unit": None}) == {"value": "", "unit": ""}
    candidates = [local("ttg_iga", None, "")]
    for rule in panel_crosscheck.AGREEMENT_RULES:
        items, _ = compare(candidates, [read("Antitransglutaminase IgA", "None")], [1], rule)
        assert [item["outcome"] for item in items] == ["value_mismatch"], rule


def strict_item(candidate, reference, flag, outcome="agree"):
    return {
        "exam_key": candidate["exam_key"],
        "name": candidate["name"],
        "page": candidate["source_page"],
        "outcome": outcome,
        "local": {
            "value": candidate["value"],
            "unit": candidate["unit"],
            "reference": reference,
            "flag": flag,
        },
        "model": None,
        "duplicate": False,
    }


def test_scan_strict_saves_a_candidate_only_with_the_compared_range_and_flag():
    """Review L1: the saved row's range and flag are the ones the readings agreed on."""
    row = local("ferritin", "222", "ng/mL", reference_range="22 a 444", printed_flag="*")
    strict, plain = panel_crosscheck.SCAN_STRICT, panel_crosscheck.VALUE_UNIT
    agreed = panel_crosscheck.agreed_candidates
    assert agreed([strict_item(row, "22 a 444", "*")], [row], strict) == [row]
    for reference, flag in (("22 a 555", "*"), ("22 a 444", None), (None, "*"), ("22 a 444", "H")):
        assert agreed([strict_item(row, reference, flag)], [row], strict) == []
        # Value-unit records compare no range or flag, so neither decides there.
        assert agreed([strict_item(row, reference, flag)], [row], plain) == [row]
    # Only agreed items are saved, and only the stored candidate they name.
    assert agreed([strict_item(row, "22 a 444", "*", "flag_mismatch")], [row], strict) == []
    other = {**row, "value": "223"}
    assert agreed([strict_item(row, "22 a 444", "*")], [other], strict) == []
    # Absent and blank are the same "none printed", as the record holds them.
    bare = local("tsh", "3,3", "mUI/L", printed_flag="")
    assert agreed([strict_item(bare, None, None)], [bare], strict) == [bare]


def _agreed_item(candidate, model_value, rule):
    """An `agree` item as `compare` records it, with the model's reading."""
    reading = {"value": model_value, "unit": candidate["unit"]}
    item = strict_item(candidate, None, None)
    if rule == panel_crosscheck.SCAN_STRICT:
        item["model"] = reading | {"reference": None, "flag": None}
    else:
        item["local"] = {"value": candidate["value"], "unit": candidate["unit"]}
        item["model"] = reading
    return item


@pytest.mark.parametrize("rule", panel_crosscheck.AGREEMENT_RULES)
def test_a_swapped_decimal_mark_is_saved_in_the_agreed_style(rule):
    """OCR_AGREEMENT 3.3 and security review L4, in both directions."""
    agreed = panel_crosscheck.agreed_candidates
    comma = local("haemoglobin", "5.5", "g/dL")
    assert agreed([_agreed_item(comma, "5,5", rule)], [comma], rule, style="comma-decimal") == [
        {**comma, "value": "5,5"}
    ]
    point = local("haemoglobin", "5,5", "g/dL")
    assert agreed([_agreed_item(point, "5.5", rule)], [point], rule, style="point-decimal") == [
        {**point, "value": "5.5"}
    ]
    # The stored candidate itself is never changed.
    assert comma["value"] == "5.5" and point["value"] == "5,5"
    # The local mark already is the style's, or there is no agreed style: the stored row.
    same = local("haemoglobin", "5,5", "g/dL")
    assert agreed([_agreed_item(same, "5.5", rule)], [same], rule, style="comma-decimal") == [same]
    assert agreed([_agreed_item(comma, "5,5", rule)], [comma], rule, style=None) == [comma]
    assert agreed([_agreed_item(comma, "5,5", rule)], [comma], rule) == [comma]


def test_the_saved_mark_matches_what_compare_agreed_under_scan_strict():
    """End to end through `compare`: local `5.5`, model `5,5`, comma-decimal report."""
    strict = panel_crosscheck.SCAN_STRICT
    candidate = local("haemoglobin", "5.5", "g/dL")
    items, _ = compare([candidate], [read("Hemoglobina", "5,5", "g/dL")], [1], strict, COMMA)
    assert [item["outcome"] for item in items] == ["agree"]
    saved = panel_crosscheck.agreed_candidates(items, [candidate], strict, style=COMMA)
    assert [row["value"] for row in saved] == ["5,5"]
    items, _ = compare([candidate], [read("Hemoglobina", "5,5", "g/dL")], [1], strict, None)
    assert panel_crosscheck.agreed_candidates(items, [candidate], strict, style=None) == [candidate]


def test_the_stored_review_decides_the_rule_a_record_may_be_saved_under():
    ocr, text = {"method": "ocr"}, {"method": "text"}
    require = panel_crosscheck.require_rule
    assert require(ocr, {"agreement_rule": "scan-strict"}) == "scan-strict"
    assert require(text, {"agreement_rule": "value-unit"}) == "value-unit"
    assert require(text, {}) == "value-unit"
    for review, record in (
        (text, {"agreement_rule": "scan-strict"}),
        (ocr, {}),
        (None, {"agreement_rule": "scan-strict"}),
    ):
        with pytest.raises(panel_crosscheck.CrossCheckFailure, match="review-changed"):
            require(review, record)
