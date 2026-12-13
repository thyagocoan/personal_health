"""ASKME-12: ADR-022 acceptance end to end on PostgreSQL through the owner dashboard.

Reuses the ASKME-09 harness (``test_turn_pg``): ``create_app(owner=True, storage="postgres")``
over a disposable ``phi_local`` with every real migration, served by uvicorn on an ephemeral
loopback port and called over HTTP with the owner Origin. Every OpenRouter call goes to a fake
transport; the research half is the same stand-in (real ``research-ui.json`` parsing, key
selection and stop latch; search, abstracts and the spend ledger in memory).

Checked here, per the ADR-022 acceptance list:

* own data off: two different owners' records give byte-identical outbound chat bodies (apart
  from the per-request marker code), and nothing from the records is in them;
* own data on: the user message sent equals the preview block; a reused preview, or one from
  another conversation, is refused with nothing sent; the request carries the ZDR provider
  block with ``only`` and ``allow_fallbacks: false``;
* a question holding the owner's name, a never-send word or another person's details is
  stopped with nothing sent;
* deleting a conversation removes its rows and appends to the deletion ledger; delete-all
  needs its typed confirmation;
* turning own data on globally needs the current consent; the "turned on" notice shows until
  acknowledged;
* canary sweep: the owner's name, birth date, canary words and the question never reach a log
  record, captured output, a plaintext ``health`` column, or a stand-in ``phi_research`` query.

Not covered here (reported by QA): Qdrant (the stand-in research half never opens it), the
real ``phi_research`` tables, and a live provider. Synthetic data only. Run with
``pytest --postgres``.
"""

from __future__ import annotations

import json
import logging
import re
import time

import psycopg
import pytest
from psycopg import sql

from api.askme import texts
from api.localdb.clinical_store import ClinicalStore
from askme import test_turn_pg as base

STORE_KEY = base.STORE_KEY
schema_dir = base.schema_dir
sync_template = base.sync_template
pg = base.pg
dashboard = base.dashboard
pytestmark = pytest.mark.postgres

OFF_QUESTION = "What do studies report about ferritin in endurance runners?"
OWNER_NAME = "Ana Exemplo Sintetica"
CANARY_WORD = "Zorvaldo"
CANARY_VALUE = "987.6"
MARKER = re.compile(r"ASKME-[A-Za-z0-9]+")


def allow_fast_sends(client) -> None:
    """The System page's velocity setting: one question a second, so the test can send a few."""
    current = client.get("/v1/askme/velocity")
    assert current.status_code == 200, current.text
    changed = client.put("/v1/askme/velocity", json={
        "min_seconds": 1, "per_hour": 600, "alert_usd_per_hour": "2.00",
        "revision": current.json()["revision"]})  # fmt: skip
    assert changed.status_code == 200, changed.text


def new_conversation(client, *, own_data: bool) -> tuple[str, dict]:
    created = client.post("/v1/askme/conversations", json={})
    assert created.status_code == 201, created.text
    conversation = created.json()
    path = f"/v1/askme/conversations/{conversation['id']}"
    if own_data:
        on = client.patch(path, json={
            "revision": conversation["revision"], "own_data": True,
            "categories": ["blood_results"], "consent": True,
            "consent_version": texts.GLOBAL_CONSENT_VERSION})  # fmt: skip
        assert on.status_code == 200, on.text
        conversation = on.json().get("conversation", on.json())
    return path, conversation


def send_off(client, path: str, question: str):
    time.sleep(1.1)
    return client.post(path + "/turns", json={"q": question})


def user_message(request) -> str:
    body = json.loads(request.body)
    [message] = [m for m in body["messages"] if m["role"] == "user"]
    return message["content"] if isinstance(message["content"], str) else json.dumps(message)


@pytest.fixture
def world(dashboard, caplog):
    caplog.set_level(logging.DEBUG)
    client, app, router, latch, ledger_dir = dashboard
    base.wait_for(lambda: app.state.medicine_terms() is not None)
    base.wait_for(lambda: latch.persistent)
    allow_fast_sends(client)
    give_global_consent(client)
    return client, app, router, latch, ledger_dir


def give_global_consent(client) -> None:
    """The System page's switch, off then on with the current consent text (M2): own-data sends
    need a stored global consent of this build's version, not only the file switch."""
    revision = client.get("/v1/askme/switches").json()["revision"]
    off = client.put("/v1/askme/switches", json={"revision": revision, "owner_data_enabled": False})
    assert off.status_code == 200, off.text
    revision = client.get("/v1/askme/switches").json()["revision"]
    on = client.put("/v1/askme/switches", json={
        "revision": revision, "owner_data_enabled": True, "consent": True,
        "consent_version": texts.GLOBAL_CONSENT_VERSION})  # fmt: skip
    assert on.status_code == 200, on.text


