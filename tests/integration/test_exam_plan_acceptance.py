"""EXAMS-13: Plan next exams end to end through the owner app (PANEL_EXAM_PLANNING.md 3, 4, 8, 13).

The owner's ask, as a story on synthetic data: a ferritin sample is saved, the owner types an
interval, a newer lab report is imported into Medical records and waits for review (shown on
Blood panels without its number, and the next date does not move), the owner approves it (the
number joins the history, the change from the previous sample is worked out, the next date rolls
forward), a typed sample rolls it forward again and deleting that sample rolls it back. A sample
in another unit is never compared and is counted as left out.

Runs against the real owner app (``local_sync.create_app(owner=True)``) over raw ASGI, on
SQLite always and on PostgreSQL with ``pytest --postgres`` (every real migration). Both
backends must give the same payload. PDF reading is replaced by a fake ``inspect_pdf``; nothing
leaves the PC. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import json
import re
from base64 import b64encode
from datetime import date
from urllib.parse import urlencode

import pytest
from localdb import test_sync_store as sync_tests

from api import clinical_exams, local_sync

# The disposable phi_local with every real migration (fixtures re-exported for --postgres).
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg

ORIGIN = "http://127.0.0.1:3110"


async def _call(app, method, path, *, query=None, data=b"", headers=None):
    """One raw ASGI request from this computer with the owner Origin (no lifespan)."""
    request_headers = {"host": "127.0.0.1:3110", "content-type": "application/json",
                       "origin": ORIGIN}  # fmt: skip
    request_headers.update(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    events: list[dict] = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        events.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "scheme": "http", "path": path,
        "query_string": urlencode(query or {}).encode(),
        "headers": [(k.encode(), v.encode()) for k, v in request_headers.items()],
        "client": ("127.0.0.1", 25137), "server": ("127.0.0.1", 3110),
    }, receive, send)  # fmt: skip
    body = b"".join(message.get("body", b"") for message in events[1:])
    return events[0]["status"], dict(events[0]["headers"]), body


def request(app, method, path, **options):
    return asyncio.run(_call(app, method, path, **options))


ZONE = "Europe/Lisbon"
PLAN = "/v1/clinical/exam-plan"
PDF = b"%PDF-1.4\nSynthetic ferritin report bytes\n%%EOF"
PENDING_VALUE = "25.4"  # a value that must not appear anywhere while it waits for review
BANNED = re.compile(
    r"\b(?:overdue|due|late|missed|behind|urgent|soon|on track|up to date|normal|abnormal|"
    r"healthy|good|bad|better|worse|improving|worsening|concerning|risk|warning|alert|safe|"
    r"should|need to|recommended)\b",
    re.IGNORECASE,
)
PAYLOADS: dict[str, list] = {}


def _today() -> date:
    # The owner app works out "today" from the real clock in the browser's zone; every date
    # below is placed relative to it so the story holds on any run date.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(ZONE)).date()


def _months_before(day: date, months: int) -> date:
    from api.exam_plan import add_interval

    # add_interval only goes forward; walk back by finding the date whose +months is `day`.
    year, month = divmod(day.month - 1 - months, 12)
    candidate = date(day.year + year, month + 1, min(day.day, 28))
    assert add_interval(candidate, months, "months") <= day
    return candidate


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def app(request, tmp_path, monkeypatch):
    home = tmp_path / "sync"
    config = local_sync.create_profile(home, "127.0.0.1/32", 8743)
    monkeypatch.delenv("PHI_TZ", raising=False)
    if request.param == "sqlite":
        built = local_sync.create_app(home, config, owner=True)
    else:
        pg = request.getfixturevalue("pg")
        (home / "store-key").write_bytes(sync_tests.STORE_KEY)
        built = local_sync.create_app(home, config, owner=True, storage="postgres", pool=pg.pool)
    built.state.qa_backend = request.param
    return built


def call(app, method, path, **options):
    status, _headers, raw = request(app, method, path, **options)
    return status, (json.loads(raw) if raw else None)


def plan(app):
    status, body = call(app, "GET", PLAN, query={"timezone": ZONE})
    assert status == 200, body
    return body


def history(app, exam_key: str) -> list[dict]:
    status, body = call(app, "GET", "/v1/clinical/panels")
    assert status == 200, body
    for group in body["groups"]:
        for test in group["tests"]:
            if test.get("exam_key") == exam_key:
                return test["results"]
    return []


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


def import_report(app, monkeypatch, day: str, value: str, unit: str = "ng/mL") -> str:
    candidate = {"name": "Ferritina", "value": value, "unit": unit, "source_page": 1,
                 "date": day, "reference_range": "30 a 400"}  # fmt: skip

    def inspect(raw, *, private_directory):
        # The shape the real reader returns (its extractor version included).
        base = clinical_exams.classify_exam_text("Ferritina")
        return {**base, "kind": "lab", "extraction": "review", "method": "text",
                "candidates": [candidate]}  # fmt: skip

    monkeypatch.setattr(clinical_exams, "inspect_pdf", inspect)
    fields = {"category": "lab", "title": "Synthetic lab report", "date": day,
              "filename": "synthetic-report.pdf"}  # fmt: skip
    metadata = b64encode(json.dumps(fields).encode("utf-8")).decode("ascii")
    status, body = call(app, "POST", "/v1/clinical/documents", data=PDF + day.encode(),
                        headers={"content-type": "application/pdf",
                                 "x-clinical-metadata": metadata})  # fmt: skip
    assert status == 201, body
    return body["id"]


def test_import_pending_approve_history_change_and_next_date_roll_forward(app, monkeypatch):
    today = _today()
    first_day = _months_before(today, 9)  # an interval of 6 months from here has passed
    second_day = _months_before(today, 1)
    third_day = today.replace(day=1) if today.day > 1 else today
    between_day = _months_before(today, 5)
    from api.exam_plan import add_interval

    # 1. One saved sample, typed in.
    status, saved = call(app, "POST", "/v1/clinical/results", data={
        "date": first_day.isoformat(), "name": "Ferritina", "value": "48", "unit": "ng/mL",
        "reference_range": "30 a 400"})  # fmt: skip
    assert status == 201, saved

    body = plan(app)
    ferritin = body["tests"]["ferritin"]
    assert ferritin["samples"] == 1 and ferritin["last"]["value"] == "48"
    assert ferritin["next"]["date"] is None and ferritin["plan"] is None
    assert ferritin["next"]["state"] == "none"

    # 2. The owner types an interval: the next date is last sample + 6 months, and has passed.
    status, entry = call(app, "PUT", f"{PLAN}/ferritin", query={"timezone": ZONE},
                         data={"mode": "interval", "every": 6, "unit": "months"})  # fmt: skip
    assert status == 200, entry
    first_next = add_interval(first_day, 6, "months")
    body = plan(app)
    nxt = body["tests"]["ferritin"]["next"]
    assert nxt["date"] == first_next.isoformat() and nxt["anchor_date"] == first_day.isoformat()
    assert nxt["state"] == "passed" and nxt["source"] == "owner"
    # No count or list of passed dates anywhere in the payload (ER5).
    assert "passed" not in json.dumps({k: v for k, v in body.items() if k != "tests"})

    # 3. A newer report is imported into Medical records: it waits for review.
    document = import_report(app, monkeypatch, second_day.isoformat(), PENDING_VALUE)
    body = plan(app)
    ferritin = body["tests"]["ferritin"]
    assert ferritin["pending"] == [{"document_id": document, "title": "Synthetic lab report",
                                    "date": second_day.isoformat(), "count": 1,
                                    "ai_only": False}]  # fmt: skip
    assert ferritin["samples"] == 1 and ferritin["last"]["value"] == "48"
    assert ferritin["next"]["date"] == first_next.isoformat()  # a pending value moves nothing
    assert PENDING_VALUE not in json.dumps(body)
    assert all(row["value"] != PENDING_VALUE for row in history(app, "ferritin"))

    # 4. The owner approves it in Medical records: it joins the history, the next date rolls.
    status, approved = call(app, "POST", f"/v1/clinical/documents/{document}/review",
                            data={"date": second_day.isoformat(), "indices": [0]})  # fmt: skip
    assert status == 200 and approved == {"saved": 1}, approved
    body = plan(app)
    ferritin = body["tests"]["ferritin"]
    assert ferritin["pending"] == [] and ferritin["samples"] == 2
    assert ferritin["last"]["value"] == PENDING_VALUE
    assert ferritin["last"]["document_id"] == document and ferritin["last"]["source_page"] == 1
    assert ferritin["last"]["verification"] == "owner"
    second_next = add_interval(second_day, 6, "months")
    assert ferritin["next"]["date"] == second_next.isoformat()
    assert ferritin["next"]["state"] == "upcoming"
    # A sample printed in another unit, dated between the two (never compared, never hidden).
    status, other = call(app, "POST", "/v1/clinical/results", data={
        "date": between_day.isoformat(), "name": "Ferritina", "value": "4.1",
        "unit": "ug/dL"})  # fmt: skip
    assert status == 201, other
    body = plan(app)
    assert body["tests"]["ferritin"]["next"]["date"] == second_next.isoformat()
    rows = history(app, "ferritin")
    assert [r["value"] for r in rows] == [PENDING_VALUE, "4.1", "48"]  # newest first
    figures = body["variation"][rows[0]["id"]]
    previous = figures["from_previous"]
    assert previous["compared"] is True and previous["unit"] == "ng/mL"
    assert previous["reference_result_id"] == rows[2]["id"]
    assert previous["excluded"]["other_unit"] == 1  # nothing skipped silently
    assert previous["absolute"] == "-22.6" and previous["percent"] == "-47.1"
    # The first ng/mL sample is the reference; the ug/dL sample is left out and counted.
    first = figures["from_first"]
    assert first["compared"] is True and first["reference_result_id"] == rows[2]["id"]
    assert first["excluded"]["other_unit"] == 1
    assert body["changes"][rows[1]["id"]]["compared"] is False
    assert body["changes"][rows[1]["id"]]["reason"] == "unit_differs"

    # 5. A typed newer sample rolls the date forward; deleting it rolls it back.
    status, third = call(app, "POST", "/v1/clinical/results", data={
        "date": third_day.isoformat(), "name": "Ferritina", "value": "0",
        "unit": "ng/mL"})  # fmt: skip
    assert status == 201, third
    body = plan(app)
    ferritin = body["tests"]["ferritin"]
    assert ferritin["last"]["value"] == "0" and ferritin["last"]["numeric"] == 0
    assert ferritin["next"]["date"] == add_interval(third_day, 6, "months").isoformat()
    zero = body["variation"][history(app, "ferritin")[0]["id"]]["from_previous"]
    assert zero["compared"] is True and zero["absolute"] == "-25.4"
    assert zero["percent"] == "-100.0"  # a recorded zero is a number, not missing
    status, _ = call(app, "DELETE", f"/v1/clinical/results/{third['id']}")
    assert status == 204
    body = plan(app)
    assert body["tests"]["ferritin"]["next"]["date"] == second_next.isoformat()
    assert body["tests"]["ferritin"]["last"]["value"] == PENDING_VALUE

    # No judging or scheduling word in any payload text (3.5).
    for text in walk(body):
        assert not BANNED.search(text.replace("_", " ")), text
    names = {row["id"]: f"result:{row['date']}:{row['value']}" for row in history(app, "ferritin")}
    names[document] = "document"
    PAYLOADS.setdefault("story", []).append((app.state.qa_backend, _comparable(body, names)))


def _comparable(body: dict, names: dict[str, str]) -> dict:
    """The payload with backend-specific identifiers replaced by what they name."""
    text = json.dumps(body, sort_keys=True)
    for found, name in names.items():
        text = text.replace(found, name)
    left = re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32}",
                      text)  # fmt: skip
    assert not left, left
    return json.loads(json.dumps(json.loads(text), sort_keys=True))


def test_a_typed_date_a_past_date_and_no_next_date(app):
    today = _today()
    sample_day = _months_before(today, 2)
    status, _ = call(app, "POST", "/v1/clinical/results", data={
        "date": sample_day.isoformat(), "name": "TSH", "value": "2.1", "unit": "mUI/L"})  # fmt: skip
    assert status == 201
    target = add_days(today, 90)
    status, entry = call(app, "PUT", f"{PLAN}/tsh", query={"timezone": ZONE},
                         data={"mode": "date", "date": target.isoformat()})  # fmt: skip
    assert status == 200, entry
    nxt = plan(app)["tests"]["tsh"]
    assert nxt["next"]["date"] == target.isoformat() and nxt["next"]["state"] == "upcoming"
    assert nxt["plan"]["set_on"] == today.isoformat()
    # A sample on the day the date was typed does not use it up (only a later one does, 3.2).
    status, later = call(app, "POST", "/v1/clinical/results", data={
        "date": today.isoformat(), "name": "TSH", "value": "2.4", "unit": "mUI/L"})  # fmt: skip
    assert status == 201
    # The sample is dated the same day the date was typed, so it is not "after" it.
    assert plan(app)["tests"]["tsh"]["next"]["state"] in {"upcoming", "today"}
    # A past date cannot be typed (the app never sets dates for the owner).
    status, refused = call(app, "PUT", f"{PLAN}/tsh", query={"timezone": ZONE},
                           data={"mode": "date", "date": add_days(today, -1).isoformat()})  # fmt: skip
    assert status == 422, refused
    # "No next date" is the owner's choice and is said so.
    status, _ = call(app, "PUT", f"{PLAN}/tsh", query={"timezone": ZONE}, data={"mode": "none"})
    assert status == 200
    nxt = plan(app)["tests"]["tsh"]["next"]
    assert nxt["date"] is None and nxt["state"] == "none"
    # The time zone is required; the route never guesses one.
    assert call(app, "GET", PLAN)[0] == 422
    assert call(app, "GET", PLAN, query={"timezone": "Mars/Base"})[0] == 422
    assert later["value"] == "2.4"


def add_days(day: date, days: int) -> date:
    from datetime import timedelta

    return day + timedelta(days=days)


def test_both_backends_give_the_same_story_payload():
    """Parity (ADR-023 Data): runs last; needs both parametrisations of the story to have run."""
    runs = dict(PAYLOADS.get("story", []))
    if set(runs) != {"sqlite", "postgres"}:
        pytest.skip("parity needs the story on both backends (run with --postgres)")
    assert runs["sqlite"] == runs["postgres"]
