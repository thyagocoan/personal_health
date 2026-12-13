"""Owner-triggered cross-check of a saved lab report, the egress log and the results view.

The provider is a fake transport and the configuration a temporary file: no test here reads
the checkout's `.env` or opens a connection.
"""

import asyncio
import hashlib
import http.client
import importlib.util
import json
import logging
import re
import secrets
import sqlite3
import struct
import sys
import threading
from base64 import b64decode
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from test_clinical_exams import _synthetic_pdf
from test_personal_clinical import DOC_FIELDS, PDF, call, doc_metadata, request, review_of, upload

from api import clinical_exams, openrouter_client, panel_crosscheck
from api.clinical_exams import PageImage
from api.openrouter_client import Response
from api.personal_clinical import ClinicalStore, create_clinical_router

KEY = "sk-or-v1-" + "synthetic0" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic page image"
BASE = "/v1/clinical"
LAB = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "Ferritina 222 ng/mL  [22 a 444]\n"
    "TSH: 3,3 mUI/L\n"
    "Zinco: 111,0 µg/dL\n"
    "Glicose 88 mg/dL\n"
    "Antitransglutaminase IgA: Não reagente\n"
)


def row(name, value, unit="", page=1, printed_date="13/02/2011"):
    return {
        "page": page,
        "test_name_as_printed": name,
        "value_as_printed": value,
        "unit_as_printed": unit,
        "reference_range_as_printed": None,
        # Required since OCR-AGREE-05: a missing key reads as an unusable flag.
        "flag_as_printed": None,
        "collection_date_as_printed": printed_date,
    }


READING = [
    row("Ferritina", "222", "ng/ml"),
    row("TSH", "3,9", "mUI/L"),
    row("Zinco", "111.0", "mg/dL"),
    row("Antitransglutaminase IgA", "NAO REAGENTE"),
    row("Creatinina", "1,3", "mg/dL"),
    row("Frutosamina", "333", "µmol/L"),
]


def completion(rows=READING, *, model=None, status=200):
    content = rows if isinstance(rows, str) else json.dumps({"rows": rows})
    body = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    if model:
        body["model"] = model
    return Response(status, json.dumps(body).encode())


class Provider:
    """A fake transport: answers in turn, repeats the last answer, records every request."""

    def __init__(self, *answers):
        self.answers = list(answers) or [completion()]
        self.requests = []

    def __call__(self, sent):
        self.requests.append(sent)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer):
            answer = answer(sent)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Renderer:
    def __init__(self, pages=(1,), total=None, available=True):
        self.pages, self.total, self.available = pages, total or len(pages), available
        self.calls = []

    def __call__(self, raw, *, private_directory, timeout):
        self.calls.append((raw, private_directory))
        if not self.available:
            return None
        return [PageImage(number, "image/png", PNG) for number in self.pages], self.total


class Workspace:
    def __init__(self, tmp_path, monkeypatch, *, key=KEY, model=""):
        self.home = tmp_path / "profile"
        self.home.mkdir()
        (self.home / "store-key").write_bytes(secrets.token_bytes(32))
        self.env_file = tmp_path / "checkout" / ".env"
        self.env_file.parent.mkdir()
        self.configure(key, model)
        self.provider = Provider()
        self.renderer = Renderer()
        self.monkeypatch = monkeypatch
        self.bodies = []
        self.app = FastAPI()
        self.app.include_router(
            create_clinical_router(
                self.home,
                env_file=self.env_file,
                crosscheck_transport=lambda sent: self.provider(sent),
                render_pages=lambda raw, **options: self.renderer(raw, **options),
            )
        )

    def configure(self, key=KEY, model=""):
        self.env_file.write_text(
            f"# synthetic\nOPENROUTER_API_KEY={key}\nOPENROUTER_MODEL={model}\n", "utf-8"
        )

    def send(self, method, path, **options):
        status, _, body = request(self.app, method, BASE + path, **options)
        self.bodies.append(body)
        return status, json.loads(body) if body else None

    def get(self, path):
        return self.send("GET", path)[1]

    def report(self, text=LAB, content=PDF, **fields):
        self.monkeypatch.setattr(
            "api.clinical_exams.inspect_pdf", lambda raw, *, private_directory: review_of(text)
        )
        code, record = upload(self.app, content, **fields)
        assert code == 201
        return record["id"]

    def crosscheck(self, identifier, data=None, **options):
        body = {"consent": True} if data is None else data
        return self.send("POST", f"/documents/{identifier}/crosscheck", data=body, **options)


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


def outcomes(items):
    return [(item["exam_key"], item["outcome"], item["saved"]) for item in items]


def test_agreed_values_are_saved_and_everything_else_waits_for_the_owner(workspace, caplog):
    caplog.set_level(logging.DEBUG)
    document = workspace.report()
    workspace.provider = Provider(completion(model="anthropic/claude-opus-5.5-20260921"))
    code, result = workspace.crosscheck(document)
    assert code == 200
    assert result["status"] == "completed"
    assert result["model"] == "anthropic/claude-opus-5.5-20260921"
    assert result["model_requested"] == "anthropic/claude-opus-5.5"
    assert (result["pages_sent"], result["pages_total"]) == ([1], 1)
    assert (result["imported"], result["pending"]) == (2, 3)
    assert outcomes(result["items"]) == [
        ("ferritin", "agree", True),
        ("tsh", "value_mismatch", False),
        ("zinc", "unit_mismatch", False),
        ("glucose", "local_only", False),
        ("ttg_iga", "agree", True),
        ("creatinine", "model_only", False),
    ]
    tsh = result["items"][1]
    assert tsh == {
        "exam_key": "tsh",
        "name": "TSH",
        "page": 1,
        "outcome": "value_mismatch",
        "local": {"value": "3,3", "unit": "mUI/L"},
        "model": {"value": "3,9", "unit": "mUI/L"},
        "saved": False,
        "duplicate": False,
        "date_mismatch": False,
    }
    # Changed deliberately (CROSSCHECK-URINE-3): the record carries the printed name of values
    # only the AI model read, which the Blood panels summary shows.
    assert result["unrecognised"] == [
        {
            "page": 1,
            "name": "Frutosamina",
            "value": "333",
            "unit": "µmol/L",
            "printed_name": "Frutosamina",
        }
    ]
    assert result["items"][5]["printed_name"] == "Creatinina"
    assert "printed_section" not in result["items"][5]
    assert result["date"] == {
        "status": "agreed",
        "local": "2011-02-13",
        "model": ["13/02/2011"],
        "used": "2011-02-13",
    }
    # Changed deliberately (OCR-AGREE-07): every record counts the two scan-strict outcomes,
    # zero under the value-unit rule of a text-layer report.
    assert result["counts"] == {
        "agree": 2,
        "value_mismatch": 1,
        "unit_mismatch": 1,
        "local_only": 1,
        "model_only": 1,
        "range_mismatch": 0,
        "flag_mismatch": 0,
        "unrecognised": 1,
        "not_covered": 0,
    }
    assert result["agreement_rule"] == "value-unit"
    assert result["provider"] == {
        "data_collection": "deny",
        "zdr": True,
        "require_parameters": True,
    }

    # The saved values are the local reading in the report's own spelling.
    status = workspace.get("/status")
    saved = {entry["name"]: entry for entry in status["results"]}
    assert set(saved) == {"Ferritin", "Tissue transglutaminase IgA"}
    ferritin = saved["Ferritin"]
    assert (ferritin["value"], ferritin["unit"], ferritin["date"]) == ("222", "ng/mL", "2011-02-13")
    assert ferritin["reference_range"] == "22 a 444" and ferritin["exam_key"] == "ferritin"
    assert ferritin["document_id"] == document and ferritin["source_page"] == 1
    assert saved["Tissue transglutaminase IgA"]["value"] == "Não reagente"
    assert {entry["verification"] for entry in status["results"]} == {"machine-checked"}
    summary = status["documents"][0]
    # Changed deliberately (AI-DRAFTS-BE): the two values only the model read wait as drafts,
    # so they count as pending; `candidate_count` still counts the values read on this PC.
    assert (summary["candidate_count"], summary["model_draft_count"]) == (5, 2)
    assert summary["pending_count"] == 5 and result["model_pending"] == 2
    assert summary["crosscheck"] == {
        "at": result["at"],
        "model": result["model"],
        "counts": result["counts"],
        # OCR-AGREE-07c: a text-layer report has no by-hand rows.
        "by_hand_required": False,
    }
    assert "_crosscheck" not in summary and "_review" not in summary

    review = workspace.get(f"/documents/{document}/review")
    # The stored record is the run result without its status and the by-hand signal, which
    # is read from the stored review each time (OCR-AGREE-07c).
    assert review["crosscheck"] == {
        key: value for key, value in result.items() if key not in {"status", "by_hand_required"}
    }
    assert [
        (entry["exam_key"], entry["approved"], entry["outcome"], entry["source"])
        for entry in review["candidates"]
    ] == [
        ("ferritin", True, "agree", "local"),
        ("tsh", False, "value_mismatch", "local"),
        ("zinc", False, "unit_mismatch", "local"),
        ("glucose", False, "local_only", "local"),
        ("ttg_iga", True, "agree", "local"),
        ("creatinine", False, "model_only", "model"),
        (None, False, "unrecognised", "model"),
    ]
    assert review["candidates"][-2:] == [
        {
            "exam_key": "creatinine",
            "name": "Creatinine",
            # Added deliberately (CROSSCHECK-URINE): every AI draft keeps the name as printed.
            "printed_name": "Creatinina",
            "value": "1,3",
            "unit": "mg/dL",
            "source_page": 1,
            "source": "model",
            "outcome": "model_only",
            "date": DOC_FIELDS["date"],
            "approved": False,
        },
        {
            "exam_key": None,
            "name": "Frutosamina",
            "printed_name": "Frutosamina",
            # Added deliberately (CROSSCHECK-URINE-2): its name is never mapped to an exam.
            "name_mapping": "none",
            "value": "333",
            "unit": "µmol/L",
            "source_page": 1,
            "source": "model",
            "outcome": "unrecognised",
            "date": DOC_FIELDS["date"],
            "approved": False,
        },
    ]
    assert review["pending_count"] == 5

    # One request left the computer, to one host, under the no-retention policy.
    (sent,) = workspace.provider.requests
    assert (sent.host, sent.path) == ("openrouter.ai", "/api/v1/chat/completions")
    assert set(sent.headers) == {
        "Authorization",
        "Content-Type",
        "Accept",
        "User-Agent",
        "Connection",
    }
    body = json.loads(sent.body)
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert body["model"] == "anthropic/claude-opus-5.5" and "models" not in body
    assert DOC_FIELDS["title"] not in sent.body.decode() and "Synthetic" not in sent.body.decode()
    assert workspace.renderer.calls == [(PDF, workspace.home)]

    sends = workspace.get("/egress")["sends"]
    assert len(sends) == 1
    assert sends[0] == {
        "id": sends[0]["id"],
        "document_id": document,
        "title": DOC_FIELDS["title"],
        "at": result["at"],
        "model": result["model"],
        "pages": [1],
        "page_count": 1,
        "provider": result["provider"],
        "status": "completed",
        "requests": 1,
        "counts": result["counts"],
        # Added deliberately (OCR-AGREE-07, C5): the SHA-256 of the exact page bytes sent.
        "page_sha256": [hashlib.sha256(PNG).hexdigest()],
    }
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", result["at"])
    everything = b"".join(workspace.bodies).decode() + caplog.text
    assert KEY not in everything and "Bearer" not in everything
    # The log line carries counts, not names or values.
    assert "Cross-check completed: 1 page(s), 2 imported, 3 pending" in caplog.text
    assert "Ferritin" not in caplog.text and DOC_FIELDS["title"] not in caplog.text


