"""OCR-AGREE-12: independent acceptance of the scanned-PDF agreement mode (OCR_AGREEMENT.md).

Route-level checks on the integrated tree: the 4.3 states, the by-hand 409, the strict scan rule
field by field, the "Stop all sharing" 403s, the `review-changed` 409 and the rollback (14).
Everything is synthetic. The AI model is a fake transport, the OCR service a fake connection
and the cross-check configuration a temporary file; nothing opens a network connection.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
from datetime import date

import pytest
from test_clinical_crosscheck import (
    KEY,
    PNG,
    SHARING_OFF,
    SHARING_ON,
    Provider,
    Renderer,
    Workspace,
    changing_review,
    completion,
    outcomes,
    shared_workspace,
    strict_row,
)
from test_ocr_dispatch import _OCR_PAGE, _RENDER_URL, _engine, _no_local_tools, _Service, _text
from test_personal_clinical import PDF, review_of, upload

from api import (
    clinical_exams,
    exam_plan_routes,
    ocr_service,
    openrouter_client,
    panel_crosscheck,
)
from api.openrouter_client import Response
from api.personal_clinical import (
    BY_HAND_ALREADY_ENTERED,
    BY_HAND_KEY_TAKEN,
    BY_HAND_LINK_MISSING,
    BY_HAND_NAME_MISMATCH,
    BY_HAND_REFUSAL,
    REVIEW_CHANGED_DETAIL,
    ClinicalStore,
)

HIDDEN = {"value", "unit", "reference_range", "printed_flag"}


@pytest.fixture(autouse=True)
def no_network(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)
    # Every test chooses its own engine; none inherits one from the shell.
    for name in ("PHI_OCR_ENGINE", "PHI_OCR_URL", "PHI_RUNTIME", "PHI_OCR_RENDER_URL"):
        monkeypatch.delenv(name, raising=False)
    # In container mode the key comes only from the lab key file: a synthetic one here.
    key_file = tmp_path / "synthetic-lab-key"
    key_file.write_text(KEY, encoding="utf-8")
    monkeypatch.setenv(openrouter_client.LAB_KEY_PATH_VARIABLE, str(key_file))


@pytest.fixture
def ws(tmp_path, monkeypatch):
    return Workspace(tmp_path, monkeypatch)


@pytest.fixture
def fresh_latch(monkeypatch):
    from api.research import share_switch

    latch = share_switch.StopLatch()
    monkeypatch.setattr(share_switch, "LATCH", latch)
    return latch


# --------------------------------------------------------------------------- fixtures

# A synthetic scanned report: one line per field the strict rule compares (3.2).
STRICT_TEXT = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "Ferritina 222 ng/mL  [22 a 444]\n"
    "TSH: 3,3 mUI/L\n"
    "Glicose 88 mg/dL\n"
    "Zinco: 111,0 µg/dL\n"
    "Creatinina: 0,9 mg/dL  [0,7 a 1,3]\n"
    "Sódio: 140 mEq/L  [135 a 145]\n"
    "Potássio: 5,4 mEq/L\n"
    "Ureia: 60 mg/dL\n"
    "Hemoglobina glicada: 0 %\n"
    "Ácido úrico: 13,2 mg/dL  [2,5 a 7,0]\n"
)


def strict_candidates(candidates):
    by_key = {row["exam_key"]: row for row in candidates}
    by_key["glucose"]["value"] = "5500"  # against the model's "5,500" (F1)
    by_key["urea"]["printed_flag"] = "H"  # against the model's "h": case is kept
    by_key["uric_acid"]["printed_flag"] = "H"  # the same flag in both readings


def tesseract_review(text=STRICT_TEXT, change=strict_candidates, read=1, total=1):
    review = review_of(
        text, method="ocr", ocr_engine="tesseract", ocr_pages_read=read, ocr_pages_total=total
    )
    if change:
        change(review["candidates"])
    return review


def upload_review(ws, review, content=PDF):
    ws.monkeypatch.setattr(
        "api.clinical_exams.inspect_pdf",
        lambda raw, *, private_directory: copy.deepcopy(review),
    )
    code, record = upload(ws.app, content)
    assert code == 201
    return record["id"]


# The AI model's reading of the same page, and the outcome each row must give (3.2, 3.3, 3.4).
STRICT_READING = [
    strict_row("Ferritina", "222", "ng/mL", reference="22 a 444"),
    strict_row("TSH", "33", "mUI/L"),
    strict_row("Glicose", "5,500", "mg/dL"),
    strict_row("Zinco", "111,0", "mg/dL"),
    strict_row("Creatinina", "0,9", "mg/dL"),
    strict_row("Sódio", "140", "mEq/L", reference="135-145"),
    strict_row("Potássio", "5,4", "mEq/L", flag="H"),
    strict_row("Ureia", "60", "mg/dL", flag="h"),
    strict_row("Hemoglobina glicada", "0", "%"),
    strict_row("Ácido úrico", "13.2", "mg/dL", reference="2,5 a 7,0", flag="H"),
]
EXPECTED = [
    ("ferritin", "agree", True),
    ("tsh", "value_mismatch", False),  # decimal dropped
    ("glucose", "value_mismatch", False),  # 5500 against 5,500
    ("zinc", "unit_mismatch", False),  # µg/dL against mg/dL
    ("creatinine", "range_mismatch", False),  # one range absent
    ("sodium", "range_mismatch", False),  # connector differs
    ("potassium", "flag_mismatch", False),  # one flag absent
    ("urea", "flag_mismatch", False),  # H against h
    ("a1c", "agree", True),  # a zero agrees with a zero
    ("uric_acid", "agree", True),  # one mark, one digit: a decimal mark either way
]


def local_rows(review):
    return [entry for entry in review["candidates"] if entry["source"] == "local"]


def by_hand_indices(review):
    return [index for index, entry in enumerate(review["candidates"]) if entry.get("by_hand")]


def approve(ws, document, indices, date="2011-02-13"):
    return ws.send("POST", f"/documents/{document}/review", data={"date": date, "indices": indices})


def assert_by_hand_refused(ws, document):
    """Every by-hand index, alone and together, is refused with the signed-off text."""
    review = ws.get(f"/documents/{document}/review")
    hand = by_hand_indices(review)
    assert hand, "no by-hand rows to try"
    before = ws.get("/status")["results"]
    for indices in [[index] for index in hand] + [hand]:
        assert approve(ws, document, indices) == (409, {"detail": BY_HAND_REFUSAL})
    assert ws.get("/status")["results"] == before
    return review


# --------------------------------------------------------------------------- 4.3 states


def test_state_none_a_scanned_pdf_offers_nothing_and_the_check_only_drafts(ws, monkeypatch):
    """4.3 row 1: `PHI_OCR_ENGINE=none`, the rollback state, through the real dispatch."""
    _engine(
        monkeypatch, engine="none", runtime="container", url="http://ocr:8080", render=_RENDER_URL
    )
    service = _Service(
        {
            "text": _text([""]),
            "ocr": {"format": ocr_service.FORMAT, "text": _OCR_PAGE, "pages_read": 1},
        }
    )
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    code, record = upload(ws.app, PDF)
    assert code == 201
    document = record["id"]
    # OCR was never asked; nothing is listed, nothing is pre-filled.
    assert [target.split("?")[0] for target, _ in service.requests] == ["/v1/text"]
    review = ws.get(f"/documents/{document}/review")
    assert review["candidates"] == [] and review.get("method") != "ocr"
    assert review["agreement_rule"] == "value-unit" and review["by_hand_required"] is False
    # The optional AI check gives AI drafts only; none is saved automatically.
    ws.provider = Provider(completion([strict_row("Ferritina", "222", "ng/mL")]))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["imported"] == 0
    assert outcomes(result["items"]) == [("ferritin", "model_only", False)]
    assert ws.get("/status")["results"] == []
    (draft,) = ws.get(f"/documents/{document}/review")["candidates"]
    assert draft["source"] == "model" and draft["value"] == "222" and "by_hand" not in draft


def test_state_off_tesseract_without_a_check_lists_tests_with_no_values(ws, monkeypatch):
    """4.3 row 2 through the real dispatch: tests and pages only, nothing saved or pre-filled."""
    _engine(
        monkeypatch,
        engine="tesseract",
        runtime="container",
        url="http://ocr:8080",
        render=_RENDER_URL,
    )
    service = _Service(
        {
            "text": _text(["", "", ""]),
            "ocr": {
                "format": ocr_service.FORMAT,
                "text": _OCR_PAGE,
                "pages_read": 1,
                "pages_total": 3,
            },
        }
    )
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    code, record = upload(ws.app, PDF)
    assert code == 201
    document = record["id"]
    review = ws.get(f"/documents/{document}/review")
    assert (review["method"], review["ocr_engine"]) == ("ocr", "tesseract")
    assert (review["ocr_pages_read"], review["ocr_pages_total"]) == (1, 3)
    assert review["agreement_rule"] == "scan-strict" and review["by_hand_required"] is True
    assert review["crosscheck"] is None
    (row,) = review["candidates"]
    assert row["by_hand"] is True and row["exam_key"] == "ferritin" and row["source_page"] == 1
    assert not HIDDEN & set(row)
    assert ws.get("/status")["results"] == []
    # Refused before any check as well.
    assert_by_hand_refused(ws, document)


def test_state_run_saves_only_rows_that_agree_on_every_field(ws):
    """4.3 row 3 and the strict rule (3.2-3.4): value, unit, range and flag must all agree."""
    document = upload_review(ws, tesseract_review())
    ws.provider = Provider(completion(STRICT_READING))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["agreement_rule"] == "scan-strict"
    assert result["by_hand_required"] is True
    assert outcomes(result["items"]) == EXPECTED
    assert result["date"]["status"] == "agreed" and result["imported"] == 3
    counts = result["counts"]
    assert (counts["agree"], counts["value_mismatch"], counts["unit_mismatch"]) == (3, 2, 1)
    assert (counts["range_mismatch"], counts["flag_mismatch"]) == (2, 2)
    assert counts["local_only"] == counts["model_only"] == counts["unrecognised"] == 0
    # Each compared item carries both readings' range and flag (5.3).
    items = {item["exam_key"]: item for item in result["items"]}
    assert items["potassium"]["local"]["flag"] is None
    assert items["potassium"]["model"]["flag"] == "H"
    assert items["sodium"]["local"]["reference"] == "135 a 145"
    assert items["sodium"]["model"]["reference"] == "135-145"

    saved = {entry["exam_key"]: entry for entry in ws.get("/status")["results"]}
    assert set(saved) == {"ferritin", "a1c", "uric_acid"}
    assert {entry["verification"] for entry in saved.values()} == {"machine-checked"}
    assert {entry["agreement"] for entry in saved.values()} == {"scan-strict"}
    # A zero is saved as zero, never as missing.
    assert saved["a1c"]["value"] == "0"
    assert saved["uric_acid"]["value"] == "13,2"
    assert saved["uric_acid"].get("printed_flag") == "H"
    assert saved["ferritin"]["reference_range"] == "22 a 444"

    review = ws.get(f"/documents/{document}/review")
    by_outcome = {entry["exam_key"]: entry for entry in local_rows(review)}
    for key, outcome, was_saved in EXPECTED:
        entry = by_outcome[key]
        assert entry["outcome"] == outcome, key
        if was_saved:
            assert entry["approved"] is True and "by_hand" not in entry, key
        else:
            # By hand: no value read on this PC is offered (4.1), the reason stays (B5).
            assert entry["by_hand"] is True and not HIDDEN & set(entry), key
    assert_by_hand_refused(ws, document)
    # A crafted request mixing an already saved row with a by-hand row is refused too.
    keys = [entry.get("exam_key") for entry in review["candidates"]]
    mixed = [keys.index("ferritin"), keys.index("tsh")]
    assert approve(ws, document, mixed) == (409, {"detail": BY_HAND_REFUSAL})


def test_a_collection_date_the_readings_disagree_on_saves_nothing(ws):
    """3.2 row 6: every field agrees but the printed date differs: every row goes by hand."""
    document = upload_review(ws, tesseract_review())
    reading = [{**row, "collection_date_as_printed": "14/02/2011"} for row in STRICT_READING]
    ws.provider = Provider(completion(reading))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["date"]["status"] == "mismatch"
    assert result["imported"] == 0 and all(item["date_mismatch"] for item in result["items"])
    assert not any(item["saved"] for item in result["items"])
    assert ws.get("/status")["results"] == []
    review = assert_by_hand_refused(ws, document)
    rows = {entry["exam_key"]: entry for entry in local_rows(review)}
    # The rows both readings agreed on stay by hand; their only reason is the date.
    assert rows["ferritin"]["by_hand"] is True and rows["ferritin"]["outcome"] == "agree"


def test_a_missing_value_is_never_agreed_with_a_zero_or_saved(ws):
    review = tesseract_review(
        "Laudo laboratorial\nData da coleta: 13/02/2011\nHemoglobina glicada: 0 %\n"
        "Ferritina 222 ng/mL\n",
        change=None,
    )
    document = upload_review(ws, review)
    reading = [strict_row("Hemoglobina glicada", "", "%"), strict_row("Ferritina", "222", "ng/mL")]
    ws.provider = Provider(completion(reading))
    result = ws.crosscheck(document)[1]
    assert outcomes(result["items"]) == [
        ("a1c", "local_only", False),
        ("ferritin", "agree", True),
    ]
    assert [entry["exam_key"] for entry in ws.get("/status")["results"]] == ["ferritin"]


@pytest.mark.parametrize(
    ("setup", "status", "detail", "sent"),
    [
        ("provider-5xx", 502, "provider-error", True),
        ("invalid-json", 502, "provider-invalid-response", True),
        ("timeout", 502, "provider-timeout", True),
        ("render", 502, "render-failed", False),
        ("not-configured", 503, "Cross-check is not set up", False),
    ],
)
def test_state_check_failed_saves_nothing_and_keeps_the_by_hand_list(
    ws, monkeypatch, setup, status, detail, sent
):
    """4.3 row 4: the existing error, nothing saved, the by-hand list stays."""
    document = upload_review(ws, tesseract_review())
    if setup == "provider-5xx":
        ws.provider = Provider(Response(503, b""))
    elif setup == "invalid-json":
        ws.provider = Provider(completion("not json"))
    elif setup == "timeout":
        ws.provider = Provider(TimeoutError("synthetic"))
    elif setup == "render":
        ws.renderer = Renderer(available=False)
    else:
        ws.configure(key="")
    code, body = ws.crosscheck(document)
    assert (code, body) == (status, {"detail": detail})
    assert ws.get("/status")["results"] == []
    review = ws.get(f"/documents/{document}/review")
    assert review["crosscheck"] is None and review["by_hand_required"] is True
    assert all(entry["by_hand"] and not HIDDEN & set(entry) for entry in review["candidates"])
    sends = ws.get("/egress")["sends"]
    if sent:
        (send,) = sends
        assert send["status"] not in {"started", "completed"} and "counts" not in send
        assert send["page_sha256"] == [hashlib.sha256(PNG).hexdigest()]
    else:
        assert sends == [] and ws.provider.requests == []
    assert_by_hand_refused(ws, document)


def test_state_ocr_service_down_gives_the_manual_finding(ws, monkeypatch):
    """4.3 row 5: the existing `ocr-unavailable` finding; nothing is listed or pre-filled."""
    _engine(
        monkeypatch,
        engine="tesseract",
        runtime="container",
        url="http://ocr:8080",
        render=_RENDER_URL,
    )
    monkeypatch.setattr(
        ocr_service, "_connection", _Service({"connect": ConnectionRefusedError("synthetic")})
    )
    _no_local_tools(monkeypatch)
    code, record = upload(ws.app, PDF)
    assert code == 201
    review = ws.get(f"/documents/{record['id']}/review")
    assert (review["extraction"], review["reason"]) == ("manual", "ocr-unavailable")
    assert review["candidates"] == [] and review["by_hand_required"] is False


def test_state_pages_cut_short_rows_on_unread_pages_are_only_ai_drafts(ws):
    """4.3 row 6: Tesseract read page 1 of 2; a value on page 2 is an AI draft, never saved."""
    review = tesseract_review(
        "Laudo laboratorial\nData da coleta: 13/02/2011\nFerritina 222 ng/mL  [22 a 444]\n",
        change=None,
        read=1,
        total=2,
    )
    document = upload_review(ws, review)
    ws.renderer = Renderer(pages=(1, 2))
    ws.provider = Provider(
        completion(
            [
                strict_row("Ferritina", "222", "ng/mL", reference="22 a 444"),
                strict_row("Creatinina", "0,9", "mg/dL", reference="0,7 a 1,3", flag="H", page=2),
            ]
        )
    )
    result = ws.crosscheck(document)[1]
    assert outcomes(result["items"]) == [
        ("ferritin", "agree", True),
        ("creatinine", "model_only", False),
    ]
    assert result["pages_sent"] == [1, 2]
    assert [entry["exam_key"] for entry in ws.get("/status")["results"]] == ["ferritin"]
    review = ws.get(f"/documents/{document}/review")
    assert (review["ocr_pages_read"], review["ocr_pages_total"]) == (1, 2)
    (draft,) = [entry for entry in review["candidates"] if entry["source"] == "model"]
    assert (draft["exam_key"], draft["source_page"], draft["printed_flag"]) == (
        "creatinine",
        2,
        "H",
    )
    assert draft["approved"] is False


# --------------------------------------------------------------------------- sharing and changes


def test_sharing_stopped_before_the_send_on_a_scanned_report(ws, fresh_latch):
    document = upload_review(ws, tesseract_review())
    fresh_latch.stop()
    assert ws.crosscheck(document) == (403, {"detail": "sharing_stopped"})
    assert ws.renderer.calls == [] and ws.provider.requests == []
    assert ws.get("/egress") == {"sends": []}
    review = ws.get(f"/documents/{document}/review")
    assert review["crosscheck"] is None and review["by_hand_required"] is True
    assert ws.get("/status")["results"] == []


def test_sharing_stopped_during_the_check_of_a_scanned_report(ws, fresh_latch):
    store = shared_workspace(ws, SHARING_ON)
    document = upload_review(ws, tesseract_review())

    def first_then_stop(sent):
        store.state = SHARING_OFF
        return Response(503, b"")

    ws.provider = Provider(first_then_stop, completion(STRICT_READING))
    assert ws.crosscheck(document) == (403, {"detail": "sharing_stopped_during"})
    assert len(ws.provider.requests) == 1
    (send,) = ws.get("/egress")["sends"]
    assert (send["status"], send["requests"]) == ("sharing-stopped", 1)
    assert send["page_sha256"] == [hashlib.sha256(PNG).hexdigest()]
    assert ws.get("/status")["results"] == []
    review = ws.get(f"/documents/{document}/review")
    assert review["crosscheck"] is None and review["by_hand_required"] is True
    assert_by_hand_refused(ws, document)


def test_review_changed_while_the_check_ran_answers_409_through_the_route(
    ws, monkeypatch, fresh_latch
):
    store = shared_workspace(ws, SHARING_ON)
    document = upload_review(ws, tesseract_review())
    ws.provider = Provider(completion(STRICT_READING))
    changing_review(ws, monkeypatch, store, lambda review: review.update(method="text"))
    assert ws.crosscheck(document) == (409, {"detail": REVIEW_CHANGED_DETAIL})
    (send,) = ws.get("/egress")["sends"]
    assert (send["status"], send["requests"]) == ("review-changed", 1)
    assert "counts" not in send
    assert ws.get("/status")["results"] == []
    assert ws.get(f"/documents/{document}/review")["crosscheck"] is None


# --------------------------------------------------------------------------- rollback (14)


def _rolled_back(monkeypatch):
    """Section 14: the engine back to `none`, as the container would read it."""
    _engine(monkeypatch, engine="none", runtime="container", url="http://ocr:8080")
    assert clinical_exams.ocr_engine() == "none"
    service = _Service({"text": _text([""]), "ocr": {"format": ocr_service.FORMAT}})
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    return service


def test_rollback_keeps_the_stored_rule_and_by_hand_rows_stay_refused(ws, monkeypatch):
    document = upload_review(ws, tesseract_review())
    ws.provider = Provider(completion(STRICT_READING))
    assert ws.crosscheck(document)[0] == 200
    before_results = ws.get("/status")["results"]
    before_review = ws.get(f"/documents/{document}/review")

    service = _rolled_back(monkeypatch)
    monkeypatch.setattr(clinical_exams, "inspect_pdf", _real_inspect_pdf)
    # The start-up refresh does not re-read a current review, so nothing changes.
    counts = ClinicalStore(ws.home).refresh_reviews()
    assert counts["current"] == 1 and counts["kept"] == counts["refreshed"] == 0
    # Uploading the same file again keeps the stored review too.
    code, record = upload(ws.app, PDF)
    assert code in {200, 201} and record["id"] == document
    assert all(not target.startswith("/v1/ocr") for target, _ in service.requests)

    after = ws.get(f"/documents/{document}/review")
    assert after["agreement_rule"] == "scan-strict" and after["by_hand_required"] is True
    assert after["candidates"] == before_review["candidates"]
    assert after["crosscheck"]["agreement_rule"] == "scan-strict"
    assert ws.get("/status")["results"] == before_results
    assert {entry["agreement"] for entry in before_results} == {"scan-strict"}
    assert_by_hand_refused(ws, document)

    # A check run again after the rollback still judges the stored review under scan-strict.
    ws.provider = Provider(completion(STRICT_READING))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["agreement_rule"] == "scan-strict"
    assert result["by_hand_required"] is True and result["imported"] == 0
    assert outcomes(result["items"]) == EXPECTED
    assert_by_hand_refused(ws, document)


@pytest.mark.parametrize("text_layer", [[""], ["Laudo laboratorial digitalizado"]])
def test_rollback_with_an_older_extractor_review_never_offers_a_tesseract_value(
    ws, monkeypatch, text_layer
):
    """A stored Tesseract review from an older extractor is re-read on start-up after the
    rollback. Whatever replaces it, no value read by Tesseract becomes approvable.

    With an empty text layer the re-read is a manual finding and the review is kept. With a
    few words on the text layer the re-read is a text review without values, which replaces it:
    the document then reads `value-unit` (QA observation, OCR-AGREE-12 residual risk)."""
    review = tesseract_review()
    review["version"] = clinical_exams.EXTRACTOR_VERSION - 1
    document = upload_review(ws, review)
    ws.provider = Provider(completion(STRICT_READING))
    assert ws.crosscheck(document)[0] == 200
    saved = ws.get("/status")["results"]

    _rolled_back(monkeypatch)
    monkeypatch.setattr(ocr_service, "_connection", _Service({"text": _text(text_layer)}))
    monkeypatch.setattr(clinical_exams, "inspect_pdf", _real_inspect_pdf)
    counts = ClinicalStore(ws.home).refresh_reviews()
    after = ws.get(f"/documents/{document}/review")
    if text_layer == [""]:
        assert counts["kept"] == 1
        assert after["agreement_rule"] == "scan-strict" and after["by_hand_required"] is True
    assert ws.get("/status")["results"] == saved
    local = [entry for entry in after["candidates"] if entry["source"] == "local"]
    # Either the Tesseract rows are still by hand, or there are no local rows at all.
    assert all(entry.get("by_hand") or entry.get("approved") for entry in local)
    assert not any(
        entry.get("value") in {"33", "5500", "5,4", "60", "140", "0,9", "111,0"}
        for entry in after["candidates"]
        if not entry.get("approved")
    )


_real_inspect_pdf = clinical_exams.inspect_pdf


def test_rule_name_set_is_the_documented_one():
    """Guards the two rule names the stored records and the pages depend on (5.1)."""
    assert panel_crosscheck.AGREEMENT_RULES == ("value-unit", "scan-strict")


# --------------------------------------------------------------------------- defects found


def test_by_hand_rows_are_not_offered_on_blood_panels_as_values_to_approve(ws):
    """OCR-AGREE-12 QA defect D1, fixed: a by-hand row is refused with 409 BY_HAND_REFUSAL, so
    Blood panels never says it is waiting for review "once you approve it"."""
    document = upload_review(ws, tesseract_review())
    # Every row of this document is typed by hand and refused if approved.
    assert_by_hand_refused(ws, document)
    payload = exam_plan_routes.assemble(ClinicalStore(ws.home), date(2026, 12, 13))
    offered = {key: test["pending"] for key, test in payload["tests"].items() if test["pending"]}
    assert offered == {}


def summary_of(ws, document):
    (found,) = [entry for entry in ws.get("/status")["documents"] if entry["id"] == document]
    return found


def test_by_hand_rows_are_counted_apart_from_values_to_review_before_a_check(ws):
    """D1, off state: ten rows to type by hand, none waiting for approval (summary and review)."""
    review = tesseract_review()
    ws.monkeypatch.setattr(
        "api.clinical_exams.inspect_pdf",
        lambda raw, *, private_directory: copy.deepcopy(review),
    )
    code, record = upload(ws.app, PDF)
    assert code == 201
    # The upload answer counts them the same way, so "Document saved." names no value to review.
    assert (record["candidate_count"], record["by_hand_count"], record["pending_count"]) == (
        10,
        10,
        0,
    )
    summary = summary_of(ws, record["id"])
    assert (summary["candidate_count"], summary["by_hand_count"]) == (10, 10)
    assert (summary["pending_model_count"], summary["pending_count"]) == (0, 0)
    # `pending_count` stays the last key; the new count sits beside `candidate_count`.
    keys = list(summary)
    assert keys[-2:] == ["pending_model_count", "pending_count"]
    assert keys.index("by_hand_count") == keys.index("candidate_count") + 1
    offered = ws.get(f"/documents/{record['id']}/review")
    assert offered["pending_count"] == 0
    assert len(by_hand_indices(offered)) == 10


def test_after_a_check_only_ai_drafts_wait_for_review_and_by_hand_rows_are_apart(ws):
    """D1 after the check: 3 saved, 7 by hand, and only the page-2 AI draft waits for approval;
    Blood panels lists that draft alone as a value waiting for review."""
    review = tesseract_review(read=1, total=2)
    document = upload_review(ws, review)
    ws.renderer = Renderer(pages=(1, 2))
    page_two = strict_row("Creatinina", "0,9", "mg/dL", reference="0,7 a 1,3", page=2)
    reading = [row for row in STRICT_READING if row is not STRICT_READING[4]] + [page_two]
    ws.provider = Provider(completion(reading))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["imported"] == 3 and result["by_hand_required"] is True
    summary = summary_of(ws, document)
    assert (summary["by_hand_count"], summary["pending_model_count"]) == (7, 1)
    assert summary["pending_count"] == 1
    offered = ws.get(f"/documents/{document}/review")
    assert offered["pending_count"] == 1 and len(by_hand_indices(offered)) == 7
    payload = exam_plan_routes.assemble(ClinicalStore(ws.home), date(2026, 12, 13))
    waiting = {key: test["pending"] for key, test in payload["tests"].items() if test["pending"]}
    assert set(waiting) == {"creatinine"}
    ((line,),) = waiting.values()
    assert (line["document_id"], line["count"], line["ai_only"]) == (document, 1, True)


def typed(row, document, value="999", **changes):
    """A result typed from "Enter by hand" for a by-hand review row: the owner's own value."""
    return {
        "date": "2011-02-13",
        "name": row["name"],
        "value": value,
        "unit": "mg/dL",
        "document_id": document,
        "source_page": row["source_page"],
        "exam_key": row["exam_key"],
        **changes,
    }


