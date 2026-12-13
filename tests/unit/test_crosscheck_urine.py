"""Second-reading rows read with the urine-section rules of the local reader.

The second reading names no section, so a row is placed by what the two readings found on its
page. A row from a urine section maps to the urine test or to nothing, never to a blood test.
Every name, value and date below is invented.
"""

import pytest

from api import clinical_exams, ocr_agreement, panel_crosscheck
from api.panel_crosscheck import compare

URINE_KEYS = set(clinical_exams.PANEL_MEMBERS["urinalysis"])


def local(key, value, unit="", page=1):
    return {
        "exam_key": key,
        "name": clinical_exams.exam_label(key),
        "value": value,
        "unit": unit,
        "source_page": page,
    }


def read(name, value, unit="", page=1, reference=None):
    return {
        "page": page,
        "name": name,
        "value": value,
        "unit": unit,
        "reference": reference,
        "date": None,
    }


def keyed(items, unrecognised):
    """(exam key, page, model value) for every model reading; None for unrecognised rows."""
    found = [
        (item["exam_key"], item["page"], item["model"]["value"])
        for item in items
        if item["model"] is not None
    ]
    found += [(None, row["page"], row["value"]) for row in unrecognised]
    return sorted(found, key=lambda entry: (entry[1], entry[2], entry[0] or ""))


def never_blood(items, values):
    """No model reading with one of these values was placed on a test outside the urine group."""
    for item in items:
        if item["model"] is not None and item["model"]["value"] in values:
            assert clinical_exams.exam_group(item["exam_key"]) == "urine", item


URINE_ROWS = [
    read("Glucose", "Negative"),
    read("Protein", "Trace"),
    read("Leucocytes", "2-5", "/HPF"),
]


def test_section_names_read_like_the_local_reader_inside_a_urine_section():
    assert clinical_exams.exam_key_for_name("Glucose") == "glucose"
    assert clinical_exams.exam_key_for_name("Glucose", "urine") == "urine_glucose"
    assert clinical_exams.exam_key_for_name("Leucócitos", "microscopy") == "urine_leucocytes"
    assert clinical_exams.exam_key_for_name("Leucócitos", "dipstick") == (
        "urine_leucocyte_esterase"
    )
    # Inside a urine section a test outside the urine group may be the urine measurement.
    assert clinical_exams.exam_key_for_name("Creatinine", "urine") is None
    assert clinical_exams.exam_key_for_name("Urine glucose", "urine") == "urine_glucose"
    assert clinical_exams.exam_key_for_name("PSA livre", "urine") is None


def test_urinalysis_rows_the_local_reader_also_read_map_to_urine_tests():
    # Regression: "Glucose Negative" from a urinalysis page became a blood glucose draft.
    candidates = [local("urine_glucose", "Negative"), local("urine_protein", "Trace")]
    items, unrecognised = compare(candidates, URINE_ROWS, [1])
    assert keyed(items, unrecognised) == [
        ("urine_leucocytes", 1, "2-5"),
        ("urine_glucose", 1, "Negative"),
        ("urine_protein", 1, "Trace"),
    ]
    by_key = {item["exam_key"]: item["outcome"] for item in items}
    assert by_key == {
        "urine_glucose": "agree",
        "urine_protein": "agree",
        "urine_leucocytes": "model_only",
    }


def test_a_named_urinalysis_test_places_the_page_without_local_rows():
    rows = [*URINE_ROWS, read("Nitrite", "Negative")]
    items, unrecognised = compare([], rows, [1])
    assert keyed(items, unrecognised) == [
        ("urine_leucocytes", 1, "2-5"),
        ("urine_glucose", 1, "Negative"),
        ("urine_nitrite", 1, "Negative"),
        ("urine_protein", 1, "Trace"),
    ]
    never_blood(items, {"Negative", "Trace", "2-5"})


def test_worded_or_per_field_rows_on_an_unplaced_page_are_unrecognised():
    # Nothing on the page shows a urine section, but no blood test reads "Negative" or "/HPF".
    items, unrecognised = compare([], URINE_ROWS, [1])
    assert items == []
    assert [row["name"] for row in unrecognised] == ["Glucose", "Protein", "Leucocytes"]
    # A counted leucocyte row without a field unit may be the esterase pad or the count.
    rows = [read("Nitrite", "Negative"), read("Leucocytes", "Negative")]
    items, unrecognised = compare([], rows, [1])
    assert keyed(items, unrecognised) == [
        (None, 1, "Negative"),
        ("urine_nitrite", 1, "Negative"),
    ]
    # The local reader's identical reading settles which of the two it is.
    items, _ = compare([local("urine_leucocyte_esterase", "Negative")], rows, [1])
    assert {item["exam_key"]: item["outcome"] for item in items} == {
        "urine_leucocyte_esterase": "agree",
        "urine_nitrite": "model_only",
    }


