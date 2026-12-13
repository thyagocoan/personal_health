"""Synthetic attachment, local boundary, and reminder checks."""

import asyncio
import importlib.util
import json
import os
import secrets
import sys
import threading
import time
from base64 import b64encode
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI, HTTPException

from api import clinical_exams
from api.personal_clinical import MAX_DOCUMENT_BYTES, ClinicalStore, create_clinical_router

ORIGIN = "http://127.0.0.1:3110"
DOC_FIELDS = {
    "category": "lab",
    "title": "Synthetic report",
    "date": "2012-02-11",
    "note": "Synthetic review note",
    "filename": "synthetic résumé.pdf",
}
PDF = b"%PDF-1.4\nSynthetic private document bytes\n%%EOF"


async def call(
    app, method, path, *, query=None, data=b"", origin=ORIGIN, peer="127.0.0.1", headers=None
):
    request_headers = {"host": "127.0.0.1:3110", "content-type": "application/json"}
    if origin is not None:
        request_headers["origin"] = origin
    request_headers.update(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    events = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        events.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "query_string": urlencode(query or {}).encode(),
            "headers": [(key.encode(), value.encode()) for key, value in request_headers.items()],
            "client": (peer, 25137),
            "server": ("127.0.0.1", 3110),
        },
        receive,
        send,
    )
    response = events[0]
    body = b"".join(message.get("body", b"") for message in events[1:])
    return response["status"], dict(response["headers"]), body


def request(app, method, path, **options):
    return asyncio.run(call(app, method, path, **options))


def app_for(home):
    (home / "store-key").write_bytes(secrets.token_bytes(32))
    app = FastAPI()
    app.include_router(create_clinical_router(home))
    return app


def doc_metadata(fields):
    return b64encode(json.dumps(fields, ensure_ascii=False).encode("utf-8")).decode("ascii")