def by_hand_rows(ws, document):
    candidates = ws.get(f"/documents/{document}/review")["candidates"]
    return [row for row in candidates if row.get("by_hand")]


def test_typing_every_by_hand_row_from_enter_by_hand_brings_the_count_to_zero(ws):
    """Code review M1, option (a): a result typed for a by-hand row is saved with the row's
    report, page and exam, and the row counts as entered whatever value was typed."""
    document = upload_review(ws, tesseract_review())
    rows = by_hand_rows(ws, document)
    assert len(rows) == 10 and summary_of(ws, document)["by_hand_count"] == 10
    for number, row in enumerate(rows, 1):
        code, saved = ws.send("POST", "/results", data=typed(row, document))
        assert code == 201, saved
        assert (saved["document_id"], saved["source_page"], saved["exam_key"]) == (
            document,
            row["source_page"],
            row["exam_key"],
        )
        assert saved["verification"] == "owner"
        assert summary_of(ws, document)["by_hand_count"] == 10 - number
    summary = summary_of(ws, document)
    assert (summary["by_hand_count"], summary["pending_count"]) == (0, 0)
    after = ws.get(f"/documents/{document}/review")
    # Still by hand (never approvable), now marked entered, still without the OCR values.
    assert all(row["by_hand"] and row["entered"] for row in after["candidates"])
    assert not any(HIDDEN & set(row) for row in after["candidates"])
    assert after["pending_count"] == 0
    assert_by_hand_refused(ws, document)
    # Blood panels lists nothing waiting for these tests.
    payload = exam_plan_routes.assemble(ClinicalStore(ws.home), date(2026, 12, 13))
    assert not any(test["pending"] for test in payload["tests"].values())