@pytest.mark.parametrize("candidates", [[], [local("glucose", "5.1", "mmol/L")]])
def test_a_blood_page_still_reads_glucose_as_blood_glucose(candidates):
    rows = [read("Glucose", "5.1", "mmol/L"), read("Leucócitos", "6.500", "/mm³")]
    items, unrecognised = compare(candidates, rows, [1])
    assert unrecognised == []
    assert {item["exam_key"] for item in items} == {"glucose", "white_blood_cells"}
    outcome = {item["exam_key"]: item["outcome"] for item in items}["glucose"]
    assert outcome == ("agree" if candidates else "model_only")


_MIXED_PAGE = (
    "Synthetic laboratory report\n"
    "Collected: 01/02/2011\n"
    "URINALYSIS\n"
    "Specific gravity 1.020\n"
    "Glucose 0.4 mmol/L\n"
    "URINE DIPSTICK\n"
    "Protein Trace\n"
    "Leucocytes Negative\n"
    "Bilirubin Negative\n"
    "URINE MICROSCOPY\n"
    "Leucocytes 11 x10^6/L (<20)\n"
    "Creatinine 7.7 mmol/L\n"
    "\n"
    "BIOCHEMISTRY\n"
    "Glucose 5.5 mmol/L (1.0-9.0)\n"
    "Bilirubin (Total) 17 umol/L (< 33)\n"
    "Creatinine 77 umol/L\n"
)


def test_a_mixed_page_reads_bare_names_only_as_urine_tests_the_local_reader_read():
    candidates = clinical_exams.classify_exam_text(_MIXED_PAGE)["candidates"]
    assert {row["exam_key"] for row in candidates} >= {"urine_glucose", "glucose", "creatinine"}
    rows = [
        read("Specific gravity", "1.020"),
        read("Glucose", "0.4", "mmol/L"),
        read("Protein", "Trace"),
        read("Leucocytes", "Negative"),
        read("Bilirubin", "Negative"),
        read("Leucocytes", "11", "x10^6/L"),
        read("Creatinine", "7.7", "mmol/L"),
        read("Glucose", "5.5", "mmol/L"),
        read("Bilirubin (Total)", "17", "umol/L"),
        read("Creatinine", "77", "umol/L"),
        # Read by the model alone: the page has both parts, so a bare name could be either.
        read("Ketones", "Nil"),
        read("Glucose", "Negative"),
        read("TSH", "3.3", "mIU/L"),
    ]
    # The number style both readings show, as `run` passes it: "1.020" has one reading only
    # under an agreed style (security review M2, OCR-AGREE-07).
    review = clinical_exams.classify_exam_text(_MIXED_PAGE)
    style = ocr_agreement.strict_number_style(review, rows)
    assert style == "point-decimal"
    items, unrecognised = compare(candidates, rows, [1], "value-unit", style)
    assert keyed(items, unrecognised) == [
        ("urine_glucose", 1, "0.4"),
        ("urine_specific_gravity", 1, "1.020"),
        ("urine_leucocytes", 1, "11"),
        # "Bilirubin (Total)" is the blood test's own name, with no urine meaning, and the
        # local reader read the identical value.
        ("bilirubin", 1, "17"),
        (None, 1, "3.3"),
        # Fail closed: on a page with a urine section a bare name is never the blood test,
        # even where the local reader read the same blood value.
        (None, 1, "5.5"),
        # The urine creatinine is not read as the blood test.
        (None, 1, "7.7"),
        # A name with no urine meaning keeps the blood test the local reader read identically.
        ("creatinine", 1, "77"),
        (None, 1, "Negative"),
        ("urine_bilirubin", 1, "Negative"),
        ("urine_leucocyte_esterase", 1, "Negative"),
        (None, 1, "Nil"),
        ("urine_protein", 1, "Trace"),
    ]
    by_key = {item["exam_key"]: item["outcome"] for item in items}
    assert by_key["glucose"] == "local_only" and by_key["bilirubin"] == "agree"
    # Changed deliberately (OCR-AGREE-07, M3): every cross-check judges values by the strict
    # value rule, and "1.020" reads two ways even under point decimals (pinned by OCR-AGREE-04),
    # so the specific gravity is no longer saved automatically; the owner approves it.
    assert by_key["urine_specific_gravity"] == "value_mismatch"
    assert all(
        item["outcome"] in {"agree", "local_only"}
        for item in items
        if item["exam_key"] != "urine_specific_gravity"
    )
    never_blood(items, {"0.4", "Trace", "Negative", "Nil", "11", "7.7", "5.5"})
    drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
    assert {draft["exam_key"] for draft in drafts} == {None}
    assert ("Glucose", "5.5") in {(draft["printed_name"], draft["value"]) for draft in drafts}


