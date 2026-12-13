"""Report layouts, collection dates and document kinds, on synthetic text only.

Every name, value, date and identifier below is invented. The layouts imitate the shapes the
reader meets in pathology reports: rows in content order, ranges before units, one-test
tables, columns that came apart in layout mode, and scanned reports read by OCR.
"""

import time
from datetime import date, timedelta

import pytest

from api import clinical_exams


def _rows(findings):
    return [
        (row["exam_key"], row["value"], row["unit"], row.get("reference_range"))
        for row in findings["candidates"]
    ]


_CONTENT_ORDER_REPORT = (
    "Synthetic Pathology\n"
    "Patient: SYNTHETIC, PERSON Referred: 02/Mar/2011\n"
    "Collected: 23/04/2011 07:05\n"
    "Reported: 24/04/2011 09:10\n"
    "GENERAL CHEMISTRY SPECIMEN: SERUM\n"
    "Sodium 150 mmol/L (100 - 200)\n"
    "eGFR > 80 mL/min/1.73m2(> 55)\n"
    "Bilirubin (Total) 11 umol/L (< 33)\n"
    "Gamma GT 44 U/L (< 66)\n"
    "LD 222 U/L (111 - 333)\n"
    "Adj.Calcium 2.22 mmol/L (1.11 - 3.33)\n"
    "Globulin 33 g/L (11 - 55)\n"
    "\f"
    "Collected: 23/04/2011 07:05\n"
    "Reported: 24/04/2011 09:11\n"
    "HAEMATOLOGY\n"
    "HAEMOGLOBIN 150 g/L (100 - 200)\n"
    "RBC 5.55 x10 ^12 /L (1.11 - 9.99)\n"
    "HCT 0.33 (0.11 - 0.99)\n"
    "Neutrophils 50 % 5.5 x10 ^9 /L (1.1 - 9.9)\n"
    "Eosinophils 1 %< 0.2 x10 ^9 /L (< 0.9)\n"
    "PLATELETS 333 x10 ^9 /L (111 - 555)\n"
    "Prothrombin Time Patient 12.3 s (10.0 - 20.0)\n"
    "A.P.T.T. Patient 33.3 s (22.2 - 44.4)\n"
    "\f"
    "LIPID STUDIES\n"
    "Coll. Date: 23/04/2011\n"
    "LDL Chol. 3.3 (< 4.4) mmol/L\n"
    "Triglyceride 1.1 (< 2.2) mmol/L\n"
    "Desirable ranges for high risk patients are:\n"
    "Non-HDL Cholesterol <3.3 mmol/L\n"
    "HDL Cholesterol > 1.1 mmol/L\n"
)


def test_content_order_rows_keep_name_value_unit_and_printed_range():
    findings = clinical_exams.classify_exam_text(_CONTENT_ORDER_REPORT)
    assert findings["kind"] == "lab"
    assert _rows(findings) == [
        ("sodium", "150", "mmol/L", "100 - 200"),
        ("egfr", "> 80", "mL/min/1.73m2", "> 55"),
        ("bilirubin", "11", "umol/L", "< 33"),
        ("ggt", "44", "U/L", "< 66"),
        ("ldh", "222", "U/L", "111 - 333"),
        # Adjusted calcium and globulin have their own keys, apart from calcium and protein.
        ("adjusted_calcium", "2.22", "mmol/L", "1.11 - 3.33"),
        ("globulin", "33", "g/L", "11 - 55"),
        ("haemoglobin", "150", "g/L", "100 - 200"),
        ("red_blood_cells", "5.55", "x10 ^12 /L", "1.11 - 9.99"),
        # A ratio without a unit is read only with the range printed right after it.
        ("haematocrit", "0.33", "", "0.11 - 0.99"),
        # A differential keeps the absolute count, which is the one the range belongs to.
        ("neutrophils", "5.5", "x10 ^9 /L", "1.1 - 9.9"),
        ("eosinophils", "< 0.2", "x10 ^9 /L", "< 0.9"),
        ("platelets", "333", "x10 ^9 /L", "111 - 555"),
        ("pt", "12.3", "s", "10.0 - 20.0"),
        ("aptt", "33.3", "s", "22.2 - 44.4"),
        # The range may sit between the value and its unit.
        ("ldl", "3.3", "mmol/L", "< 4.4"),
        ("triglycerides", "1.1", "mmol/L", "< 2.2"),
    ]
    # Rows under "Desirable ranges" are not results, and every row carries the one
    # collection date of the report.
    assert findings["report_date"] == "2011-04-23"
    assert {row["date"] for row in findings["candidates"]} == {"2011-04-23"}
    assert [row["source_page"] for row in findings["candidates"]][-1] == 3