def test_a_check_after_typing_by_hand_saves_no_second_result(ws):
    """M1 (a), step 3: rows the check agrees on, already typed by hand for the same exam and
    page, are not saved again; the check reports them as entered."""
    document = upload_review(ws, tesseract_review())
    rows = {row["exam_key"]: row for row in by_hand_rows(ws, document)}
    # The owner types Ferritin (one of the three rows the check will agree on) as 81, not 80.
    assert ws.send("POST", "/results", data=typed(rows["ferritin"], document, "223"))[0] == 201
    ws.provider = Provider(completion(STRICT_READING))
    status, result = ws.crosscheck(document)
    # Ferritin agrees but is not saved by the check.
    expected = [(key, outcome, saved and key != "ferritin") for key, outcome, saved in EXPECTED]
    assert status == 200 and outcomes(result["items"]) == expected
    # HbA1c and uric acid are saved; Ferritin is left as the owner typed it.
    assert result["imported"] == 2 and result["entered"] == 1
    items = {item["exam_key"]: item for item in result["items"]}
    assert items["ferritin"]["entered"] is True and items["ferritin"]["saved"] is False
    # 81 typed against 80 read by both: the readings differ from what the owner entered (HS M1).
    assert items["ferritin"]["entered_differs"] is True
    assert not any(item.get("entered") for key, item in items.items() if key != "ferritin")
    # Seven rows by hand, none for Ferritin.
    assert result["pending"] == 7
    saved = ws.get("/status")["results"]
    ferritin = [entry for entry in saved if entry.get("exam_key") == "ferritin"]
    assert [(entry["value"], entry["verification"]) for entry in ferritin] == [("223", "owner")]
    assert sorted(entry["exam_key"] for entry in saved) == ["a1c", "ferritin", "uric_acid"]
    summary = summary_of(ws, document)
    assert (summary["by_hand_count"], summary["pending_count"]) == (7, 0)
    # The stored record has no `entered` marks; the review shows the row as entered instead.
    review = ws.get(f"/documents/{document}/review")
    assert "entered" not in review["crosscheck"] and not any(
        "entered" in item for item in review["crosscheck"]["items"]
    )
    (row,) = [entry for entry in review["candidates"] if entry["exam_key"] == "ferritin"]
    assert row["by_hand"] and row["entered"] and not HIDDEN & set(row)
    # A second check saves nothing more.
    ws.provider = Provider(completion(STRICT_READING))
    again = ws.crosscheck(document)[1]
    assert again["imported"] == 0 and again["entered"] == 1
    assert len(ws.get("/status")["results"]) == 3


