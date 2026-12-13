"""Exam keys added in extractor version 5, on synthetic text only.

Covers the new aliases, urine sections taking precedence over blood names, the curated
explanations and the iMedical order-form lines for the new keys. Every name, value and date
below is invented.
"""

from urllib.parse import urlparse

import pytest

from api import clinical_exams, exam_reference, imedical_catalogue

URINE_KEYS = (
    "urine_colour",
    "urine_appearance",
    "urine_ph",
    "urine_specific_gravity",
    "urine_protein",
    "urine_glucose",
    "urine_blood",
    "urine_ketones",
    "urine_bilirubin",
    "urine_urobilinogen",
    "urine_nitrite",
    "urine_leucocyte_esterase",
    "urine_leucocytes",
    "urine_erythrocytes",
    "urine_epithelial_cells",
    "urine_yeast",
    "urine_bacteria",
    "urine_crystals",
    "urine_casts",
)
NEW_KEYS = {
    "globulin": "liver",
    "adjusted_calcium": "electrolytes",
    "hepatitis_b_core_antibody": "infection",
    "hepatitis_b_e_antigen": "infection",
    "hepatitis_b_e_antibody": "infection",
    "igf_1": "hormones",
    "growth_hormone": "hormones",
    "dht": "hormones",
    "reverse_t3": "thyroid",
    "free_psa": "hormones",
    "free_psa_ratio": "hormones",
    "homocysteine": "cardiac",
    "nt_probnp": "cardiac",
    "omega_3_index": "lipids",
    "c_peptide": "glucose",
    "cholesterol_hdl_ratio": "lipids",
    "dgp_igg": "coeliac",
    "ttg_iga": "coeliac",
    **dict.fromkeys(URINE_KEYS, "urine"),
}
SOURCE_HOSTS = {
    "medlineplus.gov",
    "ptex.au",
    "labtestsonline.org.uk",
    "www.leedsth.nhs.uk",
    "www.childrensmn.org",
    "pmc.ncbi.nlm.nih.gov",
}


def _rows(text):
    findings = clinical_exams.classify_exam_text(text)
    return [(row["exam_key"], row["value"], row["unit"]) for row in findings["candidates"]]


@pytest.mark.parametrize(("key", "group"), NEW_KEYS.items())
def test_new_keys_sit_in_their_group_with_a_label(key, group):
    assert clinical_exams.exam_group(key) == group
    assert clinical_exams.exam_key_for_name(clinical_exams.exam_label(key)) == key


@pytest.mark.parametrize(
    ("printed", "key"),
    [
        ("Globulina", "globulin"),
        ("Cálcio corrigido", "adjusted_calcium"),
        ("Corrected Calcium", "adjusted_calcium"),
        ("Anti-HBc total", "hepatitis_b_core_antibody"),
        ("Hep B Core ab", "hepatitis_b_core_antibody"),
        ("HBeAg", "hepatitis_b_e_antigen"),
        ("Hepatitis Be antigen", "hepatitis_b_e_antigen"),
        ("Anti-HBe", "hepatitis_b_e_antibody"),
        ("Somatomedina C", "igf_1"),
        ("Insulin-like growth factor 1", "igf_1"),
        ("Hormônio do crescimento", "growth_hormone"),
        ("GH", "growth_hormone"),
        ("Di-hidrotestosterona", "dht"),
        ("T3 reverso", "reverse_t3"),
        ("rT3", "reverse_t3"),
        ("PSA Free/Total ratio", "free_psa_ratio"),
        ("Relação PSA livre/PSA total", "free_psa_ratio"),
        ("Homocisteína", "homocysteine"),
        ("NT-proBNP", "nt_probnp"),
        ("Índice de ômega 3", "omega_3_index"),
        ("Peptídeo C", "c_peptide"),
        ("C-Peptide", "c_peptide"),
        ("Total Chol/HDL Ratio", "cholesterol_hdl_ratio"),
        ("Relação colesterol total/HDL", "cholesterol_hdl_ratio"),
        ("Antitransglutaminase tecidual IgA", "ttg_iga"),
        ("tTG-IgA", "ttg_iga"),
        ("Deamidated Gliadin Peptide IgG", "dgp_igg"),
        ("Urine pH", "urine_ph"),
        ("Glicose urinária", "urine_glucose"),
        ("Urobilinogênio", "urine_urobilinogen"),
        ("Nitrito", "urine_nitrite"),
        ("Esterase leucocitária", "urine_leucocyte_esterase"),
        ("Specific gravity", "urine_specific_gravity"),
        # Bare names keep their blood meaning outside a urine section, or name nothing.
        ("Glucose", "glucose"),
        ("Leucócitos", "white_blood_cells"),
        ("pH", None),
        ("Colour", None),
        ("Protein", None),
        # Related but different tests are not folded into the new keys.
        ("BNP", None),
        ("Anti-HBc IgM", None),
        ("Gliadin IgG", None),
        ("IGF-BP3", None),
    ],
)
def test_printed_names_map_to_the_new_keys(printed, key):
    assert clinical_exams.exam_key_for_name(printed) == key