def test_restricts_read_and_write_to_loopback_and_origin(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/clinical/status"
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        assert request(app, "GET", path, **bad)[0] == 403
    assert request(app, "GET", path, origin=None)[0] == 200
    assert request(app, "POST", "/v1/clinical/results", origin=None)[0] == 403
    assert request(app, "DELETE", "/v1/clinical/reminder", origin=None)[0] == 403


def test_stores_encrypted_document_and_retries_without_duplicate(tmp_path, monkeypatch):
    inspections = []

    def inspect(raw, *, private_directory):
        inspections.append(private_directory)
        return clinical_exams.classify_exam_text(" ")

    monkeypatch.setattr("api.clinical_exams.inspect_pdf", inspect)
    app = app_for(tmp_path)
    options = {
        "data": PDF,
        "headers": {
            "content-type": "application/pdf",
            "x-clinical-metadata": doc_metadata(DOC_FIELDS),
        },
    }
    created = request(app, "POST", "/v1/clinical/documents", **options)
    assert created[0] == 201
    record = json.loads(created[2])
    # The upload says whether it stored a new document; the rest is the document summary.
    assert record.pop("created") is True
    retry = request(app, "POST", "/v1/clinical/documents", **options)
    assert retry[0] == 200
    assert json.loads(retry[2]) == {**record, "created": False}
    # A retry is answered from the stored record without extracting the PDF again.
    assert inspections == [tmp_path]
    status = json.loads(request(app, "GET", "/v1/clinical/status")[2])
    assert status == {"documents": [record], "results": [], "reminder": None, "followup": []}
    download = f"/v1/clinical/documents/{record['id']}"
    fetched = request(app, "GET", download, origin=None)
    assert fetched[0] == 200 and fetched[2] == PDF
    assert fetched[1][b"content-disposition"].startswith(b"attachment;")
    assert b"r%C3%A9sum%C3%A9.pdf" in fetched[1][b"content-disposition"]
    encrypted = (tmp_path / "clinical.sqlite3").read_bytes()
    assert PDF not in encrypted
    assert DOC_FIELDS["title"].encode() not in encrypted
    assert DOC_FIELDS["date"].encode() not in encrypted
    assert request(app, "DELETE", download)[0] == 204
    assert request(app, "GET", download)[0] == 404


def test_rejects_invalid_document_type_size_and_fields(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/clinical/documents"
    for fields, data, media, expected in (
        (DOC_FIELDS, PDF, "text/html", 415),
        (DOC_FIELDS, b"invalid content", "application/pdf", 422),
        ({**DOC_FIELDS, "filename": "../synthetic.pdf"}, PDF, "application/pdf", 422),
        ({**DOC_FIELDS, "date": "2026-02-29"}, PDF, "application/pdf", 422),
        ({**DOC_FIELDS, "unknown": "fixture"}, PDF, "application/pdf", 422),
    ):
        assert (
            request(
                app,
                "POST",
                path,
                data=data,
                headers={
                    "content-type": media,
                    "x-clinical-metadata": doc_metadata(fields),
                },
            )[0]
            == expected
        )
    for header in ("", "@@@", "A" * 6000):
        assert (
            request(
                app,
                "POST",
                path,
                data=PDF,
                headers={
                    "content-type": "application/pdf",
                    "x-clinical-metadata": header,
                },
            )[0]
            == 422
        )
    assert (
        request(
            app,
            "POST",
            path,
            query=DOC_FIELDS,
            data=PDF,
            headers={
                "content-type": "application/pdf",
                "x-clinical-metadata": doc_metadata(DOC_FIELDS),
            },
        )[0]
        == 422
    )
    assert (
        request(
            app,
            "POST",
            path,
            data=PDF,
            headers={
                "content-type": "application/pdf",
                "content-length": str(MAX_DOCUMENT_BYTES + 1),
                "x-clinical-metadata": doc_metadata(DOC_FIELDS),
            },
        )[0]
        == 413
    )


def test_result_and_repeat_reminder_lifecycle(tmp_path):
    app = app_for(tmp_path)
    path = "/v1/clinical/results"
    fields = {
        "name": "Synthetic marker",
        "date": "2026-04-10",
        "value": "Not detected",
        "unit": "",
        "reference_range": "Synthetic reference",
    }
    response = request(app, "POST", path, data=fields)
    assert response[0] == 201
    record = json.loads(response[2])
    assert {key: record[key] for key in fields} == fields
    assert request(app, "POST", path, data={**fields, "value": "x" * 81})[0] == 422
    assert request(app, "POST", path, data={**fields, "name": "\ud800"})[0] == 422
    assert request(app, "DELETE", f"{path}/{record['id']}")[0] == 204
    reminder = "/v1/clinical/reminder"
    assert request(app, "GET", reminder + ".ics")[0] == 404
    assert (
        request(app, "PUT", reminder, data={"next_date": "2026-05-01", "interval_days": True})[0]
        == 422
    )
    assert (
        request(app, "PUT", reminder, data={"next_date": "2026-05-01", "interval_days": 28})[0]
        == 200
    )
    calendar = request(app, "GET", reminder + ".ics")
    assert b"DTSTART;VALUE=DATE:20260501\r\n" in calendar[2]
    assert b"RRULE:FREQ=DAILY;INTERVAL=28\r\n" in calendar[2]
    assert b"CLASS:PRIVATE\r\n" in calendar[2]
    assert b"Synthetic" not in calendar[2]
    assert request(app, "GET", reminder + ".ics")[2] == calendar[2]
    assert (
        request(app, "PUT", reminder, data={"next_date": "2026-05-02", "interval_days": None})[0]
        == 200
    )
    revised = request(app, "GET", reminder + ".ics")[2]
    uid = next(line for line in calendar[2].splitlines() if line.startswith(b"UID:"))
    assert uid in revised and b"SEQUENCE:1\r\n" in revised and b"RRULE" not in revised
    assert request(app, "DELETE", reminder)[0] == 204
    assert request(app, "GET", reminder + ".ics")[0] == 404


def test_request_followup_and_explicit_result_review(tmp_path, monkeypatch):
    request_exam = {"key": "synthetic-exam", "name": "Synthetic exam", "source_page": 2}
    candidate = {
        "name": "Synthetic marker",
        "value": "1",
        "unit": "unit",
        "source_page": 2,
        "date": "2012-02-11",
    }

    def inspect(raw, *, private_directory):
        is_request = raw.endswith(b"request")
        return {
            "kind": "request" if is_request else "lab",
            "extraction": "review",
            "exams": [request_exam],
            "request_exams": [request_exam] if is_request else [],
            "exam_groups": [],
            "candidates": [] if is_request else [candidate],
        }

    monkeypatch.setattr("api.clinical_exams.inspect_pdf", inspect)
    app = app_for(tmp_path)
    base = "/v1/clinical"

    def save(category):
        response = request(
            app,
            "POST",
            base + "/documents",
            data=PDF + category.encode(),
            headers={
                "content-type": "application/pdf",
                "x-clinical-metadata": doc_metadata({**DOC_FIELDS, "category": category}),
            },
        )
        assert response[0] == 201
        return json.loads(response[2])["id"]

    order = save("request")
    report = save("lab")
    status = json.loads(request(app, "GET", base + "/status")[2])
    assert status["results"] == []
    item = status["followup"][0]
    # Items from a request are recommendations until the owner says otherwise.
    assert item["status"] == "recommended" and item["document_id"] == order
    item_url = f"{base}/followup/{item['id']}"
    assert request(app, "PATCH", item_url, data={"status": "completed"}, origin=None)[0] == 403
    assert request(app, "PATCH", item_url, data={"status": "completed"})[0] == 200
    assert (
        request(app, "POST", base + "/followup", data={"label": "Synthetic discussion"})[0] == 201
    )
    approval = {"date": "2012-02-11", "indices": [0]}
    assert request(app, "POST", f"{base}/documents/{order}/review", data=approval)[0] == 422
    review = f"{base}/documents/{report}/review"
    assert request(app, "POST", review, data={**approval, "date": "2026-02-12"})[0] == 422
    # Each draft row now says whether it was already approved, and that this PC read it
    # (AI-DRAFTS-BE added "source"; AI-only drafts say "model").
    offered = json.loads(request(app, "GET", review)[2])
    assert offered["candidates"] == [{**candidate, "source": "local", "approved": False}]
    assert offered["pending_count"] == 1 and offered["category"] == "lab"
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 1}
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 0}
    offered = json.loads(request(app, "GET", review)[2])
    assert offered["candidates"] == [{**candidate, "source": "local", "approved": True}]
    assert offered["pending_count"] == 0
    status = json.loads(request(app, "GET", base + "/status")[2])
    assert status["results"][0]["document_id"] == report
    assert status["results"][0]["source_page"] == 2
    assert request(app, "DELETE", f"{base}/documents/{report}")[0] == 409
    assert {row["status"] for row in status["followup"]} == {"discuss", "completed"}
    assert (
        request(
            app, "PATCH", f"{base}/documents/{order}", data={"category": "other", "date": None}
        )[0]
        == 200
    )
    assert len(json.loads(request(app, "GET", base + "/status")[2])["followup"]) == 1