def test_running_it_again_keeps_saved_results_and_owner_decisions(workspace):
    document = workspace.report()
    first = workspace.crosscheck(document)[1]
    before = workspace.get("/status")["results"]
    again = workspace.crosscheck(document)[1]
    assert (again["imported"], again["pending"]) == (0, 3)
    assert outcomes(again["items"]) == outcomes(first["items"])
    assert workspace.get("/status")["results"] == before
    assert len(workspace.get("/egress")["sends"]) == 2

    # The owner approves a row the readings disagreed on: that result is the owner's.
    review = f"/documents/{document}/review"
    approval = {"date": "2011-02-13", "indices": [1]}
    assert workspace.send("POST", review, data=approval) == (200, {"saved": 1})
    results = {entry["name"]: entry for entry in workspace.get("/status")["results"]}
    assert results["TSH"]["verification"] == "owner" and results["TSH"]["value"] == "3,3"
    assert results["Ferritin"]["verification"] == "machine-checked"

    # A second reading that now disagrees changes the record but never a saved result.
    workspace.provider = Provider(completion([row("Ferritina", "223", "ng/mL")]))
    changed = workspace.crosscheck(document)[1]
    assert changed["imported"] == 0
    assert outcomes(changed["items"])[:2] == [
        ("ferritin", "value_mismatch", True),
        ("tsh", "local_only", True),
    ]
    assert {entry["id"] for entry in workspace.get("/status")["results"]} == {
        *(entry["id"] for entry in before),
        results["TSH"]["id"],
    }
    assert workspace.get(review)["crosscheck"]["counts"]["value_mismatch"] == 1

    # A machine-checked result can be removed like any other; its row is pending again.
    assert workspace.send("DELETE", f"/results/{results['Ferritin']['id']}")[0] == 204
    offered = workspace.get(review)
    assert [entry["approved"] for entry in offered["candidates"]] == [
        False,
        True,
        False,
        False,
        True,
    ]
    assert workspace.send("DELETE", f"/documents/{document}")[0] == 409


def test_a_date_the_readings_disagree_on_stops_every_automatic_import(workspace):
    document = workspace.report()
    workspace.provider = Provider(
        completion([row("Ferritina", "222", "ng/mL", printed_date="14/02/2011"), *READING[1:]])
    )
    code, result = workspace.crosscheck(document)
    assert code == 200 and (result["imported"], result["pending"]) == (0, 5)
    assert result["date"]["status"] == "mismatch" and result["date"]["used"] is None
    assert result["date"]["model"] == ["14/02/2011", "13/02/2011"]
    assert all(item["date_mismatch"] and not item["saved"] for item in result["items"])
    assert result["items"][0]["outcome"] == "agree"
    assert workspace.get("/status")["results"] == []

    # A report without a printed collection date has no date to import under.
    undated = workspace.report(LAB.replace("Data da coleta: 13/02/2011\n", ""), PDF + b"undated")
    workspace.provider = Provider(completion([row("Ferritina", "222", "ng/mL", printed_date=None)]))
    result = workspace.crosscheck(undated)[1]
    assert (result["date"]["status"], result["imported"]) == ("missing", 0)
    assert all(item["date_mismatch"] for item in result["items"])

    # Changed deliberately (CLIN-FIX-BE M3): when the second reading gives no date, the date
    # was not compared, so nothing is saved automatically; the agreed values wait for review.
    workspace.provider = Provider(completion([row("Ferritina", "222", "ng/mL", printed_date=None)]))
    result = workspace.crosscheck(document)[1]
    assert (result["date"]["status"], result["imported"]) == ("local_only", 0)
    assert (result["date"]["local"], result["date"]["used"]) == ("2011-02-13", None)
    assert result["items"][0]["outcome"] == "agree"
    assert all(item["date_mismatch"] and not item["saved"] for item in result["items"])
    assert workspace.get("/status")["results"] == []
    assert result["pending"] == 5


def test_the_store_saves_agreed_rows_only_under_an_agreed_date(workspace):
    document = workspace.report()
    store = ClinicalStore(workspace.home)
    draft = workspace.get(f"/documents/{document}/review")["candidates"][0]
    reading = {"value": draft["value"], "unit": draft["unit"]}
    item = {
        "exam_key": draft["exam_key"],
        "name": draft["name"],
        "page": draft["source_page"],
        "outcome": "agree",
        "local": reading,
        "model": reading,
        "duplicate": False,
    }

    def record(status):
        date = {"status": status, "local": "2011-02-13", "model": [], "used": "2011-02-13"}
        return {"items": [dict(item)], "pages_sent": [1], "unrecognised": [], "date": date}

    # Even with a date passed in, a date that was not agreed saves nothing.
    for status in ("local_only", "mismatch", "missing"):
        assert store.record_crosscheck(document, record(status), "2011-02-13")["imported"] == 0
    assert store.results() == []
    assert store.record_crosscheck(document, record("agreed"), "2011-02-13")["imported"] == 1
    assert [entry["verification"] for entry in store.results()] == ["machine-checked"]


def documents_by_id(workspace):
    return {entry["id"]: entry for entry in workspace.get("/status")["documents"]}


def test_an_agreed_collection_date_dates_a_report_the_owner_left_undated(workspace):
    dated = workspace.report()
    code, created = upload(workspace.app, PDF + b"undated", date=None)
    assert code == 201 and (created["date"], created["date_source"]) == (None, None)
    undated = created["id"]
    before = documents_by_id(workspace)
    assert (before[undated]["date"], before[undated]["date_source"]) == (None, None)
    assert (before[dated]["date"], before[dated]["date_source"]) == (DOC_FIELDS["date"], "owner")

    assert workspace.crosscheck(undated)[1]["date"]["status"] == "agreed"
    assert workspace.crosscheck(dated)[1]["date"]["status"] == "agreed"
    after = documents_by_id(workspace)
    assert (after[undated]["date"], after[undated]["date_source"]) == (
        "2011-02-13",
        "crosscheck-agreed",
    )
    # A date the owner entered is never replaced, even by an agreed one that differs.
    assert (after[dated]["date"], after[dated]["date_source"]) == (DOC_FIELDS["date"], "owner")
    review = workspace.get(f"/documents/{undated}/review")
    assert "date_source" not in review["crosscheck"]


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([row("Ferritina", "222", "ng/mL", printed_date="14/02/2011")], "mismatch"),
        ([row("Ferritina", "222", "ng/mL", printed_date=None)], "local_only"),
    ],
)
def test_only_an_agreed_date_dates_the_report(workspace, rows, status):
    document = workspace.report(date=None)
    workspace.provider = Provider(completion(rows))
    assert workspace.crosscheck(document)[1]["date"]["status"] == status
    summary = documents_by_id(workspace)[document]
    assert (summary["date"], summary["date_source"]) == (None, None)


