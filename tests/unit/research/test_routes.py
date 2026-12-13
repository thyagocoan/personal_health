"""RESEARCH-13 without a database: the research-ui.json contract, the 503 reasons, the request
checks that run before any connection, the Ask AI error mapping, and RESEARCH-11b's commands
on the command line. The PostgreSQL and Qdrant halves are in tests/integration/research.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.owner_request import owner_only
from api.research import ask, chat, config, routes, share_switch, ui_store

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import research_daily, research_storage

CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
ROUTES = [
    ("GET", "/v1/research/status", None),
    ("GET", "/v1/research/topics", None),
    ("GET", "/v1/research/topics/exam:ferritin/recent", None),
    ("POST", "/v1/research/search", {"q": "iron"}),
    ("GET", "/v1/research/items/5e5e0000-0000-4000-8000-000000000001", None),
    ("PUT", "/v1/research/items/5e5e0000-0000-4000-8000-000000000001/mark", {"mark": "saved"}),
    ("POST", "/v1/research/ask", {"q": "iron and fatigue", "consent": True}),
    ("GET", "/v1/research/usage", None),
    ("POST", "/v1/research/chat", {"q": "iron and fatigue", "consent": True}),
    ("GET", "/v1/research/topics/exam%3Aferritin/intervals?limit=50", None),  # EXAMS-09
    ("GET", "/v1/research/library", None),  # RESEARCH-LIVE
    ("GET", "/v1/research/library/items", None),  # RESEARCH-LIBRARY-LIST
]


def ui_document(**overrides) -> dict:
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1",
            "port": 55432,
            "database": "phi_test_research",
            "role": "phi_research_ui",
            "password_file": "secrets/research-ui-password",
        },
    }
    document.update(overrides)
    return document


def profile_with(tmp_path: Path, document: dict | str | None) -> Path:
    profile = tmp_path / "profile"
    (profile / "storage" / "secrets").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "secrets" / "research-ui-password").write_text("pw", encoding="ascii")
    path = profile / "storage" / "research-ui.json"
    if document is None:
        path.unlink(missing_ok=True)
    else:
        text = document if isinstance(document, str) else json.dumps(document)
        path.write_text(text, encoding="utf-8")
    return profile


def client_for(runtime: routes.ResearchRuntime, *, owner_check=lambda: None, **options):
    app = FastAPI()
    app.include_router(
        routes.create_research_router(
            runtime.profile, owner_check=owner_check, runtime=runtime, **options
        )
    )
    return TestClient(app)


def call(client: TestClient, method: str, path: str, body):
    return (
        client.request(method, path, json=body)
        if body is not None
        else client.request(method, path)
    )


# --------------------------------------------------------------------------- research-ui.json


def test_parse_ui_reads_the_least_privileged_role_and_keeps_ask_off_by_default(tmp_path):
    storage = profile_with(tmp_path, None) / "storage"
    cfg = config.parse_ui(storage, ui_document(), checkout=tmp_path / "checkout")
    assert cfg.database.role == "phi_research_ui" and cfg.database.connect_timeout == 3
    assert cfg.database.application_name == "phi-dashboard-research"
    assert cfg.ai.enabled is False and cfg.qdrant_url is None and cfg.research_home is None
    assert cfg.ask_key_file == storage / "secrets" / "openrouter-ask-key"
    assert cfg.price_file is None


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"postgres": {**ui_document()["postgres"], "role": "phi_research_job"}},
         "ui-config-role-refused"),
        ({"postgres": {**ui_document()["postgres"], "database": "phi_local"}},
         "ui-config-database-refused"),
        ({"postgres": {**ui_document()["postgres"], "host": "10.0.0.2"}},
         "ui-config-host-not-loopback"),
        ({"postgres": {**ui_document()["postgres"], "password_file": "../x"}},
         "ui-config-invalid:postgres"),
        ({"extra": 1}, "ui-config-unknown-key:root"),
        ({"qdrant": {"url": "http://example.org:6333"}}, "ui-config-invalid:qdrant.url"),
        ({"research_home": "relative/home"}, "ui-config-invalid:research_home"),
        ({"ai": {"enabled": "yes"}}, "ui-config-invalid:ai.enabled"),
    ],
)  # fmt: skip
def test_parse_ui_refuses(tmp_path, change, code):
    storage = profile_with(tmp_path, None) / "storage"
    with pytest.raises(config.ConfigError) as caught:
        config.parse_ui(storage, ui_document(**change), checkout=tmp_path / "checkout")
    assert caught.value.code == code


def test_research_home_inside_the_checkout_or_the_profile_is_refused(tmp_path):
    storage = profile_with(tmp_path, None) / "storage"
    for home in (tmp_path / "checkout" / "data", storage.parent / "research"):
        with pytest.raises(config.ConfigError):
            config.parse_ui(
                storage, ui_document(research_home=str(home)), checkout=tmp_path / "checkout"
            )


def test_init_writes_research_ui_json_once_and_it_parses(tmp_path):
    profile = tmp_path / "profile"
    (profile / "storage" / "secrets").mkdir(parents=True)
    (profile / "storage" / "storage.json").write_text(
        json.dumps({"postgres": {"host": "127.0.0.1", "port": 55432},
                    "qdrant": {"url": "http://127.0.0.1:6343",
                               "read_key_file": "secrets/qdrant-read-key"}}),
        encoding="utf-8",
    )  # fmt: skip
    settings = research_storage.Settings(
        tmp_path / "research-home", profile / "storage", "127.0.0.1", 55432, "phi_research",
        {"phi_research_ui": CANARY},
    )  # fmt: skip
    assert research_storage.write_ui_config(settings) is True
    path = profile / "storage" / "research-ui.json"
    text = path.read_text(encoding="utf-8")
    assert CANARY not in text
    cfg = config.parse_ui(profile / "storage", json.loads(text), checkout=tmp_path / "checkout")
    assert cfg.database.name == "phi_research" and cfg.data_class == "research"
    assert cfg.qdrant_url == "http://127.0.0.1:6343" and cfg.ai.enabled is False
    assert cfg.research_home == (tmp_path / "research-home").resolve()
    path.write_text("{}", encoding="utf-8")
    assert research_storage.write_ui_config(settings) is False
    assert path.read_text(encoding="utf-8") == "{}"  # the owner's file is kept


# --------------------------------------------------------------------------- 503 reasons


def test_without_research_ui_json_every_route_is_503_not_configured_and_pages_load(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None))
    with client_for(runtime) as client:
        for method, path, body in ROUTES:
            response = call(client, method, path, body)
            assert response.status_code == 503, path
            assert response.json() == {
                "detail": "Research index unavailable",
                "research": "store-unavailable",
                "storage": "not_configured",
            }, path
            assert "Retry-After" not in response.headers
        for path, (_, media) in routes.PAGES.items():
            page = client.get(path)
            assert page.status_code == 200 and page.headers["content-type"].startswith(media)


def test_an_unreadable_file_is_config_invalid_and_disabled_turns_the_page_off(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, "{not json"))
    with client_for(runtime) as client:
        assert client.get("/v1/research/topics").json()["storage"] == "config_invalid"
        profile_with(tmp_path, ui_document(enabled=False))
        assert client.get("/v1/research/status").json() == {"enabled": False}
        assert client.get("/v1/research/topics").json()["storage"] == "disabled"


def refuse_connection():
    raise psycopg.OperationalError(f"connection refused: {CANARY}")


def test_a_database_that_is_not_up_is_starting_with_retry_after_and_no_driver_text(tmp_path):
    runtime = routes.ResearchRuntime(
        profile_with(tmp_path, ui_document()), connect=refuse_connection
    )
    with client_for(runtime) as client:
        for method, path, body in ROUTES[:6]:
            response = call(client, method, path, body)
            assert response.status_code == 503, path
            assert response.json()["storage"] == "starting"
            assert response.headers["Retry-After"] == "5"
            assert CANARY not in response.text and "refused" not in response.text


@pytest.mark.parametrize(
    ("sqlstate", "reason"),
    [("57P03", "starting"), ("3D000", "wrong_database"), ("42P01", "schema_behind"),
     ("28P01", "config_invalid"), ("42501", "unavailable"), (None, "unavailable")],
)  # fmt: skip
def test_database_reasons_come_from_the_sqlstate_only(sqlstate, reason):
    error = type("Synthetic", (Exception,), {"sqlstate": sqlstate})(CANARY)
    assert routes.database_reason(error) == reason


# --------------------------------------------------------------------------- request checks


def test_bad_requests_are_refused_before_any_connection(tmp_path):
    def never():
        raise AssertionError("connected")

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()), connect=never)
    item = "/v1/research/items/5e5e0000-0000-4000-8000-000000000001"
    with client_for(runtime) as client:
        assert client.get("/v1/research/items/not-a-uuid").status_code == 422
        # Only the canonical form: a UUID without hyphens is the same ID written another way.
        assert (
            client.get("/v1/research/items/" + "5e5e0000000040008000000000000001").status_code
            == 422
        )
        assert client.put(item + "/mark", json={"mark": "liked"}).status_code == 400
        assert client.put(item + "/mark", json={}).status_code == 400
        assert client.put(item + "/mark", content=b"{}").status_code == 415
        assert client.post("/v1/research/search", content=b"q=iron").status_code == 415
        assert client.post("/v1/research/search", json={"q": "x", "value": 23}).status_code == 400
        assert client.post("/v1/research/search", json=["iron"]).status_code == 400
        too_big = client.post(
            "/v1/research/search",
            content=b" " * (routes.MAX_SEARCH_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )
        assert too_big.status_code == 413
        recent = "/v1/research/topics/exam:ferritin/recent"
        assert client.get(recent + "?limit=3&limit=4").status_code == 422
        assert client.get(recent + "?result=5e5e").status_code == 422
        assert client.get("/v1/research/topics/exam:fer-ritin/recent").status_code == 422


def test_the_owner_check_runs_on_every_route_and_page(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None))
    with client_for(runtime, owner_check=owner_only) as client:
        # TestClient's peer is not 127.0.0.1, so the owner check refuses everything.
        for method, path, body in ROUTES:
            assert call(client, method, path, body).status_code == 403, path
        assert client.get("/research").status_code == 403


def test_mine_is_left_out_when_the_owner_keys_cannot_be_read(tmp_path, monkeypatch):
    seen = []

    def topics(conn, *, now, mine):
        seen.append(mine)
        return {"topics": []}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    def broken():
        raise RuntimeError(CANARY)

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()), connect=Conn)
    runtime._ready = True
    monkeypatch.setattr(runtime, "ready", lambda: runtime.config())
    monkeypatch.setattr(ui_store, "topics", topics)
    with client_for(runtime, owner_exam_keys=broken) as client:
        assert client.get("/v1/research/topics").json() == {"topics": []}
    with client_for(runtime, owner_exam_keys=lambda: {"ferritin"}) as client:
        client.get("/v1/research/topics")
    assert seen == [None, {"ferritin"}]


def test_exam_keys_expand_panels_both_ways_and_groups_have_labels():
    assert {"haemoglobin", "full_blood_count"} <= ui_store.expand_exam_keys({"full_blood_count"})
    assert "full_blood_count" in ui_store.expand_exam_keys({"haemoglobin"})
    assert ui_store.group_label("activity") == "Activities"
    assert ui_store.group_label("blood_count") == "Blood count"
    assert ui_store.group_label(None) is None


# --------------------------------------------------------------------------- Ask AI mapping


class FakeService:
    def __init__(self, error: BaseException | None = None, answer: dict | None = None):
        self.error, self.answer, self.bodies = error, answer, []

    def ask(self, body):
        self.bodies.append(body)
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.mark.parametrize(
    ("error", "status", "payload"),
    [
        (ask.AskError(429, "ai_cap_reached"), 429, {"research": "ai_cap_reached"}),
        (ask.AskError(403, "consent_required"), 403, {"research": "consent_required"}),
        (RuntimeError(f"boom {CANARY}"), 503,
         {"detail": "Ask AI unavailable", "research": "ai_unavailable", "code": "internal-error"}),
        (psycopg.OperationalError(f"server closed {CANARY}"), 503,
         {"detail": "Ask AI unavailable", "research": "ai_unavailable", "code": "internal-error"}),
        (routes.ResearchUnavailable("schema_behind"), 503,
         {"detail": "Research index unavailable", "research": "store-unavailable",
          "storage": "schema_behind"}),
    ],
)  # fmt: skip
def test_ask_maps_every_failure_to_a_fixed_body(tmp_path, monkeypatch, error, status, payload):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()))
    service = FakeService(error)
    monkeypatch.setattr(runtime, "ask_service", lambda: service)
    with client_for(runtime) as client:
        response = client.post("/v1/research/ask", json={"q": "iron", "consent": True})
    assert (response.status_code, response.json()) == (status, payload)
    assert CANARY not in response.text
    assert service.bodies == [{"q": "iron", "consent": True}]


def test_ask_bodies_are_bounded_and_json(tmp_path, monkeypatch):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()))
    service = FakeService(answer={"outcome": "refused"})
    monkeypatch.setattr(runtime, "ask_service", lambda: service)
    with client_for(runtime) as client:
        big = client.post(
            "/v1/research/ask",
            content=b"{" + b" " * routes.MAX_ASK_BYTES + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert big.status_code == 413
        assert client.post("/v1/research/ask", content=b"{").status_code == 415
        broken = client.post(
            "/v1/research/ask", content=b"{", headers={"Content-Type": "application/json"}
        )
        assert broken.status_code == 400
        assert client.post("/v1/research/ask", json={"q": "x"}).json() == {"outcome": "refused"}
    assert service.bodies == [{"q": "x"}]


# --------------------------------------------------------------------------- research_daily


def test_research_daily_has_verify_and_purge_ai_and_purge_needs_confirm():
    parser = research_daily.build_parser()
    assert parser.parse_args(["verify"]).command == "verify"
    assert parser.parse_args(["purge-ai"]).confirm is False
    assert parser.parse_args(["purge-ai", "--confirm"]).confirm is True
    with pytest.raises(SystemExit) as caught:
        parser.parse_args(["purge-ai", "--yes"])
    assert caught.value.code == 3


# --------------------------------------------------------------------------- CHAT-04 configuration


def test_chat_settings_are_off_by_default_and_parse_strictly(tmp_path):
    storage = profile_with(tmp_path, None) / "storage"
    cfg = config.parse_ui(storage, ui_document(), checkout=tmp_path / "checkout")
    assert cfg.chat == config.ChatSettings(enabled=False, max_turns=8, owner_data_enabled=False)
    chosen = config.parse_ui(
        storage,
        ui_document(chat={"enabled": True, "max_turns": 3, "owner_data_enabled": True}),
        checkout=tmp_path / "checkout",
    )
    assert chosen.chat == config.ChatSettings(enabled=True, max_turns=3, owner_data_enabled=True)
    # The configured limit can only lower the chat's own (HD7).
    assert config.CHAT_MAX_TURNS == chat.MAX_TURNS == 8


@pytest.mark.parametrize(
    ("section", "code"),
    [
        ({"enabled": "yes"}, "ui-config-invalid:chat.enabled"),
        ({"enabled": 1}, "ui-config-invalid:chat.enabled"),
        ({"owner_data_enabled": "false"}, "ui-config-invalid:chat.owner_data_enabled"),
        ({"max_turns": 0}, "ui-config-invalid:chat.max_turns"),
        ({"max_turns": 9}, "ui-config-invalid:chat.max_turns"),
        ({"max_turns": True}, "ui-config-invalid:chat.max_turns"),
        ({"max_turns": "4"}, "ui-config-invalid:chat.max_turns"),
        ({"turns": 4}, "ui-config-unknown-key:chat"),
        ([], "ui-config-invalid:chat"),
    ],
)  # fmt: skip
def test_chat_settings_refuse_bad_values(tmp_path, section, code):
    storage = profile_with(tmp_path, None) / "storage"
    with pytest.raises(config.ConfigError) as caught:
        config.parse_ui(storage, ui_document(chat=section), checkout=tmp_path / "checkout")
    assert caught.value.code == code


# --------------------------------------------------------------------------- M4 switch and latch


def test_owner_data_switch_is_reread_when_the_file_changes_and_errors_mean_off(tmp_path):
    profile = profile_with(tmp_path, ui_document(chat={"owner_data_enabled": True}))
    switch = share_switch.OwnerDataSwitch(
        profile, checkout=tmp_path / "checkout", latch=share_switch.StopLatch()
    )
    assert switch.configured() is True and switch.refusal() is None
    profile_with(tmp_path, ui_document(chat={"owner_data_enabled": False}))
    assert switch.configured() is False and switch.refusal() == "owner_data_off"
    profile_with(tmp_path, ui_document(chat={"owner_data_enabled": True}))
    assert switch.allowed() is True
    for broken in ("{not json", json.dumps(ui_document(chat={"owner_data_enabled": "yes"})),
                   json.dumps(ui_document(extra=1))):  # fmt: skip
        profile_with(tmp_path, broken)
        assert switch.configured() is False, broken
    profile_with(tmp_path, None)
    assert switch.configured() is False and switch.refusal() == "owner_data_off"


def test_the_stop_latch_is_one_way_and_wins_over_the_switch(tmp_path):
    profile = profile_with(tmp_path, ui_document(chat={"owner_data_enabled": True}))
    latch = share_switch.StopLatch()
    switch = share_switch.OwnerDataSwitch(profile, checkout=tmp_path / "checkout", latch=latch)
    assert switch.allowed() and not latch.stopped
    latch.stop()
    latch.stop()
    assert latch.stopped and switch.refusal() == "sharing_stopped" and not switch.allowed()
    # Only Ask me's persisted resume can clear it (ASKME-08, M2); without a persistence
    # hook there is nothing to clear it with, and the research routes offer no resume.
    names = {n for n in dir(share_switch.StopLatch) if not n.startswith("__")}
    assert names == {"stop", "stopped", "load", "persistent", "resume", "set_persistence"}
    with pytest.raises(share_switch.LatchNotPersisted):
        latch.resume()
    assert latch.stopped and not switch.allowed()
    assert isinstance(share_switch.LATCH, share_switch.StopLatch)


# --------------------------------------------------------------------------- HEALTH-05 usage


@pytest.mark.parametrize(
    "query",
    ["?days=0", "?days=91", "?days=abc", "?days=-1", "?days=1e1", "?days=%EF%BC%93",
     "?days=", "?days=030", "?days=3&days=4", "?day=3", "?days=3&x=1"],
)  # fmt: skip
def test_usage_days_are_checked_before_any_connection_and_never_echoed(tmp_path, query):
    def never():
        raise AssertionError("connected")

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()), connect=never)
    with client_for(runtime) as client:
        response = client.get("/v1/research/usage" + query)
    assert response.status_code == 422
    body = response.json()
    assert body["research"] == "invalid_request"
    assert body["code"] in {"days-invalid", "query-unknown-key"}
    assert "abc" not in response.text and "1e1" not in response.text


def test_usage_groups_follow_the_spend_groups():
    for feature in ("expand", "rerank", "answer", "chat_expand", "chat_rerank", "chat_answer",
                    "nutrition_plan", "nutrition_targets"):  # fmt: skip
        assert routes.usage_group(feature) == "questions"
    assert routes.usage_group("summary") == "summaries"
    assert routes.usage_group("embed_bulk") == "embeddings"
    assert routes.usage_group("price_refresh") == "other"
    assert not set(routes.USAGE_RECENT_FIELDS) & {"item_ids", "q", "question", "prompt", "answer"}


# --------------------------------------------------------------------------- CHAT-04 route

CONVERSATION = "c-" + "ab" * 16
FAKE_TOKEN = "A" * 55


def chat_body(turn: int = 1, q: str = "What do trials report about iron and fatigue?", **extra):
    history = [
        {"turn": n, "q": "What do trials report about iron?", "state": "insufficient",
         "sentences": [], "cited": [], "token": FAKE_TOKEN}
        for n in range(1, turn)
    ]  # fmt: skip
    return {"conversation": CONVERSATION, "turn": turn, "q": q, "filters": None,
            "history": history, "consent": True, "owner_data": None, **extra}  # fmt: skip


def chat_profile(tmp_path, *, ai=True, chat_on=True, **chat_extra) -> Path:
    return profile_with(
        tmp_path, ui_document(ai={"enabled": ai}, chat={"enabled": chat_on, **chat_extra})
    )


class FakeChat:
    def __init__(self, error: BaseException | None = None, answer: dict | None = None):
        self.error, self.answer, self.bodies = error, answer, []

    def chat(self, body):
        self.bodies.append(body)
        if self.error is not None:
            raise self.error
        return self.answer


def never_connect():
    raise AssertionError("connected")


@pytest.mark.parametrize(("ai_on", "chat_on"), [(False, False), (True, False), (False, True)])
def test_chat_off_is_403_before_any_connection(tmp_path, ai_on, chat_on):
    runtime = routes.ResearchRuntime(
        chat_profile(tmp_path, ai=ai_on, chat_on=chat_on), connect=never_connect
    )
    with client_for(runtime) as client:
        response = client.post("/v1/research/chat", json=chat_body())
    assert (response.status_code, response.json()) == (403, {"research": "chat_off"})


def test_chat_is_off_when_the_file_has_no_chat_section(tmp_path):
    profile = profile_with(tmp_path, ui_document(ai={"enabled": True}))
    runtime = routes.ResearchRuntime(profile, connect=never_connect)
    with client_for(runtime) as client:
        assert client.post("/v1/research/chat", json=chat_body()).json() == {"research": "chat_off"}


def test_chat_bodies_are_bounded_json(tmp_path, monkeypatch):
    runtime = routes.ResearchRuntime(chat_profile(tmp_path), connect=never_connect)
    service = FakeChat(answer={"state": "answered"})
    monkeypatch.setattr(runtime, "chat_service", lambda: service)
    with client_for(runtime) as client:
        big = client.post(
            "/v1/research/chat",
            content=b"{" + b" " * routes.MAX_CHAT_BYTES + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert big.status_code == 413 and big.json()["code"] == "body-too-large"
        declared = client.post(
            "/v1/research/chat",
            content=b"{}",
            headers={"Content-Type": "application/json",
                     "Content-Length": str(routes.MAX_CHAT_BYTES + 1)},
        )  # fmt: skip
        assert declared.status_code == 413
        assert client.post("/v1/research/chat", content=b"{}").status_code == 415
        broken = client.post(
            "/v1/research/chat", content=b"{", headers={"Content-Type": "application/json"}
        )
        assert broken.status_code == 400
        # 64 KiB is enough for a full eight-turn history (16,000 characters of it).
        fits = json.dumps(chat_body(q="x" * 300)).encode() + b" " * 40_000
        ok = client.post("/v1/research/chat", content=fits,
                         headers={"Content-Type": "application/json"})  # fmt: skip
        assert ok.status_code == 200 and ok.json() == {"state": "answered"}
    assert len(service.bodies) == 1


QUESTION_CANARY = "quokka-question-canary"


@pytest.mark.parametrize(
    ("error", "status", "payload"),
    [
        (chat.ChatError(429, "ai_cap_reached", {"detail": "Spending limit reached",
                                                "research": "ai_cap_reached",
                                                "cap": "questions-daily-cap",
                                                "resets_at": "2026-12-12T00:00:00+00:00",
                                                "sent": False}),
         429, {"detail": "Spending limit reached", "research": "ai_cap_reached",
               "cap": "questions-daily-cap", "resets_at": "2026-12-12T00:00:00+00:00",
               "sent": False}),
        (chat.ChatError(409, "history_invalid", {"research": "history_invalid",
                                                 "code": "token-invalid",
                                                 "message": "Start a new conversation."}),
         409, {"research": "history_invalid", "code": "token-invalid",
               "message": "Start a new conversation."}),
        (chat.ChatError(422, "presend_blocked", {"research": "presend_blocked",
                                                 "checks": [{"turn": 1, "code": "value"}]}),
         422, {"research": "presend_blocked", "checks": [{"turn": 1, "code": "value"}]}),
        (chat.ChatError(504, "provider_timeout", {"research": "provider_timeout",
                                                  "code": "timeout", "sent": True}),
         504, {"research": "provider_timeout", "code": "timeout", "sent": True}),
        (chat.ChatError(503, "ai_unavailable", {"research": "ai_unavailable",
                                                "code": "key-missing", "sent": False}),
         503, {"research": "ai_unavailable", "code": "key-missing", "sent": False}),
        (RuntimeError(f"boom {CANARY} {QUESTION_CANARY}"), 503,
         {"detail": "Research chat unavailable", "research": "ai_unavailable",
          "code": "internal-error"}),
        (psycopg.OperationalError(f"server closed {CANARY}"), 503,
         {"detail": "Research chat unavailable", "research": "ai_unavailable",
          "code": "internal-error"}),
        (chat.ChatPromptError("prompt-changed"), 503,
         {"detail": "Research chat unavailable", "research": "ai_unavailable",
          "code": "internal-error"}),
        (routes.ResearchUnavailable("schema_behind"), 503,
         {"detail": "Research index unavailable", "research": "store-unavailable",
          "storage": "schema_behind"}),
    ],
)  # fmt: skip
def test_chat_maps_every_failure_to_a_fixed_body(tmp_path, monkeypatch, error, status, payload):
    runtime = routes.ResearchRuntime(chat_profile(tmp_path))
    service = FakeChat(error)
    monkeypatch.setattr(runtime, "chat_service", lambda: service)
    body = chat_body(q=f"Iron and fatigue {QUESTION_CANARY}?")
    with client_for(runtime) as client:
        response = client.post("/v1/research/chat", json=body)
    assert (response.status_code, response.json()) == (status, payload)
    assert CANARY not in response.text and QUESTION_CANARY not in response.text
    assert service.bodies == [body]


def test_chat_passes_a_rejected_turn_through_with_its_papers(tmp_path, monkeypatch):
    runtime = routes.ResearchRuntime(chat_profile(tmp_path))
    answer = {"state": "rejected", "papers": [{"item_id": "x", "title": "Synthetic"}],
              "sent": {"question_chars": 12, "owner_data_items": 0}}  # fmt: skip
    monkeypatch.setattr(runtime, "chat_service", lambda: FakeChat(answer=answer))
    with client_for(runtime) as client:
        response = client.post("/v1/research/chat", json=chat_body())
    assert (response.status_code, response.json()) == (200, answer)


def test_configured_max_turns_lowers_the_limit_after_validation(tmp_path, monkeypatch):
    runtime = routes.ResearchRuntime(chat_profile(tmp_path, max_turns=2))
    service = FakeChat(answer={"state": "answered"})
    monkeypatch.setattr(runtime, "chat_service", lambda: service)
    with client_for(runtime) as client:
        assert client.post("/v1/research/chat", json=chat_body(2)).status_code == 200
        over = client.post("/v1/research/chat", json=chat_body(3))
        assert (over.status_code, over.json()) == (409, {"research": "turn_limit",
                                                         "max_turns": 2})  # fmt: skip
        # The request is validated first: consent and malformed bodies keep their own codes.
        no_consent = client.post("/v1/research/chat", json=chat_body(3, consent=False))
        assert (no_consent.status_code, no_consent.json()) == (403, {"research": "consent_required"})
        bad = client.post("/v1/research/chat", json=chat_body(3, conversation="c-1"))
        assert bad.status_code == 400 and bad.json()["code"] == "conversation-invalid"
    assert [body["turn"] for body in service.bodies] == [2]


def test_owner_data_is_refused_whatever_the_switch_says_and_the_latch_names_itself(tmp_path):
    latch = share_switch.StopLatch()
    profile = chat_profile(tmp_path, owner_data_enabled=False)
    runtime = routes.ResearchRuntime(profile, connect=never_connect, share_latch=latch)
    body = chat_body(owner_data={"results": ["5e5e0000-0000-4000-8000-000000000001"]})
    with client_for(runtime) as client:
        off = client.post("/v1/research/chat", json=body)
        assert (off.status_code, off.json()) == (403, {"research": "owner_data_off"})
        # Turned on in the file (re-read on this request, no restart): Phase B is not built,
        # so it is still refused.
        chat_profile(tmp_path, owner_data_enabled=True)
        on = client.post("/v1/research/chat", json=body)
        assert (on.status_code, on.json()) == (403, {"research": "owner_data_off"})
        stopped = client.post("/v1/research/stop-sharing")
        # A latch with no persistence hook (no PostgreSQL): the stop lasts until a restart.
        assert (stopped.status_code, stopped.json()) == (200, {
            "sharing": "stopped", "until": "restart", "saved": False,
            "text": routes.STOPPED_UNTIL_RESTART_TEXT,
        })  # fmt: skip
        after = client.post("/v1/research/chat", json=body)
        assert (after.status_code, after.json()) == (403, {"research": "sharing_stopped"})
        # Off again in the file and back on: the latch holds until the process restarts.
        chat_profile(tmp_path, owner_data_enabled=False)
        chat_profile(tmp_path, owner_data_enabled=True)
        assert client.post("/v1/research/chat", json=body).json() == {"research": "sharing_stopped"}
    assert latch.stopped


def test_stop_sharing_works_without_research_set_up_and_has_no_undo_route(tmp_path):
    latch = share_switch.StopLatch()
    runtime = routes.ResearchRuntime(
        profile_with(tmp_path, None), connect=never_connect, share_latch=latch
    )
    with client_for(runtime) as client:
        assert client.get("/v1/research/stop-sharing").status_code == 405
        response = client.post("/v1/research/stop-sharing", content=b"anything")
        assert response.status_code == 200 and latch.stopped
        assert client.post("/v1/research/stop-sharing").status_code == 200
        for method in ("DELETE", "PUT"):
            assert client.request(method, "/v1/research/stop-sharing").status_code == 405
        assert client.post("/v1/research/start-sharing").status_code == 404
    assert latch.stopped
    router = routes.create_research_router(
        runtime.profile, owner_check=lambda: None, runtime=runtime
    )
    sharing = {(route.path, *sorted(route.methods)) for route in router.routes
               if "shar" in route.path}  # fmt: skip
    assert sharing == {("/v1/research/stop-sharing", "POST")}


def test_stop_sharing_is_owner_only(tmp_path):
    latch = share_switch.StopLatch()
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None), share_latch=latch)
    with client_for(runtime, owner_check=owner_only) as client:
        assert client.post("/v1/research/stop-sharing").status_code == 403
    assert not latch.stopped


def test_runtime_uses_the_process_latch_unless_given_one(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None))
    assert runtime.share_switch.latch is share_switch.LATCH


def test_the_search_and_other_callers_share_one_e5_loaded_at_most_once(tmp_path, monkeypatch):
    """ASKME-09b: the research search's loader and `runtime.embedder` (the Ask me owner index)
    return the same object, loaded once even under concurrent first use and across a
    configuration reload that rebuilds the searcher."""
    import threading

    from api.research import embedding

    loads: list = []
    gate = threading.Event()

    def load(directory):
        gate.wait(2)
        loads.append(directory)
        return object()

    monkeypatch.setattr(embedding, "load_local_embedder", load)
    monkeypatch.delenv("PHI_RUNTIME", raising=False)
    home = tmp_path / "research-home"
    profile = profile_with(tmp_path, ui_document(research_home=str(home)))
    runtime = routes.ResearchRuntime(profile, checkout=tmp_path / "checkout")
    cfg = runtime.config()
    search_loader = runtime._embedder(cfg)
    seen: list = []
    threads = [threading.Thread(target=lambda: seen.append(runtime.embedder())) for _ in range(4)]
    threads.append(threading.Thread(target=lambda: seen.append(search_loader())))
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join(5)
    assert len(seen) == 5 and all(found is seen[0] for found in seen)
    assert loads == [embedding.model_directory(home)]
    # A reload rebuilds the searcher's loader, never the model.
    profile_with(tmp_path, ui_document(research_home=str(home), chat={"enabled": True}))
    assert runtime._embedder(runtime.config())() is seen[0] and len(loads) == 1


def test_a_failed_e5_load_is_tried_again_and_no_home_is_not_configured(tmp_path, monkeypatch):
    from api.research import embedding

    attempts: list = []

    def load(directory):
        attempts.append(directory)
        if len(attempts) == 1:
            raise OSError("synthetic: weights missing")
        return "model"

    monkeypatch.setattr(embedding, "load_local_embedder", load)
    monkeypatch.delenv("PHI_RUNTIME", raising=False)
    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()))
    with pytest.raises(routes.ResearchUnavailable):
        runtime.embedder()  # no research_home
    assert runtime._embedder(runtime.config()) is None and attempts == []
    home = tmp_path / "research-home"
    profile_with(tmp_path, ui_document(research_home=str(home)))
    with pytest.raises(OSError):
        runtime.embedder()
    assert runtime.embedder() == "model" and len(attempts) == 2


def test_a_saved_stop_lasts_until_resumed_on_ask_me_and_a_failed_save_until_restart(tmp_path):
    """ASKME-09: with the dashboard's persistence hook the stop is saved and the text names the
    Ask me resume; a hook that fails leaves the stop in memory only, and the text says so."""
    saved: list[bool] = []
    latch = share_switch.StopLatch(saved.append)
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None), share_latch=latch)
    with client_for(runtime) as client:
        response = client.post("/v1/research/stop-sharing")
    assert response.status_code == 200 and latch.stopped and saved == [True]
    assert response.json() == {"sharing": "stopped", "until": "resumed", "saved": True,
                               "text": routes.STOPPED_UNTIL_RESUMED_TEXT}  # fmt: skip
    assert routes.STOPPED_UNTIL_RESUMED_TEXT == (
        "Sharing is stopped on this PC. It stays stopped, also after a restart, until you resume"
        " it on the Ask me page or the System page."
    )
    assert routes.STOPPED_UNTIL_RESTART_TEXT == (
        "Sharing is stopped on this PC, but the stop could not be saved, so it ends when the"
        " dashboard restarts, which can happen after an update or a crash."
    )

    def failing(stopped: bool) -> None:
        raise OSError("synthetic")

    broken = share_switch.StopLatch(failing)
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None), share_latch=broken)
    with client_for(runtime) as client:
        body = client.post("/v1/research/stop-sharing").json()
    assert broken.stopped and body["saved"] is False and body["until"] == "restart"
    assert body["text"] == routes.STOPPED_UNTIL_RESTART_TEXT
    assert "when the dashboard restarts" not in routes.STOPPED_UNTIL_RESUMED_TEXT


class UsageConnection:
    """A connection for `usage_report`: no rows; records the order of the reads."""

    def __init__(self):
        self.events: list[str] = []

    def transaction(self):
        events = self.events

        class Transaction:
            def __enter__(self):
                events.append("begin")

            def __exit__(self, *exc_info):
                events.append("end")

        return Transaction()

    def execute(self, sql, params=None):
        self.events.append("sql")
        return type("Rows", (), {"fetchall": staticmethod(list)})()


def test_usage_carries_the_askme_spend_from_the_same_transaction():
    conn = UsageConnection()
    askme = {"askme_today_usd": "0.42", "askme_month_usd": "6.10", "last_hour_usd": "0.01",
             "cap": None}  # fmt: skip

    def askme_of():
        conn.events.append("askme")
        return askme

    report = routes.usage_report(conn, now=datetime(2026, 12, 12, tzinfo=UTC), days=30,
                                 spend_of=lambda: {"questions_today_usd": "0.00"},
                                 askme_of=askme_of)  # fmt: skip
    assert report["askme_spend"] == askme and report["spend"] == {"questions_today_usd": "0.00"}
    assert conn.events.index("askme") < conn.events.index("end")
    without = routes.usage_report(UsageConnection(), now=datetime(2026, 12, 12, tzinfo=UTC),
                                  days=1, spend_of=dict)  # fmt: skip
    assert "askme_spend" not in without


def test_the_usage_route_asks_the_shared_ledger_for_askme_spend(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_report(conn, **options):
        seen.update(options)
        return {"spend": options["spend_of"](), "askme_spend": options["askme_of"]()}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()), connect=Conn)
    monkeypatch.setattr(runtime, "ready", lambda: "cfg")
    monkeypatch.setattr(runtime, "questions_spend", lambda conn, cfg: {"q": 1})
    monkeypatch.setattr(runtime, "askme_spend", lambda conn, cfg: {"askme_today_usd": "0.00"})
    monkeypatch.setattr(routes, "usage_report", fake_report)
    with client_for(runtime) as client:
        response = client.get("/v1/research/usage")
    assert response.status_code == 200
    assert response.json() == {"spend": {"q": 1}, "askme_spend": {"askme_today_usd": "0.00"}}


# --------------------------------------------------------------------------- SEC-FIX-1 L-3


def stalled_call(app, method: str, path: str) -> tuple[int, dict]:
    """Call the ASGI app as a client that sends part of a JSON body and then stalls."""
    import asyncio

    messages: list[dict] = []
    first = [True]

    async def receive():
        if first[0]:
            first[0] = False
            return {"type": "http.request", "body": b'{"q": "iron', "more_body": True}
        await asyncio.Event().wait()  # the rest never arrives

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 3110),
        "headers": [(b"host", b"127.0.0.1:3110"), (b"content-type", b"application/json")],
    }  # fmt: skip
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=10))
    start = next(m for m in messages if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], json.loads(raw)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/research/search"),
        ("PUT", "/v1/research/items/5e5e0000-0000-4000-8000-000000000001/mark"),
        ("POST", "/v1/research/ask"),
        ("POST", "/v1/research/chat"),
    ],
)
def test_sec_fix_1_l3_a_stalled_request_body_is_answered_408_with_a_fixed_body(
    tmp_path, monkeypatch, method, path
):
    assert routes.BODY_TIMEOUT_SECONDS == 20
    monkeypatch.setattr(routes, "BODY_TIMEOUT_SECONDS", 0.05)
    runtime = routes.ResearchRuntime(chat_profile(tmp_path), connect=never_connect)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    assert stalled_call(app, method, path) == (
        408,
        {"detail": "Invalid research request", "research": "invalid_request",
         "code": "body-timeout"},
    )  # fmt: skip


# --------------------------------------------------------------------------- CONT-08b container


CONTAINER_ENV = {"PHI_RUNTIME": "container", "HTTPS_PROXY": "http://egress-proxy:3129"}
QDRANT_READ_KEY = "synthetic-qdrant-read-key-0123456789"


def container_ui(tmp_path: Path, monkeypatch) -> config.UiConfig:
    for name, value in CONTAINER_ENV.items():
        monkeypatch.setenv(name, value)
    layout = config.ContainerLayout(
        home=tmp_path / "research-home", ui_config=tmp_path / "config-ui",
        job_secrets=tmp_path / "s", job_keys=tmp_path / "k",
        ui_secrets=tmp_path / "dashboard-gen", ui_keys=tmp_path / "keys-dashboard",
    )  # fmt: skip
    for path in (layout.home, layout.ui_config, layout.ui_secrets, layout.ui_keys):
        path.mkdir(parents=True)
    (layout.ui_config / config.UI_CONFIG_FILE).write_text(json.dumps({"version": 1}), "utf-8")
    return config.load_ui(tmp_path / "unused-profile", environ=CONTAINER_ENV, layout=layout)


def test_container_search_uses_the_qdrant_constant_and_the_read_key(tmp_path, monkeypatch):
    import dataclasses

    from api.research import index

    cfg = container_ui(tmp_path, monkeypatch)
    runtime = routes.ResearchRuntime(tmp_path / "unused-profile", connect=never_connect)
    # No read key yet: sparse search, labelled as before.
    assert runtime._qdrant(cfg) is None
    cfg.qdrant_read_key_file.write_text(QDRANT_READ_KEY + "\n", "utf-8")
    client = runtime._qdrant(cfg)
    assert isinstance(client, index.QdrantClient)  # before CONT-08b: None (url refused)
    assert (client.host, client.port) == ("qdrant", 6333)
    # The URL is the code constant, whatever the configuration object carries.
    forged = dataclasses.replace(cfg, qdrant_url="http://127.0.0.1:1")
    assert (runtime._qdrant(forged).host, runtime._qdrant(forged).port) == ("qdrant", 6333)


def test_host_search_qdrant_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("PHI_RUNTIME", raising=False)
    profile = profile_with(tmp_path, ui_document(qdrant={"url": "http://127.0.0.1:6343"}))
    (profile / "storage" / "secrets" / "qdrant-read-key").write_text(QDRANT_READ_KEY, "ascii")
    cfg = config.load_ui(profile, checkout=tmp_path / "checkout")
    runtime = routes.ResearchRuntime(profile, connect=never_connect)
    client = runtime._qdrant(cfg)
    assert (client.host, client.port) == ("127.0.0.1", 6343)
    # Without a qdrant block the page stays sparse-only, as before.
    plain = config.load_ui(profile_with(tmp_path, ui_document()), checkout=tmp_path / "checkout")
    assert runtime._qdrant(plain) is None


def test_container_askme_key_reads_the_askme_file_then_the_shared_file_never_a_fallback(
    tmp_path, monkeypatch
):
    cfg = container_ui(tmp_path, monkeypatch)
    calls = []

    def fallback():
        calls.append(1)
        raise AssertionError("no environment or .env fallback in container mode")

    chosen = routes.askme_key(cfg, fallback=fallback)
    assert (chosen.key, chosen.source, chosen.reason) == (None, "none", "key-missing")
    cfg.ask_key_file.parent.mkdir(parents=True)
    cfg.ask_key_file.write_text(CANARY + "\n", "utf-8")
    assert routes.askme_key(cfg, fallback=fallback).source == "shared"
    cfg.askme_key_file.parent.mkdir(parents=True)
    cfg.askme_key_file.write_text("", "utf-8")  # present but unusable: refuse, no fall-through
    chosen = routes.askme_key(cfg, fallback=fallback)
    assert (chosen.key, chosen.source, chosen.reason) == (None, "askme", "key-unreadable")
    cfg.askme_key_file.write_text(CANARY + "\n", "utf-8")
    chosen = routes.askme_key(cfg, fallback=fallback)
    assert chosen.source == "askme" and chosen.key.authorization() == f"Bearer {CANARY}"
    # The configuration alone keeps container rules, even if the variable went missing.
    monkeypatch.delenv("PHI_RUNTIME")
    cfg.askme_key_file.unlink()
    cfg.ask_key_file.unlink()
    assert routes.askme_key(cfg, fallback=fallback).reason == "key-missing"
    assert calls == []
    assert CANARY not in repr(chosen) and "label" not in repr(chosen)


def test_host_askme_key_uses_the_shared_file_then_the_fallback(tmp_path, monkeypatch):
    from api.research import model_client

    monkeypatch.delenv("PHI_RUNTIME", raising=False)
    cfg = config.load_ui(profile_with(tmp_path, ui_document()), checkout=tmp_path / "checkout")
    assert cfg.askme_key_file is None
    chosen = routes.askme_key(cfg, fallback=lambda: model_client.ApiKey(CANARY))
    assert chosen.source == "fallback" and chosen.key is not None
    cfg.ask_key_file.write_text(CANARY, "utf-8")
    assert routes.askme_key(cfg, fallback=lambda: None).source == "shared"


# --------------------------------------------------------------------------- CONT-08c


def container_layout(tmp_path: Path, monkeypatch) -> config.ContainerLayout:
    """Container mode for the whole process: the variable set and `config.CONTAINER` pointed at
    a temporary layout (what `ResearchRuntime.config()` and `load_ui()` read without options)."""
    for name, value in CONTAINER_ENV.items():
        monkeypatch.setenv(name, value)
    layout = config.ContainerLayout(
        home=tmp_path / "research-home", ui_config=tmp_path / "config-ui",
        job_secrets=tmp_path / "s", job_keys=tmp_path / "k",
        ui_secrets=tmp_path / "dashboard-gen", ui_keys=tmp_path / "keys-dashboard",
    )  # fmt: skip
    for path in (layout.home, layout.ui_config, layout.ui_secrets, layout.ui_keys):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "CONTAINER", layout)
    return layout


def reason_of(runtime: routes.ResearchRuntime) -> str | None:
    try:
        runtime.config()
    except routes.ResearchUnavailable as error:
        return error.reason
    return None


def test_container_config_is_stamped_at_the_config_ui_file(tmp_path, monkeypatch):
    layout = container_layout(tmp_path, monkeypatch)
    ui_file = layout.ui_config / config.UI_CONFIG_FILE
    profile = tmp_path / "unused-profile"  # no storage\research-ui.json at all
    runtime = routes.ResearchRuntime(profile, connect=never_connect)
    assert reason_of(runtime) == routes.NOT_CONFIGURED
    ui_file.write_text(json.dumps({"version": 1}), "utf-8")
    cfg = runtime.config()  # before CONT-08c: not_configured (stamp at the profile path)
    assert cfg.container is True and cfg.ai.enabled is False
    assert runtime.config() is cfg  # same stamp: cached
    ui_file.write_text(json.dumps({"version": 1, "ai": {"enabled": True}}), "utf-8")
    assert runtime.config().ai.enabled is True  # the change is picked up with no restart
    ui_file.write_text("{not json", "utf-8")
    assert reason_of(runtime) == routes.CONFIG_INVALID
    ui_file.unlink()
    assert reason_of(runtime) == routes.NOT_CONFIGURED
    # A file at the host profile path is not what container mode reads.
    profile_with(tmp_path, ui_document())
    assert reason_of(routes.ResearchRuntime(tmp_path / "profile")) == routes.NOT_CONFIGURED


def test_host_config_is_still_stamped_at_the_profile_file(tmp_path, monkeypatch):
    layout = container_layout(tmp_path, monkeypatch)
    monkeypatch.delenv("PHI_RUNTIME")
    (layout.ui_config / config.UI_CONFIG_FILE).write_text(json.dumps({"version": 1}), "utf-8")
    profile = profile_with(tmp_path, None)
    runtime = routes.ResearchRuntime(profile, connect=never_connect)
    assert reason_of(runtime) == routes.NOT_CONFIGURED  # the config-ui file is not read
    profile_with(tmp_path, ui_document())
    cfg = runtime.config()
    assert cfg.container is False and cfg.database.role == "phi_research_ui"


class ListsTransport:
    """Keyless `models` and `zdr` lists for the given models; `fail` answers 404 instead."""

    def __init__(self, models):
        self.models = tuple(models)
        self.fail = False
        self.requests: list = []

    def __call__(self, request):
        from api.research.model_client import MODELS_PATH, ZDR_PATH, HttpResponse

        self.requests.append(request)
        if self.fail:
            return HttpResponse(404, b"{}", {"Content-Type": "application/json"})
        price = {"prompt": "0.000002", "completion": "0.00001"}
        if request.path == MODELS_PATH:
            body = {"data": [{"id": m, "canonical_slug": f"{m}-20260928", "pricing": price}
                             for m in self.models]}  # fmt: skip
        else:
            assert request.path == ZDR_PATH
            body = {"data": [{"model_id": m, "provider_name": "Google",
                              "tag": "google-vertex/global", "pricing": price,
                              "supported_parameters": ["max_tokens", "response_format"],
                              "safety_retention": False} for m in self.models]}  # fmt: skip
        return HttpResponse(200, json.dumps(body).encode(), {"Content-Type": "application/json"})


PRICE_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def price_runtime(tmp_path, monkeypatch, *, container=True):
    """A runtime whose wall time (`now`) and monotonic time (`clock`) the test moves."""
    from api.research import model_client

    if container:
        container_layout(tmp_path, monkeypatch)
        (config.CONTAINER.ui_config / config.UI_CONFIG_FILE).write_text(
            json.dumps({"version": 1, "ai": {"enabled": True}}), "utf-8"
        )
        profile = tmp_path / "unused-profile"
    else:
        monkeypatch.delenv("PHI_RUNTIME", raising=False)
        home = tmp_path / "research-home"
        profile = profile_with(tmp_path, ui_document(ai={"enabled": True}, research_home=str(home)))
    runtime_cfg = config.load_ui(profile, checkout=tmp_path / "checkout")
    transport = ListsTransport(model_client.dashboard_price_models(runtime_cfg.ai.models))
    moments = {"now": PRICE_NOW, "clock": 1000.0}
    runtime = routes.ResearchRuntime(
        profile, checkout=tmp_path / "checkout", connect=never_connect,
        model_transport=transport, now=lambda: moments["now"], clock=lambda: moments["clock"],
    )  # fmt: skip
    return runtime, runtime.config(), transport, moments


def test_container_prices_are_refreshed_when_due_and_not_when_fresh(tmp_path, monkeypatch):
    from api.research import model_client

    runtime, cfg, transport, moments = price_runtime(tmp_path, monkeypatch)
    assert cfg.price_file == config.CONTAINER.ui_price_file and not cfg.price_file.exists()
    table = runtime._prices(cfg)  # missing: fetched first
    assert table is not None and table.fetched_at == PRICE_NOW
    assert [r.path for r in transport.requests] == [model_client.MODELS_PATH,
                                                     model_client.ZDR_PATH]  # fmt: skip
    assert all("Authorization" not in r.headers for r in transport.requests)  # keyless
    assert set(table.models) == set(model_client.dashboard_price_models(cfg.ai.models))
    moments["now"] = PRICE_NOW + timedelta(hours=23)
    assert runtime._prices(cfg).fetched_at == PRICE_NOW
    assert len(transport.requests) == 2  # fresh: nothing sent
    moments["now"] = PRICE_NOW + timedelta(hours=24)
    assert runtime._prices(cfg).fetched_at == PRICE_NOW + timedelta(hours=24)
    assert len(transport.requests) == 4


def test_a_failed_container_price_refresh_backs_off_for_ten_minutes(tmp_path, monkeypatch):
    runtime, cfg, transport, moments = price_runtime(tmp_path, monkeypatch)
    runtime._prices(cfg)
    before = cfg.price_file.read_bytes()
    transport.fail = True
    moments["now"] = PRICE_NOW + timedelta(hours=25)
    # Due, the fetch fails: the existing file is still used, unchanged.
    assert runtime._prices(cfg).fetched_at == PRICE_NOW
    assert len(transport.requests) == 3 and cfg.price_file.read_bytes() == before
    moments["clock"] += routes.PRICE_RETRY_SECONDS - 1
    assert runtime._prices(cfg).fetched_at == PRICE_NOW
    assert len(transport.requests) == 3  # backing off: nothing sent
    transport.fail = False
    moments["clock"] += 1
    assert runtime._prices(cfg).fetched_at == PRICE_NOW + timedelta(hours=25)
    assert len(transport.requests) == 5 and runtime._price_failed_at is None


def test_a_failed_first_container_price_refresh_leaves_no_table(tmp_path, monkeypatch):
    runtime, cfg, transport, _moments = price_runtime(tmp_path, monkeypatch)
    transport.fail = True
    assert runtime._prices(cfg) is None and not cfg.price_file.exists()
    assert runtime._prices(cfg) is None and len(transport.requests) == 1  # backing off


def test_the_ask_client_takes_the_refreshed_container_prices(tmp_path, monkeypatch):
    runtime, cfg, transport, moments = price_runtime(tmp_path, monkeypatch)
    cfg.ask_key_file.parent.mkdir(parents=True)
    cfg.ask_key_file.write_text(CANARY + "\n", "utf-8")
    client = runtime.model_client(cfg)
    assert client.prices.fetched_at == PRICE_NOW and len(transport.requests) == 2
    assert runtime.model_client(cfg) is client and len(transport.requests) == 2
    # A day later the same client is kept, and the next request refreshes its prices.
    moments["now"] = PRICE_NOW + timedelta(days=1)
    assert runtime.model_client(cfg) is client
    assert client.prices.fetched_at == PRICE_NOW + timedelta(days=1)
    assert len(transport.requests) == 4
    assert all("Authorization" not in r.headers for r in transport.requests)


def test_host_prices_are_never_refreshed(tmp_path, monkeypatch):
    from api.research import model_client, spend

    runtime, cfg, transport, moments = price_runtime(tmp_path, monkeypatch, container=False)
    assert cfg.container is False
    assert cfg.price_file == tmp_path / "research-home" / "ai" / config.PRICE_FILE
    assert runtime._prices(cfg) is None  # missing: no table, and no fetch
    models = model_client.dashboard_price_models(cfg.ai.models)
    old = spend.build_price_table(
        transport_lists(transport, model_client.MODELS_PATH), {"data": []},
        transport_lists(transport, model_client.ZDR_PATH), models,
        now=PRICE_NOW - timedelta(days=3),
    )  # fmt: skip
    old.save(cfg.price_file)
    transport.requests.clear()
    assert runtime._prices(cfg).fetched_at == PRICE_NOW - timedelta(days=3)  # as the job left it
    cfg.ask_key_file.write_text(CANARY, "utf-8")
    moments["now"] = PRICE_NOW + timedelta(days=2)
    assert runtime.model_client(cfg).prices.fetched_at == PRICE_NOW - timedelta(days=3)
    assert runtime.model_client(cfg).prices.fetched_at == PRICE_NOW - timedelta(days=3)
    assert transport.requests == [] and runtime._price_failed_at is None


def transport_lists(transport: ListsTransport, path: str) -> dict:
    """One list as the fake answers it (used to write a job-style table on the host)."""
    from api.research.model_client import HttpRequest

    return json.loads(transport(HttpRequest("GET", path, {}, None, 0.0)).body)