def test_name_abbreviations_units_and_qualifiers_do_not_hide_the_value():
    findings = clinical_exams.classify_exam_text(
        "Synthetic laboratory report\n"
        "Tissue transglutaminase IgA [tTG] Not Detected\n"
        "Ferritin [FER] 250 ug/L\n"
        "Deamidated gliadin peptide IgG (Total) [DGP] Non reactive\n"
        "Sodium : 150 mmol/L\n"
        "TSH (mIU/L) 3.30 mIU/L (1.00 - 5.00)\n"
        "Creatinine re-std. 77 umol/L 11 - 111\n"
        "Ala. Aminotransferase (ALT) 44 IU/L\n"
        "Vitamin B12 444 pmol/L 111 - 999\n"
    )
    assert _rows(findings) == [
        ("ttg_iga", "Not Detected", "", None),
        ("ferritin", "250", "ug/L", None),
        ("dgp_igg", "Non reactive", "", None),
        ("sodium", "150", "mmol/L", None),
        ("tsh", "3.30", "mIU/L", "1.00 - 5.00"),
        ("creatinine", "77", "umol/L", "11 - 111"),
        ("alt", "44", "IU/L", None),
        ("b12", "444", "pmol/L", "111 - 999"),
    ]


def test_one_test_tables_read_their_single_dated_row():
    findings = clinical_exams.classify_exam_text(
        "Synthetic laboratory report\n"
        "Collected: 22/06/2011 06:06\n"
        "GLUCOSE\n"
        "Date Time Lab# Collection Type Specimen Glucose\n"
        "(mmol/L)\n"
        "----------------------------------------\n"
        "22/06/11 06:06 12121212 Fasting fl-ox 4.4\n"
        "Glucose Reference Ranges\n"
        "Fasting 1.0 - 9.0 mmol/L\n"
        "\f"
        "Date Time Request Creatinine\n"
        "22/06/2011 06:06 11-12121212 77\n"
        "Units µmol/L\n"
        "Reference Ranges 11 - 111\n"
        "\f"
        "Date Time Lab No. Ferritin Units Ref. Range\n"
        "22/06/11 06:06 12121212 222 nmol/L (22 - 444)\n"
    )
    assert _rows(findings) == [
        ("glucose", "4.4", "mmol/L", None),
        ("creatinine", "77", "µmol/L", "11 - 111"),
        ("ferritin", "222", "nmol/L", "22 - 444"),
    ]
    assert {row["source_page"] for row in findings["candidates"]} == {1, 2, 3}


@pytest.mark.parametrize(
    "table",
    [
        # A cumulative table has several dated rows; none is proposed.
        (
            "Date Time Lab# Glucose\n(mmol/L)\n"
            "22/06/11 06:06 12121212 4.4\n02/01/11 06:00 12120000 5.5\n"
        ),
        # Without a unit anywhere the number is not proposed.
        "Date Time Lab# Glucose\n22/06/11 06:06 12121212 4.4\n",
        # A row with nothing after its identifier has no value.
        "Date Time Lab# Glucose\n(mmol/L)\n22/06/11 06:06 12121212\n",
    ],
)
def test_tables_that_cannot_be_read_safely_propose_nothing(table):
    findings = clinical_exams.classify_exam_text("Laboratory report\n" + table)
    assert findings["candidates"] == []