def upload(app, content=PDF, **fields):
    response = request(
        app,
        "POST",
        "/v1/clinical/documents",
        data=content,
        headers={
            "content-type": "application/pdf",
            "x-clinical-metadata": doc_metadata({**DOC_FIELDS, **fields}),
        },
    )
    return response[0], json.loads(response[2])


def review_of(text, **overrides):
    return {**clinical_exams.classify_exam_text(text), "method": "text", **overrides}


def use_review(monkeypatch, review):
    calls = []

    def inspect(raw, *, private_directory):
        calls.append(raw)
        return review(raw) if callable(review) else review

    monkeypatch.setattr("api.clinical_exams.inspect_pdf", inspect)
    return calls


LAB_TEXT = (
    "Laudo laboratorial\nData da coleta: 11/02/2012\n"
    "Hemograma completo\nFerritina 222 ng/mL\nZinco: 111,0 µg/dL\n"
)


def test_same_file_uploaded_twice_at_once_is_extracted_once(tmp_path, monkeypatch):
    started = threading.Event()
    calls = []

    def inspect(raw, *, private_directory):
        calls.append(raw)
        started.set()
        time.sleep(0.2)
        return review_of(LAB_TEXT)

    monkeypatch.setattr("api.clinical_exams.inspect_pdf", inspect)
    app = app_for(tmp_path)
    options = {
        "data": PDF,
        "headers": {
            "content-type": "application/pdf",
            "x-clinical-metadata": doc_metadata(DOC_FIELDS),
        },
    }

    async def both():
        first = asyncio.create_task(call(app, "POST", "/v1/clinical/documents", **options))
        await asyncio.to_thread(started.wait, 5)
        return await asyncio.gather(first, call(app, "POST", "/v1/clinical/documents", **options))

    first, retry = asyncio.run(both())
    assert (first[0], retry[0]) == (201, 200) and len(calls) == 1
    assert json.loads(first[2])["created"] is True and json.loads(retry[2])["created"] is False
    assert json.loads(first[2])["id"] == json.loads(retry[2])["id"]


def test_document_summary_reports_review_progress_extraction_and_exam_names(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(LAB_TEXT))
    app = app_for(tmp_path)
    code, record = upload(app)
    assert code == 201 and record["created"] is True
    assert (record["candidate_count"], record["pending_count"]) == (2, 2)
    assert record["extraction"] == "review" and record["extraction_method"] == "text"
    assert "extraction_reason" not in record
    # English label and the wording found in the document, for the document search.
    assert record["exam_names"] == [
        "Full blood count",
        "hemograma completo",
        "Ferritin",
        "ferritina",
        "Zinc",
        "zinco",
    ]
    review = f"/v1/clinical/documents/{record['id']}/review"
    approval = {"date": "2012-02-11", "indices": [1]}
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 1}
    offered = json.loads(request(app, "GET", review)[2])
    assert [row["approved"] for row in offered["candidates"]] == [False, True]
    assert offered["candidates"][1]["unit"] == "µg/dL" and offered["pending_count"] == 1
    status = json.loads(request(app, "GET", "/v1/clinical/status")[2])
    summary = status["documents"][0]
    assert (summary["candidate_count"], summary["pending_count"]) == (2, 1)
    assert status["results"][0]["unit"] == "µg/dL"
    # Removing the approved result makes its draft row pending again.
    result = f"/v1/clinical/results/{status['results'][0]['id']}"
    assert request(app, "DELETE", result)[0] == 204
    summary = json.loads(request(app, "GET", "/v1/clinical/status")[2])["documents"][0]
    assert summary["pending_count"] == 2

    use_review(monkeypatch, clinical_exams.classify_exam_text(" "))
    _, unread = upload(app, PDF + b"unread")
    assert unread["extraction"] == "manual" and unread["extraction_reason"] == "no-text"
    assert (unread["candidate_count"], unread["pending_count"]) == (0, 0)
    assert unread["exam_names"] == [] and "extraction_method" not in unread