def test_typing_every_row_then_checking_saves_nothing_twice(ws):
    document = upload_review(ws, tesseract_review())
    for row in by_hand_rows(ws, document):
        assert ws.send("POST", "/results", data=typed(row, document))[0] == 201
    ws.provider = Provider(completion(STRICT_READING))
    status, result = ws.crosscheck(document)
    assert status == 200 and result["imported"] == 0
    assert result["entered"] == 10 and result["pending"] == 0
    assert len(ws.get("/status")["results"]) == 10
    assert summary_of(ws, document)["by_hand_count"] == 0


def test_an_unlinked_result_is_saved_as_before_and_changes_no_count(ws):
    document = upload_review(ws, tesseract_review())
    fields = {"date": "2011-02-13", "name": "Ferritin", "value": "223", "unit": "ng/mL"}
    code, saved = ws.send("POST", "/results", data=fields)
    assert code == 201
    assert saved == {"id": saved["id"], **fields, "verification": "owner"}
    assert summary_of(ws, document)["by_hand_count"] == 10
    # Without the link a later check still saves its agreed row: the duplicate notice case (R5).
    ws.provider = Provider(completion(STRICT_READING))
    assert ws.crosscheck(document)[1]["imported"] == 3


@pytest.mark.parametrize(
    "change",
    [
        {"document_id": "0" * 32},  # no such report
        {"document_id": "NOT-AN-ID"},
        {"source_page": 2},  # the test is listed on page 1 only
        {"source_page": "1"},
        {"source_page": 0},
        {"exam_key": "tsh_unknown"},
        {"exam_key": "cortisol_free"},
        {"exam_key": None},  # a partial link
        {"document_id": None},
    ],
)
def test_a_link_to_no_by_hand_row_is_refused_and_saves_nothing(ws, change):
    document = upload_review(ws, tesseract_review())
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "ferritin"]
    body = typed(row, document, **change)
    body = {key: value for key, value in body.items() if value is not None}
    assert ws.send("POST", "/results", data=body) == (422, {"detail": BY_HAND_LINK_MISSING})
    assert ws.get("/status")["results"] == []