def test_rows_the_page_alone_cannot_place_with_confidence_are_unrecognised():
    # A number under a name with a blood meaning may be a blood row whose part of the page
    # neither reading recognised.
    rows = [
        read("Nitrite", "Negative"),
        read("Glucose", "92", "mg/dL"),
        read("Albumina", "3,0", "mg/dL"),
        read("Glucose", "Negative"),
    ]
    items, unrecognised = compare([], rows, [1])
    assert sorted(item["exam_key"] for item in items) == ["urine_glucose", "urine_nitrite"]
    assert [(row["name"], row["value"]) for row in unrecognised] == [
        ("Glucose", "92"),
        ("Albumina", "3,0"),
    ]
    # Two different worded readings placed on one urine test by the page alone.
    rows = [read("Nitrite", "Negative"), read("Glucose", "Negative"), read("Glucose", "Trace")]
    items, unrecognised = compare([], rows, [1])
    assert [item["exam_key"] for item in items] == ["urine_nitrite"]
    assert [row["value"] for row in unrecognised] == ["Negative", "Trace"]
    # The same line read twice is still one reading.
    rows = [read("Nitrite", "Negative"), read("Glucose", "Negative"), read("Glicose", "Negative")]
    items, unrecognised = compare([], rows, [1])
    assert {item["exam_key"] for item in items} == {"urine_nitrite", "urine_glucose"}
    assert unrecognised == []


PORTUGUESE_ROWS = [
    read("Glucose", "Negative", page=2),
    read("Leucócitos", "5.000", "/mL", page=2),
    read("Hemoglobina", "Negativo", page=2),
]


def test_a_urine_page_never_reads_glucose_leucocytes_or_haemoglobin_as_blood_tests():
    # The local reader found a urine section on page 2 and nothing else there.
    candidates = [local("urine_protein", "Negativo", page=2)]
    items, unrecognised = compare(candidates, PORTUGUESE_ROWS, [2])
    assert keyed(items, unrecognised) == [
        # A leucocyte count without a field unit may be the esterase pad or the count.
        (None, 2, "5.000"),
        ("urine_glucose", 2, "Negative"),
        ("urine_blood", 2, "Negativo"),
    ]
    never_blood(items, {"Negative", "5.000", "Negativo"})
    drafts = panel_crosscheck.model_drafts(items, unrecognised, PORTUGUESE_ROWS)
    shown = {
        (draft["exam_key"], draft["name"], draft["printed_name"], draft["source_page"])
        for draft in drafts
    }
    assert shown == {
        ("urine_glucose", "Urine glucose", "Glucose", 2),
        ("urine_blood", "Urine blood", "Hemoglobina", 2),
        (None, "Leucócitos", "Leucócitos", 2),
    }


def test_a_urine_page_with_another_part_reads_them_only_where_the_local_reader_did():
    candidates = [
        local("urine_protein", "Negativo", page=2),
        local("urine_glucose", "Negative", page=2),
        local("glucose", "5.0", "mmol/L", page=2),
    ]
    items, unrecognised = compare(candidates, PORTUGUESE_ROWS, [2])
    assert keyed(items, unrecognised) == [
        (None, 2, "5.000"),
        ("urine_glucose", 2, "Negative"),
        (None, 2, "Negativo"),
    ]
    never_blood(items, {"Negative", "5.000", "Negativo"})
    # The same rows on a page with no urine section are worded results no blood test has,
    # except the leucocyte count, which is the blood count there.
    items, unrecognised = compare([], PORTUGUESE_ROWS, [2])
    assert keyed(items, unrecognised) == [
        ("white_blood_cells", 2, "5.000"),
        (None, 2, "Negative"),
        (None, 2, "Negativo"),
    ]