_SCRAMBLED_LAYOUT = (
    "Synthetic Pathology\n"
    "Collected:   23/04/2011 07:05        Reported: 24/04/2011 09:10\n"
    "   GENERAL CHEMISTRY                     150     mmol/L     (100 - 200)\n"
    "                                         5.5\n"
    "             Sodium                      111     mmol/L     (1.5 - 9.5)\n"
    "             Potassium                   7.7\n"
    "             Chloride                            mmol/L     (99 - 199)\n"
    "             Urea                          77\n"
    "             Creatinine                         umol/L     (11 - 111)\n"
    "                                                U/L        (< 44)\n"
    "                                                U/L        (< 55)\n"
    "                                                mmol/L     (1.00 - 3.00)\n"
)
_SCRAMBLED_CONTENT_ORDER = (
    "Synthetic Pathology\n"
    "Collected: 23/04/2011 07:05\n"
    "Reported: 24/04/2011 09:10\n"
    "Sodium 150 mmol/L (100 - 200)\n"
    "Potassium 5.5 mmol/L (1.5 - 9.5)\n"
    "Chloride 111 mmol/L (99 - 199)\n"
    "Urea 7.7 mmol/L (1.1 - 9.9)\n"
    "Creatinine 77 umol/L (11 - 111)\n"
)


def test_a_page_whose_columns_came_apart_proposes_no_rows():
    findings = clinical_exams.classify_exam_text(_SCRAMBLED_LAYOUT)
    # "Sodium 111 mmol/L (1.5 - 9.5)" pairs a name with its neighbour's value and range.
    assert findings["candidates"] == [] and findings["report_markers"] is True
    # The same rows printed in order are read.
    ordered = clinical_exams.classify_exam_text(_SCRAMBLED_CONTENT_ORDER)
    assert [row["value"] for row in ordered["candidates"]] == ["150", "5.5", "111", "7.7", "77"]


class _Extractor:
    def __init__(self, layout, content_order):
        self.layout, self.content_order, self.calls = layout, content_order, []

    def __call__(self, arguments, timeout):
        self.calls.append((arguments, timeout))
        if "-Language" in arguments:
            return ""
        return self.content_order if "-raw" in arguments else self.layout


def _pdf(tmp_path, monkeypatch, extractor):
    path = tmp_path / "fixture.pdf"
    path.write_bytes(b"%PDF-1.4\n% synthetic fixture")
    monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: str(tmp_path / "pdftotext"))
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: None)
    monkeypatch.setattr(clinical_exams, "_extract", extractor)
    return path


def test_content_order_is_used_when_it_reads_more_rows(tmp_path, monkeypatch):
    extractor = _Extractor(_SCRAMBLED_LAYOUT, _SCRAMBLED_CONTENT_ORDER)
    findings = clinical_exams.inspect_pdf_path(_pdf(tmp_path, monkeypatch, extractor))
    assert findings["kind"] == "lab" and findings["method"] == "text"
    assert len(findings["candidates"]) == 5 and findings["report_date"] == "2011-04-23"
    layout, ordered = (arguments for arguments, _ in extractor.calls)
    assert "-layout" in layout and "-raw" in ordered
    assert ordered[ordered.index("-l") + 1] == str(clinical_exams.MAX_PAGES)
    assert extractor.calls[1][1] <= clinical_exams.EXTRACTION_SECONDS


