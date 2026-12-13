"""ASKME-09: one full Ask me turn through the dashboard app on PostgreSQL.

`create_app(..., owner=True, storage="postgres")` over a disposable `phi_local` with every real
migration, served by uvicorn on an ephemeral loopback port and called over HTTP with the owner
Origin. The switches are on in `research-ui.json`; the conversation turns own data on with
consent, prepares, and sends one turn with the preview. Checked: the turn is saved answered,
the share row and its completion are written, the spend reaches the shared ledger and the Ask
me status, and the lifecycle took the process lock, bound the latch and refreshed the prices.

The research half is a stand-in (`ResearchRuntime` with its real `research-ui.json` parsing,
key selection and stop latch; local search, abstracts and the spend ledger in memory), and
every OpenRouter call goes to a fake transport (`model_client.https_transport`), so nothing
leaves the PC. Synthetic data only. Run with ``pytest --postgres``.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from localdb import test_sync_store as sync_tests

from api import local_sync
from api.askme import texts
from api.localdb.askme_store import AskMeStore
from api.localdb.clinical_store import ClinicalStore
from api.localdb.profile_store import ProfileStore
from api.research import model_client, share_switch, spend
from api.research import routes as research_routes
from api.research.model_client import HttpResponse

STORE_KEY = sync_tests.STORE_KEY
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
pytestmark = pytest.mark.postgres

MODEL = spend.DEFAULT_MODELS["askme_answer"]
KEY = "sk-or-v1-SYNTHETIC0123456789abcdefSYNTHETIC0123456789"
QUESTION = "How has my ferritin changed?"
ITEM_ID = "11111111-1111-4111-8111-111111111111"
ABSTRACT = "Ferritin was measured in 40 endurance runners across a season."
RECORD_SENTENCE = "Your records list ferritin results from different dates."
RESEARCH_SENTENCE = "One study measured ferritin in endurance runners across a training season."
PRICE = {"prompt": "0.000003", "completion": "0.000015"}


# --------------------------------------------------------------------------- fakes


def _json(data: dict, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(data).encode(), {"Content-Type": "application/json"})


class OpenRouter:
    """The keyless lists, a key route that is not available, and one chat answer."""

    def __init__(self):
        self.requests: list[model_client.HttpRequest] = []
        self._lock = threading.Lock()

    def __call__(self, request: model_client.HttpRequest) -> HttpResponse:
        with self._lock:
            self.requests.append(request)
        if request.path == model_client.MODELS_PATH:
            return _json({"data": [{"id": MODEL, "canonical_slug": f"{MODEL}-20260928",
                                    "pricing": PRICE}]})  # fmt: skip
        if request.path.startswith("/api/v1/endpoints/zdr"):
            return _json({"data": [{
                "model_id": MODEL, "provider_name": "Amazon Bedrock", "tag": "amazon-bedrock",
                "pricing": PRICE, "supported_parameters": ["max_tokens", "response_format"],
                "safety_retention": False,
            }]})  # fmt: skip
        if request.path == model_client.CHAT_PATH:
            content = {
                "verdict": "answered",
                "records": [{"text": RECORD_SENTENCE, "sources": ["R1", "R2"]}],
                "research": [{"text": RESEARCH_SENTENCE, "sources": ["P1"]}],
            }
            return _json({
                "id": "gen-synthetic", "model": f"{MODEL}-20260928", "provider": "Amazon Bedrock",
                "choices": [{"finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(content)}}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 80, "cost": 0.0048},
            })  # fmt: skip
        return _json({"error": {"code": 404}}, 404)

    def chats(self) -> list[model_client.HttpRequest]:
        return [r for r in self.requests if r.path == model_client.CHAT_PATH]


class Searcher:
    def search(self, q, filters, *, limit):
        return {"results": [{"item_id": ITEM_ID, "title": "Ferritin in runners",
                             "kind": "article", "journal": "Synthetic Journal",
                             "published_date": "2024-05-01", "pmid": "12345678",
                             "review": "reviewed"}][:limit]}  # fmt: skip


class ResearchConnection:
    """`phi_research` stand-in: abstracts by ID, and no earlier Ask me sends."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        rows = [(uuid.UUID(ITEM_ID), "abstract", None, ABSTRACT)] if "item_text" in sql else []
        return type("Rows", (), {"fetchall": staticmethod(lambda: rows)})()


class SameVector:
    """A local e5 stand-in: every text gets one vector, so every paper is relevant (1.0)."""

    def _rows(self, texts):
        import numpy as np

        from api.research import embedding

        return np.ones((len(texts), embedding.DIMENSION))

    embed_queries = embed_passages = _rows


