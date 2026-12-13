"""Values only the AI model read during a cross-check, offered as drafts for the owner.

Synthetic reports and a fake provider only: nothing here reads the checkout's `.env` or opens a
connection.
"""

import http.client
import json

import pytest
from test_clinical_crosscheck import LAB, PNG, READING, Provider, Workspace, completion, row
from test_personal_clinical import DOC_FIELDS, doc_metadata, request, review_of

from api import clinical_exams, openrouter_client
from api.personal_clinical import ClinicalStore


@pytest.fixture(autouse=True)
def no_network_and_no_real_configuration(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return Workspace(tmp_path, monkeypatch)


def review(workspace, document):
    return workspace.get(f"/documents/{document}/review")


def drafts(offered):
    return [entry for entry in offered["candidates"] if entry["source"] == "model"]


def index_of(offered, name, value):
    return next(
        index
        for index, entry in enumerate(offered["candidates"])
        if (entry["name"], entry["value"]) == (name, value)
    )


def approve(workspace, document, indices, day):
    path = f"/documents/{document}/review"
    return workspace.send("POST", path, data={"date": day, "indices": indices})


def with_range(entry, printed):
    return {**entry, "reference_range_as_printed": printed}


def test_drafts_are_offered_never_saved_and_become_owner_results_one_by_one(workspace):
    document = workspace.report()
    reading = [*READING[:4], with_range(READING[4], "0,5 a 1,5"), READING[5]]
    workspace.provider = Provider(completion(reading))
    result = workspace.crosscheck(document)[1]
    assert (result["imported"], result["pending"], result["model_pending"]) == (2, 3, 2)
    # Only the two values both readings agreed on were saved.
    saved = workspace.get("/status")["results"]
    assert {entry["name"] for entry in saved} == {"Ferritin", "Tissue transglutaminase IgA"}

    offered = review(workspace, document)
    creatinine, fructosamine = drafts(offered)
    assert creatinine["reference_range"] == "0,5 a 1,5" and creatinine["exam_key"] == "creatinine"
    assert fructosamine["exam_key"] is None and "reference_range" not in fructosamine
    assert creatinine["date"] == fructosamine["date"] == DOC_FIELDS["date"]
    assert offered["pending_count"] == 5

    # The owner approves one draft at a time, under the date it is offered with.
    first = index_of(offered, "Creatinine", "1,3")
    other_day = "2011-01-01"
    assert approve(workspace, document, [first], other_day)[0] == 422
    assert approve(workspace, document, [first], DOC_FIELDS["date"]) == (200, {"saved": 1})
    assert approve(workspace, document, [first], DOC_FIELDS["date"]) == (200, {"saved": 0})
    second = index_of(offered, "Frutosamina", "333")
    assert approve(workspace, document, [second], DOC_FIELDS["date"]) == (200, {"saved": 1})

    results = {entry["name"]: entry for entry in workspace.get("/status")["results"]}
    assert results["Creatinine"]["verification"] == "owner"
    assert results["Creatinine"]["reference_range"] == "0,5 a 1,5"
    assert results["Creatinine"]["exam_key"] == "creatinine"
    # A name with no known exam is saved as an "other" result, like one the owner typed in.
    assert results["Frutosamina"]["verification"] == "owner"
    assert "exam_key" not in results["Frutosamina"] and "source" not in results["Frutosamina"]
    assert results["Frutosamina"]["date"] == DOC_FIELDS["date"]
    view = workspace.get("/panels")
    other = next(group for group in view["groups"] if group["key"] == "other")
    assert [test["name"] for test in other["tests"]] == ["Frutosamina"]

    offered = review(workspace, document)
    assert [entry["approved"] for entry in drafts(offered)] == [True, True]
    assert offered["pending_count"] == 3
    summary = workspace.get("/status")["documents"][0]
    assert (summary["candidate_count"], summary["model_draft_count"]) == (5, 2)
    assert summary["pending_count"] == 3


@pytest.mark.parametrize(
    ("printed", "status", "offered_date"),
    [
        ("13/02/2011", "agreed", "2011-02-13"),
        (None, "local_only", "2011-02-13"),
        ("14/02/2011", "mismatch", None),
    ],
)
def test_drafts_are_never_saved_automatically_whatever_the_date(
    workspace, printed, status, offered_date
):
    # An undated document: the draft's date comes from the cross-check, if it may.
    document = workspace.report(date=None)
    reading = [{**entry, "collection_date_as_printed": printed} for entry in READING]
    workspace.provider = Provider(completion(reading))
    result = workspace.crosscheck(document)[1]
    assert result["date"]["status"] == status and result["model_pending"] == 2
    names = {entry["name"] for entry in workspace.get("/status")["results"]}
    assert not names & {"Creatinine", "Frutosamina"}
    offered = drafts(review(workspace, document))
    assert [entry["date"] for entry in offered] == [offered_date] * 2
    assert not any(entry["approved"] for entry in offered)


def test_an_undated_draft_needs_the_owner_to_give_a_date(workspace):
    text = LAB.replace("Data da coleta: 13/02/2011\n", "")
    document = workspace.report(text, date=None)
    workspace.provider = Provider(
        completion([row("Creatinina", "1,3", "mg/dL", printed_date=None)])
    )
    result = workspace.crosscheck(document)[1]
    assert (result["date"]["status"], result["imported"]) == ("missing", 0)
    offered = review(workspace, document)
    (draft,) = drafts(offered)
    assert draft["date"] is None
    index = offered["candidates"].index(draft)
    path = f"/documents/{document}/review"
    assert workspace.send("POST", path, data={"indices": [index]})[0] == 422
    assert workspace.send("POST", path, data={"date": None, "indices": [index]})[0] == 422
    assert approve(workspace, document, [index], "2011-02-10") == (200, {"saved": 1})
    (saved,) = workspace.get("/status")["results"]
    assert (saved["date"], saved["verification"]) == ("2011-02-10", "owner")


def test_running_it_again_replaces_unapproved_drafts_and_keeps_approved_ones(workspace):
    document = workspace.report()
    workspace.crosscheck(document)
    offered = review(workspace, document)
    assert [(entry["name"], entry["value"]) for entry in drafts(offered)] == [
        ("Creatinine", "1,3"),
        ("Frutosamina", "333"),
    ]
    first = index_of(offered, "Creatinine", "1,3")
    assert approve(workspace, document, [first], DOC_FIELDS["date"]) == (200, {"saved": 1})
    saved = workspace.get("/status")["results"]

    second = [
        *READING[:4],
        row("Creatinina", "1,1", "mg/dL"),
        row("Frutosamina", "366", "µmol/L"),
        row("Synthetic marker", "7", "U/L"),
    ]
    workspace.provider = Provider(completion(second))
    for _ in range(2):
        result = workspace.crosscheck(document)[1]
        listed = [
            (entry["name"], entry["value"], entry["approved"])
            for entry in drafts(review(workspace, document))
        ]
        # The approved draft stays; the unapproved ones are this run's, each listed once.
        assert listed == [
            ("Creatinine", "1,3", True),
            ("Creatinine", "1,1", False),
            ("Frutosamina", "366", False),
            ("Synthetic marker", "7", False),
        ]
        assert result["model_pending"] == 3
    # A run that no longer reads the approved value still lists it, and saves nothing new.
    workspace.provider = Provider(completion(READING[:4]))
    assert workspace.crosscheck(document)[1]["model_pending"] == 0
    listed = [(entry["value"], entry["approved"]) for entry in drafts(review(workspace, document))]
    assert listed == [("1,3", True)]
    assert workspace.get("/status")["results"] == saved


def refresh(workspace, monkeypatch, text):
    """Re-read the stored report with a newer extractor version."""
    monkeypatch.setattr(clinical_exams, "EXTRACTOR_VERSION", clinical_exams.EXTRACTOR_VERSION + 1)
    store = ClinicalStore(workspace.home)
    outcome = store.refresh_reviews(inspect=lambda raw, *, private_directory: review_of(text))
    assert outcome["refreshed"] == 1


@pytest.mark.parametrize(
    ("printed", "outcome"),
    [("Creatinina 1,3 mg/dL\n", "agree"), ("Creatinina 1,1 mg/dL\n", "value_mismatch")],
)
def test_a_refresh_keeps_drafts_unless_this_pc_now_reads_the_value(
    workspace, monkeypatch, printed, outcome
):
    document = workspace.report()
    workspace.crosscheck(document)
    assert len(drafts(review(workspace, document))) == 2
    refresh(workspace, monkeypatch, LAB)
    # A refreshed review that still does not read the value keeps the drafts.
    assert len(drafts(review(workspace, document))) == 2

    refresh(workspace, monkeypatch, LAB + printed)
    offered = review(workspace, document)
    # The local row wins and is compared again with what the model read.
    assert [entry["name"] for entry in drafts(offered)] == ["Frutosamina"]
    creatinine = next(entry for entry in offered["candidates"] if entry["exam_key"] == "creatinine")
    assert (creatinine["source"], creatinine["outcome"]) == ("local", outcome)
    assert offered["pending_count"] == 5
    assert workspace.get("/status")["documents"][0]["model_draft_count"] == 1


def test_an_approved_draft_this_pc_now_reads_is_listed_once(workspace, monkeypatch):
    document = workspace.report()
    workspace.crosscheck(document)
    offered = review(workspace, document)
    first = index_of(offered, "Creatinine", "1,3")
    assert approve(workspace, document, [first], DOC_FIELDS["date"]) == (200, {"saved": 1})
    refresh(workspace, monkeypatch, LAB + "Creatinina 1,3 mg/dL\n")
    offered = review(workspace, document)
    listed = [entry for entry in offered["candidates"] if entry["exam_key"] == "creatinine"]
    assert [(entry["source"], entry["approved"]) for entry in listed] == [("local", True)]
    assert listed[0]["outcome"] == "agree"
    # Approving the local row, under its printed collection date, saves nothing twice.
    index = offered["candidates"].index(listed[0])
    assert approve(workspace, document, [index], "2011-02-13") == (200, {"saved": 0})


def test_drafts_follow_the_category_and_a_corrected_document_date(workspace):
    document = workspace.report()
    workspace.crosscheck(document)
    path = f"/documents/{document}"
    assert workspace.send("PATCH", path, data={"category": "lab", "date": "2011-02-13"})[0] == 200
    assert {entry["date"] for entry in drafts(review(workspace, document))} == {"2011-02-13"}
    # Filed as something else, the document offers nothing to approve.
    moved = workspace.send("PATCH", path, data={"category": "other", "date": "2011-02-13"})[1]
    assert moved["pending_count"] == 0 and moved["model_draft_count"] == 0
    assert review(workspace, document)["candidates"] == []


def test_a_saved_image_offers_what_only_the_model_read(workspace):
    fields = {**DOC_FIELDS, "filename": "synthetic.png"}
    created = request(
        workspace.app,
        "POST",
        "/v1/clinical/documents",
        data=PNG,
        headers={"content-type": "image/png", "x-clinical-metadata": doc_metadata(fields)},
    )
    assert created[0] == 201
    document = json.loads(created[2])["id"]
    result = workspace.crosscheck(document)[1]
    assert (result["imported"], result["pending"], result["model_pending"]) == (0, 0, 6)
    summary = next(
        entry for entry in workspace.get("/status")["documents"] if entry["id"] == document
    )
    assert (summary["candidate_count"], summary["model_draft_count"]) == (0, 6)
    assert summary["pending_count"] == 6 and "extraction" not in summary
    assert workspace.get("/status")["results"] == []


MIXED = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "URINA TIPO I\n"
    "Proteínas: Negativo\n"
    "Glicose: Negativo\n"
    "\n"
    "Material: soro\n"
    "Glicose 88 mg/dL\n"
    "Hemoglobina 14,4 g/dL\n"
)