def test_a_link_to_a_report_that_is_not_by_hand_is_refused(ws):
    """Only rows of a Tesseract-read report are typed from "Enter by hand"."""
    document = upload_review(ws, review_of(STRICT_TEXT, method="ocr", ocr_engine="windows"))
    row = {"name": "Ferritin", "exam_key": "ferritin", "source_page": 1}
    assert ws.send("POST", "/results", data=typed(row, document)) == (
        422,
        {"detail": BY_HAND_LINK_MISSING},
    )
    assert ws.get("/status")["results"] == []


def test_a_second_result_for_an_entered_row_is_refused(ws):
    document = upload_review(ws, tesseract_review())
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "tsh"]
    assert ws.send("POST", "/results", data=typed(row, document, "3,3"))[0] == 201
    assert ws.send("POST", "/results", data=typed(row, document, "2,6")) == (
        409,
        {"detail": BY_HAND_ALREADY_ENTERED},
    )
    assert [entry["value"] for entry in ws.get("/status")["results"]] == ["3,3"]
    # Removing the typed result puts the row back on the list.
    (saved,) = ws.get("/status")["results"]
    assert ws.send("DELETE", f"/results/{saved['id']}")[0] == 204
    assert summary_of(ws, document)["by_hand_count"] == 10


def test_a_typed_result_equal_to_the_ocr_reading_keeps_the_row_by_hand(ws):
    """Round 4, CR1 and HS m2: a typed result whose name, value and unit equal this PC's reading
    marks the row entered only; the row stays by hand, with no OCR range or flag, never
    "Already saved"; the check then neither saves Ferritin nor reports a difference."""
    document = upload_review(ws, tesseract_review())
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "ferritin"]
    same = typed(row, document, "222", unit="ng/mL")
    assert same["name"] == row["name"]
    assert ws.send("POST", "/results", data=same)[0] == 201
    review = ws.get(f"/documents/{document}/review")
    (after,) = [entry for entry in review["candidates"] if entry.get("exam_key") == "ferritin"]
    assert after["by_hand"] is True and after["entered"] is True and after["approved"] is False
    assert not HIDDEN & set(after)
    summary = summary_of(ws, document)
    assert (summary["by_hand_count"], summary["entered_count"]) == (9, 1)
    ws.provider = Provider(completion(STRICT_READING))
    result = ws.crosscheck(document)[1]
    items = {item["exam_key"]: item for item in result["items"]}
    assert items["ferritin"]["saved"] is False and items["ferritin"]["entered"] is True
    assert items["ferritin"]["entered_differs"] is False
    assert result["imported"] == 2 and result["entered"] == 1
    ferritin = [e for e in ws.get("/status")["results"] if e.get("exam_key") == "ferritin"]
    assert [entry.get("verification") for entry in ferritin] == ["owner"]