def test_a_layout_that_reads_well_is_kept(tmp_path, monkeypatch):
    # Content order that reads no more rows than the layout never replaces it.
    layout = "Laudo laboratorial\nData da coleta: 07/05/2011\nTSH 3,3 mUI/L\nFerritina 222 ng/mL\n"
    worse = "Laudo laboratorial\nTSH\n3,3 mUI/L\nFerritina 222 ng/mL\n"
    extractor = _Extractor(layout, worse)
    findings = clinical_exams.inspect_pdf_path(_pdf(tmp_path, monkeypatch, extractor))
    assert [row["exam_key"] for row in findings["candidates"]] == ["tsh", "ferritin"]
    assert findings["report_date"] == "2011-05-07"
    # Documents without report wording are read once.
    request = _Extractor("Solicitação de exames\n1. Ferritina\n" + "Texto sintético. " * 6, "")
    clinical_exams.inspect_pdf_path(_pdf(tmp_path, monkeypatch, request))
    assert len(request.calls) == 1


def test_content_order_only_gets_the_time_that_is_left(tmp_path, monkeypatch):
    now = [1000.0]
    calls = []

    def extract(arguments, timeout):
        calls.append(timeout)
        now[0] += clinical_exams.EXTRACTION_BUDGET_SECONDS - 4 if not calls[1:] else timeout
        return _SCRAMBLED_LAYOUT

    monkeypatch.setattr(clinical_exams.time, "monotonic", lambda: now[0])
    clinical_exams.inspect_pdf_path(_pdf(tmp_path, monkeypatch, extract))
    assert calls == [clinical_exams.EXTRACTION_SECONDS, 4]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Data da coleta: 05/06/2011", "2011-06-05"),
        ("Data de coleta/recebimento: 05/06/2011 06:06", "2011-06-05"),
        ("Coletado em 05/06/2011", "2011-06-05"),
        ("Colhido em: 2011-06-05", "2011-06-05"),
        ("Collected on 05/06/2011", None),
        ("Collection date: 2011-06-05", "2011-06-05"),
        ("Collected: 19/07/2011 06:06", "2011-07-19"),
        ("Collected: 07/19/2011 06:06", "2011-07-19"),
        ("Collected: 19/Jul/2011", "2011-07-19"),
        ("Date collect. 19-07-2011", "2011-07-19"),
        ("Collected :\n19/07/2011", "2011-07-19"),
    ],
)
def test_collection_date_labels(line, expected):
    findings = clinical_exams.classify_exam_text(f"Laboratory report\n{line}\nTSH 3.3 mIU/L\n")
    assert findings.get("report_date") == expected


def test_a_document_that_shows_day_first_dates_reads_ambiguous_ones_day_first():
    text = (
        "Synthetic pathology report\n"
        "REFERRED: 02/03/11\n"
        "COLLECTED: 05/03/11 07:07\n"
        "REPORTED: 06/03/11 09:09\n"
        "Ferritin 222 ug/L 22 - 444\n"
        "Ranges revised as of 29/01/2001.\n"
    )
    findings = clinical_exams.classify_exam_text(text)
    assert findings["report_date"] == "2011-03-05"
    # Without a date that shows the order, an English day and month stay unread.
    unclear = clinical_exams.classify_exam_text(text.replace("29/01/2001", "the start"))
    assert "report_date" not in unclear
    # Dates that show both orders decide nothing either.
    mixed = clinical_exams.classify_exam_text(text + "Printed 12/29/2011.\n")
    assert "report_date" not in mixed


def test_collection_date_wins_over_report_print_and_referral_dates():
    findings = clinical_exams.classify_exam_text(
        "Laboratory report\n"
        "Referred: 01/02/2011 Collected: 13/02/2011 06:06\n"
        "Reported: 14/02/2011 Printed Date: 03/Mar/2011\n"
        "DOB: 01/01/1950\n"
        "Data de liberação: 15/02/2011\n"
        "Ferritin 222 ug/L (22 - 444)\n"
    )
    assert findings["report_date"] == "2011-02-13"
    assert findings["candidates"][0]["date"] == "2011-02-13"