def placed(name, value, unit="", section=None):
    return {**row(name, value, unit), "section_as_printed": section}


def test_an_unplaced_urine_name_is_never_saved_or_shown_as_the_blood_test(workspace):
    # The model gives no section: on this page "Hemoglobina Negativo" and "Glicose 88" could
    # each sit in the urine part or the serum part, so neither names an exam.
    document = workspace.report(MIXED)
    workspace.provider = Provider(
        completion([row("Hemoglobina", "Negativo"), row("Glicose", "88", "mg/dL")])
    )
    workspace.crosscheck(document)
    offered = review(workspace, document)
    unplaced = drafts(offered)
    assert [(entry["name"], entry["exam_key"]) for entry in unplaced] == [
        ("Hemoglobina", None),
        ("Glicose", None),
    ]
    assert {entry["name_mapping"] for entry in unplaced} == {"none"}
    # Regression: the "Glicose" draft was taken for the local blood glucose row and hidden.
    glucose = next(entry for entry in offered["candidates"] if entry["exam_key"] == "glucose")
    assert glucose["outcome"] == "local_only"

    index = index_of(offered, "Hemoglobina", "Negativo")
    assert approve(workspace, document, [index], DOC_FIELDS["date"]) == (200, {"saved": 1})
    (saved,) = workspace.get("/status")["results"]
    assert saved["name"] == "Hemoglobina" and saved["name_mapping"] == "none"
    assert "exam_key" not in saved
    # Regression: the saved "Hemoglobina Negativo" joined the blood haemoglobin results.
    view = workspace.get("/panels")
    assert [group["key"] for group in view["groups"]] == ["other"]
    (test,) = view["groups"][0]["tests"]
    assert (test["exam_key"], test["name"]) == (None, "Hemoglobina")