def test_only_a_typed_result_marks_a_row_entered_never_an_approved_ai_draft():
    """Round 4, item 1: the shape that tells a typed result apart, in both stores' key sets."""
    from api.personal_clinical import _document_keys

    base = {"document_id": "d" * 32, "date": "2011-02-13", "exam_key": "tsh", "source_page": 1}
    typed_row = {**base, "name": "TSH", "value": "3,3", "unit": "mUI/L"}
    draft = {**typed_row, "value": "2,6", "printed_name": "TSH"}
    checked = {**typed_row, "value": "2,7", "verification": "machine-checked"}
    keys = _document_keys([typed_row, draft, checked])["d" * 32]
    assert keys.typed == {("tsh", 1): [("3,3", "mui/l")]}
    assert len(keys) == 3 and len(keys.read) == 2


def test_two_rows_for_one_exam_on_one_page_take_two_typed_results(ws):
    """Round 4, HS M2b and CR6: the k-th typed result marks the k-th row, in page order."""

    def doubled(candidates):
        strict_candidates(candidates)
        tsh = next(row for row in candidates if row["exam_key"] == "tsh")
        candidates.insert(candidates.index(tsh) + 1, {**tsh, "value": "2,6"})

    document = upload_review(ws, tesseract_review(change=doubled))
    rows = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "tsh"]
    assert len(rows) == 2 and summary_of(ws, document)["by_hand_count"] == 11

    def tsh_entered():
        review = ws.get(f"/documents/{document}/review")["candidates"]
        return [bool(entry.get("entered")) for entry in review if entry.get("exam_key") == "tsh"]

    assert ws.send("POST", "/results", data=typed(rows[0], document, "3,3"))[0] == 201
    assert tsh_entered() == [True, False]
    assert ws.send("POST", "/results", data=typed(rows[1], document, "2,6"))[0] == 201
    assert tsh_entered() == [True, True]
    assert summary_of(ws, document)["by_hand_count"] == 9
    assert ws.send("POST", "/results", data=typed(rows[0], document, "2,7")) == (
        409,
        {"detail": BY_HAND_ALREADY_ENTERED},
    )


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("TSH", 422),  # another known test
        ("Glicose", 422),
        ("Ferritin", 201),
        ("Ferritina", 201),  # the name as printed on the report
        ("Synthetic marker", 201),  # a name no exam is known by
    ],
)
def test_a_typed_name_of_another_test_is_refused(ws, name, code):
    """Round 4, HS M2a and CR3."""
    document = upload_review(ws, tesseract_review())
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "ferritin"]
    answer = ws.send("POST", "/results", data=typed(row, document, name=name))
    assert answer[0] == code
    if code == 422:
        assert answer[1] == {"detail": BY_HAND_NAME_MISMATCH}
        assert ws.get("/status")["results"] == []