def test_urine_section_names_only_ever_name_urine_tests():
    for overlay in (
        clinical_exams.URINE_SECTION_NAMES,
        clinical_exams.DIPSTICK_SECTION_NAMES,
    ):
        for key in overlay:
            assert clinical_exams.exam_group(key) == "urine", key
    assert set(clinical_exams.PANEL_MEMBERS["urinalysis"]) == set(URINE_KEYS)
    assert "globulin" in clinical_exams.PANEL_MEMBERS["liver_panel"]
    assert "cholesterol_hdl_ratio" in clinical_exams.PANEL_MEMBERS["lipid_panel"]


def test_each_section_table_resolves_its_own_names():
    # Regression: tables with the same alias strings compiled to one cached pattern, and the
    # last table's owners were used for every section.
    text = "leucocitos"
    found = {
        section: clinical_exams._exam_key(pattern.match(text))
        for section, pattern in clinical_exams._SECTION_PATTERNS.items()
    }
    assert found == {
        None: "white_blood_cells",
        "urine": "urine_leucocytes",
        "microscopy": "urine_leucocytes",
        "dipstick": "urine_leucocyte_esterase",
    }


_URINE_REPORT = (
    "Synthetic laboratory report\n"
    "Collected: 01/02/2011\n"
    "URINALYSIS\n"
    "Colour Pale yellow\n"
    "Appearance Slightly cloudy\n"
    "pH 6.5 (1.0-9.0)\n"
    "Specific gravity 1.020\n"
    "Glucose 0.4 mmol/L\n"
    "Leucocytes Negative\n"
    "URINE DIPSTICK\n"
    "Protein Trace\n"
    "Blood ++\n"
    "Ketones Nil\n"
    "Leucocytes Negative\n"
    "Bilirubin Negative\n"
    "URINE MICROSCOPY\n"
    "Leucocytes 11 x10^6/L (<20)\n"
    "Erythrocytes Nil\n"
    "Epithelial cells Few\n"
    "Casts Not seen\n"
    "Creatinine 7.7 mmol/L\n"
    "\n"
    "BIOCHEMISTRY\n"
    "Glucose 5.5 mmol/L (1.0-9.0)\n"
    "Bilirubin (Total) 17 umol/L (< 33)\n"
)


def test_names_inside_a_urine_section_are_the_urine_tests():
    assert _rows(_URINE_REPORT) == [
        ("urine_colour", "Pale yellow", ""),
        ("urine_appearance", "Slightly cloudy", ""),
        ("urine_ph", "6.5", ""),
        ("urine_specific_gravity", "1.020", ""),
        # Without the section this row was read as blood glucose.
        ("urine_glucose", "0.4", "mmol/L"),
        # A bare "Leucocytes Negative" before any dipstick or microscopy heading is not read:
        # it could be the esterase pad or a cell count.
        ("urine_protein", "Trace", ""),
        ("urine_blood", "++", ""),
        ("urine_ketones", "Nil", ""),
        ("urine_leucocyte_esterase", "Negative", ""),
        ("urine_bilirubin", "Negative", ""),
        ("urine_leucocytes", "11", "x10^6/L"),
        ("urine_erythrocytes", "Nil", ""),
        ("urine_epithelial_cells", "Few", ""),
        ("urine_casts", "Not seen", ""),
        # Creatinine inside the urine section may be urine creatinine, so it is not read;
        # the biochemistry heading closes the section and blood names apply again.
        ("glucose", "5.5", "mmol/L"),
        ("bilirubin", "17", "umol/L"),
    ]
    findings = clinical_exams.classify_exam_text(_URINE_REPORT)
    exams = [exam["key"] for exam in findings["exams"]]
    assert "urine_glucose" in exams and "urine_leucocyte_esterase" in exams
    # The page's glucose names are counted for both tests, each from its own section.
    assert "glucose" in exams


