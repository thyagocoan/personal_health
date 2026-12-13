"""ASKME-08 `/v1/askme/*` routes: switches and their consent rows, conversation consent rules,
the persisted stop latch and its resume, status, the single-process guard and body limits.

(Named `test_askme_routes.py`: pytest's prepend import mode refuses a second `test_routes.py`
next to `tests/unit/research/test_routes.py`.) Synthetic data only; the engine is the one from
`test_turn` with a fake transport, so nothing leaves the process.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import test_turn as tt
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.askme import routes, settings, texts
from api.localdb import askme_store
from api.research import share_switch


class FakeRuntime:
    """The research runtime as the Ask me routes use it (no database, no Qdrant)."""

    medicine_terms = None

    def __init__(self, guard):
        self.guard = guard
        self.down: Exception | None = None

    def config(self):
        raise RuntimeError("no configuration in this test")

    def ready(self):
        if self.down is not None:
            raise self.down
        return "cfg"

    def _guard(self, cfg):
        return self.guard

    def failure_reason(self, error):
        return "store-unavailable"

    def connect(self):
        raise OSError("no database in this test")


class FakeConnection:
    def __init__(self, taken=True):
        self.taken = taken
        self.closed = False
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        taken = self.taken
        return type("Row", (), {"fetchone": staticmethod(lambda: (taken,))})()

    def close(self):
        self.closed = True


def ui_document(**askme) -> str:
    return json.dumps({
        "version": 1,
        "data_class": "test",
        "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_test_research"},
        "chat": {"enabled": True},
        "askme": askme,
    })  # fmt: skip


def make_profile(tmp_path: Path, **askme) -> Path:
    profile = tmp_path / "profile"
    (profile / "storage").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "research-ui.json").write_text(ui_document(**askme), "utf-8")
    return profile


def owner_ok():
    return None


def make_client(tmp_path, *, rig=None, store="rig", latch=None, process=None, askme=None,
                key_status=None, **rig_options):  # fmt: skip
    rig = rig or tt.make_rig(**rig_options)
    profile = make_profile(tmp_path, **(askme or {"enabled": True, "owner_data_enabled": True,
                                                  "revision": 3}))  # fmt: skip
    switch_file = settings.SwitchFile(profile, checkout=tmp_path / "checkout", environ={})
    rig.engine.switches = switch_file
    latch = latch or share_switch.StopLatch()
    rig.engine.gate = settings.SharingGate(latch, rig.store)
    router = routes.create_askme_router(
        profile,
        owner_check=owner_ok,
        store=rig.store if store == "rig" else store,
        runtime=FakeRuntime(rig.guard),
        latch=latch,
        process=process,
        switches=switch_file,
        engine=rig.engine if store == "rig" else None,
        key_status=key_status or (lambda selection: {"source": selection.source,
                                                     "state": "ok", "label": "sk-or-v1-abc"}),
    )  # fmt: skip
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    client.rig, client.latch, client.profile, client.switches = rig, latch, profile, switch_file
    return client


def put(client, path, body):
    return client.put(path, json=body)


# --------------------------------------------------------------------------- availability


def test_without_postgresql_every_route_answers_503(tmp_path):
    client = make_client(tmp_path, store=None)
    for method, path in (("get", "/v1/askme/status"), ("get", "/v1/askme/switches"),
                         ("get", "/v1/askme/conversations")):  # fmt: skip
        response = getattr(client, method)(path)
        assert response.status_code == 503
        assert response.json() == {"askme": "askme_requires_postgresql"}
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("environ", "connection", "expected"),
    [
        ({"WEB_CONCURRENCY": "2"}, FakeConnection(), {"askme": "askme_multi_process"}),
        ({}, FakeConnection(taken=False), {"askme": "askme_multi_process"}),
        ({}, None, {"detail": "Local storage unavailable", "storage": "unavailable"}),
    ],
)
def test_the_routes_refuse_a_second_process(tmp_path, environ, connection, expected):
    def connect():
        if connection is None:
            raise OSError("synthetic")
        return connection

    guard = settings.ProcessGuard(connect, environ=environ)
    client = make_client(tmp_path, process=guard)
    response = client.get("/v1/askme/switches")
    assert response.status_code == 503 and response.json() == expected
    if connection is not None and not connection.taken:
        assert connection.closed


def test_the_process_lock_is_taken_once_and_released(tmp_path):
    connection = FakeConnection()
    guard = settings.ProcessGuard(lambda: connection, environ={})
    client = make_client(tmp_path, process=guard)
    assert client.get("/v1/askme/switches").status_code == 200
    assert client.get("/v1/askme/switches").status_code == 200
    assert len(connection.sql) == 1 and "pg_try_advisory_lock" in connection.sql[0]
    guard.release()
    assert connection.closed and "pg_advisory_unlock" in connection.sql[-1]


# --------------------------------------------------------------------------- status


def test_status_reports_switches_and_never_the_key_label(tmp_path):
    client = make_client(tmp_path)
    response = client.get("/v1/askme/status")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["switches"] == {"enabled": True, "owner_data_enabled": True, "revision": 3}
    assert body["enabled"] is True and body["owner_data"] == "allowed"
    assert "label" not in body["key"] and "sk-or" not in response.text
    assert body["sharing"] == {"stopped": False, "changed_at": tt.NOW.isoformat(), "saved": True}
    assert body["velocity"]["used_last_hour"] == 0 and body["storage"] == "ok"
    assert body["research"] == "ok" and float(body["turn_worst_case_usd"]) > 0
    assert set(body["spend"]) >= {"cap", "alert_last_hour"}
    assert body["limits"]["question_chars"] > 0 and body["index"] is None


def test_status_with_an_unsaved_stop_says_so(tmp_path):
    client = make_client(tmp_path)
    client.rig.store.sharing_fails = True
    client.latch.stop()  # the hook fails: the stop holds in memory only
    sharing = client.get("/v1/askme/status").json()["sharing"]
    assert sharing["stopped"] is True and sharing["saved"] is False


# --------------------------------------------------------------------------- switches (C8)


def test_switches_turn_own_data_on_only_with_the_current_consent(tmp_path):
    client = make_client(tmp_path, askme={"enabled": True, "owner_data_enabled": False,
                                          "revision": 7})  # fmt: skip
    store = client.rig.store
    assert client.get("/v1/askme/switches").json() == {
        "enabled": True, "owner_data_enabled": False, "revision": 7,
    }  # fmt: skip
    refused = put(client, "/v1/askme/switches", {"revision": 7, "owner_data_enabled": True})
    assert refused.status_code == 409 and refused.json() == {"askme": "consent_required"}
    stale_version = put(client, "/v1/askme/switches", {
        "revision": 7, "owner_data_enabled": True, "consent": True,
        "consent_version": "askme_global_consent_v0",
    })  # fmt: skip
    assert stale_version.json() == {"askme": "consent_required"}
    stale = put(client, "/v1/askme/switches", {
        "revision": 6, "owner_data_enabled": True, "consent": True,
        "consent_version": texts.GLOBAL_CONSENT_VERSION,
    })  # fmt: skip
    assert stale.status_code == 409 and stale.json() == {"askme": "revision_conflict"}
    assert store.consents == []
    accepted = put(client, "/v1/askme/switches", {
        "revision": 7, "owner_data_enabled": True, "consent": True,
        "consent_version": texts.GLOBAL_CONSENT_VERSION,
    })  # fmt: skip
    assert accepted.status_code == 200
    assert accepted.json() == {"enabled": True, "owner_data_enabled": True, "revision": 8}
    assert store.consents == [("consent_global_on", texts.GLOBAL_CONSENT_VERSION)]
    saved = json.loads((client.profile / "storage" / "research-ui.json").read_text("utf-8"))
    assert saved["askme"] == {"enabled": True, "owner_data_enabled": True, "revision": 8}
    assert saved["chat"] == {"enabled": True}  # the rest of the file is kept
    off = put(client, "/v1/askme/switches", {"revision": 8, "owner_data_enabled": False})
    assert off.json() == {"enabled": True, "owner_data_enabled": False, "revision": 9}
    assert store.consents[-1] == ("consent_global_off", None)
    # Turning Ask me itself off needs no consent and writes no own-data row.
    put(client, "/v1/askme/switches", {"revision": 9, "enabled": False})
    assert len(store.consents) == 2
    assert client.get("/v1/askme/switches").json()["enabled"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"revision": 3},
        {"revision": "3", "enabled": True},
        {"revision": 3, "enabled": "yes"},
        {"revision": 3, "enabled": True, "extra": 1},
        [],
    ],
)
def test_switch_bodies_are_validated(tmp_path, body):
    client = make_client(tmp_path)
    response = put(client, "/v1/askme/switches", body)
    assert response.status_code == 422 and response.json() == {"askme": "invalid"}


def test_an_unreadable_switch_file_is_off_and_is_never_rewritten(tmp_path):
    client = make_client(tmp_path)
    path = client.profile / "storage" / "research-ui.json"
    path.write_text("{not json", "utf-8")
    assert client.get("/v1/askme/switches").json() == {
        "enabled": False, "owner_data_enabled": False, "revision": None,
    }  # fmt: skip
    response = put(client, "/v1/askme/switches", {"revision": 0, "enabled": True})
    assert response.status_code == 503 and response.json() == {"askme": "switches_unavailable"}
    assert path.read_text("utf-8") == "{not json"


# --------------------------------------------------------------------------- conversations


def conversation(client, **fields):
    cid = tt.new_conversation(client.rig, **fields)
    return cid, client.rig.store.rows[cid]["revision"]


def test_turning_own_data_on_for_a_conversation_needs_switch_gate_and_consent(tmp_path):
    client = make_client(tmp_path, askme={"enabled": True, "owner_data_enabled": False,
                                          "revision": 1})  # fmt: skip
    cid, revision = conversation(client)
    consent = {"consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION}
    path = f"/v1/askme/conversations/{cid}"
    body = {"revision": revision, "own_data": True, **consent}
    assert client.patch(path, json=body).json() == {"askme": "owner_data_off"}
    put(client, "/v1/askme/switches", {"revision": 1, "owner_data_enabled": True, **consent})
    client.latch.stop()
    response = client.patch(path, json=body)
    assert response.status_code == 403 and response.json() == {"askme": "sharing_stopped"}
    client.latch.resume()
    response = client.patch(path, json={"revision": revision, "own_data": True})
    assert response.status_code == 409 and response.json() == {"askme": "consent_required"}
    response = client.patch(path, json=body)
    assert response.status_code == 200 and response.json()["own_data"] is True


def test_adding_categories_while_own_data_is_on_needs_consent(tmp_path):
    client = make_client(tmp_path)
    cid, revision = conversation(client, own_data=True, categories=("blood_results",))
    path = f"/v1/askme/conversations/{cid}"
    grow = {"revision": revision, "categories": ["blood_results", "medicines"]}
    response = client.patch(path, json=grow)
    assert response.status_code == 409 and response.json() == {"askme": "consent_required"}
    consent = {"consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION}
    response = client.patch(path, json={**grow, **consent})
    assert response.status_code == 200
    shrink = {"revision": response.json()["revision"], "categories": ["medicines"]}
    assert client.patch(path, json=shrink).status_code == 200
    stale = client.patch(path, json={"revision": 1, "title": "x"})
    assert stale.status_code == 409 and stale.json() == {"askme": "revision_conflict"}
    assert client.patch(path, json={"revision": 1, "id": "x"}).json() == {"askme": "invalid"}


def test_the_patch_records_the_consent_version_and_an_old_one_refuses_sends(tmp_path):
    # ASKME-13 M2: the version consented with is kept on the conversation; an older one (or
    # none, as before this fix) is 403 consent_outdated until the consent is given again.
    rig = tt.make_rig(tt.model_reply(tt.own_answer()))
    client = make_client(tmp_path, rig=rig)
    cid, revision = conversation(client)
    path = f"/v1/askme/conversations/{cid}"
    consent = {"consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION}
    on = client.patch(path, json={"revision": revision, "own_data": True, **consent})
    assert on.status_code == 200 and rig.store.rows[cid]["consent_version"] == (
        texts.GLOBAL_CONSENT_VERSION
    )
    rig.store.rows[cid]["consent_version"] = "askme_global_consent_v1"
    rig.store.rows[cid]["preview_each_turn"] = False
    refused = client.post(path + "/prepare", json={"q": tt.ON_QUESTION})
    assert refused.status_code == 403
    assert refused.json() == {"askme": "consent_outdated", "consent": "conversation"}
    sent = client.post(path + "/turns", json={"q": tt.ON_QUESTION})
    assert sent.json() == {"askme": "consent_outdated", "consent": "conversation"}
    assert rig.transport.requests == []
    # Consent given again on a conversation whose own data stays on.
    again = client.patch(path, json={"revision": rig.store.rows[cid]["revision"],
                                     "own_data": True, **consent})  # fmt: skip
    assert again.status_code == 200
    assert rig.store.rows[cid]["consent_version"] == texts.GLOBAL_CONSENT_VERSION
    assert client.post(path + "/turns", json={"q": tt.ON_QUESTION}).status_code == 200
    # Turning own data off drops the version.
    off = client.patch(path, json={"revision": rig.store.rows[cid]["revision"],
                                   "own_data": False})  # fmt: skip
    assert off.status_code == 200 and rig.store.rows[cid]["consent_version"] is None


def test_consenting_again_needs_the_global_own_data_switch(tmp_path):
    # Lead decision (ASKME-13-FIX): re-consent, and consent for added categories, on a
    # conversation whose own data is on is refused while the global switch is off.
    client = make_client(tmp_path, askme={"enabled": True, "owner_data_enabled": False,
                                          "revision": 1})  # fmt: skip
    cid, revision = conversation(client, own_data=True, categories=("blood_results",))
    client.rig.store.rows[cid]["consent_version"] = "askme_global_consent_v1"
    path = f"/v1/askme/conversations/{cid}"
    consent = {"consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION}
    for change in ({"own_data": True}, {"categories": ["blood_results", "activity_sleep"]}):
        response = client.patch(path, json={"revision": revision, **change, **consent})
        assert response.status_code == 403 and response.json() == {"askme": "owner_data_off"}
    assert client.rig.store.rows[cid]["consent_version"] == "askme_global_consent_v1"
    assert client.rig.store.rows[cid]["revision"] == revision
    # A change that gives no consent is not refused.
    renamed = client.patch(path, json={"revision": revision, "title": "Iron"})
    assert renamed.status_code == 200
    put(client, "/v1/askme/switches", {"revision": 1, "owner_data_enabled": True, **consent})
    again = client.patch(path, json={"revision": renamed.json()["revision"], "own_data": True,
                                     **consent})  # fmt: skip
    assert again.status_code == 200
    assert client.rig.store.rows[cid]["consent_version"] == texts.GLOBAL_CONSENT_VERSION


def test_global_consent_given_again_while_on_is_recorded(tmp_path):
    # ASKME-13-FIX: switch on with an older stored consent; a PUT with the current version
    # records it, so the next prepare is not `consent_outdated` (no re-consent loop).
    rig = tt.make_rig()
    rig.store.settings_row["consent"] = {"version": "askme_global_consent_v2",
                                         "at": tt.NOW.isoformat()}  # fmt: skip
    client = make_client(tmp_path, rig=rig, askme={"enabled": True, "owner_data_enabled": True,
                                                   "revision": 1})  # fmt: skip
    cid, _ = conversation(client, own_data=True, preview=True)
    path = f"/v1/askme/conversations/{cid}/prepare"
    outdated = client.post(path, json={"q": tt.ON_QUESTION})
    assert outdated.json() == {"askme": "consent_outdated", "consent": "global"}
    # A stale version is refused and records nothing.
    stale = put(
        client,
        "/v1/askme/switches",
        {
            "revision": 1,
            "owner_data_enabled": True,
            "consent": True,
            "consent_version": "askme_global_consent_v2",
        },
    )
    assert stale.status_code == 409 and stale.json() == {"askme": "consent_required"}
    assert rig.store.consents == []
    renewed = put(
        client,
        "/v1/askme/switches",
        {
            "revision": 1,
            "owner_data_enabled": True,
            "consent": True,
            "consent_version": texts.GLOBAL_CONSENT_VERSION,
        },
    )
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["owner_data_enabled"] is True and renewed.json()["revision"] == 2
    assert rig.store.consents == [("consent_global_on", texts.GLOBAL_CONSENT_VERSION)]
    prepared = client.post(path, json={"q": tt.ON_QUESTION})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["outcome"] == "send"
    # A PUT without consent while on stays a plain switch write and records nothing.
    plain = put(client, "/v1/askme/switches", {"revision": 2, "owner_data_enabled": True})
    assert plain.status_code == 200 and len(rig.store.consents) == 1


def test_a_turn_racing_a_conversation_change_is_conversation_changed(tmp_path):
    rig = tt.make_rig(tt.model_reply(tt.own_answer()))
    client = make_client(tmp_path, rig=rig)
    cid, _ = conversation(client, own_data=True, preview=False)
    original = rig.research.search

    def search(q, *, limit):
        rig.store.rows[cid]["revision"] += 1  # a PATCH from another window
        return original(q, limit=limit)

    rig.research.search = search
    response = client.post(f"/v1/askme/conversations/{cid}/turns", json={"q": tt.ON_QUESTION})
    assert response.status_code == 409 and response.json() == {"askme": "conversation_changed"}
    assert rig.transport.requests == []


def test_the_first_key_seen_is_not_a_changed_key(tmp_path, monkeypatch):
    # D8: a key that was never changed shows no "key changed" notice; it becomes the baseline,
    # and a later replacement of the key file does show it.
    import os
    from types import SimpleNamespace

    from api.research import model_client
    from api.research import routes as research_routes

    key_file = tmp_path / "openrouter-askme-key"
    key_file.write_text(tt.KEY, encoding="ascii")
    os.utime(key_file, (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr(FakeRuntime, "config", lambda self: SimpleNamespace(
        askme_key_file=key_file, ask_key_file=None))  # fmt: skip
    monkeypatch.setattr(research_routes, "askme_key", lambda cfg, fallback=None: (
        model_client.KeySelection(model_client.ApiKey(tt.KEY), "askme", None)))  # fmt: skip
    client = make_client(tmp_path)
    first = client.get("/v1/askme/status").json()["key"]
    assert first["set_at"] is not None and first["changed_since_seen"] is False
    assert client.rig.store.settings_row["key_seen_at"] == first["set_at"]
    assert client.get("/v1/askme/status").json()["key"]["changed_since_seen"] is False
    os.utime(key_file, (1_800_000_000, 1_800_000_000))  # the key file was replaced
    assert client.get("/v1/askme/status").json()["key"]["changed_since_seen"] is True


def test_conversation_routes_hide_receipt_items(tmp_path):
    rig = tt.make_rig(tt.model_reply(tt.own_answer()))
    client = make_client(tmp_path, rig=rig)
    cid, _ = conversation(client, own_data=True, preview=False)
    response = client.post(f"/v1/askme/conversations/{cid}/turns", json={"q": tt.ON_QUESTION})
    assert response.status_code == 200, response.text
    shown = client.get(f"/v1/askme/conversations/{cid}").json()
    [saved] = shown["turns"]
    assert "items" not in saved["receipt"] and saved["record_refs"][0]["ref"] == "R1"
    assert "record" not in saved["record_refs"][0]  # no store IDs in the response
    assert client.get("/v1/askme/conversations/" + tt.tc.CONVERSATION_ID).status_code == 404


def test_the_conversation_read_gives_papers_outcome_and_receipt_sent(tmp_path):
    """HS-BATCH-3 M1: the page chooses its text from `papers_outcome` and `receipt.sent`."""
    rig = tt.make_rig(tt.model_reply(tt.research_answer()))
    client = make_client(tmp_path, rig=rig)
    cid, _ = conversation(client)
    path = f"/v1/askme/conversations/{cid}/turns"
    assert client.post(path, json={"q": tt.OFF_QUESTION}).status_code == 200
    rig.clock.now += 10
    rig.research.scores = {item["title"]: 0.5 for item in tt.ITEMS}
    local = client.post(path, json={"q": tt.OFF_QUESTION})
    assert local.status_code == 200 and local.json()["turn"]["papers_outcome"] == "below_floor"
    assert len(rig.transport.requests) == 1  # the second turn sent nothing
    sent, kept = client.get(f"/v1/askme/conversations/{cid}").json()["turns"]
    assert (sent["papers_outcome"], sent["receipt"]["sent"]) == ("sent", True)
    assert (kept["papers_outcome"], kept["receipt"]["sent"]) == ("below_floor", False)
    assert (kept["state"], kept["verdict"]) == ("refused", "no_papers")
    assert kept["text"] == "Nothing was sent. " + texts.NO_PAPERS_BELOW_FLOOR_TEXT


def test_turn_route_maps_velocity_to_429_with_retry_after(tmp_path):
    rig = tt.make_rig(tt.model_reply(tt.research_answer()), tt.model_reply(tt.research_answer()))
    client = make_client(tmp_path, rig=rig)
    cid, _ = conversation(client)
    path = f"/v1/askme/conversations/{cid}/turns"
    assert client.post(path, json={"q": tt.OFF_QUESTION}).status_code == 200
    response = client.post(path, json={"q": tt.OFF_QUESTION})
    assert response.status_code == 429
    assert response.json() == {"askme": "askme_velocity", "retry_after": 5}
    assert response.headers["retry-after"] == "5"


def test_prepare_returns_a_refusal_without_a_preview(tmp_path):
    client = make_client(tmp_path)
    cid, _ = conversation(client)
    response = client.post(f"/v1/askme/conversations/{cid}/prepare",
                           json={"q": "What is a normal ferritin range?"})  # fmt: skip
    body = response.json()
    assert response.status_code == 200 and body["outcome"] == "refuse"
    assert "preview" not in body and client.rig.transport.requests == []


def test_delete_all_needs_the_exact_confirmation(tmp_path):
    client = make_client(tmp_path)
    conversation(client)
    wrong = client.request("DELETE", "/v1/askme/conversations", json={"confirm": "yes"})
    assert wrong.status_code == 422 and wrong.json() == {"askme": "confirm_required"}
    response = client.request("DELETE", "/v1/askme/conversations",
                              json={"confirm": routes.DELETE_ALL_CONFIRMATION})  # fmt: skip
    assert response.json() == {"deleted": 1}


# --------------------------------------------------------------------------- bodies


def test_bodies_are_bounded_typed_and_parsed(tmp_path):
    client = make_client(tmp_path)
    cid, _ = conversation(client)
    path = f"/v1/askme/conversations/{cid}/prepare"
    big = client.post(path, content=b"{" + b" " * routes.MAX_BODY_BYTES + b"}",
                      headers={"Content-Type": "application/json"})  # fmt: skip
    assert big.status_code == 413 and big.json() == {"askme": "body_too_large"}
    typed = client.post(path, content=b"{}", headers={"Content-Type": "text/plain"})
    assert typed.status_code == 415
    broken = client.post(path, content=b"{", headers={"Content-Type": "application/json"})
    assert broken.status_code == 400 and broken.json() == {"askme": "body_invalid"}
    for response in (big, typed, broken):
        assert response.headers["cache-control"] == "no-store"
    query = client.get("/v1/askme/shares?days=0")
    assert query.status_code == 422 and query.json() == {"askme": "query_invalid"}


@pytest.mark.parametrize(
    "token",
    [
        "", "bogus", "1.abc", "01.0123456789abcdef0123456789abcdef",
        "-1.0123456789abcdef0123456789abcdef", "1.0123456789ABCDEF0123456789ABCDEF",
        "1.0123456789abcdef0123456789abcdef0", "123456789012345678.0123456789abcdef0123456789abcdef",
        " 1.0123456789abcdef0123456789abcdef", "1,0123456789abcdef0123456789abcdef",
    ],
)  # fmt: skip
def test_shares_refuses_a_bad_cursor_before_the_store_is_read(tmp_path, token):
    """HS-BATCH-4: `before` must be exactly a `next_before` token: 422 `cursor_invalid`."""
    client = make_client(tmp_path)
    response = client.get("/v1/askme/shares", params={"days": "30", "before": token})
    assert response.status_code == 422 and response.json() == {"askme": "cursor_invalid"}
    assert not any(e.startswith("store.shares") for e in client.rig.store.events)


def test_shares_passes_a_valid_cursor_and_answers_next_before(tmp_path):
    client = make_client(tmp_path)
    first = client.get("/v1/askme/shares?days=30")
    assert first.status_code == 200 and first.json()["next_before"] is None
    token = "1765537200000000.0123456789abcdef0123456789abcdef"
    older = client.get("/v1/askme/shares", params={"days": "30", "before": token})
    assert older.status_code == 200, older.text
    assert client.rig.store.events[-2:] == ["store.shares:None", f"store.shares:{token}"]
    repeated = client.get(f"/v1/askme/shares?days=30&before={token}&before={token}")
    assert repeated.status_code == 422 and repeated.json() == {"askme": "query_invalid"}


def test_share_cursor_round_trips_and_is_strict():
    share = uuid.UUID("01234567-89ab-cdef-0123-456789abcdef")
    at = datetime(2026, 12, 12, 15, 0, 0, 123456, tzinfo=UTC)
    token = askme_store.share_cursor(at, share)
    assert token == "1797087600123456.0123456789abcdef0123456789abcdef"
    assert askme_store.parse_share_cursor(token) == (at, share)
    # Another zone, the same instant: the same token.
    from zoneinfo import ZoneInfo

    assert askme_store.share_cursor(at.astimezone(ZoneInfo("America/Sao_Paulo")), share) == token
    for bad in (None, 5, b"1.0", "1.0123456789abcdef0123456789abcdef\n"):
        with pytest.raises(askme_store.InvalidAskMeInput):
            askme_store.parse_share_cursor(bad)


# --------------------------------------------------------------------------- sharing (M2)


def test_resume_needs_the_typed_confirmation_and_logs_a_row(tmp_path):
    client = make_client(tmp_path)
    store = client.rig.store
    settings.bind_latch(client.latch, store)
    assert client.latch.stop() is True
    assert store.sharing["stopped"] is True and store.consents == [("sharing_stopped", None)]
    wrong = client.post("/v1/askme/resume-sharing", json={"confirm": "Resume Sharing"})
    assert wrong.status_code == 422 and client.latch.stopped
    response = client.post("/v1/askme/resume-sharing",
                           json={"confirm": routes.RESUME_CONFIRMATION})  # fmt: skip
    assert response.status_code == 200
    assert response.json()["sharing"]["stopped"] is False
    assert not client.latch.stopped and store.sharing["stopped"] is False
    assert store.consents[-1] == ("sharing_resumed", None)


def test_a_failed_resume_write_leaves_sharing_stopped(tmp_path):
    client = make_client(tmp_path)
    store = client.rig.store
    settings.bind_latch(client.latch, store)
    client.latch.stop()
    store.sharing_fails = True
    response = client.post("/v1/askme/resume-sharing",
                           json={"confirm": routes.RESUME_CONFIRMATION})  # fmt: skip
    assert response.status_code == 503
    assert response.json() == {"askme": "sharing_state_unreadable"}
    assert client.latch.stopped


def test_a_stop_survives_a_restart(tmp_path):
    store = tt.FakeStore()
    first = share_switch.StopLatch()
    settings.bind_latch(first, store)
    first.stop()
    restarted = share_switch.StopLatch()  # a new process
    assert settings.bind_latch(restarted, store) is True and restarted.stopped
    store.sharing_fails = True
    unreadable = share_switch.StopLatch()
    assert settings.bind_latch(unreadable, store) is True  # unreadable: stopped (N3)


def test_the_router_gives_an_unbound_latch_the_store_hook(tmp_path):
    latch = share_switch.StopLatch()
    client = make_client(tmp_path, latch=latch)
    assert latch.persistent
    latch.stop()
    assert client.rig.store.sharing["stopped"] is True