def test_approval_follows_the_category_the_owner_keeps(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(LAB_TEXT))
    app = app_for(tmp_path)
    _, record = upload(app)
    document = f"/v1/clinical/documents/{record['id']}"
    approval = {"date": "2012-02-11", "indices": [0]}

    corrected = request(
        app, "PATCH", document, data={"category": "prescription", "date": "2012-02-11"}
    )
    assert corrected[0] == 200
    summary = json.loads(corrected[2])
    assert (summary["candidate_count"], summary["pending_count"]) == (0, 0)
    offered = json.loads(request(app, "GET", document + "/review")[2])
    assert offered["candidates"] == [] and offered["pending_count"] == 0
    assert offered["category"] == "prescription" and offered["kind"] == "lab"
    assert request(app, "POST", document + "/review", data=approval)[0] == 422
    assert json.loads(request(app, "GET", "/v1/clinical/status")[2])["results"] == []

    restored = request(app, "PATCH", document, data={"category": "lab", "date": "2012-02-11"})
    assert json.loads(restored[2])["candidate_count"] == 2
    assert json.loads(request(app, "POST", document + "/review", data=approval)[2]) == {"saved": 1}
    # The store checks the category again inside its own transaction.
    store = ClinicalStore(tmp_path)
    store.update_document(record["id"], "other", None)
    with pytest.raises(HTTPException) as refused:
        store.save_review(record["id"], [{"name": "Synthetic", "value": "1"}], "2012-02-11")
    assert refused.value.status_code == 422


def test_approved_results_are_recognised_across_extractor_spellings(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(LAB_TEXT))
    app = app_for(tmp_path)
    _, record = upload(app)
    store = ClinicalStore(tmp_path)
    # A result approved from the earlier extractor, which stored folded units.
    earlier = {"name": "Zinc", "value": "111,0", "unit": "ug/dl", "source_page": 1}
    assert store.save_review(record["id"], [earlier], "2012-02-11") == 1
    review = f"/v1/clinical/documents/{record['id']}/review"
    offered = json.loads(request(app, "GET", review)[2])
    assert [row["approved"] for row in offered["candidates"]] == [False, True]
    approval = {"date": "2012-02-11", "indices": [0, 1]}
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 1}
    results = json.loads(request(app, "GET", "/v1/clinical/status")[2])["results"]
    assert sorted(row["unit"] for row in results) == ["ng/mL", "ug/dl"]


def test_dates_outside_a_plausible_range_are_rejected_except_for_reminders(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(LAB_TEXT, candidates=[]))
    app = app_for(tmp_path)
    base = "/v1/clinical"
    today = date.today()
    tomorrow = (today + timedelta(days=1)).isoformat()
    result = {"name": "Synthetic marker", "value": "1", "unit": ""}
    for invalid in (tomorrow, "0001-01-01", "1899-12-31"):
        assert upload(app, PDF + invalid.encode(), date=invalid)[0] == 422
        assert request(app, "POST", base + "/results", data={**result, "date": invalid})[0] == 422
    assert json.loads(request(app, "GET", base + "/status")[2])["documents"] == []

    code, record = upload(app, date=today.isoformat())
    assert code == 201 and record["date"] == today.isoformat()
    document = f"{base}/documents/{record['id']}"
    for invalid in (tomorrow, "1899-12-31"):
        patch = {"category": "lab", "date": invalid}
        assert request(app, "PATCH", document, data=patch)[0] == 422
        approval = {"date": invalid, "indices": [0]}
        assert request(app, "POST", document + "/review", data=approval)[0] == 422
    oldest = {"category": "lab", "date": "1900-01-01"}
    assert json.loads(request(app, "PATCH", document, data=oldest)[2])["date"] == "1900-01-01"
    created = request(app, "POST", base + "/results", data={**result, "date": "1900-01-01"})
    assert created[0] == 201

    # An appointment reminder is the one date that belongs in the future.
    reminder = {"next_date": (today + timedelta(days=400)).isoformat(), "interval_days": None}
    assert request(app, "PUT", base + "/reminder", data=reminder)[0] == 200
    early = {"next_date": "0001-01-01", "interval_days": None}
    assert request(app, "PUT", base + "/reminder", data=early)[0] == 422


def test_owner_can_delete_added_checklist_items_but_not_request_items(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of("Pedido de exames\nFerritina\n"))
    app = app_for(tmp_path)
    base = "/v1/clinical/followup"
    upload(app, category="request")
    added = request(app, "POST", base, data={"label": "Synthetic discussion", "note": "Synthetic"})
    assert added[0] == 201
    manual = json.loads(added[2])["id"]
    plan = json.loads(request(app, "GET", "/v1/clinical/status")[2])["followup"]
    derived = next(item["id"] for item in plan if "document_id" in item)
    assert request(app, "PATCH", f"{base}/{derived}", data={"status": "completed"})[0] == 200

    assert request(app, "DELETE", f"{base}/{manual}", origin=None)[0] == 403
    assert request(app, "DELETE", f"{base}/{manual}", peer="192.0.2.10")[0] == 403
    assert request(app, "DELETE", f"{base}/not-an-identifier")[0] == 404
    assert request(app, "DELETE", f"{base}/{'0' * 32}")[0] == 404
    assert request(app, "DELETE", f"{base}/{derived}")[0] == 409
    assert request(app, "DELETE", f"{base}/{manual}")[0] == 204
    assert request(app, "DELETE", f"{base}/{manual}")[0] == 404
    plan = json.loads(request(app, "GET", "/v1/clinical/status")[2])["followup"]
    assert [(item["id"], item["status"]) for item in plan] == [(derived, "completed")]