class StandInRuntime(research_routes.ResearchRuntime):
    """The real configuration, key and latch handling; search, abstracts and ledger local."""

    ledger = spend.MemoryLedger()

    def ready(self):
        return self.config()

    def connect(self):
        return ResearchConnection()

    def searcher(self):
        return Searcher()

    def embedder(self):
        return SameVector()

    def _guard(self, cfg):
        if self.guard is None:
            self.guard = spend.SpendGuard(self.ledger, cfg.ai.caps, now=self.now)
        return self.guard


# --------------------------------------------------------------------------- world


@contextmanager
def served(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="error")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(timeout=15)
            assert not thread.is_alive()


def wait_for(predicate, seconds=15.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def write_home(tmp_path: Path) -> tuple[Path, dict]:
    home = tmp_path / "sync"
    config = local_sync.create_profile(home, "127.0.0.1/32", 8743)
    (home / "store-key").write_bytes(STORE_KEY)  # the disposable database's identity key
    storage = home / "storage"
    (storage / "secrets").mkdir(parents=True, exist_ok=True)
    (storage / "secrets" / "openrouter-ask-key").write_text(KEY, encoding="ascii")
    (storage / "research-ui.json").write_text(json.dumps({
        "version": 1,
        "data_class": "test",
        "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_test_research"},
        "askme": {"enabled": True, "owner_data_enabled": True, "revision": 1},
    }), encoding="utf-8")  # fmt: skip
    return home, config


def seed(pool, home: Path) -> None:
    ProfileStore(pool).save({"name": "Ana Exemplo Sintetica", "dob": "1983-04-07"})
    clinical = ClinicalStore(pool, home=home, root_key=STORE_KEY)
    for day, value in (("2026-06-01", "41"), ("2026-09-11", "25")):
        clinical.save_entry({"date": day, "name": "Ferritina", "value": value, "unit": "ng/mL",
                             "reference_range": "30 a 400"})  # fmt: skip


@pytest.fixture
def dashboard(pg, tmp_path, monkeypatch):
    home, config = write_home(tmp_path)
    seed(pg.pool, home)
    ledger_dir = tmp_path / "askme-ledger"
    ledger_dir.mkdir()
    monkeypatch.setenv("PHI_ASKME_LEDGER_DIR", str(ledger_dir))
    monkeypatch.delenv("PHI_TZ", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    latch = share_switch.StopLatch()
    monkeypatch.setattr(share_switch, "LATCH", latch)
    router = OpenRouter()
    monkeypatch.setattr(model_client, "https_transport", router)
    StandInRuntime.ledger = spend.MemoryLedger()
    monkeypatch.setattr(research_routes, "RUNTIME_FACTORY", StandInRuntime)
    app = local_sync.create_app(home, config, owner=True, storage="postgres", pool=pg.pool)
    with served(app) as port:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", port)
        origin = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=origin, headers={"Origin": origin}, timeout=60) as client:
            yield client, app, router, latch, ledger_dir
    # Shutdown released the process lock.
    with pg.pool.connection() as conn:
        held = conn.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'").fetchone()
    assert held[0] == 0


# --------------------------------------------------------------------------- the turn