def test_every_draft_keeps_the_name_as_printed_and_its_page():
    rows = [
        read("Creatinina", "0,9", "mg/dL", page=3),
        read("Frutosamina", "250", "µmol/L", page=3),
    ]
    items, unrecognised = compare([], rows, [3])
    drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
    assert [(draft["name"], draft["printed_name"], draft["source_page"]) for draft in drafts] == [
        ("Creatinine", "Creatinina", 3),
        ("Frutosamina", "Frutosamina", 3),
    ]


def test_the_cardiac_group_label_names_related_markers_too():
    assert clinical_exams.EXAM_GROUPS["cardiac"][0] == "Heart, circulation and related markers"
    assert clinical_exams.exam_group("nt_probnp") == "cardiac"


def test_pages_are_placed_one_by_one():
    rows = [
        read("Nitrite", "Negative", page=1),
        read("Glucose", "Negative", page=1),
        read("Glucose", "5.1", "mmol/L", page=2),
    ]
    items, unrecognised = compare([], rows, [1, 2])
    assert keyed(items, unrecognised) == [
        ("urine_glucose", 1, "Negative"),
        ("urine_nitrite", 1, "Negative"),
        ("glucose", 2, "5.1"),
    ]


def test_drafts_from_a_urine_page_carry_the_urine_test_and_its_printed_range():
    rows = [
        read("Nitrite", "Negative", reference="Negative"),
        read("Glucose", "Negative", reference="Negative"),
        read("pH", "6.0", reference="5.0-8.0"),
    ]
    items, unrecognised = compare([], rows, [1])
    drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
    assert {(draft["exam_key"], draft["name"]) for draft in drafts} == {
        ("urine_nitrite", "Urine nitrite"),
        ("urine_glucose", "Urine glucose"),
        ("urine_ph", "Urine pH"),
    }
    assert all(draft["outcome"] == "model_only" for draft in drafts)
    ranges = {draft["exam_key"]: draft.get("reference_range") for draft in drafts}
    assert ranges == {
        "urine_nitrite": "Negative",
        "urine_glucose": "Negative",
        "urine_ph": "5.0-8.0",
    }
    assert URINE_KEYS >= set(ranges)


def placed(name, value, unit="", page=1, section=None):
    return {**read(name, value, unit, page), "section": section}


@pytest.mark.parametrize(
    ("section", "where"),
    [
        ("URINALYSIS", "urine"),
        ("Urina tipo I > Exame químico", "dipstick"),
        ("URINE MICROSCOPY", "microscopy"),
        ("EAS > Sedimentoscopia", "microscopy"),
        ("Material: urina", "urine"),
        ("Urinalysis > Physical, chemical and microscopic examination", "urine"),
        ("BIOCHEMISTRY", "blood"),
        ("Material: soro", "blood"),
        ("Hemograma", "blood"),
        ("Parasitológico de fezes", "other"),
        # CROSSCHECK-URINE-3: the sediment heading alone, as the local reader reads it.
        ("Sedimentoscopia", "microscopy"),
        ("SEDIMENTO URINÁRIO", "microscopy"),
        ("Sedimento", "microscopy"),
        # Urine chemistry is urine, though "Bioquímica" alone is a blood heading.
        ("Bioquímica urinária", "urine"),
        ("BIOQUIMICA DA URINA", "urine"),
        ("Urinary biochemistry", "urine"),
        ("Biochemistry, urine", "urine"),
        ("Bioquímica", "blood"),
        ("Bioquímica urinária > Material: soro", None),
        # The sedimentation rate of blood is no urine sediment.
        ("Hematologia > VHS (hemossedimentação)", "blood"),
        ("Velocidade de sedimentação", None),
        # Two kinds of specimen in one heading, or none named, place nothing.
        ("Sangue e urina", None),
        ("Exame químico", None),
        ("Results", None),
        ("", None),
        (None, None),
    ],
)
def test_a_printed_heading_places_a_row_only_when_it_names_one_specimen(section, where):
    assert panel_crosscheck.placement(section) == where