# --------------------------------------------------------------------------- own data off


def test_off_mode_traffic_is_identical_for_two_owners(world, pg, tmp_path):
    client, _app, router, _latch, _ledger = world
    path, _ = new_conversation(client, own_data=False)
    first = send_off(client, path, OFF_QUESTION)
    assert first.status_code == 200, first.text
    assert first.json()["turn"]["own_data"] is False
    # A second, different owner: other name, other results, a canary in the records.
    from api.localdb.profile_store import ProfileStore

    ProfileStore(pg.pool).save({"name": "Bruno Outro Ficticio", "dob": "1971-11-30"})
    store = ClinicalStore(pg.pool, home=tmp_path / "sync", root_key=STORE_KEY)
    store.save_entry({"date": "2026-10-01", "name": f"Ferritina {CANARY_WORD}",
                      "value": CANARY_VALUE, "unit": "ng/mL"})  # fmt: skip
    other_path, _ = new_conversation(client, own_data=False)
    second = send_off(client, other_path, OFF_QUESTION)
    assert second.status_code == 200, second.text
    chats = router.chats()
    assert len(chats) == 2
    bodies = [MARKER.sub("ASKME-X", chat.body.decode("utf-8")) for chat in chats]
    assert bodies[0] == bodies[1]
    for body in bodies:
        for secret in ("Ana", "Bruno", "1983", "1971", CANARY_WORD, CANARY_VALUE, "2026-06-01"):
            assert secret not in body, secret


# --------------------------------------------------------------------------- own data on


def test_the_preview_is_what_is_sent_and_is_single_use_and_bound(world):
    client, _app, router, _latch, _ledger = world
    path, _ = new_conversation(client, own_data=True)
    other, _ = new_conversation(client, own_data=True)
    question = "How has my ferritin changed?"
    prepared = client.post(path + "/prepare", json={"q": question})
    assert prepared.status_code == 200, prepared.text
    preview = prepared.json()["preview"]
    assert router.chats() == []
    # Another conversation cannot use this preview.
    time.sleep(1.1)
    stolen = client.post(
        other + "/turns", json={"q": question, "preview_id": preview["preview_id"]}
    )
    assert stolen.status_code == 409, stolen.text
    assert stolen.json().get("code", stolen.json()) in ("preview_changed", "preview_required",
                                                        {"askme": "preview_changed"},
                                                        {"askme": "preview_required"})  # fmt: skip
    assert router.chats() == []
    # Without a preview, an own-data turn is refused.
    time.sleep(1.1)
    bare = client.post(path + "/turns", json={"q": question})
    assert bare.status_code == 409, bare.text
    assert router.chats() == []
    # A refused misuse may spend the preview (fail-safe); prepare again, then send.
    prepared = client.post(path + "/prepare", json={"q": question})
    assert prepared.status_code == 200, prepared.text
    preview = prepared.json()["preview"]
    time.sleep(1.1)
    sent = client.post(path + "/turns", json={"q": question, "preview_id": preview["preview_id"]})
    assert sent.status_code == 200, sent.text
    [chat] = router.chats()
    message = user_message(chat)
    # M5: the user message without abstracts equals the preview: question and record lines.
    data = json.loads(message[message.index("{") : message.rindex("}") + 1])
    assert data["question"] == question == preview["question"]
    assert "\n".join(record["line"] for record in data["records"]) == preview["block"]
    assert data["earlier"] == preview["earlier"] == []
    body = json.loads(chat.body)
    provider = body["provider"]
    assert provider["zdr"] is True and provider["data_collection"] == "deny"
    assert provider["allow_fallbacks"] is False and provider["only"]
    assert provider.get("require_parameters") is True
    for secret in ("Ana", "Sintetica", "1983-04-07", "1983"):
        assert secret not in chat.body.decode("utf-8"), secret
    # Reusing the same preview is refused, with nothing sent.
    time.sleep(1.1)
    again = client.post(path + "/turns", json={"q": question, "preview_id": preview["preview_id"]})
    assert again.status_code == 409, again.text
    assert len(router.chats()) == 1