def test_a_report_without_a_printed_date_stays_undated(workspace):
    text = LAB.replace("Data da coleta: 13/02/2011\n", "")
    document = workspace.report(text, date=None)
    workspace.provider = Provider(completion([row("Ferritina", "222", "ng/mL")]))
    assert workspace.crosscheck(document)[1]["date"]["status"] == "missing"
    assert documents_by_id(workspace)[document]["date"] is None


def test_the_owner_edit_of_a_cross_check_date_wins_from_then_on(workspace):
    document = workspace.report(date=None)
    workspace.crosscheck(document)
    path = f"/documents/{document}"
    # Saving the form with the date unchanged keeps where the date came from.
    same = workspace.send("PATCH", path, data={"category": "lab", "date": "2011-02-13"})
    assert same == (200, {**same[1], "date": "2011-02-13", "date_source": "crosscheck-agreed"})

    changed = workspace.send("PATCH", path, data={"category": "lab", "date": "2011-02-12"})
    assert (changed[1]["date"], changed[1]["date_source"]) == ("2011-02-12", "owner")
    workspace.crosscheck(document)
    summary = documents_by_id(workspace)[document]
    assert (summary["date"], summary["date_source"]) == ("2011-02-12", "owner")

    # A date the owner cleared stays cleared: the next cross-check does not fill it in.
    cleared = workspace.send("PATCH", path, data={"category": "lab", "date": None})
    assert (cleared[1]["date"], cleared[1]["date_source"]) == (None, None)
    workspace.crosscheck(document)
    assert documents_by_id(workspace)[document]["date"] is None


def test_an_owner_date_saved_while_the_cross_check_runs_is_kept(workspace):
    document = workspace.report(date=None)
    store = ClinicalStore(workspace.home)

    def owner_edits_meanwhile(sent):
        assert store.update_document(document, "lab", "2011-01-30") is not None
        return completion()

    workspace.provider = Provider(owner_edits_meanwhile)
    assert workspace.crosscheck(document)[1]["date"]["status"] == "agreed"
    summary = documents_by_id(workspace)[document]
    assert (summary["date"], summary["date_source"]) == ("2011-01-30", "owner")


@pytest.mark.parametrize(
    ("stored", "resolved", "expected"),
    [
        ({"date": None}, {"status": "agreed", "used": "2011-02-13"}, "2011-02-13"),
        # An earlier cross-check date follows a later agreed one.
        (
            {"date": "2011-02-12", "date_source": "crosscheck-agreed"},
            {"status": "agreed", "used": "2011-02-13"},
            "2011-02-13",
        ),
        # A date the folder import read from the report follows an agreed one too.
        (
            {"date": "2011-02-12", "date_source": "extracted"},
            {"status": "agreed", "used": "2011-02-13"},
            "2011-02-13",
        ),
        ({"date": "2011-02-12", "date_source": "extracted"}, {"status": "local_only"}, None),
        # Dates saved before the marker existed are the owner's.
        ({"date": "2011-02-12"}, {"status": "agreed", "used": "2011-02-13"}, None),
        ({"date": "2011-02-12", "date_source": "owner"}, {"status": "agreed", "used": "x"}, None),
        ({"date": None, "date_source": "owner"}, {"status": "agreed", "used": "2011-02-13"}, None),
        ({"date": None}, {"status": "local_only", "used": "2011-02-13"}, None),
        ({"date": None}, {"status": "agreed", "used": None}, None),
        ({"date": None}, {"status": "agreed", "used": "13/02/2011"}, None),
        ({"date": None}, None, None),
    ],
)
def test_which_documents_take_the_agreed_date(stored, resolved, expected):
    assert ClinicalStore._agreed_document_date(stored, resolved) == expected


def test_the_agreed_date_reaches_the_checklist_through_the_saved_results(workspace):
    order = workspace.report(
        "Pedido de exames\nFerritina - a cada 6 meses\n",
        PDF + b"order",
        category="request",
        date="2010-06-01",
    )
    item = next(entry for entry in workspace.get("/status")["followup"] if entry["exam_key"])
    assert (item["document_id"], item["next_due"]) == (order, "2010-12-01")

    report = workspace.report(date=None)
    assert workspace.crosscheck(report)[1]["imported"] == 2
    status = workspace.get("/status")
    item = next(entry for entry in status["followup"] if entry["exam_key"] == "ferritin")
    # Six months from the agreed collection date of the newest ferritin result.
    assert item["last_result_date"] == "2011-02-13" and item["next_due"] == "2011-08-13"
    assert item["recurrence"]["document_date"] == "2010-06-01"
    summary = next(entry for entry in status["documents"] if entry["id"] == report)
    assert summary["date"] == item["last_result_date"]

    # Refiled as a request with its date sent back unchanged, the report keeps date and source.
    refiled = workspace.send(
        "PATCH", f"/documents/{report}", data={"category": "request", "date": "2011-02-13"}
    )
    assert (refiled[1]["date"], refiled[1]["date_source"]) == ("2011-02-13", "crosscheck-agreed")


def run_directly(workspace, document, store=None):
    return panel_crosscheck.run(
        store or ClinicalStore(workspace.home),
        workspace.home,
        document,
        env_file=workspace.env_file,
        transport=lambda sent: workspace.provider(sent),
        render=lambda raw, **options: workspace.renderer(raw, **options),
    )


def test_a_failure_after_the_pages_were_sent_still_closes_the_send_record(workspace, monkeypatch):
    document = workspace.report(date=None)
    store = ClinicalStore(workspace.home)

    def locked(*arguments):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "record_crosscheck", locked)
    with pytest.raises(sqlite3.OperationalError):
        run_directly(workspace, document, store)
    (send,) = store.egress()
    assert (send["status"], send["requests"]) == ("save-failed", 1)
    assert send["model"] == "anthropic/claude-opus-5.5" and "counts" not in send
    # Nothing was saved and the document is as it was.
    assert store.status()["results"] == [] and store.review(document)["crosscheck"] is None
    assert documents_by_id(workspace)[document]["date"] is None


def test_a_send_record_that_cannot_be_closed_after_saving_keeps_the_result(
    workspace, monkeypatch, caplog
):
    document = workspace.report()
    store = ClinicalStore(workspace.home)

    def unwritable(*arguments):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "finish_egress", unwritable)
    result = run_directly(workspace, document, store)
    # The results were committed before the send record was closed, so the owner gets them.
    assert result["status"] == "completed" and result["imported"] == 2
    assert len(store.results()) == 2
    (send,) = store.egress()
    assert send["status"] == "started"
    # The warning names no document, exam, value or error text.
    assert "Cross-check send record could not be closed" in caplog.text
    for private in ("disk I/O", DOC_FIELDS["title"], "Ferritin", document):
        assert private not in caplog.text


def test_an_unexpected_reading_error_closes_the_send_record_too(workspace, monkeypatch):
    document = workspace.report()
    store = ClinicalStore(workspace.home)

    def broken(*arguments, **options):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(openrouter_client, "transcribe", broken)
    with pytest.raises(RuntimeError):
        run_directly(workspace, document, store)
    (send,) = store.egress()
    assert send["status"] == "failed" and send["requests"] == 0


def test_the_first_error_is_raised_when_the_send_record_cannot_be_closed(
    workspace, monkeypatch, caplog
):
    document = workspace.report()
    store = ClinicalStore(workspace.home)

    def locked(*arguments):
        raise sqlite3.OperationalError("database is locked")

    def unwritable(*arguments):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "record_crosscheck", locked)
    monkeypatch.setattr(store, "finish_egress", unwritable)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        run_directly(workspace, document, store)
    assert "send record could not be closed" in caplog.text


def test_nul_from_the_second_reading_is_never_stored(workspace, monkeypatch):
    document = workspace.report(date=None)
    store = ClinicalStore(workspace.home)
    real = openrouter_client.transcribe

    def with_nul(*arguments, **options):
        reading = real(*arguments, **options)
        rows = [
            {**reading.rows[0], "name": "Ferri\x00tina", "date": "13/02/\x002011"},
            {**reading.rows[1], "value": "\x00"},
            *[{**entry, "unit": entry["unit"] + "\x00"} for entry in reading.rows[2:]],
        ]
        return reading._replace(rows=rows)

    monkeypatch.setattr(openrouter_client, "transcribe", with_nul)
    result = run_directly(workspace, document, store)
    stored = json.dumps([store.review(document), store.egress(), store.status()])
    assert "\\u0000" not in json.dumps(result) and "\\u0000" not in stored
    assert result["items"][0]["outcome"] == "agree"
    # A row that was nothing but NUL is not a reading of the line.
    assert result["items"][1] == {**result["items"][1], "outcome": "local_only", "model": None}
    assert result["date"]["status"] == "agreed"