def test_rows_under_printed_headings_follow_the_local_reader_rules_there():
    rows = [
        placed("Glucose", "5.2", "mmol/L", section="BIOCHEMISTRY"),
        placed("Glucose", "0.3", "mmol/L", section="URINALYSIS"),
        placed("Leucocytes", "Negative", section="URINALYSIS > Dipstick"),
        placed("Leucocytes", "10", "x10^6/L", section="URINE MICROSCOPY"),
        # Before a dipstick or microscopy heading only a per-field count is placed.
        placed("Leucócitos", "3", "/HPF", section="URINALYSIS"),
        placed("Leucócitos", "Negativo", section="URINALYSIS"),
        # A test outside the urine group under a urine heading may be the urine measurement.
        placed("Creatinine", "8.0", "mmol/L", section="URINALYSIS"),
        # A worded result under a blood heading is no blood result of that name.
        placed("Hemoglobina", "Negativo", section="Material: soro"),
        placed("Hemoglobina", "14,1", "g/dL", section="Material: soro"),
        placed("Leucócitos", "Raros", section="Parasitológico de fezes"),
    ]
    items, unrecognised = compare([], rows, [1])
    assert keyed(items, unrecognised) == [
        ("urine_glucose", 1, "0.3"),
        ("urine_leucocytes", 1, "10"),
        ("haemoglobin", 1, "14,1"),
        ("urine_leucocytes", 1, "3"),
        ("glucose", 1, "5.2"),
        (None, 1, "8.0"),
        ("urine_leucocyte_esterase", 1, "Negative"),
        (None, 1, "Negativo"),
        (None, 1, "Negativo"),
        (None, 1, "Raros"),
    ]


def test_a_row_without_a_heading_falls_back_to_the_page_and_headed_rows_place_it():
    rows = [
        placed("Glucose", "Negative", section="URINALYSIS"),
        placed("Protein", "Trace"),
        placed("Glucose", "5.1", "mmol/L", page=2, section="Biochemistry"),
        placed("Albumin", "Negative", page=2),
    ]
    items, unrecognised = compare([], rows, [1, 2])
    # Page 1 shows only a urine section; page 2 shows a serum part and no urine section, so
    # a worded "Albumin" there is no blood albumin.
    assert keyed(items, unrecognised) == [
        ("urine_glucose", 1, "Negative"),
        ("urine_protein", 1, "Trace"),
        ("glucose", 2, "5.1"),
        (None, 2, "Negative"),
    ]


def test_rows_under_urine_sediment_and_urine_chemistry_headings_are_urine_rows():
    rows = [
        placed("Leucócitos", "3", "/campo", section="Sedimentoscopia"),
        placed("Hemácias", "Raras", section="Sedimentoscopia"),
        # Urine creatinine under urinary biochemistry is not the blood test.
        placed("Creatinina", "120", "mg/dL", section="Bioquímica urinária"),
        placed("Creatinina", "0,9", "mg/dL", section="Bioquímica"),
    ]
    items, unrecognised = compare([], rows, [1])
    keys = keyed(items, unrecognised)
    assert ("urine_leucocytes", 1, "3") in keys
    assert (None, 1, "120") in keys and ("creatinine", 1, "0,9") in keys
    never_blood(items, {"3", "Raras", "120"})


def test_the_summary_items_and_unrecognised_rows_carry_the_name_and_section_as_printed():
    rows = [
        placed("Glicose", "Negativo", section="URINA TIPO I"),
        placed("Glicose", "Negativo", section="Parasitológico de fezes"),
        # Without a heading, on a page with no urine section.
        placed("Creatinina", "0,9", "mg/dL", page=2),
        placed("Frutosamina", "250", "µmol/L", section="Bioquímica"),
    ]
    items, unrecognised = compare([], rows, [1, 2])
    shown = {
        (item["exam_key"], item["name"], item["printed_name"], item.get("printed_section"))
        for item in items
    }
    assert shown == {
        ("urine_glucose", "Urine glucose", "Glicose", "URINA TIPO I"),
        ("creatinine", "Creatinine", "Creatinina", None),
    }
    assert unrecognised == [
        {
            "page": 1,
            "name": "Glicose",
            "value": "Negativo",
            "unit": "",
            "printed_name": "Glicose",
            "printed_section": "Parasitológico de fezes",
        },
        {
            "page": 1,
            "name": "Frutosamina",
            "value": "250",
            "unit": "µmol/L",
            "printed_name": "Frutosamina",
            "printed_section": "Bioquímica",
        },
    ]
    # Drafts take the name and section of the very row each one came from.
    drafts = panel_crosscheck.model_drafts(items, unrecognised, rows)
    assert {
        (draft["name"], draft["printed_name"], draft.get("printed_section")) for draft in drafts
    } == {
        ("Urine glucose", "Glicose", "URINA TIPO I"),
        ("Glicose", "Glicose", "Parasitológico de fezes"),
        ("Creatinine", "Creatinina", None),
        ("Frutosamina", "Frutosamina", "Bioquímica"),
    }