def test_printed_sections_place_rows_and_recover_agreement_on_a_mixed_page(workspace):
    document = workspace.report(MIXED)
    workspace.provider = Provider(
        completion(
            [
                placed("Proteínas", "Negativo", section="URINA TIPO I"),
                placed("Glicose", "Negativo", section="URINA TIPO I"),
                placed("Hemoglobina", "Negativo", section="URINA TIPO I > Exame químico"),
                placed("Glicose", "88", "mg/dL", section="Material: soro"),
                placed("Hemoglobina", "14,4", "g/dL", section="Material: soro"),
            ]
        )
    )
    result = workspace.crosscheck(document)[1]
    by_key = {item["exam_key"]: item["outcome"] for item in result["items"]}
    assert by_key == {
        "urine_protein": "agree",
        "urine_glucose": "agree",
        "glucose": "agree",
        "haemoglobin": "agree",
        "urine_blood": "model_only",
    }
    assert result["imported"] == 4 and result["unrecognised"] == []
    (draft,) = drafts(review(workspace, document))
    assert (draft["exam_key"], draft["printed_name"]) == ("urine_blood", "Hemoglobina")
    assert draft["printed_section"] == "URINA TIPO I > Exame químico"
    assert "name_mapping" not in draft


def test_a_saved_ai_draft_keeps_its_printed_name_and_section(workspace):
    document = workspace.report(MIXED)
    workspace.provider = Provider(
        completion(
            [
                placed("Hemoglobina", "Negativo", section="URINA TIPO I > Exame químico"),
                # Under a stool heading a bare urine name names nothing.
                placed("Glicose", "Negativo", section="Parasitológico de fezes"),
            ]
        )
    )
    workspace.crosscheck(document)
    offered = review(workspace, document)
    indices = [
        index_of(offered, "Urine blood", "Negativo"),
        index_of(offered, "Glicose", "Negativo"),
    ]
    assert approve(workspace, document, indices, DOC_FIELDS["date"]) == (200, {"saved": 2})
    results = {entry["name"]: entry for entry in workspace.get("/status")["results"]}
    blood = results["Urine blood"]
    assert (blood["exam_key"], blood["printed_name"]) == ("urine_blood", "Hemoglobina")
    assert blood["printed_section"] == "URINA TIPO I > Exame químico"
    stool = results["Glicose"]
    assert stool["printed_name"] == "Glicose"
    assert stool["printed_section"] == "Parasitológico de fezes"
    assert stool["name_mapping"] == "none" and "exam_key" not in stool
    view = workspace.get("/panels")
    other = next(group for group in view["groups"] if group["key"] == "other")
    assert [(test["name"], test["printed_section"]) for test in other["tests"]] == [
        ("Glicose", "Parasitológico de fezes")
    ]