def test_nul_in_the_provider_answer_is_removed_by_the_parser(workspace):
    document = workspace.report()
    workspace.provider = Provider(completion([row("Ferri\u0000tina", "222\u0000", "ng/mL")]))
    result = workspace.crosscheck(document)[1]
    assert result["items"][0]["outcome"] == "agree"
    stored = json.dumps([workspace.get(f"/documents/{document}/review"), workspace.get("/egress")])
    assert "\\u0000" not in stored


def test_without_configuration_nothing_is_rendered_or_sent(workspace, monkeypatch):
    document = workspace.report()
    path = f"/documents/{document}/crosscheck"
    assert workspace.get("/crosscheck/config") == {
        "configured": True,
        "model": "anthropic/claude-opus-5.5",
        "reason": None,
        "renderer": clinical_exams.can_render_pdf_pages(),
        "max_pages": 16,
    }
    workspace.configure(model="synthetic/reader-2")
    assert workspace.get("/crosscheck/config")["model"] == "synthetic/reader-2"
    for key, model, reason in (
        ("", "", "key-missing"),
        ("too short", "", "key-invalid"),
        (KEY, "not a model", "model-invalid"),
    ):
        workspace.configure(key, model)
        assert workspace.get("/crosscheck/config") == {
            "configured": False,
            "model": None,
            "reason": reason,
            "renderer": clinical_exams.can_render_pdf_pages(),
            "max_pages": 16,
        }
        assert workspace.crosscheck(document) == (503, {"detail": "Cross-check is not set up"})
    workspace.env_file.unlink()
    assert workspace.get("/crosscheck/config")["configured"] is False
    assert workspace.crosscheck(document) == (503, {"detail": "Cross-check is not set up"})
    assert workspace.provider.requests == [] and workspace.renderer.calls == []
    assert workspace.get("/egress") == {"sends": []}
    assert workspace.get(f"/documents/{document}/review")["crosscheck"] is None
    assert workspace.get("/status")["results"] == []

    # The configuration is read for each request; a process variable takes precedence.
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setenv("OPENROUTER_MODEL", "synthetic/from-process")
    assert workspace.get("/crosscheck/config")["model"] == "synthetic/from-process"
    assert workspace.send("POST", path, data={"consent": True})[0] == 200
    assert json.loads(workspace.provider.requests[0].body)["model"] == "synthetic/from-process"
    assert KEY not in b"".join(workspace.bodies).decode()


def test_consent_origin_and_category_are_required_before_anything_is_sent(workspace):
    document = workspace.report()
    path = f"/documents/{document}/crosscheck"
    for body in ({}, {"consent": False}, {"consent": "true"}, {"consent": 1}, {"consent": None}):
        assert workspace.send("POST", path, data=body) == (
            422,
            {"detail": "Confirm that the full pages may be sent"},
        )
    assert workspace.send("POST", path, data={"consent": True, "extra": 1})[0] == 422
    assert workspace.send("POST", path, data=b"consent=true")[0] == 422
    assert workspace.crosscheck(document, origin=None)[0] == 403
    assert workspace.crosscheck(document, peer="192.0.2.10")[0] == 403
    assert workspace.crosscheck(document, origin="https://synthetic.example.invalid")[0] == 403
    for other in ("/crosscheck/config", "/egress", "/panels"):
        assert workspace.send("GET", other, peer="192.0.2.10")[0] == 403
        assert workspace.send("GET", other, origin=None)[0] == 200
    assert workspace.crosscheck("0" * 32)[0] == 404
    assert workspace.crosscheck("not-an-identifier")[0] == 404

    # The category the owner keeps decides, whatever the extractor made of the file.
    patch = {"category": "other", "date": None}
    assert workspace.send("PATCH", f"/documents/{document}", data=patch)[0] == 200
    assert workspace.crosscheck(document) == (
        422,
        {"detail": "Only a lab report can be cross-checked"},
    )
    order = workspace.report("Pedido de exames\nFerritina\n", PDF + b"order", category="request")
    assert workspace.crosscheck(order)[0] == 422
    assert workspace.provider.requests == [] and workspace.renderer.calls == []
    assert workspace.get("/egress") == {"sends": []}


@pytest.mark.parametrize(
    ("answers", "reason", "requests"),
    [
        ([Response(500, b"synthetic")], "provider-error", 2),
        ([Response(404, b'{"error": {"message": "No endpoints found"}}')], "provider-error", 1),
        ([Response(401, b"{}")], "provider-rejected-key", 1),
        ([TimeoutError("synthetic")], "provider-timeout", 1),
        ([completion("The pages show a ferritin of 80.")], "provider-invalid-response", 1),
        ([completion([{"page": 9, "test_name_as_printed": "x"}])], "provider-invalid-response", 1),
        ([Response(200, b'{"error": {"message": "synthetic"}}')], "provider-error", 1),
    ],
)
def test_provider_failures_import_nothing_and_are_logged_as_sends(
    workspace, caplog, answers, reason, requests
):
    document = workspace.report()
    workspace.provider = Provider(*answers)
    assert workspace.crosscheck(document) == (502, {"detail": reason})
    assert len(workspace.provider.requests) == requests
    assert workspace.get("/status")["results"] == []
    assert workspace.get(f"/documents/{document}/review")["crosscheck"] is None
    # The pages may have left the computer, so the attempt is listed.
    (send,) = workspace.get("/egress")["sends"]
    assert (send["status"], send["requests"], send["page_count"]) == (reason, requests, 1)
    assert "counts" not in send
    assert KEY not in b"".join(workspace.bodies).decode() + caplog.text
    # A later attempt that succeeds imports as usual.
    workspace.provider = Provider()
    assert workspace.crosscheck(document)[1]["imported"] == 2


def test_a_failed_first_attempt_is_retried_once_and_then_imported(workspace):
    document = workspace.report()
    workspace.provider = Provider(Response(503, b""), completion())
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["imported"] == 2
    assert workspace.get("/egress")["sends"][0]["requests"] == 2


def test_pages_that_cannot_be_rendered_fail_before_anything_is_sent(workspace):
    document = workspace.report()
    workspace.renderer = Renderer(available=False)
    assert workspace.crosscheck(document) == (502, {"detail": "render-failed"})
    assert workspace.provider.requests == [] and workspace.get("/egress") == {"sends": []}


def test_error_text_that_quotes_the_request_never_reaches_a_response_or_log(workspace, caplog):
    caplog.set_level(logging.DEBUG)
    document = workspace.report()

    def leaky(sent):
        raise OSError(f"synthetic failure quoting {sent.headers['Authorization']}")

    workspace.provider = Provider(leaky)
    assert workspace.crosscheck(document) == (502, {"detail": "provider-error"})
    workspace.get("/egress")
    workspace.get(f"/documents/{document}/review")
    assert KEY not in b"".join(workspace.bodies).decode() + caplog.text
    assert "Cross-check failed: provider-error after 2 request(s)" in caplog.text
    # The stored record and send log hold no credential either.
    store = ClinicalStore(workspace.home)
    workspace.provider = Provider()
    workspace.crosscheck(document)
    stored = json.dumps([store.egress(), store.review(document), store.status()])
    assert KEY not in stored and "Bearer" not in stored and "sk-or" not in stored


def test_only_the_pages_that_were_sent_are_compared(workspace):
    text = LAB + "\f\fLaudo laboratorial\nCreatinina 1,3 mg/dL\n"
    document = workspace.report(text)
    workspace.renderer = Renderer(pages=(1, 2), total=5)
    code, result = workspace.crosscheck(document)
    assert code == 200
    assert (result["pages_sent"], result["pages_total"]) == ([1, 2], 5)
    # The row on page 3 was not checked: it has no outcome and simply stays pending.
    assert "creatinine" not in [item["exam_key"] for item in result["items"] if item["local"]]
    assert result["counts"]["not_covered"] == 1 and result["pending"] == 4
    candidates = workspace.get(f"/documents/{document}/review")["candidates"]
    local = [entry for entry in candidates if entry["source"] == "local"]
    assert "outcome" not in local[-1] and local[-1]["source_page"] == 3
    body = json.loads(workspace.provider.requests[0].body)
    labels = [part["text"] for part in body["messages"][1]["content"][1:] if part["type"] == "text"]
    assert labels == ["Page 1", "Page 2"]
    assert workspace.get("/egress")["sends"][0]["pages"] == [1, 2]


def test_a_saved_image_is_sent_as_it_is_and_can_only_show_what_the_model_read(workspace):
    fields = {**DOC_FIELDS, "filename": "synthetic.png"}
    created = request(
        workspace.app,
        "POST",
        BASE + "/documents",
        data=PNG,
        headers={"content-type": "image/png", "x-clinical-metadata": doc_metadata(fields)},
    )
    assert created[0] == 201
    document = json.loads(created[2])["id"]
    code, result = workspace.crosscheck(document)
    assert code == 200 and (result["imported"], result["pending"]) == (0, 0)
    assert {item["outcome"] for item in result["items"]} == {"model_only"}
    assert result["date"]["status"] == "missing" and workspace.renderer.calls == []
    body = json.loads(workspace.provider.requests[0].body)
    image = body["messages"][1]["content"][2]["image_url"]["url"]
    assert image.startswith("data:image/png;base64,")