def test_several_collection_dates_give_no_single_date():
    findings = clinical_exams.classify_exam_text(
        "Laboratory report\nCollected: 13/02/2011\nTSH 3.3 mIU/L\n"
        "\fLaboratory report\nCollected: 20/02/2011\nFerritin 222 ug/L\n"
    )
    assert "report_date" not in findings
    assert [row["date"] for row in findings["candidates"]] == ["2011-02-13", "2011-02-20"]


def test_a_two_digit_year_is_never_in_the_future():
    ahead = (date.today() + timedelta(days=400)).strftime("%d/%m/%y")
    findings = clinical_exams.classify_exam_text(
        f"Laudo laboratorial\nData da coleta: {ahead}\nTSH 3,3 mUI/L\n"
    )
    assert "report_date" not in findings


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (
            (
                "Synthetic Imaging\nUltrasound Abdomen\nFINDINGS\nThe liver is normal in size.\n"
                "CONCLUSION\nNo abnormality.\nSonographer: A. SYNTHETIC\n"
            ),
            "imaging",
        ),
        # A form that names a scan and no findings is the referral for it.
        ("Synthetic Radiology\nUltrasound - Liver\nPlease book\nDr Synthetic\n", "request"),
        (
            (
                "CLIENT INSTRUCTIONS\nDraw 0.5 mL on a 1 mL syringe.\n"
                "Subcutaneous administration.\nSynthetic medicine A\n"
            ),
            "prescription",
        ),
        (
            (
                "Clinical Review - Synthetic Clinic\nConsultation summary\n"
                "Pathology Test   Patient Result   Clinic range\n"
                "Ferritin 222 ug/L (22 - 444)\n"
                "Treatment Plan\nDiscussed.\n"
            ),
            "other",
        ),
        ("Tax Invoice\nInvoice number INV-0001\nAmount due $10.00\n", "other"),
    ],
)
def test_document_kinds(text, kind):
    findings = clinical_exams.classify_exam_text(text)
    assert findings["kind"] == kind
    # Values quoted in a letter or invoice are not lab results.
    assert findings["candidates"] == [] and findings["request_exams"] == []


def test_scanned_report_with_a_requested_tests_footer_is_a_lab_report():
    # OCR of a scanned report: columns come out as separate lists and words are misspelt.
    findings = clinical_exams.classify_exam_text(
        "SYNTHETIC, PERSON\n"
        "Lab Referenca: 11-00000000-FBE-O\n"
        "FULL BLOOD EXAMINATION\n"
        "Collected :\n"
        "03/10/2011\n"
        "Reported :\n"
        "Haemoglobin\nPCV:\nRCC:\nMCV :\n"
        "150\n0.33 L/L\n5.55\n99\n"
        "g/L\n(100-200)\n(0.11-0.99)\n"
        "Requested Tests : FBE, MBI*, LIP*, TFT*\n"
        "\f"
        "Lab Reference: 11-00000000-MBI-O\n"
        "collected: 03/10/2011\n"
        "Sodium :\nPotassium\nGlucose\n"
        "150\n5.5\n4.4\n"
        "Requested Tests : FBE, MBI\n"
        "Glucose serum specimen\n"
        "As of 29/01/2001, the method changed.\n"
    )
    assert findings["kind"] == "lab" and findings["report_markers"] is True
    assert findings["request_exams"] == [] and findings["candidates"] == []
    assert findings["report_date"] == "2011-10-03"