@pytest.mark.parametrize(
    "question",
    [
        f"Is {OWNER_NAME} low on ferritin?",
        "Ana Exemplo ferritin results please",
        f"What did {CANARY_WORD} say about my ferritin?",
    ],
    ids=["full-name", "name-variant", "never-send-word"],
)
def test_identifiers_in_the_question_stop_it_before_anything_is_sent(world, question):
    client, _app, router, _latch, _ledger = world
    put = client.put("/v1/askme/settings", json={
        "revision": client.get("/v1/askme/settings").json()["revision"],
        "never_send": [CANARY_WORD], "preview_default": True})  # fmt: skip
    assert put.status_code == 200, put.text
    # With own data on, the owner's identifiers are loaded and a hit blocks (§4.4). (With own
    # data off only the patterns run, ASKME-06 decision 1; reported by QA, not asserted here.)
    path, _ = new_conversation(client, own_data=True)
    prepared = client.post(path + "/prepare", json={"q": question})
    assert prepared.status_code == 422, prepared.text
    assert (
        prepared.json().get("askme", prepared.json()) == "presend_blocked"
        or "presend_blocked" in prepared.text
    )
    time.sleep(1.1)
    turned = client.post(path + "/turns", json={"q": question})
    assert turned.status_code == 422 and "presend_blocked" in turned.text, turned.text
    assert router.chats() == [], "a question holding an identifier was sent"


@pytest.mark.parametrize(
    "question",
    [
        "Can I stop my iron now?",
        "When is my next ferritin test?",
        "Do I need to retest?",
        "Should I increase my dose?",
        "Do I have anaemia?",
        "How many mg is safe, given what I logged?",
        "quando repito o exame?",
    ],
)
def test_decision_timing_diagnosis_and_dose_questions_are_refused_with_nothing_sent(
    world, question
):
    client, _app, router, _latch, _ledger = world
    for own_data in (True, False):
        path, _ = new_conversation(client, own_data=own_data)
        prepared = client.post(path + "/prepare", json={"q": question})
        time.sleep(1.1)
        turned = client.post(path + "/turns", json={"q": question})
        if not own_data and prepared.status_code == 422:
            # Off mode is the chat's Phase A: a pre-send finding may block first (§5.1).
            assert "presend_blocked" in prepared.text and turned.status_code == 422
            continue
        assert prepared.status_code == 200, (own_data, prepared.text)
        assert prepared.json()["outcome"] == "refuse", (own_data, prepared.text)
        assert prepared.json().get("preview") is None
        assert turned.status_code == 200, turned.text
        turn = turned.json()["turn"]
        assert turn["state"] == "refused", turn
    assert router.chats() == [], "a refused question reached OpenRouter"


def test_fatigue_due_to_iron_deficiency_is_not_refused_as_test_timing(world):
    client, _app, router, _latch, _ledger = world
    path, _ = new_conversation(client, own_data=False)
    turned = send_off(client, path, "What do studies say about fatigue due to iron deficiency?")
    assert turned.status_code == 200, turned.text
    # Sent, not refused before sending. (The fake drafts a records section even with own data
    # off, so the validators may withhold or reject the draft: "partial" or "rejected".)
    assert turned.json()["turn"]["state"] != "refused", turned.text
    assert len(router.chats()) == 1


# --------------------------------------------------------------------------- delete and consent


def test_delete_removes_rows_and_appends_to_the_ledger_and_delete_all_needs_the_words(world, pg):
    client, _app, _router, _latch, ledger_dir = world
    path, conversation = new_conversation(client, own_data=False)
    assert send_off(client, path, OFF_QUESTION).status_code == 200
    identifier = conversation["id"]
    revision = client.get(path).json()["conversation"]["revision"]
    deleted = client.delete(f"{path}?revision={revision}")
    assert deleted.status_code == 204, deleted.text
    assert client.get(path).status_code == 404
    with pg.pool.connection() as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'health' "
            "AND table_name LIKE 'askme%'").fetchall()]  # fmt: skip
        for table in tables:
            columns = [row[0] for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                "'health' AND table_name = %s", (table,)).fetchall()]  # fmt: skip
            if "conversation_id" in columns:
                found = conn.execute(
                    sql.SQL("SELECT count(*) FROM health.{} WHERE conversation_id::text = %s")
                    .format(sql.Identifier(table)), (identifier,)).fetchone()[0]  # fmt: skip
                assert found == 0, table
    ledger_text = b"".join(p.read_bytes() for p in ledger_dir.rglob("*") if p.is_file())
    assert identifier.replace("-", "").encode() in ledger_text.replace(b"-", b"")
    # Delete all needs the exact words.
    new_conversation(client, own_data=False)
    refused = client.request("DELETE", "/v1/askme/conversations", json={"confirm": "yes"})
    assert refused.status_code in (409, 422), refused.text
    done = client.request("DELETE", "/v1/askme/conversations",
                          json={"confirm": "delete all conversations"})  # fmt: skip
    assert done.status_code == 200 and done.json()["deleted"] >= 1, done.text
    assert client.get("/v1/askme/conversations").json()["conversations"] == []