def test_a_second_cross_check_of_the_same_document_is_refused_while_one_runs(workspace):
    document = workspace.report()
    other = workspace.report(LAB, PDF + b"other")
    started, release = threading.Event(), threading.Event()

    def slow(sent):
        started.set()
        assert release.wait(5)
        return completion()

    workspace.provider = Provider(slow)
    path = BASE + "/documents/{}/crosscheck"

    async def overlapping():
        first = asyncio.create_task(
            call(workspace.app, "POST", path.format(document), data={"consent": True})
        )
        await asyncio.to_thread(started.wait, 5)
        second = await call(workspace.app, "POST", path.format(document), data={"consent": True})
        # Another document is not held up by the one in progress.
        release.set()
        third = await call(workspace.app, "POST", path.format(other), data={"consent": True})
        return await first, second, third

    first, second, third = asyncio.run(overlapping())
    assert (first[0], second[0], third[0]) == (200, 409, 200)
    assert json.loads(second[2]) == {"detail": "A cross-check of this document is already running"}
    assert json.loads(first[2])["imported"] == 2
    # Once it has finished the document can be checked again.
    assert workspace.crosscheck(document)[0] == 200


def test_results_saved_before_the_cross_check_existed_read_as_owner_results(workspace):
    document = workspace.report()
    store = ClinicalStore(workspace.home)
    # Rows as the earlier versions wrote them: no verification label and no exam key.
    manual = store.save_entry(
        {"date": "2010-05-01", "name": "Ferritina", "value": "180", "unit": "ng/mL"}
    )
    earlier = {"name": "TSH", "value": "3,3", "unit": "mui/l", "source_page": 1}
    assert store.save_review(document, [earlier], "2011-02-13") == 1
    status = workspace.get("/status")
    assert {entry["verification"] for entry in status["results"]} == {"owner"}
    assert all("exam_key" not in entry for entry in status["results"])
    created = workspace.send(
        "POST",
        "/results",
        data={"date": "2010-06-01", "name": "Synthetic marker", "value": "1", "unit": ""},
    )
    assert created[0] == 201 and created[1]["verification"] == "owner"

    # The cross-check leaves them alone and skips the row the owner already approved.
    result = workspace.crosscheck(document)[1]
    assert result["imported"] == 2
    assert outcomes(result["items"])[1] == ("tsh", "value_mismatch", True)
    view = workspace.get("/panels")
    tests = {test["name"]: test for group in view["groups"] for test in group["tests"]}
    assert [group["key"] for group in view["groups"]] == ["iron", "thyroid", "coeliac", "other"]
    ferritin = tests["Ferritin"]["results"]
    assert [(entry["date"], entry["verification"]) for entry in ferritin] == [
        ("2011-02-13", "machine-checked"),
        ("2010-05-01", "owner"),
    ]
    assert ferritin[0]["flag"] == "within" and ferritin[0]["reference"] == "22 a 444"
    assert (ferritin[0]["reference_low"], ferritin[0]["reference_high"]) == (22.0, 444.0)
    assert ferritin[0]["document_id"] == document and ferritin[0]["source_page"] == 1
    assert ferritin[1]["id"] == manual["id"] and ferritin[1]["document_id"] is None
    assert tests["TSH"]["results"][0]["verification"] == "owner"
    assert tests["Tissue transglutaminase IgA"]["results"][0]["numeric"] is None
    assert tests["Synthetic marker"]["exam_key"] is None
    assert view["counts"] == {
        "groups": 4,
        "tests": 4,
        "results": 5,
        "owner": 3,
        "machine_checked": 2,
    }