def test_one_full_turn_saves_the_turn_the_share_row_and_the_spend(dashboard, pg):
    client, app, router, latch, ledger_dir = dashboard
    wait_for(lambda: app.state.medicine_terms() is not None)
    status = client.get("/v1/askme/status")
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["consent_version"] == texts.GLOBAL_CONSENT_VERSION
    assert body["enabled"] is True and body["owner_data"] == "allowed"
    assert body["sending"] == "ok" and body["storage"] == "ok"
    assert body["key"]["source"] == "shared" and "label" not in body["key"]
    assert body["spend"]["askme_today_usd"] == "0.00"
    # The lifecycle bound the latch to the store and created the deletion ledger.
    wait_for(lambda: (ledger_dir / "ledger").exists() or any(ledger_dir.iterdir()))
    assert latch.persistent and not latch.stopped

    # The switches were written on in research-ui.json by hand, so no global consent is
    # recorded yet: own data is refused until it is (ASKME-13 M2).
    created = client.post("/v1/askme/conversations", json={})
    assert created.status_code == 201, created.text
    conversation = created.json()
    path = f"/v1/askme/conversations/{conversation['id']}"
    AskMeStore(pg.pool, root_key=STORE_KEY).log_consent(
        "consent_global_on", consent_version="askme_global_consent_v1"
    )
    turned_on = client.patch(path, json={
        "revision": conversation["revision"], "own_data": True, "categories": ["blood_results"],
        "consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION,
    })  # fmt: skip
    assert turned_on.status_code == 200, turned_on.text

    outdated = client.post(path + "/prepare", json={"q": QUESTION})
    assert outdated.status_code == 403
    assert outdated.json() == {"askme": "consent_outdated", "consent": "global"}
    AskMeStore(pg.pool, root_key=STORE_KEY).log_consent(
        "consent_global_on", consent_version=texts.GLOBAL_CONSENT_VERSION
    )
    assert client.get(path).json()["conversation"]["consent_version"] == (
        texts.GLOBAL_CONSENT_VERSION
    )
    prepared = client.post(path + "/prepare", json={"q": QUESTION})
    assert prepared.status_code == 200, prepared.text
    preview = prepared.json()["preview"]
    assert preview["counts"] and "Ana" not in json.dumps(prepared.json())
    assert router.chats() == []  # nothing is sent by prepare

    sent = client.post(path + "/turns", json={"q": QUESTION, "preview_id": preview["preview_id"]})
    assert sent.status_code == 200, sent.text
    turn = sent.json()["turn"]
    assert turn["state"] == "answered" and turn["own_data"] is True
    assert len(router.chats()) == 1
    payload = router.chats()[0].body.decode("utf-8")
    assert "Ana" not in payload and "Sintetica" not in payload and "1983" not in payload

    # The turn is saved and reads back.
    saved = client.get(path).json()["turns"]
    assert [t["state"] for t in saved] == ["answered"]
    # The share row and its completion (categories and counts only).
    shares = client.get("/v1/askme/shares?days=1").json()
    [recent] = shares["recent"]
    # Share-log classes, not the page's category names.
    assert recent["categories"] == ["lab_result"] and recent["item_count"] >= 2
    assert recent["status"] is not None and recent["attempts"] == 1
    assert recent["cost_usd"] is not None
    with pg.pool.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM health.ai_share_log WHERE step <> 'consent'"
        ).fetchone()
    assert rows[0] == 1
    # The spend reached the ledger the research routes share, and the Ask me status.
    records = [r for r in StandInRuntime.ledger.records if r.feature == "askme_answer"]
    assert len(records) == 1
    assert client.get("/v1/askme/status").json()["spend"]["askme_today_usd"] != "0.00"


def test_a_stop_from_research_is_saved_and_only_the_ask_me_resume_clears_it(dashboard, pg):
    client, _app, _router, latch, _ledger = dashboard
    wait_for(lambda: latch.persistent)
    stopped = client.post("/v1/research/stop-sharing")
    assert stopped.json()["until"] == "resumed" and latch.stopped
    with pg.pool.connection() as conn:
        assert conn.execute("SELECT stopped FROM health.sharing_state").fetchone()[0] is True
    status = client.get("/v1/askme/status").json()
    assert status["owner_data"] == "sharing_stopped" and status["sharing"]["saved"] is True
    resumed = client.post("/v1/askme/resume-sharing", json={"confirm": "resume sharing"})
    assert resumed.status_code == 200 and resumed.json()["sharing"]["stopped"] is False
    assert not latch.stopped


class Orthogonal:
    """A local e5 stand-in whose question and passages never match (cosine 0)."""

    def embed_queries(self, texts_):
        import numpy as np

        from api.research import embedding

        rows = np.zeros((len(texts_), embedding.DIMENSION))
        rows[:, 0] = 1.0
        return rows

    def embed_passages(self, texts_):
        import numpy as np

        from api.research import embedding

        rows = np.zeros((len(texts_), embedding.DIMENSION))
        rows[:, 1] = 1.0
        return rows


def _no_model(self):
    raise RuntimeError("synthetic: the local model cannot be loaded")


@pytest.mark.parametrize(
    ("embedder", "outcome"),
    [(lambda self: Orthogonal(), "below_floor"), (_no_model, "relevance_unavailable")],
    ids=["below_floor", "relevance_unavailable"],
)
def test_own_data_off_without_papers_is_saved_here_and_sends_nothing(
    dashboard, pg, monkeypatch, embedder, outcome
):
    """HS-BATCH-3 M1 on PostgreSQL: no chat request, no spend, no share row; the local
    no-answer is sealed, read back and says why."""
    client, app, router, _latch, _ledger = dashboard
    wait_for(lambda: app.state.medicine_terms() is not None)
    monkeypatch.setattr(StandInRuntime, "embedder", embedder)
    created = client.post("/v1/askme/conversations", json={})
    assert created.status_code == 201, created.text
    path = f"/v1/askme/conversations/{created.json()['id']}"
    question = "What does research say about ferritin in endurance athletes?"
    response = client.post(path + "/turns", json={"q": question})
    assert response.status_code == 200, response.text
    turn = response.json()["turn"]
    assert (turn["state"], turn["verdict"]) == ("refused", "no_papers")
    assert turn["papers_outcome"] == outcome
    assert turn["receipt"] == {"sent": False, "withheld": [], "dropped": [], "unavailable": []}
    assert turn["text"] == texts.nothing_sent_text(outcome)
    assert router.chats() == []
    assert [r for r in StandInRuntime.ledger.records if r.feature == "askme_answer"] == []
    with pg.pool.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM health.ai_share_log WHERE step <> 'consent'"
        ).fetchone()
    assert rows[0] == 0
    [saved] = client.get(path).json()["turns"]
    assert saved["pending"] is False and saved["papers_outcome"] == outcome
    assert saved["receipt"]["sent"] is False and saved["text"] == turn["text"]