def test_request_without_listed_exams_only_gets_a_reminder_when_it_is_no_report(
    tmp_path, monkeypatch
):
    review = {"value": review_of("Laudo laboratorial\nExames solicitados\nResultado: liberado\n")}
    use_review(monkeypatch, lambda raw: review["value"])
    app = app_for(tmp_path)
    assert review["value"]["report_markers"] is True and review["value"]["request_exams"] == []
    upload(app, category="request")
    assert json.loads(request(app, "GET", "/v1/clinical/status")[2])["followup"] == []
    review["value"] = review_of("Pedido de exames\nConforme conversado\n")
    upload(app, PDF + b"second", category="request")
    plan = json.loads(request(app, "GET", "/v1/clinical/status")[2])["followup"]
    assert [item["label"] for item in plan] == ["Review this test request"]


def stale(review):
    return {key: value for key, value in review.items() if key != "version"}


def test_refresh_replaces_outdated_reviews_and_keeps_what_the_owner_decided(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = ClinicalStore(tmp_path)
    fields = {
        "title": "Synthetic title",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
    }
    earlier_lab = stale(review_of("Laudo laboratorial\nZinco: 111,0 µg/dL\n"))
    earlier_lab["candidates"][0]["unit"] = "ug/dl"
    lab, _ = store.capture_document(
        {**fields, "category": "lab", "date": "2012-02-11", "_review": earlier_lab}, PDF + b"lab"
    )
    store.capture_document(
        {
            **fields,
            "category": "request",
            "date": None,
            "_review": stale(review_of("Pedido de exames\nFerritina\nVitamina A\n")),
        },
        PDF + b"order",
    )
    unread, _ = store.capture_document(
        {
            **fields,
            "category": "other",
            "date": None,
            "_review": clinical_exams.classify_exam_text(" "),
        },
        PDF + b"unread",
    )
    current, _ = store.capture_document(
        {**fields, "category": "lab", "date": None, "_review": review_of(LAB_TEXT)},
        PDF + b"current",
    )
    image, _ = store.capture_document(
        {**fields, "category": "other", "date": None, "media_type": "image/png"}, b"synthetic"
    )
    assert store.save_review(lab["id"], earlier_lab["candidates"], "2012-02-11") == 1
    added = store.add_followup({"label": "Synthetic discussion", "status": "discuss"})
    plan = {item["label"]: item for item in store.status()["followup"]}
    store.update_followup(plan["Ferritin"]["id"], "completed")
    store.update_followup(plan["Vitamin A"]["id"], "completed")
    # The owner renames nothing here but corrects type and date before the refresh.
    store.update_document(unread["id"], "imaging", "2012-01-05")

    reviews = {
        PDF + b"lab": review_of("Laudo laboratorial\nZinco: 111,0 µg/dL\nTSH 3,3 mUI/L\n"),
        PDF + b"order": review_of("Pedido de exames\nFerritina\nVitamina C\n"),
        PDF + b"unread": review_of(LAB_TEXT, method="ocr"),
    }
    seen = []

    def inspect(raw, *, private_directory):
        seen.append(raw)
        assert private_directory == tmp_path
        return reviews[raw]

    outcome = store.refresh_reviews(inspect)
    assert dict(outcome) == {"pdfs": 4, "current": 1, "refreshed": 3, "category_differs": 1}
    assert sorted(seen) == sorted(reviews)
    status = store.status()
    documents = {document["id"]: document for document in status["documents"]}
    assert documents[current["id"]] == current and documents[image["id"]] == image
    # Owner corrections stay; the newly found rows wait behind the category the owner chose.
    kept = documents[unread["id"]]
    assert (kept["category"], kept["date"], kept["title"]) == (
        "imaging",
        "2012-01-05",
        "Synthetic title",
    )
    assert kept["extraction"] == "review" and kept["extraction_method"] == "ocr"
    assert kept["candidate_count"] == 0 and "Ferritin" in kept["exam_names"]
    assert store.review(unread["id"])["kind"] == "lab"
    # The approved result survives and still marks its row, now in the report's own spelling.
    assert [result["unit"] for result in status["results"]] == ["ug/dl"]
    refreshed = store.review(lab["id"])
    assert [(row["unit"], row["approved"]) for row in refreshed["candidates"]] == [
        ("µg/dL", True),
        ("mUI/L", False),
    ]
    assert documents[lab["id"]]["pending_count"] == 1
    # Derived checklist items follow the new review; the owner's own item is untouched.
    plan = {item["label"]: item for item in status["followup"]}
    assert set(plan) == {"Synthetic discussion", "Ferritin", "Vitamin C"}
    assert plan["Synthetic discussion"]["id"] == added["id"]
    assert plan["Ferritin"]["status"] == "completed"
    assert plan["Vitamin C"]["status"] == "recommended"

    # Nothing is outdated any more, so a second run reads no document.
    seen.clear()
    assert dict(store.refresh_reviews(inspect)) == {"pdfs": 4, "current": 4}
    assert seen == []


def test_refresh_retries_manual_reviews_and_never_downgrades_extracted_ones(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = ClinicalStore(tmp_path)
    fields = {
        "title": "Synthetic title",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
        "category": "lab",
        "date": None,
    }
    extracted, _ = store.capture_document(
        {**fields, "_review": stale(review_of(LAB_TEXT))}, PDF + b"extracted"
    )
    unread, _ = store.capture_document(
        {**fields, "_review": clinical_exams._manual("pdf-text-unavailable")}, PDF + b"unread"
    )

    def unavailable(raw, *, private_directory):
        return clinical_exams._manual("pdf-text-unavailable")

    # With the extractor unavailable the earlier extraction is kept and stays due for refresh.
    assert dict(store.refresh_reviews(unavailable)) == {"pdfs": 2, "kept": 1, "still_manual": 1}
    assert store.review(extracted["id"])["extraction"] == "review"
    assert len(store.review(extracted["id"])["candidates"]) == 2

    def available(raw, *, private_directory):
        return review_of(LAB_TEXT)

    assert dict(store.refresh_reviews(available)) == {"pdfs": 2, "refreshed": 2}
    assert store.review(unread["id"])["extraction"] == "review"
    assert store.review(extracted["id"])["version"] == clinical_exams.EXTRACTOR_VERSION


def test_importing_a_saved_file_again_updates_an_outdated_review(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = ClinicalStore(tmp_path)
    fields = {
        "title": "Synthetic title",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
        "category": "other",
        "date": None,
    }
    manual = clinical_exams._manual("pdf-text-unavailable")
    saved, inserted = store.capture_document({**fields, "_review": manual}, PDF)
    assert inserted and saved["extraction"] == "manual"
    again, inserted = store.capture_document({**fields, "_review": review_of(LAB_TEXT)}, PDF)
    assert not inserted and again["id"] == saved["id"] and again["extraction"] == "review"
    downgraded, _ = store.capture_document({**fields, "_review": manual}, PDF)
    assert downgraded["extraction"] == "review"
    assert store.find_document(fields, PDF)["id"] == saved["id"]
    assert store.find_document(fields, PDF + b"other") is None


@pytest.fixture
def command(monkeypatch):
    """Load the import script the way `python -m scripts.import_clinical_folder` runs it."""
    checkout = Path(__file__).resolve().parents[2]
    loaded = set(sys.modules)
    monkeypatch.syspath_prepend(str(checkout))
    spec = importlib.util.spec_from_file_location(
        "synthetic_import_clinical_folder", checkout / "scripts" / "import_clinical_folder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    # The script imports the backend as `src.api`; drop those copies again for later tests.
    for name in set(sys.modules) - loaded:
        if name.split(".")[0] == "src":
            del sys.modules[name]


def test_refresh_command_prints_counts_only(tmp_path, monkeypatch, capsys, command):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = command.ClinicalStore(tmp_path)
    store.capture_document(
        {
            "title": "Synthetic private title",
            "filename": "synthetic.pdf",
            "media_type": "application/pdf",
            "category": "other",
            "date": None,
            "_review": stale(review_of(LAB_TEXT)),
        },
        PDF,
    )
    extractor = sys.modules[command.ClinicalStore.__module__].clinical_exams
    monkeypatch.setattr(
        extractor, "inspect_pdf", lambda raw, *, private_directory: review_of(LAB_TEXT)
    )
    monkeypatch.setattr(
        sys, "argv", ["import_clinical_folder", "--refresh", "--home", str(tmp_path)]
    )
    command.main()
    assert capsys.readouterr().out.splitlines() == [
        "category_differs: 1",
        "pdfs: 1",
        "refreshed: 1",
    ]
    assert store.review(store.status()["documents"][0]["id"])["extraction"] == "review"

    for arguments in (["--refresh", str(tmp_path)], ["--refresh", "--apply"], []):
        monkeypatch.setattr(sys, "argv", ["import_clinical_folder", *arguments])
        with pytest.raises(SystemExit) as stopped:
            command.main()
        assert stopped.value.code == 2
    missing = tmp_path / "missing"
    monkeypatch.setattr(
        sys, "argv", ["import_clinical_folder", "--refresh", "--home", str(missing)]
    )
    with pytest.raises(SystemExit) as stopped:
        command.main()
    assert stopped.value.code == 1 and not missing.exists()
    # Titles, exam names and values never reach the console.
    printed = capsys.readouterr()
    assert "Synthetic private title" not in printed.out + printed.err
    assert "Ferritin" not in printed.out + printed.err


def test_refresh_command_counts_owner_intervals_dropped_with_unlisted_exams(
    tmp_path, monkeypatch, capsys, command
):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    store = command.ClinicalStore(tmp_path)
    earlier = stale(review_of("Pedido de exames\nFerritina\nTSH\nZinco\n"))
    store.capture_document(
        {
            "title": "Synthetic private title",
            "filename": "synthetic.pdf",
            "media_type": "application/pdf",
            "category": "request",
            "date": "2012-02-11",
            "_review": earlier,
        },
        PDF,
    )
    items = {item["exam_key"]: item for item in store.status()["followup"]}
    store.update_followup(items["tsh"]["id"], override={"every": 1, "unit": "years"})
    # A status alone is not an interval, so zinc is not counted.
    store.update_followup(items["zinc"]["id"], "completed")
    store.update_followup(items["ferritin"]["id"], override={"every": 2, "unit": "months"})
    extractor = sys.modules[command.ClinicalStore.__module__].clinical_exams
    monkeypatch.setattr(
        extractor,
        "inspect_pdf",
        lambda raw, *, private_directory: review_of("Pedido de exames\nFerritina\n"),
    )
    monkeypatch.setattr(
        sys, "argv", ["import_clinical_folder", "--refresh", "--home", str(tmp_path)]
    )
    command.main()
    assert capsys.readouterr().out.splitlines() == [
        "override_dropped: 1",
        "pdfs: 1",
        "refreshed: 1",
    ]
    kept = {item["exam_key"]: item for item in store.status()["followup"]}
    assert set(kept) == {"ferritin"}
    assert kept["ferritin"]["override"] == {"every": 2, "unit": "months"}


def test_store_removes_abandoned_extraction_copies_when_it_opens(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    abandoned = tmp_path / (clinical_exams.TRANSIENT_PREFIX + "abandoned.pdf")
    running = tmp_path / (clinical_exams.TRANSIENT_PREFIX + "running.pdf")
    for path in (abandoned, running):
        path.write_bytes(PDF)
    old = time.time() - clinical_exams.TRANSIENT_MAX_AGE_SECONDS - 5
    os.utime(abandoned, (old, old))
    ClinicalStore(tmp_path)
    assert not abandoned.exists() and running.exists()
    assert MAX_DOCUMENT_BYTES == clinical_exams.MAX_PDF_BYTES == 10 * 1024 * 1024


def test_document_summary_counts_ai_drafts_still_waiting(tmp_path, monkeypatch):
    """HEALTH-03: `pending_model_count` is the AI drafts the owner has not approved yet. It is
    additive: placed before `pending_count`, which stays the last key."""
    import http.client

    from test_clinical_crosscheck import Workspace

    from api import openrouter_client

    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)
    workspace = Workspace(tmp_path, monkeypatch)

    def summary_of(document):
        return next(
            entry for entry in workspace.get("/status")["documents"] if entry["id"] == document
        )

    document = workspace.report()
    before = summary_of(document)
    # A review without any cross-check has no AI drafts.
    assert (before["model_draft_count"], before["pending_model_count"]) == (0, 0)
    assert workspace.crosscheck(document)[1]["model_pending"] == 2
    summary = summary_of(document)
    assert (summary["model_draft_count"], summary["pending_model_count"]) == (2, 2)
    assert summary["pending_count"] == 5
    keys = list(summary)
    assert keys[-2:] == ["pending_model_count", "pending_count"]
    assert keys.index("model_draft_count") == keys.index("pending_model_count") - 1

    path = f"/documents/{document}/review"
    offered = workspace.get(path)
    first = next(
        index for index, row in enumerate(offered["candidates"]) if row["source"] == "model"
    )
    approval = {"date": offered["candidates"][first]["date"], "indices": [first]}
    assert workspace.send("POST", path, data=approval) == (200, {"saved": 1})
    summary = summary_of(document)
    assert (summary["model_draft_count"], summary["pending_model_count"]) == (2, 1)
    assert summary["pending_count"] == 4

    # Filed as something else, nothing waits, drafts included.
    moved = workspace.send(
        "PATCH", f"/documents/{document}", data={"category": "other", "date": None}
    )[1]
    assert (moved["pending_model_count"], moved["pending_count"]) == (0, 0)


def test_panels_rows_carry_the_printed_flag_as_saved_and_never_derive_it(tmp_path):
    """HEALTH-03B (HP-1): `printed_flag` is additive on every panels row. A result the owner
    types in keeps no printed flag, so it is None, also where this PC places a value above its
    printed range (HEALTH-03C carries the flag from a report's review rows only)."""
    from api.personal_clinical import _with_printed_flags

    app = app_for(tmp_path)
    path = "/v1/clinical/results"
    fields = {"name": "Synthetic marker", "date": "2026-04-10", "unit": "mg/L"}
    for value, printed in (("9", "3 a 7"), ("5", "3 a 7"), ("5", None)):
        body = {**fields, "value": value, "reference_range": printed}
        body = {key: item for key, item in body.items() if item is not None}
        assert request(app, "POST", path, data={**body, "date": f"2026-04-1{value}"})[0] == 201
    view = json.loads(request(app, "GET", "/v1/clinical/panels")[2])
    rows = [row for group in view["groups"] for test in group["tests"] for row in test["results"]]
    assert sorted(str(row["flag"]) for row in rows) == ["None", "above", "within"]
    assert all(list(row)[-1] == "printed_flag" and row["printed_flag"] is None for row in rows)

    # A flag saved with a result is returned verbatim; anything else reads None.
    saved = [
        {"id": "a", "printed_flag": "H"},
        {"id": "b", "printed_flag": "  "},
        {"id": "c", "printed_flag": 1},
        {"id": "d"},
    ]
    view = {
        "groups": [{"tests": [{"results": [{"id": key, "flag": "within"} for key in "abcde"]}]}]
    }
    flags = [
        row["printed_flag"]
        for row in _with_printed_flags(view, saved)["groups"][0]["tests"][0]["results"]
    ]
    assert flags == ["H", None, None, None, None]


FLAGGED_LAB_TEXT = (
    "Laudo laboratorial\nData da coleta: 11/02/2012\n"
    "Ferritina 9 ng/mL 11 a 111 L\n"
    "Hemoglobina 22,2 g/dL (11,1 a 19,9) h\n"
    "Zinco: 111,0 µg/dL\n"
)


def test_approved_results_keep_the_flag_the_report_printed(tmp_path, monkeypatch):
    """HEALTH-03C (HP-1): the review row's `printed_flag` is saved with the result the owner
    approves, inside its sealed payload, and the panels return it verbatim. A row that printed
    none, and a result approved before flags were kept, read None; nothing is backfilled."""
    use_review(monkeypatch, review_of(FLAGGED_LAB_TEXT))
    app = app_for(tmp_path)
    _, record = upload(app)
    store = ClinicalStore(tmp_path)
    # Approved earlier from a review row that kept no flag (before HEALTH-03C).
    earlier = {"name": "Ferritin", "exam_key": "ferritin", "value": "9", "unit": "ng/mL"}
    assert store.save_review(record["id"], [{**earlier, "source_page": 2}], "2012-01-11") == 1

    review = f"/v1/clinical/documents/{record['id']}/review"
    offered = json.loads(request(app, "GET", review)[2])["candidates"]
    assert [row.get("printed_flag") for row in offered] == ["L", "h", None]
    approval = {"date": "2012-02-11", "indices": [0, 1, 2]}
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 3}

    results = json.loads(request(app, "GET", "/v1/clinical/status")[2])["results"]
    flags = {(row["exam_key"], row["date"]): row.get("printed_flag") for row in results}
    assert flags == {
        ("ferritin", "2012-01-11"): None,
        ("ferritin", "2012-02-11"): "L",
        ("haemoglobin", "2012-02-11"): "h",
        ("zinc", "2012-02-11"): None,
    }
    # A row with no printed flag saves no key, as before.
    unflagged = [row for row in results if flags[(row["exam_key"], row["date"])] is None]
    assert len(unflagged) == 2 and not any("printed_flag" in row for row in unflagged)

    view = json.loads(request(app, "GET", "/v1/clinical/panels")[2])
    rows = {
        row["id"]: row
        for group in view["groups"]
        for test in group["tests"]
        for row in test["results"]
    }
    by_id = {row["id"]: flags[(row["exam_key"], row["date"])] for row in results}
    assert {key: row["printed_flag"] for key, row in rows.items()} == by_id
    # The printed letter is shown as printed; `flag` stays this PC's own placement.
    haemoglobin = next(row for row in results if row["exam_key"] == "haemoglobin")
    assert rows[haemoglobin["id"]]["flag"] == "above"
    assert rows[haemoglobin["id"]]["printed_flag"] == "h"


def test_an_agreed_crosscheck_imports_the_printed_flag_with_the_result(tmp_path, monkeypatch):
    """HEALTH-03C: a machine-checked import carries the review row's flag; the AI model's own
    reading has no flag field, so its drafts and their approvals keep none."""
    import http.client

    from test_clinical_crosscheck import LAB, Workspace

    from api import openrouter_client

    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)
    workspace = Workspace(tmp_path, monkeypatch)
    flagged = LAB.replace("[22 a 444]\n", "[22 a 444] *\n")
    assert flagged != LAB
    document = workspace.report(flagged)
    code, result = workspace.crosscheck(document)
    assert code == 200 and result["imported"] == 2

    results = workspace.get("/status")["results"]
    ferritin = next(row for row in results if row["exam_key"] == "ferritin")
    assert (ferritin["verification"], ferritin["printed_flag"]) == ("machine-checked", "*")
    ttg_iga = next(row for row in results if row["exam_key"] == "ttg_iga")
    assert "printed_flag" not in ttg_iga

    path = f"/documents/{document}/review"
    offered = workspace.get(path)["candidates"]
    draft = next(index for index, row in enumerate(offered) if row["source"] == "model")
    assert "printed_flag" not in offered[draft]
    approval = {"date": offered[draft]["date"], "indices": [draft]}
    assert workspace.send("POST", path, data=approval) == (200, {"saved": 1})
    view = workspace.get("/panels")
    flags = {
        row["id"]: row["printed_flag"]
        for group in view["groups"]
        for test in group["tests"]
        for row in test["results"]
    }
    assert flags[ferritin["id"]] == "*"
    assert sorted(flag for flag in flags.values() if flag) == ["*"]