def test_a_store_from_before_the_cross_check_gains_its_table_without_losing_rows(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = ClinicalStore(tmp_path)
    fields = {"title": "Synthetic", "filename": "synthetic.pdf", "media_type": "application/pdf"}
    saved, _ = store.capture_document(
        {**fields, "category": "lab", "date": None, "_review": review_of(LAB)}, PDF
    )
    store.save_entry({"date": "2010-05-01", "name": "Ferritina", "value": "180", "unit": "ng/mL"})
    with closing(sqlite3.connect(tmp_path / "clinical.sqlite3")) as connection, connection:
        connection.execute("DROP TABLE egress")
    reopened = ClinicalStore(tmp_path)
    assert reopened.egress() == [] and len(reopened.results()) == 1
    assert reopened.review(saved["id"])["crosscheck"] is None
    assert reopened.crosscheck_queue() == [saved["id"]]
    assert "crosscheck" not in reopened.status()["documents"][0]


@pytest.fixture
def command(monkeypatch, tmp_path):
    """Load the import script the way `python -m scripts.import_clinical_folder` runs it."""
    checkout = Path(__file__).resolve().parents[2]
    loaded = set(sys.modules)
    monkeypatch.syspath_prepend(str(checkout))
    spec = importlib.util.spec_from_file_location(
        "synthetic_crosscheck_command", checkout / "scripts" / "import_clinical_folder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The script uses its own copies of the backend modules; they get the same guards.
    client = sys.modules["src.api.openrouter_client"]
    monkeypatch.setattr(client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.setattr(client, "_pause", lambda seconds: None)
    yield module
    for name in set(sys.modules) - loaded:
        if name.split(".")[0] == "src":
            del sys.modules[name]


def test_crosscheck_command_prints_counts_only(tmp_path, monkeypatch, capsys, command):
    home = tmp_path / "profile"
    home.mkdir()
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    env_file = tmp_path / "checkout" / ".env"
    env_file.parent.mkdir()
    client = sys.modules["src.api.openrouter_client"]
    exams = sys.modules["src.api.clinical_exams"]
    provider = Provider()
    renderer = Renderer()
    monkeypatch.setattr(client, "DEFAULT_ENV_FILE", env_file)
    monkeypatch.setattr(client, "_https_transport", lambda sent: provider(sent))
    monkeypatch.setattr(exams, "render_pdf_pages", lambda raw, **options: renderer(raw, **options))
    store = command.ClinicalStore(home)
    fields = {"filename": "synthetic.pdf", "media_type": "application/pdf", "date": None}
    for number, category in enumerate(("lab", "lab", "request", "other")):
        store.capture_document(
            {
                **fields,
                "title": f"Synthetic private title {number}",
                "category": category,
                "_review": review_of(LAB),
            },
            PDF + bytes([number]),
        )
    store.capture_document(
        {**fields, "title": "Synthetic image", "category": "lab", "media_type": "image/png"}, PNG
    )

    def run(*arguments):
        monkeypatch.setattr(
            sys, "argv", ["import_clinical_folder", "--home", str(home), *arguments]
        )
        code = 0
        try:
            command.main()
        except SystemExit as stopped:
            code = stopped.code
        printed = capsys.readouterr()
        # Counts only: no title, file name, exam name, value or credential.
        for line in printed.out.splitlines():
            assert re.fullmatch(r"[a-z_-]+: \d+", line), line
        for private in ("Synthetic", "Ferritin", "ng/mL", "synthetic.pdf", KEY, "sk-or"):
            assert private not in printed.out + printed.err
        counts = dict(line.split(": ") for line in printed.out.splitlines())
        return code, {label: int(count) for label, count in counts.items()}, printed.err

    consent = "--i-consent-to-send-full-pages"
    # Without the consent flag, and with options that do not belong together, nothing runs.
    for arguments in (
        ["--crosscheck"],
        ["--crosscheck", "--force"],
        ["--crosscheck", consent, str(tmp_path)],
        ["--crosscheck", consent, "--refresh"],
        ["--crosscheck", consent, "--apply"],
        ["--refresh", "--force"],
        ["--refresh", consent],
    ):
        assert run(*arguments)[0] == 2
    # Without a key the run stops before any document is opened.
    code, counts, message = run("--crosscheck", consent)
    assert (code, counts) == (1, {}) and "not set up" in message
    assert provider.requests == [] and renderer.calls == []

    env_file.write_text(f"OPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=\n", "utf-8")
    code, counts, _ = run("--crosscheck", consent)
    assert code == 0
    assert counts == {
        "completed": 2,
        "date_agreed": 2,
        "documents": 2,
        "imported": 4,
        "pending": 6,
        "rows_agree": 4,
        "rows_local_only": 2,
        "rows_model_only": 2,
        "rows_not_covered": 0,
        "rows_unit_mismatch": 2,
        "rows_unrecognised": 2,
        "rows_value_mismatch": 2,
        # Added deliberately (OCR-AGREE-07): the scan-strict outcomes, zero for text layers.
        "rows_range_mismatch": 0,
        "rows_flag_mismatch": 0,
    }
    assert len(provider.requests) == 2 and len(store.status()["results"]) == 4
    # Documents that already have a record are left alone unless forced.
    assert run("--crosscheck", consent) == (0, {"documents": 0}, "")
    assert len(provider.requests) == 2

    # A second model can be run over the same documents; saved results stay as they are.
    env_file.write_text(f"OPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=synthetic/reader-2\n", "utf-8")
    code, counts, _ = run("--crosscheck", consent, "--force")
    assert code == 0 and (counts["documents"], counts["imported"], counts["rows_agree"]) == (
        2,
        0,
        4,
    )
    assert [json.loads(sent.body)["model"] for sent in provider.requests] == [
        "anthropic/claude-opus-5.5",
        "anthropic/claude-opus-5.5",
        "synthetic/reader-2",
        "synthetic/reader-2",
    ]
    assert len(store.status()["results"]) == 4
    sends = store.egress()
    assert [send["model"] for send in sends] == ["synthetic/reader-2"] * 2 + [
        "anthropic/claude-opus-5.5"
    ] * 2
    assert all(send["counts"]["agree"] == 2 for send in sends)

    # One document failing does not stop the next one.
    provider.answers = [Response(500, b""), Response(500, b""), completion()]
    code, counts, message = run("--crosscheck", consent, "--force")
    assert code == 2 and "could not be cross-checked" in message
    assert (counts["documents"], counts["completed"], counts["failed_provider-error"]) == (2, 1, 1)
    # A rejected key does: every later send would fail the same way.
    provider.answers = [Response(401, b"{}")]
    sent_before = len(provider.requests)
    code, counts, _ = run("--crosscheck", consent, "--force")
    assert code == 2
    assert counts == {"documents": 2, "failed_provider-rejected-key": 1, "not_attempted": 1}
    assert len(provider.requests) == sent_before + 1
    missing = tmp_path / "missing"
    monkeypatch.setattr(
        sys, "argv", ["import_clinical_folder", "--crosscheck", consent, "--home", str(missing)]
    )
    with pytest.raises(SystemExit) as stopped:
        command.main()
    assert stopped.value.code == 1 and not missing.exists()


def test_a_date_the_folder_import_read_is_marked_and_an_agreed_date_may_replace_it(
    workspace, monkeypatch, command, tmp_path
):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "synthetic-dated.pdf").write_bytes(PDF + b"dated")
    (folder / "synthetic-undated.pdf").write_bytes(PDF + b"undated")
    (folder / "synthetic-edited.pdf").write_bytes(PDF + b"edited")
    undated_text = LAB.replace("Data da coleta: 13/02/2011\n", "")
    texts = {b"dated": LAB, b"undated": undated_text, b"edited": LAB}
    monkeypatch.setattr(
        command,
        "inspect_pdf",
        lambda raw, *, private_directory: review_of(texts[raw.removeprefix(PDF)]),
    )
    counts = command.import_pdfs(folder, workspace.home)
    assert (counts["lab"], counts["added"]) == (3, 3)
    saved = {entry["title"]: entry for entry in workspace.get("/status")["documents"]}
    dated, undated = saved["synthetic-dated"], saved["synthetic-undated"]
    edited = saved["synthetic-edited"]
    assert (dated["date"], dated["date_source"]) == ("2011-02-13", "extracted")
    assert (undated["date"], undated["date_source"]) == (None, None)

    # Any owner edit of the date makes it the owner's; an agreed date never replaces it.
    path = f"/documents/{edited['id']}"
    changed = workspace.send("PATCH", path, data={"category": "lab", "date": "2011-02-12"})
    assert (changed[1]["date"], changed[1]["date_source"]) == ("2011-02-12", "owner")

    for document in (dated["id"], edited["id"]):
        assert workspace.crosscheck(document)[1]["date"]["status"] == "agreed"
    after = documents_by_id(workspace)
    assert (after[dated["id"]]["date"], after[dated["id"]]["date_source"]) == (
        "2011-02-13",
        "crosscheck-agreed",
    )
    assert (after[edited["id"]]["date"], after[edited["id"]]["date_source"]) == (
        "2011-02-12",
        "owner",
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows page rendering only")
def test_real_extraction_and_real_page_images_with_a_fake_provider(tmp_path):
    if not clinical_exams.can_render_pdf_pages() or not clinical_exams._pdftotext_path():
        pytest.skip("Local PDF text utility or Windows renderer unavailable")
    home = tmp_path / "profile"
    home.mkdir()
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY={KEY}\n", "utf-8")
    reading = [row("Creatinine", "0.80", "mg/dL", printed_date="2011-02-13")]
    provider = Provider(completion(reading))
    app = FastAPI()
    app.include_router(
        create_clinical_router(home, env_file=env_file, crosscheck_transport=provider)
    )
    pdf = _synthetic_pdf(
        (("Laboratory report", "Collection date: 2011-02-13", "Creatinine: 0.80 mg/dL"),), size=16
    )
    code, record = upload(app, pdf)
    assert code == 201 and record["candidate_count"] == 1
    path = f"{BASE}/documents/{record['id']}/crosscheck"
    status, _, body = request(app, "POST", path, data={"consent": True})
    result = json.loads(body)
    if status == 502 and result == {"detail": "render-failed"}:
        pytest.skip("Windows PDF renderer unavailable")
    assert status == 200 and (result["imported"], result["pending"]) == (1, 0)
    assert (result["pages_sent"], result["pages_total"]) == ([1], 1)
    assert result["items"][0]["outcome"] == "agree" and result["date"]["status"] == "agreed"
    sent = json.loads(provider.requests[0].body)["messages"][1]["content"]
    assert [part["type"] for part in sent] == ["text", "text", "image_url"]
    kind, encoded = sent[2]["image_url"]["url"].split(",", 1)
    image = b64decode(encoded)
    assert kind == "data:image/png;base64" and image.startswith(b"\x89PNG\r\n\x1a\n")
    assert max(struct.unpack(">II", image[16:24])) == 2000
    # Only the encrypted store and its key remain in the profile.
    assert sorted(item.name for item in home.iterdir()) == ["clinical.sqlite3", "store-key"]


# ------------------------------------------------- scan-strict agreement (OCR-AGREE-07)

SCANNED = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "Ferritina 222 ng/mL  [22 a 444]\n"
    "TSH: 3,3 mUI/L\n"
    "Zinco: 111,0 µg/dL\n"
    # Read on this PC only: the canary that must never leave the computer (11.3).
    "Glicose 987,6 mg/dL\n"
    "Antitransglutaminase IgA: Não reagente\n"
)


def strict_row(name, value, unit="", reference=None, flag=None, page=1):
    return {
        **row(name, value, unit, page),
        "reference_range_as_printed": reference,
        "flag_as_printed": flag,
    }


SCANNED_READING = [
    strict_row("Ferritina", "222", "ng/mL", reference="22 a 444"),
    # The model reads a flag this PC did not: entered by hand.
    strict_row("TSH", "3,3", "mUI/L", flag="H"),
    # The decimal mark differs; one mark followed by one digit can only be a decimal mark.
    strict_row("Zinco", "111.0", "µg/dL"),
    strict_row("Antitransglutaminase IgA", "NAO REAGENTE"),
    strict_row("Creatinina", "1,3", "mg/dL", reference="0,5 a 1,5", flag="H"),
]


def scanned_report(workspace, engine="tesseract", text=SCANNED):
    review = review_of(text, method="ocr", ocr_engine=engine, ocr_pages_read=1, ocr_pages_total=2)
    workspace.monkeypatch.setattr(
        "api.clinical_exams.inspect_pdf", lambda raw, *, private_directory: review
    )
    code, record = upload(workspace.app, PDF)
    assert code == 201
    return record["id"]


def test_a_scanned_report_saves_only_rows_both_readings_give_in_full(workspace, monkeypatch):
    # The rule follows the stored review, not the environment.
    monkeypatch.setenv("PHI_OCR_ENGINE", "none")
    document = scanned_report(workspace)
    workspace.renderer = Renderer(pages=(1, 2))
    workspace.provider = Provider(completion(SCANNED_READING))
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["agreement_rule"] == "scan-strict"
    assert outcomes(result["items"]) == [
        ("ferritin", "agree", True),
        ("tsh", "flag_mismatch", False),
        ("zinc", "agree", True),
        ("glucose", "local_only", False),
        ("ttg_iga", "agree", True),
        ("creatinine", "model_only", False),
    ]
    assert result["counts"] == {
        "agree": 3,
        "value_mismatch": 0,
        "unit_mismatch": 0,
        "local_only": 1,
        "model_only": 1,
        "range_mismatch": 0,
        "flag_mismatch": 1,
        "unrecognised": 0,
        "not_covered": 0,
    }
    tsh = result["items"][1]
    assert tsh["local"] == {"value": "3,3", "unit": "mUI/L", "reference": None, "flag": None}
    assert tsh["model"] == {"value": "3,3", "unit": "mUI/L", "reference": None, "flag": "H"}
    assert result["items"][0]["local"]["reference"] == "22 a 444"

    # Saved: machine-checked, marked scan-strict, and the value is this PC's candidate (L4).
    saved = {entry["exam_key"]: entry for entry in workspace.get("/status")["results"]}
    assert set(saved) == {"ferritin", "zinc", "ttg_iga"}
    assert saved["zinc"]["value"] == "111,0"
    assert {entry["agreement"] for entry in saved.values()} == {"scan-strict"}
    assert {entry["verification"] for entry in saved.values()} == {"machine-checked"}
    panels = workspace.get("/panels")
    marks = {
        test["exam_key"]: [row["agreement"] for row in test["results"]]
        for group in panels["groups"]
        for test in group["tests"]
    }
    assert marks == {
        "ferritin": ["scan-strict"],
        "zinc": ["scan-strict"],
        "ttg_iga": ["scan-strict"],
    }

    # The rows not saved are typed by hand: no value read on this PC is offered (4.1).
    review = workspace.get(f"/documents/{document}/review")
    assert review["agreement_rule"] == "scan-strict"
    assert (review["ocr_pages_read"], review["ocr_pages_total"]) == (1, 2)
    local = [entry for entry in review["candidates"] if entry["source"] == "local"]
    assert [(entry["exam_key"], entry["approved"], entry.get("by_hand")) for entry in local] == [
        ("ferritin", True, None),
        ("tsh", False, True),
        ("zinc", True, None),
        ("glucose", False, True),
        ("ttg_iga", True, None),
    ]
    for entry in local:
        if entry.get("by_hand"):
            assert not {"value", "unit", "reference_range", "printed_flag"} & set(entry)
            # The reason stays: the outcome of the comparison (section 6, B5).
            assert entry["outcome"] in {"flag_mismatch", "local_only"}
        else:
            assert entry["value"] and entry["outcome"] == "agree"
    assert local[0]["value"] == "222"
    # The AI-only row is an AI draft with the flag the model read (4.2).
    (draft,) = [entry for entry in review["candidates"] if entry["source"] == "model"]
    assert (draft["exam_key"], draft["value"], draft["printed_flag"]) == ("creatinine", "1,3", "H")

    # A by-hand row is never approved from the review, whatever the request says.
    before = workspace.get("/status")["results"]
    for indices in ([1], [3], [0, 1]):
        status, answer = workspace.send(
            "POST",
            f"/documents/{document}/review",
            data={"date": "2011-02-13", "indices": indices},
        )
        assert (status, answer) == (
            409,
            {
                "detail": "This row was read from a scanned page and was not saved by the "
                "two-reading check. Enter the value by hand from the report."
            },
        )
    assert workspace.get("/status")["results"] == before
    # The AI draft is still approved one by one, as before.
    index = review["candidates"].index(draft)
    approval = {"date": draft["date"], "indices": [index]}
    assert workspace.send("POST", f"/documents/{document}/review", data=approval) == (
        200,
        {"saved": 1},
    )

    # What was sent: the page hashes, and never a value read only on this PC (C5, 11.3).
    (send,) = workspace.get("/egress")["sends"]
    assert send["page_sha256"] == [hashlib.sha256(PNG).hexdigest()] * 2
    (sent,) = workspace.provider.requests
    assert b"987" not in sent.body and b"Glicose" not in sent.body


def test_windows_ocr_rows_are_judged_strictly_but_stay_offered(workspace):
    document = scanned_report(workspace, engine="windows")
    workspace.provider = Provider(completion(SCANNED_READING))
    result = workspace.crosscheck(document)[1]
    assert result["agreement_rule"] == "scan-strict"
    assert result["counts"]["flag_mismatch"] == 1 and result["imported"] == 3
    review = workspace.get(f"/documents/{document}/review")
    tsh = next(entry for entry in review["candidates"] if entry["exam_key"] == "tsh")
    assert "by_hand" not in tsh and tsh["value"] == "3,3"
    index = review["candidates"].index(tsh)
    approval = {"date": "2011-02-13", "indices": [index]}
    assert workspace.send("POST", f"/documents/{document}/review", data=approval) == (
        200,
        {"saved": 1},
    )


def test_a_tesseract_report_without_a_check_offers_no_values(workspace):
    document = scanned_report(workspace)
    review = workspace.get(f"/documents/{document}/review")
    assert review["agreement_rule"] == "scan-strict" and review["crosscheck"] is None
    assert review["candidates"] and all(entry["by_hand"] for entry in review["candidates"])
    assert all("value" not in entry and "unit" not in entry for entry in review["candidates"])
    assert [entry["source_page"] for entry in review["candidates"]] == [1] * 5
    summary = workspace.get("/status")["documents"][0]
    # OCR-AGREE-12 D1: rows to type by hand are counted apart; none waits for approval.
    assert (summary["by_hand_count"], summary["pending_count"]) == (5, 0)
    assert review["pending_count"] == 0


def test_a_text_layer_report_keeps_the_value_unit_rule_with_strict_values(workspace):
    document = workspace.report()
    rows = [strict_row("Ferritina", "222", "ng/mL", flag="H"), strict_row("TSH", "33", "mUI/L")]
    workspace.provider = Provider(completion(rows))
    result = workspace.crosscheck(document)[1]
    assert result["agreement_rule"] == "value-unit"
    # The flag is not compared under value-unit, and "33" is never "3,3" (M3).
    assert outcomes(result["items"])[:2] == [
        ("ferritin", "agree", True),
        ("tsh", "value_mismatch", False),
    ]
    assert result["items"][0]["local"] == {"value": "222", "unit": "ng/mL"}
    assert result["counts"]["range_mismatch"] == result["counts"]["flag_mismatch"] == 0
    saved = workspace.get("/status")["results"]
    assert [entry.get("agreement") for entry in saved] == [None]
    review = workspace.get(f"/documents/{document}/review")
    assert review["agreement_rule"] == "value-unit"
    assert not any(entry.get("by_hand") for entry in review["candidates"])


@pytest.mark.parametrize(
    ("engine", "required"), [("tesseract", True), ("windows", False), (None, False)]
)
def test_by_hand_rows_are_signalled_only_where_values_are_removed(
    workspace, monkeypatch, engine, required
):
    """OCR-AGREE-07c: one boolean, from the stored review, where the pages read the check."""
    # The environment never decides it.
    monkeypatch.setenv("PHI_OCR_ENGINE", "windows" if engine == "tesseract" else "tesseract")
    document = workspace.report() if engine is None else scanned_report(workspace, engine)
    review = workspace.get(f"/documents/{document}/review")
    assert review["by_hand_required"] is required
    assert any(entry.get("by_hand") for entry in review["candidates"]) is required
    summary = workspace.get("/status")["documents"][0]
    assert "crosscheck" not in summary  # no check yet: no check summary either
    workspace.renderer = Renderer(pages=(1, 2))
    workspace.provider = Provider(completion(SCANNED_READING))
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["by_hand_required"] is required
    assert result["agreement_rule"] == ("value-unit" if engine is None else "scan-strict")
    summary = workspace.get("/status")["documents"][0]
    assert summary["crosscheck"]["by_hand_required"] is required
    assert workspace.get(f"/documents/{document}/review")["by_hand_required"] is required
    # Only a lab document has rows to type by hand.
    status, _ = workspace.send(
        "PATCH", f"/documents/{document}", data={"category": "imaging", "date": None}
    )
    assert status == 200
    assert workspace.get(f"/documents/{document}/review")["by_hand_required"] is False
    assert workspace.get("/status")["documents"][0]["crosscheck"]["by_hand_required"] is False


def test_sends_logged_before_page_hashes_read_null(workspace):
    store = ClinicalStore(workspace.home)
    document = workspace.report()
    store.log_egress(
        {
            "document_id": document,
            "title": "Synthetic",
            "at": "2011-02-13T10:00:00Z",
            "model": "synthetic/reader",
            "pages": [1],
            "page_count": 1,
            "provider": {},
            "status": "started",
            "requests": 0,
        }
    )
    (send,) = workspace.get("/egress")["sends"]
    assert send["page_sha256"] is None


def test_rejudging_a_row_uses_the_stored_rule():
    from api.personal_clinical import _review_candidates

    row = {
        "exam_key": "ferritin",
        "name": "Ferritin",
        "value": "222",
        "unit": "ng/mL",
        "source_page": 1,
        "printed_flag": "H",
    }
    draft = {
        "exam_key": "ferritin",
        "name": "Ferritin",
        "printed_name": "Ferritina",
        "value": "222",
        "unit": "ng/ml",
        "source_page": 1,
        "source": "model",
        "outcome": "model_only",
    }
    for rule, outcome in (
        (None, "agree"),
        ("value-unit", "agree"),
        ("scan-strict", "flag_mismatch"),
    ):
        record = {"items": []} | ({} if rule is None else {"agreement_rule": rule})
        entry = {
            "category": "lab",
            "_review": {"candidates": [row], "method": "ocr", "ocr_engine": "windows"},
            "_crosscheck": record,
            "_model_drafts": [draft],
        }
        (offered,) = _review_candidates(entry, set())
        assert offered["outcome"] == outcome, rule


# ------------------------------------------- stop all sharing and changed reviews (12-FIX)


class SharedStateStore(ClinicalStore):
    """The SQLite store with the persisted sharing read the PostgreSQL store has.

    `state` is what `health.sharing_state` would read; an exception instance is raised, as an
    unreadable row or a storage error would be."""

    def __init__(self, home, state):
        super().__init__(home)
        self.state = state
        self.reads = 0

    def sharing_state(self):
        self.reads += 1
        if isinstance(self.state, BaseException):
            raise self.state
        return dict(self.state)


SHARING_ON = {"stopped": False, "changed_at": "2026-12-12T08:00:00Z", "revision": 1}
SHARING_OFF = {"stopped": True, "changed_at": "2026-12-12T09:00:00Z", "revision": 2}


@pytest.fixture
def latch(monkeypatch):
    from api.research import share_switch

    fresh = share_switch.StopLatch()
    monkeypatch.setattr(share_switch, "LATCH", fresh)
    return fresh


def shared_workspace(workspace, state):
    store = SharedStateStore(workspace.home, state)
    workspace.app = FastAPI()
    workspace.app.include_router(
        create_clinical_router(
            workspace.home,
            store=store,
            env_file=workspace.env_file,
            crosscheck_transport=lambda sent: workspace.provider(sent),
            render_pages=lambda raw, **options: workspace.renderer(raw, **options),
        )
    )
    return store


def nothing_left(workspace, document):
    assert workspace.provider.requests == []
    assert workspace.get("/egress") == {"sends": []}
    assert workspace.get(f"/documents/{document}/review")["crosscheck"] is None
    assert workspace.get("/status")["results"] == []


def test_the_process_stop_latch_refuses_the_check_before_any_page_is_drawn(workspace, latch):
    """Security M-1: "Stop all sharing" also stops the lab cross-check."""
    document = workspace.report()
    latch.stop()
    assert workspace.crosscheck(document) == (403, {"detail": "sharing_stopped"})
    assert workspace.renderer.calls == []
    nothing_left(workspace, document)


@pytest.mark.parametrize(
    "state",
    [SHARING_OFF, RuntimeError("synthetic unreadable state"), None],
    ids=["stopped", "unreadable", "missing-row"],
)
def test_a_persisted_or_unreadable_stop_refuses_the_check(workspace, latch, state):
    """A stop saved by another process holds, and a state that cannot be read is a stop (N3)."""
    if state is None:
        from api.localdb.askme_store import SharingStateUnreadable

        state = SharingStateUnreadable()
    store = shared_workspace(workspace, state)
    document = workspace.report()
    assert workspace.crosscheck(document) == (403, {"detail": "sharing_stopped"})
    assert store.reads == 1 and workspace.renderer.calls == []
    nothing_left(workspace, document)


def test_after_a_resume_the_check_runs_and_reads_the_state_fresh(workspace, latch):
    store = shared_workspace(workspace, SHARING_ON)
    document = workspace.report()
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["imported"] == 2
    # Read before drawing and again just before the send.
    assert store.reads == 2 and len(workspace.provider.requests) == 1
    store.state = SHARING_OFF
    assert workspace.crosscheck(document)[0] == 403
    assert len(workspace.provider.requests) == 1


def test_a_stop_made_while_pages_are_drawn_holds_before_the_send(workspace, latch):
    store = shared_workspace(workspace, SHARING_ON)
    document = workspace.report()
    drawn = workspace.renderer

    def draw_then_stop(raw, **options):
        store.state = SHARING_OFF
        return drawn(raw, **options)

    workspace.renderer = draw_then_stop
    assert workspace.crosscheck(document) == (403, {"detail": "sharing_stopped"})
    assert len(drawn.calls) == 1
    nothing_left(workspace, document)
    # The persisted stop was loaded into the process latch the other features check.
    assert latch.stopped


@pytest.mark.parametrize(
    "first",
    [Response(429, b""), Response(503, b""), OSError("synthetic")],
    ids=["429", "5xx", "os"],
)
@pytest.mark.parametrize("where", ["latch", "persisted"])
def test_a_stop_after_the_first_send_ends_the_check_before_its_retry(
    workspace, latch, first, where
):
    """HS-BATCH-3 m2: the retry after a 429, a 5xx or a connection error reads the stop again.
    No second send; the send is closed as "sharing-stopped" and no value is saved."""
    store = shared_workspace(workspace, SHARING_ON)
    document = workspace.report()

    def first_then_stop(sent):
        if where == "latch":
            latch.stop()
        else:
            store.state = SHARING_OFF
        if isinstance(first, BaseException):
            raise first
        return first

    workspace.provider = Provider(first_then_stop, completion())
    assert workspace.crosscheck(document) == (403, {"detail": "sharing_stopped_during"})
    assert len(workspace.provider.requests) == 1
    (send,) = workspace.get("/egress")["sends"]
    assert (send["status"], send["requests"]) == ("sharing-stopped", 1)
    assert "counts" not in send
    assert workspace.get(f"/documents/{document}/review")["crosscheck"] is None
    assert workspace.get("/status")["results"] == []


def test_a_retry_while_sharing_stays_on_is_still_sent(workspace, latch):
    store = shared_workspace(workspace, SHARING_ON)
    document = workspace.report()
    workspace.provider = Provider(Response(503, b""), completion())
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["imported"] == 2
    assert len(workspace.provider.requests) == 2
    # Read before drawing, before the send and before the retry.
    assert store.reads == 3


def changing_review(workspace, monkeypatch, store, change):
    """`store.record_crosscheck` that first replaces the stored review, as a re-extraction
    finishing while the check runs would."""
    import copy

    import api.personal_clinical as module

    monkeypatch.setattr(module, "_replaces", lambda previous, review: True)
    original = store.record_crosscheck

    def record(identifier, *arguments):
        review = copy.deepcopy(store.document(identifier)[0]["_review"])
        change(review)
        assert store._replace_review(identifier, review) == ["refreshed"]
        return original(identifier, *arguments)

    monkeypatch.setattr(store, "record_crosscheck", record)


def test_a_range_changed_while_the_check_ran_is_not_saved(workspace, monkeypatch):
    """Review L1: under scan-strict the saved range and flag are the compared ones."""
    document = scanned_report(workspace)
    workspace.provider = Provider(completion(SCANNED_READING))
    store = ClinicalStore(workspace.home)

    def new_range(review):
        ferritin = next(row for row in review["candidates"] if row["exam_key"] == "ferritin")
        ferritin["reference_range"] = "22 a 555"

    changing_review(workspace, monkeypatch, store, new_range)
    result = run_directly(workspace, document, store)
    assert result["agreement_rule"] == "scan-strict"
    assert outcomes(result["items"])[0] == ("ferritin", "agree", False)
    assert result["imported"] == 2
    saved = {entry["exam_key"] for entry in store.status()["results"]}
    assert saved == {"zinc", "ttg_iga"}


def test_a_flag_changed_while_the_check_ran_is_not_saved(workspace, monkeypatch):
    document = scanned_report(workspace)
    workspace.provider = Provider(completion(SCANNED_READING))
    store = ClinicalStore(workspace.home)

    def new_flag(review):
        zinc = next(row for row in review["candidates"] if row["exam_key"] == "zinc")
        zinc["printed_flag"] = "H"

    changing_review(workspace, monkeypatch, store, new_flag)
    result = run_directly(workspace, document, store)
    assert ("zinc", "agree", False) in outcomes(result["items"])
    assert {entry["exam_key"] for entry in store.status()["results"]} == {"ferritin", "ttg_iga"}


def test_a_review_that_changed_rule_while_the_check_ran_saves_nothing(workspace, monkeypatch):
    """Review L1: the stored review's rule is recomputed and must be the compared one."""
    document = scanned_report(workspace)
    workspace.provider = Provider(completion(SCANNED_READING))
    store = ClinicalStore(workspace.home)
    changing_review(workspace, monkeypatch, store, lambda review: review.update(method="text"))
    with pytest.raises(panel_crosscheck.CrossCheckFailure, match="review-changed"):
        run_directly(workspace, document, store)
    assert store.status()["results"] == [] and store.review(document)["crosscheck"] is None
    (send,) = store.egress()
    # HS-BATCH-3 m-E: closed as "review-changed", not as a failed save (the pages were sent).
    assert (send["status"], send["requests"]) == ("review-changed", 1)


def test_the_route_answers_409_when_the_review_changed_rule(workspace, monkeypatch):
    document = workspace.report()
    real = panel_crosscheck.agreement_rule
    calls = []

    def changed(review):
        # The rule `run` reads first, then the stored review's in the store: a text review that
        # was read again by OCR in between.
        calls.append(review)
        return real(review) if len(calls) == 1 else panel_crosscheck.SCAN_STRICT

    monkeypatch.setattr(panel_crosscheck, "agreement_rule", changed)
    status, body = workspace.crosscheck(document)
    assert status == 409
    assert body == {
        "detail": "This report was read again while the check ran, so nothing was saved. "
        "The pages had already been sent to OpenRouter; the send is listed under Sent off this "
        "PC. Run the check again."
    }
    assert workspace.get("/status")["results"] == []