def test_a_draft_stored_before_printed_names_must_be_checked_again(workspace):
    # Regression: drafts placed by the earlier, section-blind mapping could be accepted.
    document = workspace.report(MIXED)
    store = ClinicalStore(workspace.home)
    date = {"status": "local_only", "local": "2011-02-13", "model": [], "used": None}
    record = {"items": [], "pages_sent": [1], "unrecognised": [], "date": date}
    old_draft = {
        # The earlier mapping read a bare urine "Leucócitos" as the blood count.
        "exam_key": "white_blood_cells",
        "name": clinical_exams.exam_label("white_blood_cells"),
        "value": "Negativo",
        "unit": "",
        "source_page": 1,
        "source": "model",
        "outcome": "model_only",
    }
    store.record_crosscheck(document, record, None, [old_draft])
    offered = review(workspace, document)
    (draft,) = drafts(offered)
    assert draft["stale"] is True and draft["approved"] is False
    assert all("stale" not in entry for entry in offered["candidates"] if entry is not draft)
    index = offered["candidates"].index(draft)
    local = next(i for i, entry in enumerate(offered["candidates"]) if entry["source"] == "local")
    for selection in ([index], [local, index]):
        code, body = approve(workspace, document, selection, DOC_FIELDS["date"])
        assert code == 409 and "Run the cross-check again" in body["detail"]
    assert workspace.get("/status")["results"] == []

    # A new cross-check replaces it with a draft that is placed again and may be accepted.
    workspace.provider = Provider(
        completion([placed("Leucócitos", "Negativo", section="URINA TIPO I > Exame químico")])
    )
    workspace.crosscheck(document)
    offered = review(workspace, document)
    assert all("stale" not in entry for entry in offered["candidates"])
    (draft,) = drafts(offered)
    assert (draft["exam_key"], draft["printed_name"]) == ("urine_leucocyte_esterase", "Leucócitos")
    index = offered["candidates"].index(draft)
    assert approve(workspace, document, [index], DOC_FIELDS["date"]) == (200, {"saved": 1})


def test_a_store_written_before_drafts_existed_reads_unchanged(workspace):
    document = workspace.report()
    store = ClinicalStore(workspace.home)
    candidate = review(workspace, document)["candidates"][0]
    reading = {"value": candidate["value"], "unit": candidate["unit"]}
    item = {
        "exam_key": candidate["exam_key"],
        "name": candidate["name"],
        "page": 1,
        "outcome": "agree",
        "local": reading,
        "model": reading,
        "duplicate": False,
    }
    date = {"status": "local_only", "local": "2011-02-13", "model": [], "used": None}
    record = {"items": [item], "pages_sent": [1], "unrecognised": [], "date": date}
    # The earlier three-argument call records no drafts and changes nothing else.
    stored = store.record_crosscheck(document, record, None)
    assert stored["model_pending"] == 0 and stored["imported"] == 0
    assert drafts(review(workspace, document)) == []