@pytest.mark.parametrize(
    ("embedder", "outcome"),
    [(lambda self: Orthogonal(), "below_floor"), (_no_model, "relevance_unavailable")],
    ids=["below_floor", "relevance_unavailable"],
)
def test_own_data_on_without_records_or_papers_is_saved_here_and_sends_nothing(
    dashboard, pg, monkeypatch, embedder, outcome
):
    """HS-BATCH-3 D1 on PostgreSQL: own data on, no owner record matched and no paper passed:
    no chat request, no spend, no share row (consent rows only), the local no-answer read back."""
    client, app, router, latch, _ledger = dashboard
    wait_for(lambda: app.state.medicine_terms() is not None and latch.persistent)
    monkeypatch.setattr(StandInRuntime, "embedder", embedder)
    AskMeStore(pg.pool, root_key=STORE_KEY).log_consent(
        "consent_global_on", consent_version=texts.GLOBAL_CONSENT_VERSION
    )
    created = client.post("/v1/askme/conversations", json={})
    assert created.status_code == 201, created.text
    conversation = created.json()
    path = f"/v1/askme/conversations/{conversation['id']}"
    turned_on = client.patch(path, json={
        "revision": conversation["revision"], "own_data": True, "categories": ["blood_results"],
        "consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION,
    })  # fmt: skip
    assert turned_on.status_code == 200, turned_on.text
    question = "What do my records say about zinc?"
    prepared = client.post(path + "/prepare", json={"q": question})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["outcome"] == "refuse"
    response = client.post(path + "/turns", json={"q": question})
    assert response.status_code == 200, response.text
    turn = response.json()["turn"]
    assert (turn["state"], turn["verdict"], turn["own_data"]) == ("refused", "no_papers", True)
    assert turn["papers_outcome"] == outcome and turn["receipt"]["sent"] is False
    assert {name: turn["receipt"][name] for name in ("withheld", "dropped", "unavailable")} == {
        name: prepared.json()[name] for name in ("withheld", "dropped", "unavailable")
    }
    assert turn["text"] == texts.nothing_sent_text(outcome, own_data=True)
    assert router.chats() == []
    assert [r for r in StandInRuntime.ledger.records if r.feature == "askme_answer"] == []
    with pg.pool.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM health.ai_share_log WHERE step <> 'consent'"
        ).fetchone()
    assert rows[0] == 0
    [saved] = client.get(path).json()["turns"]
    assert saved["pending"] is False and saved["papers_outcome"] == outcome
    assert saved["receipt"]["sent"] is False and saved["text"] == turn["text"]


def test_the_shares_route_pages_every_send_and_refuses_a_bad_cursor(dashboard, pg):
    """HS-BATCH-4: `next_before` reaches every own-data send through the dashboard; ties on
    `at` across the page boundary; a bad `before` is 422 `cursor_invalid`."""
    from datetime import UTC, datetime, timedelta

    client, _app, _router, _latch, _ledger = dashboard
    now = datetime.now(UTC).replace(microsecond=250000)
    rows = [(now - timedelta(minutes=1), uuid.uuid4(), tag) for tag in range(52)]
    rows += [(now - timedelta(minutes=2, seconds=tag), uuid.uuid4(), tag) for tag in range(52, 55)]
    with pg.admin() as conn:
        for at, share_id, tag in rows:
            conn.execute(
                "INSERT INTO health.ai_share_log (share_id, at, feature, step, model,"
                " provider_policy, field_classes, item_count, question_chars, turn)"
                " VALUES (%s, %s, 'askme', 'answer', 'synthetic/model', 'zdr_strict',"
                " ARRAY['lab_result']::text[], %s, 10, 1)",
                (share_id, at, tag),
            )
    first = client.get("/v1/askme/shares?days=1")
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["recent"]) == 50 and isinstance(body["next_before"], str)
    second = client.get("/v1/askme/shares", params={"days": "1", "before": body["next_before"]})
    assert second.status_code == 200, second.text
    assert second.json()["next_before"] is None
    tags = [r["item_count"] for r in body["recent"] + second.json()["recent"]]
    expected = [tag for _at, _id, tag in sorted(rows, key=lambda r: (-r[0].timestamp(), r[1]))]
    assert tags == expected
    for bad in ("bogus", body["next_before"].upper(), body["next_before"] + "0"):
        refused = client.get("/v1/askme/shares", params={"days": "1", "before": bad})
        assert refused.status_code == 422 and refused.json() == {"askme": "cursor_invalid"}