def test_a_bare_urine_name_is_read_as_the_urine_section_reads_it():
    from api.personal_clinical import _names_link_exam

    assert _names_link_exam("Glucose", "urine_glucose") is True
    assert _names_link_exam("Ferritin", "urine_glucose") is False


def test_a_typed_result_with_another_rows_name_value_and_unit_is_refused(ws):
    """Round 4, item 5: one result per content key and report, in both stores (key taken)."""
    document = upload_review(ws, tesseract_review())
    rows = {entry["exam_key"]: entry for entry in by_hand_rows(ws, document)}
    marker = {"name": "Synthetic marker", "unit": "u"}
    assert ws.send("POST", "/results", data=typed(rows["tsh"], document, "5", **marker))[0] == 201
    assert ws.send("POST", "/results", data=typed(rows["glucose"], document, "5", **marker)) == (
        409,
        {"detail": BY_HAND_KEY_TAKEN},
    )
    assert len(ws.get("/status")["results"]) == 1
    assert summary_of(ws, document)["entered_count"] == 1


def test_a_typed_result_is_read_without_the_reports_number_style(ws):
    """Round 4, CR5: linked typed results stay style-neutral, as unlinked typed results are."""
    review = tesseract_review()
    style = clinical_exams.review_number_style(review)
    assert style is not None
    document = upload_review(ws, review)
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "ferritin"]
    assert ws.send("POST", "/results", data=typed(row, document, "1.500", unit="ng/mL"))[0] == 201
    ws.provider = Provider(completion(STRICT_READING))
    assert ws.crosscheck(document)[1]["imported"] == 2
    rows = [
        entry
        for group in ws.get("/panels")["groups"]
        for test in group["tests"]
        for entry in test["results"]
    ]
    styles = {entry["verification"]: entry["number_style"] for entry in rows}
    assert styles == {"owner": None, "machine-checked": style}