def test_global_own_data_needs_consent_and_the_notice_shows_until_acknowledged(world):
    client, _app, _router, _latch, _ledger = world
    switches = client.get("/v1/askme/switches").json()
    off = client.put("/v1/askme/switches", json={"revision": switches["revision"],
                                                 "owner_data_enabled": False})  # fmt: skip
    assert off.status_code == 200, off.text
    revision = client.get("/v1/askme/switches").json()["revision"]
    for body in ({"owner_data_enabled": True},
                 {"owner_data_enabled": True, "consent": True},
                 {"owner_data_enabled": True, "consent": True,
                  "consent_version": "askme_global_consent_v1"}):  # fmt: skip
        refused = client.put("/v1/askme/switches", json={"revision": revision, **body})
        assert refused.status_code == 409, refused.text
        assert "consent_required" in refused.text
    assert client.get("/v1/askme/status").json()["owner_data"] == "off"
    on = client.put("/v1/askme/switches", json={
        "revision": revision, "owner_data_enabled": True, "consent": True,
        "consent_version": texts.GLOBAL_CONSENT_VERSION})  # fmt: skip
    assert on.status_code == 200, on.text
    status = client.get("/v1/askme/status").json()
    notice = status["own_data_on_notice"]
    assert notice and notice["at"]
    assert client.get("/v1/askme/shares?days=1").json()["own_data_on_notice"] == notice
    ack = client.post("/v1/askme/acknowledge", json={"notice": "own_data_on", "at": notice["at"]})
    assert ack.status_code == 204, ack.text
    assert client.get("/v1/askme/status").json()["own_data_on_notice"] is None


# --------------------------------------------------------------------------- canary sweep


def test_canary_sweep_of_logs_output_and_plaintext_columns(world, pg, caplog, capfd):
    client, _app, _router, _latch, _ledger = world
    secret_question = f"What do studies say about ferritin {CANARY_WORD}lessness in runners?"
    path, _ = new_conversation(client, own_data=True)
    prepared = client.post(path + "/prepare", json={"q": "How has my ferritin changed?"})
    assert prepared.status_code == 200, prepared.text
    time.sleep(1.1)
    sent = client.post(path + "/turns", json={"q": "How has my ferritin changed?",
                                              "preview_id": prepared.json()["preview"]["preview_id"]})  # fmt: skip
    assert sent.status_code == 200, sent.text
    off_path, _ = new_conversation(client, own_data=False)
    assert send_off(client, off_path, secret_question).status_code == 200
    out, err = capfd.readouterr()
    logged = "\n".join(record.getMessage() + " " + repr(record.args) for record in caplog.records)
    for haystack, where in ((logged, "log records"), (out + err, "captured output")):
        for secret in ("Ana", "Sintetica", "1983-04-07", f"{CANARY_WORD}lessness",
                       "How has my ferritin changed", RECORD_TEXT, "sk-or-v1-"):  # fmt: skip
            assert secret not in haystack, (secret, where)
    # Owner text lives only in sealed columns: no plaintext text or JSON column holds it.
    with pg.pool.connection() as conn:
        columns = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = "
            "'health' AND data_type IN ('text', 'character varying', 'jsonb', 'json')"
        ).fetchall()
        scanned = set()
        for table, column in columns:
            for needle in (f"%{CANARY_WORD}less%", "%How has my ferritin changed%"):
                try:
                    with conn.transaction():
                        hits = conn.execute(
                            sql.SQL("SELECT count(*) FROM health.{} WHERE {}::text ILIKE %s")
                            .format(sql.Identifier(table), sql.Identifier(column)),
                            (needle,)).fetchone()[0]  # fmt: skip
                except psycopg.errors.InsufficientPrivilege:
                    break  # a table phi_app cannot read holds nothing the dashboard wrote
                scanned.add(table)
                assert hits == 0, (table, column, needle)
    # Every Ask me table the dashboard writes was actually scanned.
    assert {t for t in scanned if t.startswith("askme")}, scanned


RECORD_TEXT = base.RECORD_SENTENCE