def test_portuguese_urine_section_reads_the_urine_tests():
    rows = _rows(
        "Laudo laboratorial\n"
        "URINA TIPO I\n"
        "Material: urina\n"
        "Exame físico\n"
        "Cor: Amarelo citrino\n"
        "Aspecto: Límpido\n"
        "Densidade: 1.015\n"
        "Exame químico\n"
        "Proteínas: Negativo\n"
        "Glicose: Negativo\n"
        "Hemoglobina: Negativo\n"
        "Leucócitos: Negativo\n"
        "Sedimentoscopia\n"
        "Leucócitos: Raros\n"
        "Hemácias: Raras\n"
        "Cristais: Ausentes\n"
        "\n"
        "Material: soro\n"
        "Glicose 88 mg/dL\n"
        "Hemoglobina 14,4 g/dL\n"
    )
    assert rows == [
        ("urine_colour", "Amarelo citrino", ""),
        ("urine_appearance", "Límpido", ""),
        ("urine_specific_gravity", "1.015", ""),
        ("urine_protein", "Negativo", ""),
        ("urine_glucose", "Negativo", ""),
        ("urine_blood", "Negativo", ""),
        ("urine_leucocyte_esterase", "Negativo", ""),
        ("urine_leucocytes", "Raros", ""),
        ("urine_erythrocytes", "Raras", ""),
        ("urine_crystals", "Ausentes", ""),
        ("glucose", "88", "mg/dL"),
        ("haemoglobin", "14,4", "g/dL"),
    ]


def test_without_a_urine_section_blood_names_and_bare_words_stay_as_before():
    rows = _rows(
        "Laboratory report\n"
        "Glucose 5.5 mmol/L\n"
        "Protein Negative\n"
        "pH 7.40\n"
        "Leucocytes Negative\n"
    )
    # "Protein" and "pH" are urine names only inside a urine section, and a worded
    # "Negative" is never read for the blood count.
    assert rows == [("glucose", "5.5", "mmol/L")]


def test_a_urine_section_ends_at_the_page_and_at_a_blood_panel():
    rows = _rows(
        "Laboratory report\nUrinalysis\nGlucose Negative\n\f"
        "Laboratory report\nGlucose 4.4 mmol/L\n"
    )
    assert rows == [("urine_glucose", "Negative", ""), ("glucose", "4.4", "mmol/L")]
    rows = _rows(
        "Laboratory report\nUrinalysis\nGlucose Negative\nFull Blood Count\n"
        "Haemoglobin 150 g/L\n"
    )
    assert rows == [("urine_glucose", "Negative", ""), ("haemoglobin", "150", "g/L")]


def test_urine_ph_ranges_and_intervals_are_not_read_as_values():
    assert _rows("Laboratory report\nUrine pH 5.0 - 8.0\nUrine pH 6.5 something\n") == []


def test_new_blood_keys_are_read_from_report_rows():
    rows = _rows(
        "Laboratory report\n"
        "Corrected Calcium 2.22 mmol/L (1.11-3.33)\n"
        "IGF-1 33 nmol/L\n"
        "NT-proBNP 55 ng/L\n"
        "Free PSA 0.9 ug/L\n"
        "Free/Total PSA ratio 33 %\n"
        "Hepatitis B e antigen Not detected\n"
        "Tissue Transglutaminase IgA 3 U/mL\n"
        "Deamidated Gliadin Peptide IgG Negative\n"
    )
    assert rows == [
        ("adjusted_calcium", "2.22", "mmol/L"),
        ("igf_1", "33", "nmol/L"),
        ("nt_probnp", "55", "ng/L"),
        ("free_psa", "0.9", "ug/L"),
        ("free_psa_ratio", "33", "%"),
        ("hepatitis_b_e_antigen", "Not detected", ""),
        ("ttg_iga", "3", "U/mL"),
        ("dgp_igg", "Negative", ""),
    ]


