"""RESEARCH-13: the dashboard's `/v1/research/*` routes over a real research database.

Run with ``--postgres --qdrant``. The corpus is the synthetic benchmark fixture indexed with the
word-hashing fake (test_index.py). The routes connect as `phi_research_ui` from a
`research-ui.json` written here, read Qdrant with the read-only key, and send Ask AI requests to
a fake OpenRouter transport with a canary key. Nothing leaves the PC.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
from test_index import FAKE, NOW, job, qdrant_clients, seed

from api.research import ask, chat, index, model_client, routes, spend, ui_store
from api.research.store import Store

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]

JOB, UI = "phi_research_job", "phi_research_ui"
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
SUMMARY = spend.DEFAULT_MODELS["summary"]
ANSWER = spend.DEFAULT_MODELS["answer"]
PRICE = {"prompt": "0.0000001", "completion": "0.0000005"}
QUESTION = "Does iron deficiency relate to fatigue in adults?"


# --------------------------------------------------------------------------- fakes


def http(data: dict, status: int = 200) -> model_client.HttpResponse:
    return model_client.HttpResponse(
        status, json.dumps(data).encode(), {"Content-Type": "application/json"}
    )


class Router:
    """OpenRouter stand-in: the expand step answers with two synthetic terms."""

    def __init__(self, fail: BaseException | None = None):
        self.requests: list[model_client.HttpRequest] = []
        self.fail = fail

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        assert request.path == model_client.CHAT_PATH
        payload = json.loads(request.body)
        content = {"terms": ["iron deficiency", "serum ferritin"]}
        return http(
            {
                "id": "gen-route-test",
                "model": f"{payload['model']}-20261007",
                "provider": "Google",
                "choices": [
                    {"finish_reason": "stop",
                     "message": {"role": "assistant", "content": json.dumps(content)}}
                ],
                "usage": {"prompt_tokens": 300, "completion_tokens": 20, "cost": 0.00004},
            }
        )  # fmt: skip


def price_table() -> spend.PriceTable:
    models = sorted(set(spend.DEFAULT_MODELS.values()) - {spend.DEFAULT_MODELS["embed_bulk"]})
    return spend.build_price_table(
        {"data": [{"id": m, "canonical_slug": f"{m}-20261007", "pricing": PRICE} for m in models]},
        {"data": []},
        {
            "data": [
                {"model_id": m, "provider_name": "Google", "tag": "google-vertex/global",
                 "pricing": PRICE, "safety_retention": False,
                 "supported_parameters": ["max_tokens", "reasoning", "response_format"]}
                for m in models
            ]
        },
        models,
        now=NOW,
    )  # fmt: skip


# --------------------------------------------------------------------------- world


def fill(db, ids: dict) -> SimpleNamespace:
    """Abstract text, summaries, run records and requests on top of the indexed corpus."""
    first, second = ids["pmid:39100004"], ids["pmid:39100001"]
    with db.connect(JOB) as conn:
        conn.execute(
            "INSERT INTO research.item_text (item_id, ordinal, part, section_label, body)"
            " VALUES (%s, 0, 'abstract', 'Background', 'Synthetic background sentence.'),"
            " (%s, 1, 'abstract', NULL, 'Synthetic results sentence.')",
            (first, first),
        )
        store = Store(conn)
        digest = conn.execute(
            "SELECT content_sha256 FROM research.item WHERE item_id = %s", (first,)
        ).fetchone()[0]
        store.save_summary({
            "item_id": first, "content_sha256": digest, "model": SUMMARY,
            "prompt_version": "s1", "created_at": NOW - timedelta(days=1), "state": "passed",
            "rejection_codes": [], "plain_summary": "A synthetic summary for the route test.",
            "design": "unclear", "design_disagrees_with_index": True,
            "population": "Invented adults.", "sample_size": 100,
            "sample_size_as_printed": "100 synthetic adults", "follow_up": None,
            "main_finding": "An invented finding.", "intervention_described": None,
            "limitations": ["Synthetic only."], "limitations_stated": True,
            "basis": "abstract", "cost_usd": Decimal("0.0003"),
        })  # fmt: skip
        other = conn.execute(
            "SELECT content_sha256 FROM research.item WHERE item_id = %s", (second,)
        ).fetchone()[0]
        store.save_summary({
            "item_id": second, "content_sha256": other, "model": SUMMARY, "prompt_version": "s1",
            "created_at": NOW, "state": "rejected", "rejection_codes": ["number-not-in-source"],
            "basis": "abstract", "cost_usd": Decimal("0.0002"),
        })  # fmt: skip
        # An older version's passed summary of the second item is never shown.
        store.save_summary({
            "item_id": second, "content_sha256": b"\x01" * 32, "model": SUMMARY,
            "prompt_version": "s0", "created_at": NOW, "state": "passed", "rejection_codes": [],
            "plain_summary": "STALE VERSION TEXT", "basis": "abstract", "cost_usd": 0,
            "design_disagrees_with_index": False,
        })  # fmt: skip
        conn.execute(
            "INSERT INTO research.fetch_run (started_at, finished_at, outcome, counts)"
            " VALUES (%s, %s, 'partial', %s)",
            (
                NOW - timedelta(hours=2),
                NOW - timedelta(hours=1),
                Jsonb({
                    "openrouter_key": {"checked": True, "limit_remaining": 7.5},
                    "ai_state": {"enabled": True, "paused": "credits-exhausted"},
                }),
            ),
        )  # fmt: skip
        conn.execute(
            "INSERT INTO research.outbound_request (at, host, path, http_status)"
            " VALUES (%s, 'eutils.ncbi.nlm.nih.gov', '/entrez/eutils/esearch.fcgi', 200)",
            (NOW - timedelta(days=1),),
        )
        conn.execute(
            "INSERT INTO research.model_request (at, feature, model, cost_usd, item_count,"
            " item_ids, includes_owner_question, outcome) VALUES"
            " (%s, 'summary', %s, 0.25, 1, %s, false, 'ok')",
            (NOW - timedelta(hours=3), SUMMARY, [first]),
        )
    return SimpleNamespace(first=first, second=second)


@pytest.fixture
def qdrant(qdrant_server):
    yield from qdrant_clients(qdrant_server)


def write_profile(tmp_path: Path, db, qdrant, *, ai_enabled: bool = True, ask_key: bool = True,
                  enabled: bool = True, chat: dict | None = None) -> Path:  # fmt: skip
    profile = tmp_path / "profile"
    secrets = profile / "storage" / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "research-ui-password").write_text(db.passwords[UI], encoding="ascii")
    (secrets / "qdrant-read-key").write_text(qdrant.read_key, encoding="ascii")
    if ask_key:
        (secrets / "openrouter-ask-key").write_text(CANARY + "\n", encoding="ascii")
    home = tmp_path / "research-home"
    (home / "ai").mkdir(parents=True, exist_ok=True)
    price_table().save(home / "ai" / "model-prices.json")
    params = conninfo_to_dict(db.conninfo)
    document = {
        "version": 1,
        "enabled": enabled,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1",
            "port": int(params["port"]),
            "database": db.name,
            "role": UI,
            "password_file": "secrets/research-ui-password",
        },
        "qdrant": {"url": qdrant.url, "read_key_file": "secrets/qdrant-read-key"},
        "research_home": str(home),
        "ai": {"enabled": ai_enabled},
    }
    if chat is not None:
        document["chat"] = chat
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return profile


@pytest.fixture
def world(research_db, qdrant, tmp_path):
    ids = seed(research_db)
    report = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW).run()
    assert report.outcome == "done"
    items = fill(research_db, ids)
    profile = write_profile(tmp_path, research_db, qdrant)
    router = Router()
    runtime = routes.ResearchRuntime(
        profile, embedder=FAKE, model_transport=router, now=lambda: NOW
    )
    app = FastAPI()
    mine = {"ferritin"}
    app.include_router(
        routes.create_research_router(
            profile, owner_check=lambda: None, owner_exam_keys=lambda: mine, runtime=runtime
        )
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, db=research_db, ids=ids, items=items, router=router,
            runtime=runtime, profile=profile, qdrant=qdrant, tmp=tmp_path, mine=mine,
        )  # fmt: skip


def query(db, statement: str, params=None):
    with db.connect() as conn:
        return conn.execute(statement, params).fetchall()


# --------------------------------------------------------------------------- status and topics


def test_status_reports_runs_counts_spend_and_the_last_key_check(world):
    response = world.client.get("/v1/research/status")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["enabled"] is True and data["notice"] == ui_store.NOTICE
    assert data["last_run"]["outcome"] == "partial"
    assert data["consecutive_failures"] == 1
    assert data["counts"]["items"] > 0 and data["counts"]["new_30d"] == data["counts"]["items"]
    assert data["index"]["collection"] == index.COLLECTION
    assert data["model"]["summary"] == SUMMARY and data["model"]["answer"] == ANSWER
    ai = data["ai"]
    assert ai["spend"] == {"today_usd": "0.25", "month_usd": "0.25", "ask_today_usd": "0.00"}
    assert ai["caps"] == {"daily_usd": "2.00", "monthly_usd": "20.00", "ask_daily_usd": "3.00"}
    assert ai["queue"] >= 0 and ai["paused_reason"] == "no_credits"
    assert ai["limit_remaining_usd"] == "7.50"
    assert ai["enabled"] is True and ai["ask_enabled"] is True and ai["ask_configured"] is True
    assert data["outbound_30d"] == [{"host": "eutils.ncbi.nlm.nih.gov", "requests": 1}]
    assert data["model_requests_30d"] == [{"feature": "summary", "requests": 1}]
    assert CANARY not in response.text


def test_topics_carry_groups_counts_and_mine_and_hidden_items_leave_the_counts(world):
    data = world.client.get("/v1/research/topics").json()
    by_key = {topic["topic_key"]: topic for topic in data["topics"]}
    ferritin = by_key["exam:ferritin"]
    assert ferritin["mine"] is True and ferritin["group_key"] == "exam"
    assert ferritin["new_30d"] > 0
    assert all(topic["mine"] is False for key, topic in by_key.items() if key != "exam:ferritin")
    before = ferritin["new_30d"]
    tagged = query(
        world.db,
        "SELECT t.item_id FROM research.item_topic t JOIN research.item i USING (item_id)"
        " WHERE t.topic_key = 'exam:ferritin' AND i.status = 'active' LIMIT 1",
    )[0][0]
    put = world.client.put(f"/v1/research/items/{tagged}/mark", json={"mark": "hidden"})
    assert put.status_code == 200 and put.json()["mark"] == "hidden"
    after = world.client.get("/v1/research/topics").json()["topics"]
    assert {t["topic_key"]: t for t in after}["exam:ferritin"]["new_30d"] == before - 1

    # Without the owner's exam keys, `mine` is left out rather than guessed.
    world.mine.clear()
    world.mine.add(None)  # not a string: ignored
    assert all(t["mine"] is False for t in world.client.get("/v1/research/topics").json()["topics"])


def test_recent_takes_only_the_topic_and_a_limit(world):
    response = world.client.get("/v1/research/topics/exam:ferritin/recent?limit=2")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert 1 <= len(items) <= 2
    assert all(i["kind"] == "article" and i["status"] == "active" for i in items)
    assert all("exam:ferritin" in i["topics"] and "mark" in i for i in items)
    client = world.client
    assert client.get("/v1/research/topics/exam:ferritin/recent?limit=0").status_code == 422
    assert client.get("/v1/research/topics/exam:ferritin/recent?limit=11").status_code == 422
    assert client.get("/v1/research/topics/exam:ferritin/recent?value=23").status_code == 422
    assert client.get("/v1/research/topics/EXAM:x/recent").status_code == 422
    assert client.get("/v1/research/topics/exam:not_a_topic/recent").status_code == 404


# --------------------------------------------------------------------------- search and items


def test_search_adds_the_notice_summaries_and_marks_and_never_a_stale_summary(world):
    response = world.client.post(
        "/v1/research/search", json={"q": "ferritin cut-off to diagnose iron deficiency"}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["notice"] == ui_store.NOTICE and data["mode"] == "hybrid"
    by_id = {row["item_id"]: row for row in data["results"]}
    first = by_id[str(world.items.first)]
    assert first["summary"]["state"] == "passed"
    assert first["summary"]["label"].startswith("AI-written summary of a public paper.")
    assert first["mark"] is None
    if str(world.items.second) in by_id:
        assert by_id[str(world.items.second)]["summary"]["state"] == "rejected"
    assert "STALE VERSION TEXT" not in response.text

    # Hidden items leave the results at once.
    world.client.put(f"/v1/research/items/{world.items.first}/mark", json={"mark": "hidden"})
    again = world.client.post(
        "/v1/research/search", json={"q": "ferritin cut-off to diagnose iron deficiency"}
    ).json()
    assert str(world.items.first) not in {row["item_id"] for row in again["results"]}


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"q": ""}, 400, "q-length"),
        ({"q": "x" * 301}, 400, "q-length"),
        ({"q": "iron", "filters": {"value": 23}}, 400, "filters-unknown-key"),
        ({"q": "iron", "limit": 0}, 400, "limit-invalid"),
        ({"q": "iron", "extra": 1}, 400, "body-unknown-key"),
    ],
)
def test_search_refuses_bad_bodies_with_a_code(world, body, status, code):
    response = world.client.post("/v1/research/search", json=body)
    assert (response.status_code, response.json()["code"]) == (status, code)


def test_item_view_has_the_abstract_parts_summary_facts_and_attribution(world):
    response = world.client.get(f"/v1/research/items/{world.items.first}")
    assert response.status_code == 200, response.text
    item = response.json()
    assert item["abstract"] == [
        {"section_label": "Background", "body": "Synthetic background sentence."},
        {"section_label": None, "body": "Synthetic results sentence."},
    ]
    assert item["trial_summary"] is None
    assert item["attribution"] == "Synthetic" and item["mark"] is None
    summary = item["summary"]
    assert summary["state"] == "passed" and summary["model"] == SUMMARY
    assert summary["design"] == "unclear" and summary["design_disagrees_with_index"] is True
    assert summary["sample_size_as_printed"] == "100 synthetic adults"
    assert summary["limitations"] == ["Synthetic only."]
    rejected = world.client.get(f"/v1/research/items/{world.items.second}").json()["summary"]
    assert rejected["state"] == "rejected" and rejected["plain_summary"] is None
    assert rejected["main_finding"] is None
    assert world.client.get(f"/v1/research/items/{uuid.uuid4()}").status_code == 404
    assert world.client.get("/v1/research/items/not-a-uuid").status_code == 422


def test_marks_save_hide_clear_and_refuse_bad_input(world):
    path = f"/v1/research/items/{world.items.first}/mark"
    saved = world.client.put(path, json={"mark": "saved"})
    assert saved.status_code == 200 and saved.json()["mark"] == "saved"
    assert query(world.db, "SELECT mark FROM research.owner_mark") == [("saved",)]
    assert world.client.put(path, json={"mark": "hidden"}).json()["mark"] == "hidden"
    cleared = world.client.put(path, json={"mark": None})
    assert cleared.json() == {"item_id": str(world.items.first), "mark": None, "marked_at": None}
    assert query(world.db, "SELECT count(*) FROM research.owner_mark") == [(0,)]
    assert world.client.put(path, json={"mark": "liked"}).status_code == 400
    assert world.client.put(path, json={"mark": "saved", "x": 1}).status_code == 400
    assert world.client.put(path, content=b"{", headers={"Content-Type": "application/json"}
                            ).status_code == 400  # fmt: skip
    assert world.client.put(path, content=b"{}", headers={"Content-Type": "text/plain"}
                            ).status_code == 415  # fmt: skip
    unknown = f"/v1/research/items/{uuid.uuid4()}/mark"
    assert world.client.put(unknown, json={"mark": "saved"}).status_code == 404


# --------------------------------------------------------------------------- Ask AI


def ask_body(q: str = QUESTION, **fields) -> dict:
    return {"q": q, "filters": {"topics": ["exam:ferritin"]}, "steps": ["expand"],
            "consent": True, **fields}  # fmt: skip


def test_ask_expand_sends_once_records_spend_as_the_ui_role_and_shares_one_guard(world):
    response = world.client.post("/v1/research/ask", json=ask_body())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["outcome"] == "results_only"
    assert data["search"]["ai_terms"] == ["iron deficiency", "serum ferritin"]
    assert len(world.router.requests) == 1
    assert CANARY not in response.text
    rows = query(
        world.db,
        "SELECT feature, includes_owner_question, question_chars FROM research.model_request"
        " WHERE feature = 'expand'",
    )
    assert rows == [("expand", True, len(QUESTION))]
    guard = world.runtime.guard
    world.client.post("/v1/research/ask", json=ask_body(q="Does sleep relate to fatigue?"))
    assert world.runtime.guard is guard
    status = world.client.get("/v1/research/status").json()
    assert status["ai"]["spend"]["ask_today_usd"] != "0.00"


def test_ask_refusals_send_nothing(world):
    client = world.client
    personal = client.post("/v1/research/ask", json=ask_body(q="Is my ferritin too low?"))
    assert personal.status_code == 200 and personal.json()["outcome"] == "refused"
    presend = client.post("/v1/research/ask", json=ask_body(q="my ferritin was 23 ng/mL"))
    assert presend.status_code == 422 and presend.json()["research"] == "presend_blocked"
    assert "23 ng/mL" not in presend.text
    assert client.post("/v1/research/ask", json=ask_body(consent=False)).status_code == 403
    two = ask_body(filters={"topics": ["exam:ferritin", "exam:hba1c"]})
    assert client.post("/v1/research/ask", json=two).json()["code"] == "ask-one-topic-max"
    big = client.post("/v1/research/ask", content=b"x" * (routes.MAX_ASK_BYTES + 1),
                      headers={"Content-Type": "application/json"})  # fmt: skip
    assert big.status_code == 413
    assert world.router.requests == []


def test_ask_without_a_key_is_503_key_missing_and_off_is_403(world, tmp_path):
    (world.profile / "storage" / "secrets" / "openrouter-ask-key").unlink()
    response = world.client.post("/v1/research/ask", json=ask_body())
    assert response.status_code == 503
    body = response.json()
    assert (body["research"], body["code"]) == ("ai_unavailable", "key-missing")
    write_profile(world.tmp, world.db, world.qdrant, ai_enabled=False)
    response = world.client.post("/v1/research/ask", json=ask_body())
    assert (response.status_code, response.json()) == (403, {"research": "ask_disabled"})
    assert world.router.requests == []


def test_any_other_ask_failure_is_a_503_code_without_the_exception_text(world):
    world.router.fail = RuntimeError(f"transport broke near {CANARY} and {QUESTION}")
    response = world.client.post("/v1/research/ask", json=ask_body())
    assert response.status_code == 503
    assert response.json() == {"detail": "Ask AI unavailable", "research": "ai_unavailable",
                               "code": "internal-error"}  # fmt: skip
    assert CANARY not in response.text and "transport" not in response.text
    # A refusal by the client before sending keeps its own code (no key leak either).
    world.router.fail = None
    world.runtime.model_client(world.runtime.config()).prices = None
    response = world.client.post("/v1/research/ask", json=ask_body(q="Does running help sleep?"))
    assert response.status_code == 503 and response.json()["research"] == "ai_unavailable"
    assert CANARY not in response.text
    assert isinstance(ask.AskService, type)


# --------------------------------------------------------------------------- storage states


def test_identity_and_schema_problems_are_503_with_a_storage_reason(world):
    with world.db.connect() as conn:
        conn.execute("UPDATE research.store_identity SET data_class = 'research'")
    fresh = routes.ResearchRuntime(world.profile, embedder=FAKE, now=lambda: NOW)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(world.profile, owner_check=lambda: None, runtime=fresh)
    )
    with TestClient(app) as client:
        for path in ("/v1/research/status", "/v1/research/topics", "/v1/research/search"):
            response = (
                client.post(path, json={"q": "iron"})
                if path.endswith("search")
                else client.get(path)
            )
            assert response.status_code == 503, path
            assert response.json() == {"detail": "Research index unavailable",
                                       "research": "store-unavailable",
                                       "storage": "wrong_database"}  # fmt: skip


def test_a_wrong_password_or_a_stopped_server_never_shows_driver_text(world):
    secret = world.profile / "storage" / "secrets" / "research-ui-password"
    secret.write_text("not-the-password", encoding="ascii")
    fresh = routes.ResearchRuntime(world.profile, now=lambda: NOW)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(world.profile, owner_check=lambda: None, runtime=fresh)
    )
    with TestClient(app) as client:
        response = client.get("/v1/research/topics")
        assert response.status_code == 503
        # libpq reports a refused login without a SQLSTATE, as it does a server that is not up
        # yet, so the reason is the same as the health pages give: `starting`.
        assert response.json()["storage"] in {"starting", "config_invalid"}
        assert "password" not in response.text.lower()
        assert "authentication" not in response.text.lower()


# --------------------------------------------------------------------------- HEALTH-05 / CHAT-04 status


SPEND_KEYS = {
    "questions_today_usd", "questions_daily_cap_usd", "questions_month_usd",
    "questions_monthly_cap_usd", "month_usd", "monthly_cap_usd", "day_resets_at",
    "month_resets_at",
}  # fmt: skip


def test_status_adds_the_chat_switches_budget_and_the_questions_spend(world):
    data = world.client.get("/v1/research/status").json()
    assert data["chat"] == {
        "enabled": False,  # chat ships off: no `chat` section in research-ui.json
        "owner_data_enabled": False,
        "max_turns": 8,
        "turn_worst_case_usd": data["chat"]["turn_worst_case_usd"],
    }
    worst = Decimal(data["chat"]["turn_worst_case_usd"])
    assert Decimal(0) < worst < Decimal("0.05")  # the synthetic Haiku-priced table
    assert set(data["spend"]) == SPEND_KEYS
    assert data["spend"]["questions_today_usd"] == "0.00"
    assert data["spend"]["month_usd"] == "0.25" and data["spend"]["questions_daily_cap_usd"] == "3.00"
    assert data["spend"]["day_resets_at"] == "2026-12-12T00:00:00+00:00"
    # Without the Ask key there is no client, so no budget figure; the switches still show.
    (world.profile / "storage" / "secrets" / "openrouter-ask-key").unlink()
    write_profile(world.tmp, world.db, world.qdrant, ask_key=False,
                  chat={"enabled": True, "max_turns": 5, "owner_data_enabled": True})  # fmt: skip
    data = world.client.get("/v1/research/status").json()
    # Phase B is not built: the switch in the file does not turn owner data on.
    assert data["chat"] == {"enabled": True, "owner_data_enabled": False, "max_turns": 5,
                            "turn_worst_case_usd": None}  # fmt: skip


# --------------------------------------------------------------------------- CHAT-04 chat route


def chat_reply(body: dict, content: dict) -> model_client.HttpResponse:
    return http(
        {
            "id": "gen-chat-route",
            "model": f"{body['model']}-20261007",
            "provider": "Google",
            "choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 60, "cost": 0.0002},
        }
    )  # fmt: skip


class ChatRouter:
    """OpenRouter stand-in for the three chat steps, answering by schema name."""

    WORDING = (
        "The authors describe a synthetic background for iron status.",
        "The same paper describes synthetic results on iron status.",
        "A synthetic paper reports results about iron status in its abstract.",
    )

    def __init__(self):
        self.bodies: list[dict] = []

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        assert request.path == model_client.CHAT_PATH
        body = json.loads(request.body)
        self.bodies.append(body)
        schema = body["response_format"]["json_schema"]
        if schema["name"] == "chat_expand":
            return chat_reply(body, {"terms": ["iron deficiency", "serum ferritin"]})
        if schema["name"] == "chat_rerank":
            refs = schema["schema"]["properties"]["ranked"]["items"]["enum"]
            return chat_reply(body, {"ranked": refs, "not_relevant": []})
        refs = schema["schema"]["properties"]["sentences"]["items"]["properties"]["sources"][
            "items"]["enum"]  # fmt: skip
        answers = sum(1 for b in self.bodies
                      if b["response_format"]["json_schema"]["name"] == "chat_answer")  # fmt: skip
        text = self.WORDING[(answers - 1) % len(self.WORDING)]
        return chat_reply(body, {"verdict": "answered",
                                 "sentences": [{"text": text, "sources": refs[:1]}]})  # fmt: skip

    def names(self) -> list[str]:
        return [b["response_format"]["json_schema"]["name"] for b in self.bodies]


CHAT_Q = "What do studies report about serum ferritin and iron deficiency?"


def chat_world(world, router, **chat_settings):
    write_profile(world.tmp, world.db, world.qdrant, chat={"enabled": True, **chat_settings})
    runtime = routes.ResearchRuntime(
        world.profile, embedder=FAKE, model_transport=router, now=lambda: NOW
    )
    app = FastAPI()
    app.include_router(
        routes.create_research_router(world.profile, owner_check=lambda: None, runtime=runtime)
    )
    return runtime, TestClient(app)


def chat_turn(turn: int, q: str, history: list) -> dict:
    return {"conversation": "c-" + "7e" * 16, "turn": turn, "q": q, "filters": None,
            "history": history, "consent": True, "owner_data": None}  # fmt: skip


def history_entry(response: dict, q: str) -> dict:
    return {"turn": response["turn"], "q": q, "state": response["state"],
            "sentences": response["sentences"], "cited": response["cited"],
            "token": response["token"]}  # fmt: skip


def test_chat_is_off_by_default_and_sends_nothing(world):
    response = world.client.post("/v1/research/chat", json=chat_turn(1, CHAT_Q, []))
    assert (response.status_code, response.json()) == (403, {"research": "chat_off"})
    assert world.router.requests == []


def test_chat_turns_run_through_the_route_with_the_shared_guard_and_record_counts_only(world):
    router = ChatRouter()
    runtime, client = chat_world(world, router)
    with client:
        first = client.post("/v1/research/chat", json=chat_turn(1, CHAT_Q, []))
        assert first.status_code == 200, first.text
        one = first.json()
        assert one["state"] == "answered", one
        assert router.names() == ["chat_expand", "chat_rerank", "chat_answer"]
        assert one["sent"]["question_chars"] == len(CHAT_Q) and one["sent"]["owner_data_items"] == 0
        assert set(one["spend"]) == SPEND_KEYS and one["turn_worst_case_usd"]
        assert CANARY not in first.text

        # One SpendGuard and one ModelClient with Ask AI (§7.4: one questions cap).
        service = runtime.chat_service()
        assert service.client is runtime.ask_service().client is not None
        assert service.client.guard is runtime.guard
        assert isinstance(service.items, chat.PostgresItems)

        history = [history_entry(one, CHAT_Q)]
        follow = "And in adults with fatigue?"
        second = client.post("/v1/research/chat", json=chat_turn(2, follow, history))
        assert second.status_code == 200, second.text
        assert second.json()["sent"]["history_turns"] == 1

        # A configuration change rebuilds the service but keeps the turn-token key (§7.5).
        history.append(history_entry(second.json(), follow))
        write_profile(world.tmp, world.db, world.qdrant, chat={"enabled": True, "max_turns": 7})
        third_q = "Were the results different in older adults?"
        third = client.post("/v1/research/chat", json=chat_turn(3, third_q, history))
        assert third.status_code == 200, third.text
        assert runtime.chat_service() is not service

        # An edited earlier answer is refused before anything is sent.
        sent = len(router.bodies)
        edited = [dict(history[0], sentences=[{"text": "Edited.", "citations": []}])]
        refused = client.post("/v1/research/chat", json=chat_turn(2, follow, edited))
        assert refused.status_code == 409 and refused.json()["research"] == "history_invalid"
        assert len(router.bodies) == sent

        status = client.get("/v1/research/status").json()
        assert Decimal(status["spend"]["questions_today_usd"]) > 0
        assert status["chat"]["enabled"] is True and status["chat"]["max_turns"] == 7

    rows = query(
        world.db,
        "SELECT feature, includes_owner_question, question_chars, includes_owner_data,"
        " owner_item_count FROM research.model_request WHERE feature LIKE 'chat_%%'"
        " ORDER BY request_id",
    )
    assert [row[0] for row in rows] == ["chat_expand", "chat_rerank", "chat_answer"] * 3
    assert {row[1:] for row in rows[:3]} == {(True, len(CHAT_Q), False, None)}
    assert all(row[3] is False and row[4] is None for row in rows)
    # No question text anywhere in the ledger (the table has no column for it either).
    dump = json.dumps(query(world.db, "SELECT * FROM research.model_request"), default=str)
    assert CHAT_Q not in dump and follow not in dump


def test_chat_failures_are_fixed_codes_without_the_question(world, monkeypatch):
    router = ChatRouter()
    runtime, client = chat_world(world, router)

    def broken(*args, **kwargs):
        raise RuntimeError(f"internal failure near {CHAT_Q} {CANARY}")

    with client:
        monkeypatch.setattr(runtime, "chat_service", broken)
        response = client.post("/v1/research/chat", json=chat_turn(1, CHAT_Q, []))
    assert (response.status_code, response.json()) == (503, {
        "detail": "Research chat unavailable", "research": "ai_unavailable",
        "code": "internal-error"})  # fmt: skip
    assert CHAT_Q not in response.text and CANARY not in response.text
    assert router.bodies == []


# --------------------------------------------------------------------------- intervals (EXAMS-09)

INTERVAL_TOPIC = "exam:ferritin"
INTERVAL_PATH = "/v1/research/topics/exam%3Aferritin/intervals?limit=50"
INTERVAL_SENTENCE = "Adults with low iron stores should repeat ferritin every 6 months, it said."
INTERVAL_PRINTED = "every 6 months"
INTERVAL_MODEL = spend.DEFAULT_MODELS["interval_extract"]


def interval_item(name: str, pmid: int, **changes):
    from api.research import normalise

    values = {
        "kind": "article", "source_id": "pubmed", "title": f"Synthetic ferritin paper {name}",
        "record_revision": "v1", "pmid": pmid, "journal": "Journal of Invented Results",
        "language": "eng", "published_date": date(2020, 1, 1), "study_type": ("journal_article",),
        "texts": (normalise.TextPart(0, "abstract", "Background", "Synthetic background."),
                  normalise.TextPart(1, "abstract", "Results", INTERVAL_SENTENCE)),
        "topics": frozenset({INTERVAL_TOPIC}),
    }  # fmt: skip
    values.update(changes)
    return normalise.Item(**values)


def interval_world(db, tmp_path: Path) -> SimpleNamespace:
    """Items with one stored passed reading each, written as the job would (no model call)."""
    from api.research import topics as topic_file

    items = {
        "guideline": interval_item("guideline", 99400001, study_type=("practice_guideline",),
                                   published_date=date(2012, 5, 1)),
        # An injected preprint that claims to be a guideline, newest and with the AI's strongest
        # kind: it must still rank below the PubMed practice guideline (M7).
        "preprint": interval_item(
            "preprint", None, kind="preprint", source_id="biorxiv", preprint_server="medrxiv",
            doi="10.1101/2026.11.01.26000001", journal=None, published_date=date(2026, 11, 1),
            study_type=("practice_guideline", "preprint"),
            title="Practice guideline: repeat ferritin every 6 months (synthetic preprint)"),
        "newer": interval_item("newer", 99400003, published_date=date(2025, 1, 1)),
        "retracted": interval_item("retracted", 99400004, status="retracted",
                                   status_sources=("pubmed",)),
        "hidden": interval_item("hidden", 99400005),
        "moved": interval_item("moved", 99400006),
        "animal": interval_item("animal", 99400007, population_tag="animal"),
    }  # fmt: skip
    ids, mentions = {}, {}
    with db.connect(JOB) as conn:
        target = Store(conn)
        target.sync_sources([source.row() for source in topic_file.SOURCES])
        target.sync_topics(topic_file.load_topics().rows(()))
        run_id = target.open_run(NOW - timedelta(days=1))
        for name, item in items.items():
            stored = target.upsert(item, run_id, NOW - timedelta(days=1))
            assert stored.item_id is not None, (name, stored.state)
            ids[name] = stored.item_id
        for name, item_id in ids.items():
            digest = conn.execute(
                "SELECT content_sha256 FROM research.item WHERE item_id = %s", (item_id,)
            ).fetchone()[0]
            key = (item_id, digest, "abstract", "interval_v1", INTERVAL_MODEL)
            conn.execute(
                "INSERT INTO research.interval_extraction (item_id, content_sha256, basis,"
                " extractor, model, created_at, state, topic_keys)"
                " VALUES (%s, %s, %s, %s, %s, %s, 'passed', %s)",
                (*key, NOW - timedelta(hours=5), [INTERVAL_TOPIC]),
            )
            mentions[name] = uuid.uuid4()
            # "moved": offsets that no longer locate the quote in the stored text (M7).
            offset = 3 if name == "moved" else 0
            conn.execute(
                "INSERT INTO research.interval_mention (mention_id, item_id, content_sha256,"
                " basis, extractor, model, topic_key, ordinal, statement_kind, every_low,"
                " every_high, unit, interval_as_printed, quote, part, part_ordinal, quote_offset,"
                " population, population_span, quote_length, interval_offset, population_part,"
                " population_part_ordinal, population_offset) VALUES (%s, %s, %s, %s, %s, %s,"
                " %s, 1, %s, 6, NULL, 'months', %s, %s, 'abstract', 1, %s,"
                " 'people_with_a_condition', 'Adults with low iron stores', %s, %s, 'abstract',"
                " 1, 0)",
                (mentions[name], *key, INTERVAL_TOPIC,
                 "guideline_or_consensus" if name == "preprint" else "authors_conclusion",
                 INTERVAL_PRINTED, INTERVAL_SENTENCE, offset, len(INTERVAL_SENTENCE),
                 INTERVAL_SENTENCE.index(INTERVAL_PRINTED)),
            )  # fmt: skip
        conn.execute(
            "INSERT INTO research.fetch_run (started_at, finished_at, outcome, counts)"
            " VALUES (%s, %s, 'done', %s)",
            (NOW - timedelta(hours=6), NOW - timedelta(hours=4),
             Jsonb({"interval_state": {"enabled": True, "paused": "intervals-daily-cap"}})),
        )  # fmt: skip
    with db.connect(UI) as conn:
        conn.execute(
            "INSERT INTO research.owner_mark (item_id, mark, marked_at) VALUES (%s, 'hidden', %s)",
            (ids["hidden"], NOW),
        )
    profile = tmp_path / "profile"
    secrets = profile / "storage" / "secrets"
    secrets.mkdir(parents=True)
    (secrets / "research-ui-password").write_text(db.passwords[UI], encoding="ascii")
    params = conninfo_to_dict(db.conninfo)
    document = {
        "version": 1, "data_class": "test",
        "postgres": {"host": "127.0.0.1", "port": int(params["port"]), "database": db.name,
                     "role": UI, "password_file": "secrets/research-ui-password"},
    }  # fmt: skip
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return SimpleNamespace(ids=ids, mentions=mentions, profile=profile)


def interval_client(profile: Path) -> TestClient:
    app = FastAPI()
    runtime = routes.ResearchRuntime(profile, now=lambda: NOW)
    app.include_router(
        routes.create_research_router(profile, owner_check=lambda: None, runtime=runtime)
    )
    return TestClient(app)


def test_intervals_list_located_mentions_in_the_fixed_order_as_the_ui_role(research_db, tmp_path):
    made = interval_world(research_db, tmp_path)
    with interval_client(made.profile) as client:
        response = client.get(INTERVAL_PATH)
        assert response.status_code == 200, response.text
        answer = response.json()
        # Retracted, hidden, animal and moved (M7) are left out; the PubMed practice guideline
        # comes first although it is the oldest, and the injected preprint comes last.
        assert [m["mention_id"] for m in answer["mentions"]] == [
            str(made.mentions[name]) for name in ("guideline", "newer", "preprint")
        ]
        assert (answer["state"], answer["paused_reason"]) == ("paused", "sub_cap_reached")
        with research_db.connect(UI) as conn:
            assert answer["items_indexed"] == Store(conn).interval_items_indexed(INTERVAL_TOPIC)
        first = answer["mentions"][0]
        assert first["quote"] == INTERVAL_SENTENCE and first["review"] == "not_reviewed"
        offset = first["interval"]["offset"]
        assert first["quote"][offset : offset + len(INTERVAL_PRINTED)] == INTERVAL_PRINTED
        assert first["interval"] == {"every_low": 6, "every_high": None, "unit": "months",
                                     "as_printed": INTERVAL_PRINTED, "offset": offset}  # fmt: skip
        assert first["study_type"] == ["practice_guideline"] and first["published_date"] == (
            "2012-05-01"
        )
        assert first["links"] == [
            {"kind": "pubmed", "url": "https://pubmed.ncbi.nlm.nih.gov/99400001/"}
        ]
        assert answer["mentions"][2]["is_preprint"] is True
        # EXAMS-09b: a newer finished run by a job without the interval step reads "not_run".
        with research_db.connect(JOB) as conn:
            conn.execute(
                "INSERT INTO research.fetch_run (started_at, finished_at, outcome, counts)"
                " VALUES (%s, %s, 'done', %s)",
                (NOW - timedelta(hours=3), NOW - timedelta(hours=2),
                 Jsonb({"ai_state": {"enabled": True, "paused": None}})),
            )  # fmt: skip
        later = client.get(INTERVAL_PATH).json()
        assert (later["state"], later["paused_reason"]) == ("not_run", None)
        assert later["mentions"] == answer["mentions"]
        assert client.get("/v1/research/topics/exam%3Anot_a_topic/intervals").status_code == 404
        with research_db.connect() as admin:
            admin.execute(
                "UPDATE research.topic SET enabled = false WHERE topic_key = %s",
                (INTERVAL_TOPIC,),
            )
        assert client.get(INTERVAL_PATH).status_code == 404


def test_the_exam_plan_lookups_read_snapshots_and_statuses_as_the_ui_role(
    research_db, tmp_path, monkeypatch
):
    from api import exam_plan_routes, local_sync
    from api.personal_clinical import EVIDENCE_FIELDS

    made = interval_world(research_db, tmp_path)
    monkeypatch.setattr(routes, "RUNTIME_FACTORY", lambda home: routes.ResearchRuntime(home))
    lookup, status = local_sync._exam_plan_lookups(made.profile)
    found = lookup(str(made.mentions["guideline"]))
    assert found.keys() == EVIDENCE_FIELDS | {"topic_key"}
    assert found["topic_key"] == INTERVAL_TOPIC and found["quote"] == INTERVAL_SENTENCE
    assert found["canonical_key"] == "pmid:99400001" and found["year"] == 2012
    plan = exam_plan_routes.plan_from_body(
        "ferritin",
        {"mode": "interval", "every": 6, "unit": "months",
         "mention_id": str(made.mentions["guideline"])},
        NOW.date(),
        lookup,
    )  # fmt: skip
    assert plan["interval_source"] == "evidence"
    assert plan["evidence"] == {k: v for k, v in found.items() if k != "topic_key"}
    for name in ("retracted", "hidden", "moved", "animal"):
        assert lookup(str(made.mentions[name])) is None, name
    assert lookup(str(uuid.uuid4())) is None
    assert status("pmid:99400004") == "retracted"
    assert status("pmid:99400001") == "active"
    assert status("pmid:1") is None