def test_drafts_from_a_record_without_printed_names_still_find_the_printed_row():
    # Items built without the printed fields, as a caller may still pass them.
    rows = [placed("Glicose", "Negativo", section="URINA TIPO I")]
    items, unrecognised = compare([], rows, [1])
    bare = [
        {key: value for key, value in item.items() if not key.startswith("printed_")}
        for item in items
    ]
    (draft,) = panel_crosscheck.model_drafts(bare, unrecognised, rows)
    assert (draft["printed_name"], draft["printed_section"]) == ("Glicose", "URINA TIPO I")


def saved(name, **extra):
    return {"id": name, "name": name, "value": "Negative", "unit": "", "date": "2024-02-01"} | extra


def test_results_from_unplaced_rows_stay_under_their_printed_name():
    view = panel_crosscheck.panels(
        [
            saved("Glucose", name_mapping="none"),
            # A result saved before the marker existed keeps the earlier reading of its name.
            {**saved("Glicose"), "value": "92", "unit": "mg/dL"},
        ]
    )
    groups = {group["key"]: group["tests"] for group in view["groups"]}
    assert [(test["exam_key"], test["name"]) for test in groups["other"]] == [(None, "Glucose")]
    assert [test["exam_key"] for test in groups[clinical_exams.exam_group("glucose")]] == [
        "glucose"
    ]
    assert panel_crosscheck.name_unmapped({"name": "Glucose", "name_mapping": "none"})
    # A pending draft stored before the marker existed is known by its source and outcome.
    assert panel_crosscheck.name_unmapped({"source": "model", "outcome": "unrecognised"})
    assert not panel_crosscheck.name_unmapped({"source": "model", "outcome": "model_only"})
    assert not panel_crosscheck.name_unmapped(saved("Glucose"))


def test_other_results_of_one_printed_name_stay_apart_by_printed_section():
    # Regression: a urine and a serum "Glicose" the model could not place joined one test.
    view = panel_crosscheck.panels(
        [
            saved("Glicose", name_mapping="none", printed_section="URINA TIPO I"),
            {
                **saved("Glicose", name_mapping="none", printed_section="Material: soro"),
                "id": "serum",
                "value": "92",
                "unit": "mg/dL",
            },
            # The same section spelled differently is the same section.
            {**saved("Glicose", name_mapping="none", printed_section=" urina  tipo i "), "id": "b"},
            # A result without a section, from before sections were kept, stays on its own.
            {**saved("Glicose", name_mapping="none"), "id": "old"},
        ]
    )
    (other,) = view["groups"]
    listed = [
        (test["name"], test.get("printed_section"), [row["id"] for row in test["results"]])
        for test in other["tests"]
    ]
    assert listed == [
        ("Glicose", None, ["old"]),
        ("Glicose", "Material: soro", ["serum"]),
        ("Glicose", "URINA TIPO I", ["Glicose", "b"]),
    ]
    assert view["counts"]["tests"] == 3
    # A result with an exam is grouped by its exam whatever section it was printed under.
    view = panel_crosscheck.panels(
        [
            saved("Glucose", exam_key="urine_glucose", printed_section="URINA TIPO I"),
            {**saved("Glucose", exam_key="urine_glucose", printed_section="EAS"), "id": "x"},
        ]
    )
    (group,) = view["groups"]
    (test,) = group["tests"]
    assert len(test["results"]) == 2 and "printed_section" not in test


def test_drafts_and_results_from_unplaced_rows_never_take_a_key_from_their_name():
    from api import personal_clinical

    assert personal_clinical._result_key_of(saved("Glucose")) == "glucose"
    assert personal_clinical._result_key_of(saved("Glucose", name_mapping="none")) is None
    # An explicit key still wins.
    marked = saved("Glucose", name_mapping="none", exam_key="urine_glucose")
    assert personal_clinical._result_key_of(marked) == "urine_glucose"

    # A draft stored before the marker existed, on a page where this PC read blood glucose.
    old_draft = {
        "exam_key": None,
        "name": "Glucose",
        "value": "Negative",
        "unit": "",
        "source_page": 1,
        "source": "model",
        "outcome": "unrecognised",
    }
    entry = {
        "category": "lab",
        "_review": {"candidates": [local("glucose", "5.1", "mmol/L")]},
        "_model_drafts": [old_draft],
    }
    offered = personal_clinical._review_candidates(entry, set())
    assert [(row["source"], row["name"]) for row in offered] == [
        ("local", "Glucose"),
        ("model", "Glucose"),
    ]
    # The urine draft is neither hidden behind the blood row nor compared with it.
    assert offered[0].get("outcome") is None