def test_a_typed_result_never_makes_an_ai_draft_read_as_approved(ws, monkeypatch):
    """Round 5, review L1 (the reviewer's probe): an AI draft of TSH 2.1 made before this PC
    read TSH, then TSH 2.1 typed from "Enter by hand". The draft is not approved by it: it is
    not offered as saved, and a later check replaces it rather than keeping it."""
    from api import personal_clinical

    without_tsh = STRICT_TEXT.replace("TSH: 3,3 mUI/L\n", "")
    document = upload_review(ws, tesseract_review(without_tsh, change=None))
    reading = [
        strict_row("TSH", "2.1", "mUI/L") if row["test_name_as_printed"] == "TSH" else row
        for row in STRICT_READING
    ]
    ws.provider = Provider(completion(reading))
    assert ws.crosscheck(document)[0] == 200
    store = ClinicalStore(ws.home)
    (draft,) = [d for d in store.document(document)[0]["_model_drafts"] if d["exam_key"] == "tsh"]
    # The report is read again by Tesseract, now with TSH on page 1.
    monkeypatch.setattr(personal_clinical, "_replaces", lambda previous, review: True)
    assert store._replace_review(document, tesseract_review()) == ["refreshed"]
    (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "tsh"]
    fields = typed(row, document, draft["value"], name=draft["name"], unit=draft["unit"])
    assert (fields["source_page"], fields["value"]) == (draft["source_page"], "2.1")
    assert ws.send("POST", "/results", data=fields)[0] == 201
    review = ws.get(f"/documents/{document}/review")
    tsh = [entry for entry in review["candidates"] if entry.get("exam_key") == "tsh"]
    assert not any(entry["source"] == "model" and entry["approved"] for entry in tsh)
    assert [(entry["source"], entry.get("entered")) for entry in tsh] == [("local", True)]
    ws.provider = Provider(completion(reading))
    result = ws.crosscheck(document)[1]
    drafts = store.document(document)[0]["_model_drafts"]
    assert not [d for d in drafts if d["exam_key"] == "tsh"]
    assert result["model_pending"] == len(drafts)


@pytest.mark.parametrize("typed_first", [True, False])
def test_a_refresh_keeps_the_tesseract_review_while_typed_results_exist(ws, typed_first):
    """Round 5, review L3: a stale Tesseract review is not replaced by a text review while the
    report has results typed from its "Enter by hand" rows; without them it is."""
    old = tesseract_review()
    old["version"] = clinical_exams.EXTRACTOR_VERSION - 1
    document = upload_review(ws, old)
    if typed_first:
        (row,) = [entry for entry in by_hand_rows(ws, document) if entry["exam_key"] == "tsh"]
        assert ws.send("POST", "/results", data=typed(row, document, "3,3"))[0] == 201
    store = ClinicalStore(ws.home)
    outcome = store._replace_review(document, review_of(STRICT_TEXT))
    assert outcome == (["kept"] if typed_first else ["refreshed"])
    review = ws.get(f"/documents/{document}/review")
    assert review["by_hand_required"] is typed_first
    # Uploading the same file again keeps it too.
    if typed_first:
        ws.monkeypatch.setattr(
            "api.clinical_exams.inspect_pdf",
            lambda raw, *, private_directory: review_of(STRICT_TEXT),
        )
        code, record = upload(ws.app, PDF)
        assert code in {200, 201} and record["id"] == document
        assert ws.get(f"/documents/{document}/review")["by_hand_required"] is True


def test_a_windows_ocr_report_keeps_its_rows_as_values_to_review(ws):
    """A Windows OCR reading is strict but not by hand: its rows stay values to review."""
    review = review_of(STRICT_TEXT, method="ocr", ocr_engine="windows")
    document = upload_review(ws, review)
    summary = summary_of(ws, document)
    assert (summary["by_hand_count"], summary["pending_count"]) == (0, 10)
    assert ws.get(f"/documents/{document}/review")["pending_count"] == 10