def test_request_lists_name_the_new_tests():
    findings = clinical_exams.classify_exam_text(
        "Pathology Request\n"
        "Urinalysis\n"
        "IGF-1\n"
        "Reverse T3\n"
        "Coeliac serology: tTG IgA\n"
        "Homocysteine\n"
    )
    assert findings["kind"] == "request"
    assert [exam["key"] for exam in findings["request_exams"]] == [
        "urinalysis",
        "igf_1",
        "reverse_t3",
        "homocysteine",
    ]


@pytest.mark.parametrize("key", NEW_KEYS)
def test_new_keys_have_a_sourced_explanation(key):
    entry = exam_reference.explanation(key)
    assert entry is not None
    assert set(entry) == {"summary", "detail", "source"}
    assert "reference range" in entry["detail"]
    url = urlparse(entry["source"]["url"])
    assert url.scheme == "https" and url.hostname in SOURCE_HOSTS
    text = f"{entry['summary']} {entry['detail']}".lower()
    for phrase in ("you have", "you should", "diagnos", "normal range", "reassur", "worr"):
        assert phrase not in text, (key, phrase)


def test_explanations_version_was_raised_for_the_new_entries():
    assert exam_reference.EXPLANATIONS_VERSION >= "2026-12-11.5"


@pytest.mark.parametrize(
    ("key", "menu", "label", "part_of"),
    [
        ("globulin", "J-N", "Liver function test (LFT)", True),
        ("adjusted_calcium", "C-D", "Calcium, Magnesium, Phosphate - blood", True),
        ("hepatitis_b_core_antibody", "H-I", "Hep B Core ab", False),
        ("hepatitis_b_e_antigen", "H-I", "Hep B eAg, Hep B eAb", True),
        ("hepatitis_b_e_antibody", "H-I", "Hep B eAg, Hep B eAb", True),
        ("igf_1", "H-I", "IGF-1", False),
        ("growth_hormone", "E-G", "Growth Hormone", False),
        ("dht", "C-D", "DiHydrotestosterone (DHT)", False),
        ("reverse_t3", "O-R", "Reverse T3 (RT3)", False),
        ("free_psa", "O-R", "PSA Free/Total", True),
        ("free_psa_ratio", "O-R", "PSA Free/Total", True),
        ("homocysteine", "H-I", "Homocysteine", False),
        ("nt_probnp", "A-B", "BNP (Brain Natriuretic Peptide / NT-proBNP)", False),
        ("omega_3_index", "O-R", "Omega 3/6 + Essential fatty acids- see info", True),
        ("c_peptide", "C-D", "C Peptide", False),
        ("cholesterol_hdl_ratio", "C-D", "Cholesterol/Trig/HDL/LDL", True),
        ("ttg_iga", "C-D", "Coeliac screen (TTG IgA / Gliadin IgG) (Celiac)", True),
        ("dgp_igg", "C-D", "Coeliac screen (TTG IgA / Gliadin IgG) (Celiac)", True),
        *[(key, "U-Z", "Urine Micro/Culture (MSU)", True) for key in URINE_KEYS],
    ],
)
def test_new_keys_have_their_order_form_line(key, menu, label, part_of):
    booking = imedical_catalogue.booking(key)
    assert (booking["menu"], booking["label"], booking["part_of_larger_item"]) == (
        menu,
        label,
        part_of,
    )


def test_order_form_caveats_for_labels_that_may_be_another_test():
    caveat = {key: imedical_catalogue.booking(key)["caveat"] for key in NEW_KEYS}
    assert "dipstick" in caveat["urine_glucose"] and "dipstick" in caveat["urine_ph"]
    assert caveat["urine_leucocytes"] is None
    assert "seek medical care" in caveat["nt_probnp"] and "BNP" in caveat["nt_probnp"]
    assert "Somatomedin C" in caveat["igf_1"]
    assert "Human Growth Hormone" in caveat["growth_hormone"]
    assert "not an omega-3 index" in caveat["omega_3_index"]
    assert "anti-Gliadin ab" in caveat["dgp_igg"]
    assert "ratio" in caveat["cholesterol_hdl_ratio"]
    assert caveat["hepatitis_b_core_antibody"] is None