@pytest.mark.parametrize(
    ("printed", "key"),
    [
        ("Full Blood Examination", "full_blood_count"),
        ("RCC", "red_blood_cells"),
        ("PCV", "haematocrit"),
        ("HCT", "haematocrit"),
        ("Total Chol", "total_cholesterol"),
        ("HDL - C", "hdl"),
        ("NON HDL - C", "non_hdl"),
        ("LDL Chol.", "ldl"),
        ("Triglyceride", "triglycerides"),
        ("Est. GFR (mL/min)", "egfr"),
        ("Ala. Aminotransferase (ALT)", "alt"),
        ("Asp. Aminotransferase (AST)", "ast"),
        ("Gamma Glutamyl Trans. (GGT)", "ggt"),
        ("Bilirubin (Total)", "bilirubin"),
        ("LD", "ldh"),
        ("A.P.T.T.", "aptt"),
        ("Iron", "iron"),
        ("Transferrin Sat", "transferrin_saturation"),
        ("Serum Folate", "folate"),
        ("Serum Magnesium", "magnesium"),
        ("25-hydroxy Vitamin D", "vitamin_d"),
        ("Calculated Free Testosterone", "free_testosterone"),
        ("DHEA-Sulphate", "dhea_s"),
        ("Morning Cortisol", "cortisol"),
        ("Pl.Cortisol-Rndm", "cortisol"),
        ("Total PSA", "psa"),
        ("High-sensitivity C-Reactive Protein (hs-CRP)", "crp"),
        ("Urinary Microalbumin", "urine_albumin"),
        ("Urine Albumin/Creatinine Ratio", "urine_acr"),
        ("HIV Ag/Ab", "hiv"),
        ("Hepatitis B Surface antibody [HBsAb]", "hepatitis_b_antibody"),
        ("Hepatitis C antibody (Total) [HCV]", "hepatitis_c"),
        ("T.pallidum IgG", "syphilis"),
        ("Prolactin (mIU/L)", "prolactin"),
        ("SHBG re-std.", "shbg"),
        ("Prothrombin Time Patient", "pt"),
        # Tests that gained their own key in extractor version 5.
        ("Free PSA", "free_psa"),
        ("Hepatitis B Core antibody (Total) [HBcT]", "hepatitis_b_core_antibody"),
        ("Hepatitis B e antigen", "hepatitis_b_e_antigen"),
        ("Adj.Calcium", "adjusted_calcium"),
        ("Globulin", "globulin"),
        ("IGF-1", "igf_1"),
        # Tests without an exam key, or another test, still map to nothing.
        ("DHEA", None),
        ("Anti-HBc IgM", None),
        ("IGF- BP3", None),
        ("BNP", None),
        ("Gliadin IgG", None),
        ("Iron saturation", None),
        ("Testosterone (free)", None),
    ],
)
def test_report_names_map_to_existing_exam_keys(printed, key):
    assert clinical_exams.exam_key_for_name(printed) == key


def test_english_request_list_names_its_tests():
    findings = clinical_exams.classify_exam_text(
        "Pathology Request\n"
        "Full Blood Count (FBC) with haematocrit\n"
        "High-sensitivity C-Reactive Protein (hs-CRP)\n"
        "Serum Magnesium\n"
        "Ferritin\n"
        "25-hydroxy Vitamin D\n"
        "TSH\n"
        "Serum Folate\n"
        "Homocysteine\n"
        "Urine Albumin/Creatinine Ratio\n"
    )
    assert findings["kind"] == "request"
    assert [exam["key"] for exam in findings["request_exams"]] == [
        "full_blood_count",
        "haematocrit",
        "crp",
        "magnesium",
        "ferritin",
        "vitamin_d",
        "tsh",
        "folate",
        "homocysteine",
        "urine_acr",
    ]


def test_long_runs_of_digits_do_not_stall_the_layout_checks():
    started = time.monotonic()
    findings = clinical_exams.classify_exam_text("Laboratory report\n" + "1" * 20000 + "x\n")
    assert findings["candidates"] == []
    # Without the line-length guard this input backtracks for tens of seconds.
    assert time.monotonic() - started < 5


def test_extractor_version_marks_the_new_rules():
    # Version 6 rebuilds the rows of scanned reports from OCR line positions; stored reviews
    # refresh from it (CLIN-DATE-FIX).
    assert clinical_exams.EXTRACTOR_VERSION == 6
    assert clinical_exams.classify_exam_text("Laboratory report")["version"] == 6
