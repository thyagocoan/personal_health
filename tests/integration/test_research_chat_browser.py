"""Research chat on the Research page (CHAT-05; HEALTH_PAGE_AND_CHAT.md section 7).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_research_chat_browser.py``. They need Node and the Playwright package
under ``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a
channel). ``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and the raw observations.

The harness:

- A throwaway profile from ``create_profile`` and the real owner app from
  ``create_app(home, config, owner=True)``, served by uvicorn on an ephemeral loopback port with
  ``api.local_sync.LOCAL_PORT`` patched, so the page gets the real CSP and middleware.
  OpenRouter settings are isolated (``OPENROUTER_*`` removed, an empty env file).
- ``routes.RUNTIME_FACTORY`` gives the real research router a small runtime whose
  ``chat_service()`` is the real ``chat.ChatService`` over a real ``ModelClient`` and
  ``SpendGuard`` with a fake OpenRouter transport, a fake local search and synthetic papers. So
  ``POST /v1/research/chat`` goes from the browser through the real middleware, route, parser,
  pre-send check, turn tokens, validators and spend guard. Nothing leaves the PC.
- Playwright answers the other ``/v1/research/*`` reads with SYNTHETIC JSON; the status comes
  from the same backend (``/__test/status``), so the budget is the real guard's. A few failures
  that the fakes cannot reach (a 429 after a send) are built from the real payload code.
- Every other host is aborted and recorded. Nothing contacts ports 3110, 8743 or 8745.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Request

from api.research import ask, chat, model_client, routes, search, spend

CHECKOUT = Path(__file__).resolve().parents[2]
UI = CHECKOUT / "src" / "api"
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"
CHAT_SCRIPT = UI / "research_chat.js"
PAGE_SCRIPT = UI / "research_ui.js"
PAGE = UI / "research_ui.html"

needs_browser = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
HAIKU = spend.DEFAULT_MODELS["expand"]
SONNET = spend.DEFAULT_MODELS["answer"]
HAIKU_PRICE = {"prompt": "0.0000001", "completion": "0.0000005"}
SONNET_PRICE = {"prompt": "0.000002", "completion": "0.00001"}
PROVIDERS = {HAIKU: "Google", SONNET: "Amazon Bedrock"}
MAX_TURNS = 6
XSS_TITLE = 'Synthetic <img src=x onerror="window.__xss=1"> trial of vitamin D and fatigue'
HOSTILE_Q = '<img src=x onerror="window.__xss=2"> What do trials report about fatigue?'
MEMORY_NOTE = (
    "This conversation is kept only in this open page. It is not saved on this PC or in the "
    "browser and is not put in the address bar. Reloading, closing or leaving the page ends it, "
    "and it cannot be brought back."
)
# Synthetic questions. The personal one trips the server's pre-send check; its matched parts
# must never be repeated on the page.
Q1 = "What do trials report about vitamin D supplementation and fatigue?"
Q2 = "And in older adults?"
Q_PERSONAL = "Is my ferritin low?"
Q_ELLIPTICAL = "How much?"
Q_REJECTED = "Were the results different in women?"
Q_PRESEND = "my ferritin was 23 ng/mL on 4 March 2025, is that bad"
ECHO_CANARIES = ("23 ng/mL", "4 March 2025", "ferritin was 23")
PRESEND_CODES = ("value-with-unit", "date", "test-with-number", "first-person-number")
# Each answered turn words the finding differently (a verbatim repeat of an earlier sentence is
# rejected by the chat rule). Every number is in the synthetic abstracts.
WORDING = (
    (
        "A randomised trial in 120 adults reported lower fatigue scores with vitamin D "
        "supplementation than with placebo."
    ),
    (
        "Fatigue scores fell by 1.5 points more with vitamin D supplementation than with "
        "placebo in a randomised trial of 120 adults."
    ),
)
REJECTED_WORDING = "As mentioned earlier, fatigue scores fell by 1.5 points in 120 adults."
MEDICINE_LIST_TEXT = (
    "Nothing was sent. Your medicines list could not be read on this PC, and every question is "
    "checked against it before it is sent. Try again once the Medicines page loads."
)
PAUSED_SUMMARY = "Nothing can be sent now. Questions are paused until the limit resets:"
PRICE_LIST_TEXT = (
    "Questions cannot be sent right now: this PC cannot work out the most a question can cost, "
    "because the price list is not available."
)
NO_KEY_TEXT = "Questions cannot be sent: this PC has no OpenRouter key for questions yet."
PAPERS_FOUND_HINT = "Listed as found and ranked for this question. No AI text about them is shown."


# --------------------------------------------------------------------------- static checks


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _top_level_names(source: str) -> set[str]:
    names = set(re.findall(r"^(?:const|let|var)\s+([A-Za-z_$][\w$]*)", source, re.MULTILINE))
    names |= set(re.findall(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", source, re.MULTILINE))
    return names


def test_chat_script_builds_the_dom_safely_and_keeps_nothing():
    source = _source(CHAT_SCRIPT)
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in source, unsafe
    # Memory model (design 7.5): no browser storage, cookies, address or history state.
    for kept in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.",
                 "serviceWorker", "pushState", "replaceState", "location.hash", "searchParams"):  # fmt: skip
        assert kept not in source, kept
    assert "owner_data: null" in source


def test_chat_globals_do_not_collide_with_the_page_script():
    """Both are classic scripts sharing one global scope; a clash would stop the page."""
    chat_names = _top_level_names(_source(CHAT_SCRIPT))
    page_names = _top_level_names(_source(PAGE_SCRIPT))
    assert chat_names and all(name.startswith("chat") for name in chat_names), chat_names
    assert chat_names.isdisjoint(page_names), chat_names & page_names


def test_page_loads_the_chat_before_the_page_script_and_has_no_ask_panel():
    page = _source(PAGE)
    chat_tag = '<script src="/research-chat.js" defer></script>'
    page_tag = '<script src="/research.js" defer></script>'
    assert page.index(chat_tag) < page.index(page_tag)
    assert 'id="ask-' not in page and "<script>" not in page
    assert MEMORY_NOTE in page
    # Phase B is not built: no sharing control.
    for word in ("Stop sharing", "owner data", "Share your"):
        assert word.lower() not in page.lower(), word


def test_chat_uses_the_reviewed_texts_from_the_server():
    """CH-1: the refusal, decision, abstention and rejection texts and the label come from the
    response; the page keeps no copy that could drift. The first-turn consent is ASK_NOTICE."""
    source = _source(CHAT_SCRIPT)
    for constant in (ask.REFUSAL_TEXT, ask.DECISION_TEXT, ask.ABSTAIN_TEXT, ask.REJECTED_TEXT,
                     ask.ANSWER_LABEL, ask.ANSWER_LABEL_ONE):  # fmt: skip
        assert constant not in source
    notice = ast.literal_eval(
        re.search(r"^const chatFirstNotice = (\".*\")$", source, re.MULTILINE)[1]
    )
    assert notice == ask.ASK_NOTICE
    assert "not reviewed" not in source.lower()


def _chat_constant(name: str) -> str:
    source = _source(CHAT_SCRIPT)
    return ast.literal_eval(re.search(rf"^const {name} = (\".*\")$", source, re.MULTILINE)[1])


@pytest.mark.skipif(
    not hasattr(ask, "MEDICINE_NOTICE_TEXT"), reason="ask.MEDICINE_NOTICE_TEXT not built yet"
)
def test_chat_medicine_notice_is_the_reviewed_text():
    """EXT-18 / HS-FIX-1 S4: the page's own copy of the notice equals the backend constant."""
    assert _chat_constant("chatMedicineNotice") == ask.MEDICINE_NOTICE_TEXT
    assert f'"{ask.MEDICINE_NOTICE}"' in _source(CHAT_SCRIPT)


def test_chat_medicine_list_outage_text():
    """HS-FIX-1 S3: the 503 `medicine_list_unavailable` says nothing was sent and why."""
    assert ask.MEDICINE_LIST_UNAVAILABLE["research"] == "medicine_list_unavailable"
    assert _chat_constant("chatMedicineListText") == MEDICINE_LIST_TEXT


# --------------------------------------------------------------------------- the chat backend


def _id(n: int) -> str:
    return str(uuid.UUID(int=0x5E5E_0000_0000_4000_8000_0000_0000_0000 + n))


def _paper(n: int, **extra) -> dict:
    item = {
        "item_id": _id(n),
        "kind": "article",
        "title": f"Synthetic paper {n} on vitamin D and fatigue",
        "journal": "Journal of Synthetic Studies",
        "published_date": "2020-03-01",
        "study_type": ["randomized_controlled_trial"],
        "is_preprint": False,
        "population_tag": "human",
        "status": "active",
        "journal_flags": [],
        "review": search.REVIEW_LABEL,
        "topics": ["exam:vitamin_d"],
        "snippet": "Synthetic snippet.",
        "links": [{"kind": "pubmed", "url": f"https://pubmed.ncbi.nlm.nih.gov/{1000 + n}/"}],
        "summary": None,
    }
    item.update(extra)
    return item


PAPERS = [
    _paper(1, title=XSS_TITLE, status="corrected"),
    _paper(2, kind="preprint", journal=None, is_preprint=True),
    _paper(3),
    _paper(4, population_tag="animal"),
    _paper(5),
]
ABSTRACTS = {
    paper["item_id"]: (
        "Background: A synthetic abstract. Methods: A randomised trial enrolled 120 adults with "
        "fatigue. Results: Fatigue scores fell by 1.5 points more than with placebo."
    )
    for paper in PAPERS
}


def _price_table() -> spend.PriceTable:
    models = {"data": [
        {"id": HAIKU, "canonical_slug": f"{HAIKU}-20261007", "pricing": HAIKU_PRICE},
        {"id": SONNET, "canonical_slug": f"{SONNET}-20260928", "pricing": SONNET_PRICE},
    ]}  # fmt: skip
    zdr = {"data": [
        {"model_id": HAIKU, "provider_name": "Google", "tag": "google-vertex/global",
         "pricing": HAIKU_PRICE, "supported_parameters": ["max_tokens", "response_format",
                                                          "reasoning"],
         "safety_retention": False},
        {"model_id": SONNET, "provider_name": "Amazon Bedrock", "tag": "amazon-bedrock",
         "pricing": SONNET_PRICE, "supported_parameters": ["max_tokens", "response_format"],
         "safety_retention": False},
    ]}  # fmt: skip
    return spend.build_price_table(models, {"data": []}, zdr, [HAIKU, SONNET], now=NOW)


def _data_block(body: dict) -> dict:
    user = body["messages"][-1]["content"]
    match = re.search(r"\n(CHAT-[0-9a-f]{16}) BEGIN\n(.*)\n\1 END$", user, re.DOTALL)
    assert match, "the user message carries one marked data block"
    return json.loads(match[2])


class _Transport:
    """OpenRouter stand-in. `backend.mode` picks the answer step's reply."""

    def __init__(self, backend: ChatBackend):
        self.backend = backend
        self.bodies: list[dict] = []

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        body = json.loads(request.body)
        self.bodies.append(body)
        schema = body["response_format"]["json_schema"]
        if schema["name"] == "chat_expand":
            content = {"terms": ["vitamin D", "fatigue"]}
        elif schema["name"] == "chat_rerank":
            refs = schema["schema"]["properties"]["ranked"]["items"]["enum"]
            content = {"ranked": refs, "not_relevant": []}
        else:
            mode = self.backend.mode
            if mode == "fail":
                return model_client.HttpResponse(
                    500, b'{"error": "synthetic"}', {"Content-Type": "application/json"}
                )
            earlier = sum(1 for turn in _data_block(body)["earlier_turns"]
                          if turn.get("earlier_sentences"))  # fmt: skip
            if mode == "reject":
                content = {"verdict": "answered",
                           "sentences": [{"text": REJECTED_WORDING, "sources": ["S1"]}]}  # fmt: skip
            elif mode == "insufficient":
                content = {"verdict": "insufficient", "sentences": []}
            else:
                content = {"verdict": "answered", "sentences": [
                    {"text": WORDING[earlier % len(WORDING)], "sources": ["S1", "S2"]}]}  # fmt: skip
        payload = {
            "id": "gen-synthetic",
            "model": body["model"],
            "provider": PROVIDERS[body["model"]],
            "choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "cost": 0.0002},
        }  # fmt: skip
        return model_client.HttpResponse(
            200, json.dumps(payload).encode(), {"Content-Type": "application/json"}
        )


class _Searcher:
    def __init__(self, backend: ChatBackend):
        self.backend = backend

    def search(self, q, filters=None, *, limit=search.DEFAULT_LIMIT):
        if self.backend.mode == "boom":
            raise RuntimeError("synthetic failure inside the turn")
        return {
            "mode": "hybrid",
            "index": {"collection": "public_literature", "fallback": None},
            "results": [dict(paper) for paper in PAPERS[:limit]],
        }


class ChatBackend:
    """The real chat service with fakes around it, and the runtime the router asks for."""

    def __init__(self):
        self.mode = "ok"
        self.chat_missing = False
        self.medicine_list_broken = False
        self.ledger = spend.MemoryLedger()
        self.guard = spend.SpendGuard(self.ledger, spend.Caps(), now=lambda: NOW)
        self.transport = _Transport(self)
        client = model_client.ModelClient(
            model_client.ApiKey("test-key-0123456789abcdef"), _price_table(), self.guard,
            transport=self.transport, now=lambda: NOW, sleep=lambda _: None,
        )  # fmt: skip
        self.service = chat.ChatService(
            client,
            _Searcher(self),
            lambda ids: {i: ABSTRACTS[i] for i in ids if i in ABSTRACTS},
            lambda ids: {p["item_id"]: dict(p) for p in PAPERS if p["item_id"] in ids},
            enabled=True,
            now=lambda: NOW,
            listed_terms=lambda: None if self.medicine_list_broken else frozenset(),
        )
        self.cfg = SimpleNamespace(
            enabled=True,
            ai=SimpleNamespace(enabled=True),
            chat=SimpleNamespace(enabled=True, max_turns=MAX_TURNS),
        )
        # What `routes.create_research_router` uses for POST /v1/research/chat.
        self.runtime = SimpleNamespace(
            config=lambda: self.cfg,
            chat_enabled=routes.ResearchRuntime.chat_enabled,
            share_switch=SimpleNamespace(refusal=lambda: None),
            chat_service=lambda: self.service,
            failure_reason=lambda error: routes.UNAVAILABLE,
        )

    def control(self, body: dict) -> None:
        if body.get("reset"):
            self.ledger.records.clear()
            self.mode = "ok"
            self.chat_missing = False
            self.medicine_list_broken = False
            self.cfg.chat.enabled = True
        self.mode = body.get("mode", self.mode)
        self.medicine_list_broken = body.get("medicine_list_broken", self.medicine_list_broken)
        self.chat_missing = body.get("chat_missing", self.chat_missing)
        self.cfg.chat.enabled = body.get("chat_enabled", self.cfg.chat.enabled)
        self.service.enabled = self.cfg.chat.enabled
        for feature, usd in (body.get("spent") or {}).items():
            self.ledger.record(spend.ModelRequestRecord(
                at=NOW, feature=feature, model=SONNET, outcome="ok",
                includes_owner_question=feature in spend.QUESTION_FEATURES,
                question_chars=30 if feature in spend.QUESTION_FEATURES else None,
                cost_usd=Decimal(usd),
            ))  # fmt: skip

    def status(self) -> dict:
        data = copy.deepcopy(STATUS)
        if not self.chat_missing:
            data["chat"] = {
                "enabled": self.cfg.chat.enabled,
                "owner_data_enabled": False,
                "max_turns": self.cfg.chat.max_turns,
                "turn_worst_case_usd": spend.money(self.service.turn_worst_case()),
            }
            data["spend"] = self.guard.questions_spend()
        return data


STATUS = {
    "enabled": True,
    "last_run": {"run_id": 7, "started_at": "2026-12-11T05:00:00+00:00",
                 "finished_at": "2026-12-11T05:30:00+00:00", "outcome": "done", "new_items": 3},
    "consecutive_failures": 0,
    "counts": {"items": 1234, "new_30d": 56},
    "index": {"collection": "public_literature__me5l1024__v1"},
    "model": {"embedding": "intfloat/multilingual-e5-large", "summary": HAIKU, "expand": HAIKU,
              "rerank": HAIKU, "answer": SONNET},
    "ai": {"enabled": True, "ask_enabled": True, "ask_configured": True,
           "spend": {"today_usd": "0.00", "month_usd": "0.00", "ask_today_usd": "0.00"},
           "caps": {"daily_usd": "2.00", "monthly_usd": "20.00", "ask_daily_usd": "3.00"},
           "queue": 0, "paused_reason": None},
    "outbound_30d": [],
    "model_requests_30d": [],
}  # fmt: skip
TOPICS = {"topics": [{"topic_key": "exam:vitamin_d", "label": "Vitamin D", "group_key": "vitamins",
                      "group_label": "Vitamins", "enabled": True, "new_30d": 2, "mine": False}]}  # fmt: skip


def _raw(response) -> dict:
    headers = {key.decode(): value.decode() for key, value in response.raw_headers}
    headers.pop("content-length", None)
    return {"status": response.status_code, "headers": headers, "raw": response.body.decode()}


def built_payloads(backend: ChatBackend) -> dict:
    """Failures the fakes cannot reach, from the real payload code."""
    from starlette.responses import JSONResponse

    capped = backend.service._cap_error(spend.CapReached("questions-daily-cap"))
    # A cap reached after the expand step was sent (chat.ChatService.chat sets `sent`).
    capped.payload["sent"] = True
    return {"capSent": _raw(JSONResponse(capped.payload, status_code=capped.status))}


# --------------------------------------------------------------------------- harness


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    import uvicorn
    from fastapi.responses import FileResponse, JSONResponse

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("research-chat-browser")
    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    backend = ChatBackend()
    lock = threading.Lock()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        patch.setattr(routes, "RUNTIME_FACTORY", lambda profile: backend.runtime)
        app = create_app(home, config, owner=True)
        mounted = {getattr(route, "path", None) for route in app.routes}
        # The research router serves /research, /research.js and /research.css; the chat
        # script's route is added by the backend lane (reported by CHAT-05), so the harness
        # serves the working-tree file until then.
        for path, name, media in (
            ("/research", "research_ui.html", "text/html"),
            ("/research.js", "research_ui.js", "text/javascript"),
            ("/research.css", "research_ui.css", "text/css"),
            ("/research-chat.js", "research_chat.js", "text/javascript"),
        ):
            if path not in mounted:
                app.add_api_route(
                    path,
                    lambda name=name, media=media: FileResponse(UI / name, media_type=media),
                    methods=["GET"],
                    include_in_schema=False,
                )

        def status():
            with lock:
                return JSONResponse(backend.status(), headers={"Cache-Control": "no-store"})

        # `Request` is imported at module level: FastAPI resolves the annotation there.
        async def control(request: Request):
            body = await request.json()
            with lock:
                backend.control(body)
                return JSONResponse(backend.status())

        app.add_api_route("/__test/status", status, methods=["GET"], include_in_schema=False)
        app.add_api_route("/__test/control", control, methods=["POST"], include_in_schema=False)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        try:
            yield {"base": f"http://127.0.0.1:{port}", "work": work, "backend": backend}
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


def run_driver(harness: dict, width: int, scheme: str) -> dict:
    work = harness["work"]
    log_dir = os.environ.get(LOG_DIR)
    config = {
        "base": harness["base"],
        "packageJson": str(WEB_PACKAGE),
        "width": width,
        "scheme": scheme,
        "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
        "data": {
            "topics": TOPICS,
            "search": {
                "notice": "Public research, not advice.",
                "mode": "hybrid",
                "index": {},
                "results": [],
            },
            "recent": {"topic_key": "exam:vitamin_d", "items": []},
            "item": {**PAPERS[2], "abstract": [{"section_label": None, "body": "Synthetic."}]},
            "built": built_payloads(harness["backend"]),
        },
        "q": {
            "q1": Q1,
            "q2": Q2,
            "personal": Q_PERSONAL,
            "elliptical": Q_ELLIPTICAL,
            "rejected": Q_REJECTED,
            "presend": Q_PRESEND,
            "hostile": HOSTILE_Q,
        },
        "maxTurns": MAX_TURNS,
    }
    path = work / f"config-{width}-{scheme}-{time.monotonic_ns()}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    # A fixed program and a temporary file argument; nothing comes from the network.
    completed = subprocess.run(
        ["node", str(work / "driver.mjs"), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=400,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
    result = json.loads(lines[-1])
    if log_dir:
        (Path(log_dir) / f"research-chat-{width}-{scheme}.json").write_text(
            json.dumps(result, indent=1), encoding="utf-8"
        )
    assert "error" not in result, result["error"]
    return result


# --------------------------------------------------------------------------- browser tests

VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
# Only the deliberate error answers of the flow may reach the console.
EXPECTED_CONSOLE = (
    "status of 403", "status of 409", "status of 413", "status of 422", "status of 429",
    "status of 502", "status of 503", "net::ERR_FAILED",
)  # fmt: skip
SENT_TRUE = "Your question was sent to OpenRouter, but no answer was drafted."
HEDGE = "No answer was drafted. Your question may already have been sent to OpenRouter."


def _budget_note(spent: Decimal, worst: Decimal) -> str:
    remaining = min(Decimal("3.00") - spent, Decimal("15.00") - spent, Decimal("20.00") - spent)
    more = int(remaining / worst)
    shown = f"${worst:.2f}"
    plural = "question" if more == 1 else "questions"
    verb = "fits" if more == 1 else "fit"
    return (
        f"This question can cost up to {shown}, so at least {more} more {plural} {verb} within "
        "the spending limits now."
    )


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=[f"{w}-{s}" for w, s in VIEWS])
def test_research_chat_conversation_errors_and_states(harness, width, scheme):
    r = run_driver(harness, width, scheme)
    worst = Decimal(harness["backend"].status()["chat"]["turn_worst_case_usd"])

    # Theme, CSP, a quiet console, no external request, plain text only.
    assert r["theme"] == scheme
    assert all(doc["csp"] and "script-src 'self'" in doc["csp"][0] for doc in r["documents"])
    console = [line for line in r["console"] if not any(e in line for e in EXPECTED_CONSOLE)]
    assert console == [], console
    assert r["pageErrors"] == [] and r["external"] == [] and r["csp"] == []
    assert r["xss"] is None and r["images"] == 0
    assert {name: value for name, value in r["overflow"].items() if value > 0} == {}

    # Loaded: the memory note, the budget of design 7.4, nothing asked yet.
    first = r["loaded"]
    assert first["memory"] == MEMORY_NOTE
    assert first["unavailableHidden"] is True and first["composeHidden"] is False
    assert first["budget"] == {
        "Questions today": "$0.00 of $3.00",
        "This month (all research AI)": "$0.00 of $20.00",
        "Questions this month": "$0.00 of $15.00",
    }
    assert first["budgetNote"] == _budget_note(Decimal(0), worst)
    assert first["newDisabled"] == "true" and first["chatFact"] == "Switched on"

    # Turn 1: the review shows the consent and exactly what goes out; nothing before Send.
    review = r["reviews"][0]
    assert review["title"] == "This will be sent to OpenRouter"
    assert review["notice"] == ask.ASK_NOTICE
    assert review["facts"]["Your question"] == f"{Q1} ({len(Q1)} characters)"
    assert review["facts"]["Filters"] == "randomized controlled trial"
    assert review["focus"] == "chat-review-title" and review["requestsBefore"] == review["turn"] - 1
    for later in r["reviews"][1:]:
        assert later["requestsBefore"] == later["turn"] - 1, later
    # Turn 2: the earlier question and the earlier answer sentence go with it, verbatim.
    follow = r["reviews"][1]
    assert follow["title"] == "This follow-up will be sent to OpenRouter"
    assert follow["facts"]["Earlier questions sent with it"] == Q1
    assert WORDING[0] in follow["sentencesText"]
    # Turn 5: refused questions stay on this PC and are not listed as sent.
    fifth = r["reviews"][4]
    assert fifth["facts"]["Earlier questions sent with it"] == Q1 + Q2
    assert (
        fifth["facts"]["Not sent"]
        == "2 earlier questions that this PC did not answer stay on this PC."
    )

    # Each request: the contract of 7.3, the history re-sent exactly as signed.
    bodies = r["chatBodies"]
    sent_turns = [body for body in bodies if body["conversation"] == bodies[0]["conversation"]]
    assert [body["turn"] for body in sent_turns][:7] == [1, 2, 3, 4, 5, 6, 6]
    for body in bodies:
        assert body["consent"] is True and body["owner_data"] is None
        assert re.fullmatch(r"c-[0-9a-f]{32}", body["conversation"])
        assert set(body) == {"conversation", "turn", "q", "filters", "history", "consent",
                             "owner_data"}  # fmt: skip
    assert sent_turns[0]["filters"] == {"study_types": ["randomized_controlled_trial"]}
    assert sent_turns[1]["history"][0]["q"] == Q1 and len(sent_turns[4]["history"]) == 4
    assert {entry["state"] for entry in sent_turns[5]["history"]} == {
        "answered", "personal_question", "decision_question", "rejected"}  # fmt: skip

    turns = r["turns"]
    assert [turn["state"] for turn in turns] == [
        "answered", "answered", "personal_question", "decision_question", "rejected",
        "insufficient",
    ]  # fmt: skip
    one, two, personal, decision, rejected, abstained = turns
    # Every answer carries its own label and note, as the response has them (CH-1).
    assert one["heading"] == ask.answer_label(2) and two["heading"] == ask.answer_label(2)
    assert one["note"] == ask.ANSWER_NOTE.format(model=SONNET) == two["note"]
    # S4: the medicine notice sits above the answer body when the question names one (Q1 says
    # "supplementation"); Q2 names none, and a refused turn carries none.
    assert one["labels"] == [ask.ANSWER_NOTE.format(model=SONNET), ask.MEDICINE_NOTICE_TEXT]
    assert one["noticeBeforeBody"] is True
    assert two["labels"] == [ask.ANSWER_NOTE.format(model=SONNET)]
    assert personal["labels"] == []
    assert one["sentences"] == [WORDING[0] + " source [1] source [2]"]
    assert two["sentences"] == [WORDING[1] + " source [1] source [2]"]
    assert one["cited"][0] == XSS_TITLE and one["focus"] == "chat-1-answer"
    assert one["citedBadges"][0] == [label["label"] for label in ask.item_badges(PAPERS[0])]
    assert ask.TERMS_LABEL in one["extra"]
    assert one["sent"].startswith(f"Sent to OpenRouter: your question ({len(Q1)} characters)")
    assert "5 public papers" in one["sent"] and "1 earlier question" in two["sent"]
    assert one["cost"] == "Cost of this question: $0.0006."
    assert one["status"] == "Question 1 finished: " + ask.answer_label(2)
    # Refusal and decision: the server's texts, nothing sent, no cost.
    assert personal["heading"] == "Not answered: a question about one person's health"
    assert (
        personal["body"] == ask.REFUSAL_TEXT and personal["sent"] == "Nothing was sent off this PC."
    )
    assert personal["cost"] == "No cost." and personal["note"] is None
    assert decision["body"] == ask.DECISION_TEXT and decision["question"] == Q_ELLIPTICAL
    assert decision["heading"] == "Not answered: a question asking for a clinical decision"
    # A rejected draft: the server's text, then the papers found, with no AI sentence.
    assert rejected["heading"] == "AI draft withheld" and rejected["body"] == ask.REJECTED_TEXT
    assert rejected["sentences"] == [] and rejected["cited"] == []
    assert rejected["papers"] == [paper["title"] for paper in PAPERS]
    assert "Papers found (5)" in rejected["extra"] and PAPERS_FOUND_HINT in rejected["extra"]
    for word in ("relevant", "answers the question", "answer your question"):
        assert word not in rejected["extra"].lower(), word
    assert abstained["body"] == ask.ABSTAIN_TEXT and abstained["question"] == HOSTILE_Q
    assert all("not reviewed" not in (t["heading"] + t["body"]).lower() for t in turns)

    # 422: each reason once, never the matched text; Send blocked until the text changes.
    presend = r["presend"]
    assert presend["reasons"] == [ask.PRESEND_REASONS[code] for code in PRESEND_CODES]
    assert presend["error"] == ask.PRESEND_MESSAGE
    assert presend["sendDisabled"] == "true" and presend["focus"] == "chat-review-title"
    assert presend["turns"] == 5
    for canary in ECHO_CANARIES:
        assert canary not in presend["reasonsText"] + presend["error"], canary
    assert presend["sendEnabledAfterEdit"] is True

    # The turn limit (6 here): no further question can be checked or sent.
    limit = r["limit"]
    assert limit["checkDisabled"] == "true" and limit["newDisabled"] is None
    assert limit["text"] == (
        f"This conversation has reached its limit of {MAX_TURNS} questions. Start a new "
        "conversation to ask more."
    )

    # Memory only: nothing in browser storage, cookies, the address or history.state.
    stored = r["storage"]
    assert stored == {"local": 0, "session": 0, "cookie": "", "databases": [], "state": None,
                      "search": "", "hash": ""}  # fmt: skip

    # New conversation: an inline confirmation, then an empty page with a fresh ID.
    fresh = r["newConversation"]
    assert fresh["confirmFocus"] == "chat-new-yes" and fresh["turns"] == 0
    assert fresh["focus"] == "chat-q"
    assert fresh["status"] == (
        "Started a new conversation. The earlier one has been cleared from this page."
    )
    conversations = list(dict.fromkeys(body["conversation"] for body in bodies))
    assert len(conversations) >= 3

    # 409 (an edited earlier answer) and 413 (too large): nothing sent, start again.
    errors = r["errors"]
    assert errors["edited"]["text"] == (
        "Nothing was sent. This conversation can no longer continue, for example because the "
        "dashboard on this PC restarted. Start a new conversation."
    )
    assert errors["edited"]["status"] == 409 and errors["edited"]["focus"] == "chat-new"
    assert errors["edited"]["checkDisabled"] == "true"
    assert errors["tooLarge"]["status"] == 413
    assert errors["tooLarge"]["text"] == (
        "Nothing was sent. This conversation is now too long to send with another question. "
        "Start a new conversation."
    )
    # 429 from the real guard before anything was sent, then a 429 after a send.
    assert errors["capUnsent"]["status"] == 429
    # N1: a limit reached is a neutral status line, not the red alert.
    assert errors["capUnsent"]["where"] == "status" and errors["capSent"]["where"] == "status"
    assert errors["capUnsent"]["text"].startswith(
        "Questions stopped because today’s questions limit was reached. Nothing was sent. "
        "Questions can be sent again after "
    )
    assert errors["capSent"]["text"].startswith(
        f"Questions stopped because today’s questions limit was reached. {SENT_TRUE}"
    )
    paused = r["paused"]
    assert paused["note"].startswith("Questions are paused until ") and "UTC)" in paused["note"]
    assert paused["sendDisabled"] == "true" and paused["checkDisabled"] == "true"
    assert paused["reviewOpen"] is True
    # S1: a pause is waited out, not fixed: a calm summary, never the red problem style.
    assert paused["summary"] == PAUSED_SUMMARY and paused["problem"] is False
    assert len(paused["findings"]) == 1 and paused["findings"][0] == paused["note"]
    assert paused["summaryColor"] != paused["errorColor"]
    assert paused["shared"] is True
    # HS review S6: a missing price list is waited out too: calm, not "Fix this:".
    price = r["priceList"]
    assert price["note"] == PRICE_LIST_TEXT
    assert price["summary"] == "Nothing can be sent now:" and price["problem"] is False
    assert price["findings"] == [PRICE_LIST_TEXT] and price["sendDisabled"] == "true"
    # The missing-key case stays something to fix.
    no_key = r["noKey"]
    assert no_key["summary"] == "Not ready to send. Fix this:" and no_key["problem"] is True
    assert no_key["findings"] == [NO_KEY_TEXT]
    # 502: the real provider failure says the question was sent, with the cost so far.
    assert errors["provider"]["status"] == 502
    assert errors["provider"]["text"].startswith(
        f"OpenRouter could not complete the answer. {SENT_TRUE}"
    )
    assert "Cost so far: $" in errors["provider"]["text"]
    # Without `sent` the hedge stays: a failure inside the turn and a lost connection.
    assert errors["internal"]["status"] == 503 and errors["internal"]["where"] == "error"
    # S3: the medicines list could not be read, so the question was refused before sending.
    assert errors["medicineList"]["status"] == 503
    assert errors["medicineList"]["text"] == MEDICINE_LIST_TEXT
    assert errors["medicineList"]["where"] == "error"
    assert (
        errors["internal"]["text"]
        == f"The research chat is unavailable right now. {HEDGE} Search still works on this PC."
    )
    assert errors["network"]["text"] == (
        "The connection to the dashboard on this PC failed. Your question may have reached "
        "OpenRouter."
    )
    # A chat switched off while the page was open: the server's 403, then the calm off state.
    assert errors["off"]["status"] == 403
    assert errors["off"]["text"] == (
        "Nothing was sent. The research chat is switched off in this PC’s research settings."
    )
    assert errors["off"]["composeHidden"] is True and errors["off"]["focus"] == "chat-unavailable"
    words = r["words"]
    assert words["historyTooLarge"].startswith(
        "Nothing was sent. This conversation is now too long"
    )
    assert words["turnLimit"].startswith(
        "Nothing was sent. This conversation has reached its limit of 8"
    )
    assert words["sentAbsent"] == f"OpenRouter did not answer in time. {HEDGE}"

    # Reload: the browser asks once, then the conversation is gone.
    reload = r["reload"]
    assert reload["dialogs"] == ["beforeunload"]
    assert reload["turnsBefore"] == 1 and reload["turnsAfter"] == 0

    # Off (the default) and not built yet: calm notes, no composer, nothing sent.
    off = r["off"]
    assert off["text"] == (
        "The research chat is switched off. While it is off, this page sends nothing to "
        "OpenRouter. It can be switched on in this PC’s research settings. Search still works "
        "on this PC."
    )
    assert off["isOff"] is True and off["composeHidden"] is True and off["requests"] == 0
    assert off["chatFact"] == "Switched off"
    missing = r["missing"]
    assert (
        missing["text"]
        == "The research chat is not available on this PC yet. Search still works on this PC."
    )
    assert missing["composeHidden"] is True and missing["chatFact"] == "Not reported"


# --------------------------------------------------------------------------- Node driver

DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const data = config.data
const Q = config.q
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = {
  console: [], pageErrors: [], external: [], documents: [], overflow: {}, chatBodies: [],
  chatStatuses: [], reviews: [], errors: {}, csp: [],
}
// Actions for the next chat requests: { abort }, { fulfill }, { edit }, { pad }.
const next = []

const control = async (body) => {
  const response = await fetch(base.origin + "/__test/control", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error("control failed " + response.status)
}

try {
  await control({ reset: true })
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, colorScheme: config.scheme, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== base.origin) {
      out.external.push(request.url())
      return route.abort()
    }
    if (!url.pathname.startsWith("/v1/research/")) return route.continue()
    const path = url.pathname.slice("/v1/research".length)
    const json = (status, body) => route.fulfill({ status, contentType: "application/json", headers: { "cache-control": "no-store" }, body: JSON.stringify(body) })
    if (path === "/status") {
      const response = await route.fetch({ url: base.origin + "/__test/status" })
      return route.fulfill({ response })
    }
    if (path === "/topics") return json(200, data.topics)
    // RESEARCH-LIVE: the library panel's counts, idle (test_research_library_browser.py).
    if (path === "/library") return json(200, { enabled: true, current_run: null, last_run: null })
    if (/^\/topics\/[^/]+\/recent$/.test(path)) return json(200, data.recent)
    if (path === "/search") return json(200, data.search)
    if (/^\/items\/[^/]+$/.test(path)) return json(200, data.item)
    if (path === "/chat" && request.method() === "POST") {
      const parsed = JSON.parse(request.postData())
      out.chatBodies.push(JSON.parse(request.postData()))
      const action = next.shift() ?? {}
      if (action.abort) return route.abort("failed")
      if (action.fulfill) return route.fulfill({ status: action.fulfill.status, headers: action.fulfill.headers, body: action.fulfill.raw })
      let body = request.postData()
      if (action.edit) {
        parsed.history[0].sentences[0].text += " Edited on the way."
        body = JSON.stringify(parsed)
      }
      if (action.pad) body = JSON.stringify({ ...parsed, padding: "x".repeat(70000) })
      // The real route, through the real middleware.
      const response = await route.fetch({ postData: body })
      out.chatStatuses.push(response.status())
      return route.fulfill({ response })
    }
    return json(404, { detail: "Not found" })
  })
  await context.addInitScript(() => {
    window.__csp = []
    document.addEventListener("securitypolicyviolation", (event) => {
      window.__csp.push({ blocked: event.blockedURI, directive: event.effectiveDirective })
    })
  })
  const page = await context.newPage()
  const dialogs = []
  page.on("dialog", async (dialog) => {
    dialogs.push(dialog.type())
    await dialog.accept()
  })
  page.on("console", (message) => { if (message.type() === "error") out.console.push(message.text()) })
  page.on("pageerror", (error) => out.pageErrors.push(String(error)))
  page.on("response", async (response) => {
    if (response.request().resourceType() !== "document") return
    const headers = await response.headersArray()
    out.documents.push({ url: response.url(), csp: headers.filter((h) => h.name.toLowerCase() === "content-security-policy").map((h) => h.value) })
  })
  const shot = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    if (!config.screenshots) return
    await page.locator("#chat-panel").screenshot({
      path: join(config.screenshots, `research-chat-${config.width}-${config.scheme}-${name}.png`),
      style: ".health-skip-link{display:none!important}",
    })
  }
  const textOf = (selector) => page.evaluate((s) => document.querySelector(s)?.textContent ?? null, selector)
  const focusId = () => page.evaluate(() => document.activeElement?.id ?? null)
  const attr = (selector, name) => page.getAttribute(selector, name)
  const chatFact = () => page.evaluate(() => {
    const row = [...document.querySelectorAll("#status-spend > div")].find((div) => div.querySelector("dt").textContent === "Research chat")
    return row?.querySelector("dd").textContent ?? null
  })
  const turnCount = () => page.evaluate(() => document.querySelectorAll("#chat-log > li").length)
  const load = async () => {
    await page.goto("about:blank")
    await page.goto(`${base.origin}/research`)
    await page.waitForSelector("#research-layout:not([hidden])")
    await page.waitForFunction(() => document.querySelector("#chat-unavailable").textContent !== "Loading the research chat…" || !document.querySelector("#chat-compose").hidden)
    await page.waitForFunction(() => document.querySelector("#page-status").textContent === "")
  }
  const review = async (q) => {
    await page.fill("#chat-q", q)
    await page.click("#chat-check")
    await page.waitForSelector("#chat-review:not([hidden])")
    const seen = await page.evaluate(() => ({
      title: document.querySelector("#chat-review-title").textContent,
      notice: document.querySelector("#chat-notice").textContent,
      facts: Object.fromEntries([...document.querySelectorAll("#chat-preview > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])),
      sentencesText: document.querySelector("#chat-preview details")?.textContent ?? "",
      summary: document.querySelector("#chat-check-summary").textContent,
      findings: [...document.querySelectorAll("#chat-check-list li")].map((li) => li.textContent),
      focus: document.activeElement?.id ?? null,
    }))
    seen.requestsBefore = out.chatBodies.length - out.errorRequests
    seen.turn = (await turnCount()) + 1
    return seen
  }
  // One turn that the server answers: check, review, Send, wait for the answer.
  const turn = async (q, record = true) => {
    const seen = await review(q)
    if (record) out.reviews.push(seen)
    const before = await turnCount()
    await page.click("#chat-send")
    await page.waitForFunction((n) => document.querySelectorAll("#chat-log > li").length > n, before)
    await page.waitForFunction(() => document.querySelector("#chat-status").textContent.includes("finished"))
  }
  // One turn that fails: returns the error line, the HTTP status the server gave and the focus.
  const failing = async (q, action = {}) => {
    if (action) next.push(action)
    const statuses = out.chatStatuses.length
    await review(q)
    await page.click("#chat-send")
    await page.waitForFunction(() => !document.querySelector("#chat-send").hasAttribute("aria-busy") &&
      (document.querySelector("#chat-error").textContent.length > 0 || document.querySelector("#chat-status").textContent.length > 0))
    out.errorRequests += 1
    const errorText = await textOf("#chat-error")
    return {
      text: errorText || await textOf("#chat-status"),
      where: errorText ? "error" : "status",
      status: out.chatStatuses.length > statuses ? out.chatStatuses.at(-1) : null,
      focus: await focusId(),
      checkDisabled: await attr("#chat-check", "aria-disabled"),
      composeHidden: await page.evaluate(() => document.querySelector("#chat-compose").hidden),
    }
  }
  const startNew = async () => {
    await page.click("#chat-new")
    await page.waitForSelector("#chat-new-confirm:not([hidden])")
    const confirmFocus = await focusId()
    await page.click("#chat-new-yes")
    return confirmFocus
  }
  out.errorRequests = 0

  // ----- Loaded
  await load()
  out.theme = await page.evaluate(() => document.documentElement.dataset.theme)
  out.loaded = await page.evaluate(() => ({
    memory: document.querySelector("#chat-memory").textContent,
    unavailableHidden: document.querySelector("#chat-unavailable").hidden,
    composeHidden: document.querySelector("#chat-compose").hidden,
    budget: Object.fromEntries([...document.querySelectorAll("#chat-budget-lines > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector(".chat-figure").textContent])),
    budgetNote: document.querySelector("#chat-budget-note").textContent,
    newDisabled: document.querySelector("#chat-new").getAttribute("aria-disabled"),
  }))
  out.loaded.chatFact = await chatFact()
  await shot("loaded")

  // ----- A conversation of six turns (the limit here)
  await page.selectOption("#filter-study-type", "randomized_controlled_trial")
  await turn(Q.q1)
  out.firstFocus = await focusId()
  out.firstStatus = await textOf("#chat-status")
  await shot("turn-1")
  await turn(Q.q2)
  await turn(Q.personal)
  await turn(Q.elliptical)
  await control({ mode: "reject" })
  await turn(Q.rejected)
  await shot("rejected")

  // 422 from the server's pre-send check on the sixth question.
  await review(Q.presend)
  await page.click("#chat-send")
  await page.waitForFunction(() => document.querySelector("#chat-error").textContent.length > 0)
  out.errorRequests += 1
  out.presend = await page.evaluate(() => ({
    reasons: [...document.querySelectorAll("#chat-check-list li")].map((li) => li.textContent),
    reasonsText: document.querySelector("#chat-check-list").textContent,
    error: document.querySelector("#chat-error").textContent,
    sendDisabled: document.querySelector("#chat-send").getAttribute("aria-disabled"),
    focus: document.activeElement?.id ?? null,
    turns: document.querySelectorAll("#chat-log > li").length,
  }))
  await shot("presend")
  await page.fill("#chat-q", "")
  await page.type("#chat-q", "x")
  out.presend.sendEnabledAfterEdit = await page.evaluate(() => !document.querySelector("#chat-send").hasAttribute("aria-disabled"))
  await control({ mode: "insufficient" })
  await turn(Q.hostile)
  await control({ mode: "ok" })
  out.turns = await page.evaluate(() => [...document.querySelectorAll("#chat-log > li")].map((li) => {
    const answer = li.querySelector(".chat-answer")
    return {
      state: li.dataset.state,
      question: li.querySelector(".chat-q-text").textContent,
      heading: answer.querySelector(".chat-answer-title").textContent,
      note: answer.querySelector(":scope > .ai-label")?.textContent ?? null,
      labels: [...answer.querySelectorAll(":scope > .ai-label")].map((p) => p.textContent),
      noticeBeforeBody: [...answer.children].findIndex((node) => node.classList.contains("ai-label")) < [...answer.children].findIndex((node) => node.classList.contains("chat-answer-body")),
      body: answer.querySelector(".chat-answer-body").textContent,
      sentences: [...answer.querySelectorAll(".chat-sentence")].map((p) => p.textContent),
      cited: [...answer.querySelectorAll(".citations > li .item-open")].map((b) => b.textContent),
      citedBadges: [...answer.querySelectorAll(".citations > li")].map((row) => [...row.querySelectorAll(".badges li")].map((b) => b.textContent)),
      papers: [...answer.querySelectorAll(".chat-papers > li .item-open")].map((b) => b.textContent),
      extra: answer.querySelector(".chat-answer-extra").textContent,
      sent: answer.querySelector(".chat-sent").textContent,
      cost: answer.querySelector(".chat-cost").textContent,
    }
  }))
  out.turns[0].focus = out.firstFocus
  out.turns[0].status = out.firstStatus
  out.limit = {
    checkDisabled: await attr("#chat-check", "aria-disabled"),
    newDisabled: await attr("#chat-new", "aria-disabled"),
    text: await textOf("#chat-limit"),
  }
  await shot("limit")
  out.xss = await page.evaluate(() => window.__xss ?? null)
  out.images = await page.evaluate(() => document.querySelectorAll("#chat-panel img, #chat-panel script").length)
  out.storage = await page.evaluate(async () => ({
    local: localStorage.length,
    session: sessionStorage.length,
    cookie: document.cookie,
    databases: (await indexedDB.databases()).map((db) => db.name),
    state: history.state,
    search: location.search,
    hash: location.hash,
  }))

  // ----- New conversation, then an edited earlier answer (409)
  const confirmFocus = await startNew()
  out.newConversation = {
    confirmFocus,
    turns: await turnCount(),
    focus: await focusId(),
    status: await textOf("#chat-status"),
  }
  await shot("new")
  await turn(Q.q1, false)
  out.errors.edited = await failing(Q.q2, { edit: true })
  await shot("ended")

  // ----- 413: a body over the route's 64 KiB limit
  await startNew()
  await turn(Q.q1, false)
  out.errors.tooLarge = await failing(Q.q2, { pad: true })

  // ----- 429 from the real guard before anything was sent; the page's budget was stale
  await startNew()
  await control({ spent: { chat_answer: "2.98", summary: "15.00" } })
  out.errors.capUnsent = await failing(Q.q1, {})
  await page.waitForFunction(() => document.querySelector("#chat-budget-note").textContent.startsWith("Questions are paused"))
  // The review opened for the refused question stays open and now shows the pause.
  out.paused = await page.evaluate(() => {
    const summary = document.querySelector("#chat-check-summary")
    const probe = document.createElement("p")
    probe.className = "feedback error"
    document.querySelector("#chat-review").append(probe)
    const errorColor = getComputedStyle(probe).color
    probe.remove()
    return {
      note: document.querySelector("#chat-budget-note").textContent,
      sendDisabled: document.querySelector("#chat-send").getAttribute("aria-disabled"),
      checkDisabled: document.querySelector("#chat-check").getAttribute("aria-disabled"),
      reviewOpen: !document.querySelector("#chat-review").hidden,
      summary: summary.textContent,
      problem: summary.classList.contains("problem"),
      summaryColor: getComputedStyle(summary).color,
      errorColor,
      findings: [...document.querySelectorAll("#chat-check-list li")].map((li) => li.textContent),
      shared: !document.querySelector("#chat-budget-shared").hidden,
    }
  })
  await shot("paused")
  await control({ reset: true })
  await page.click("#status-refresh")
  await page.waitForFunction(() => document.querySelector("#chat-budget-note").textContent.startsWith("This question can cost"))

  // ----- S6: no price list, so the worst case is unknown: waited out like a pause, not fixed.
  // The missing-key case stays a problem to fix. Both are set on the page's own budget state.
  const worstBefore = await page.evaluate(() => chatBudget.worst)
  const readCheck = () => page.evaluate(() => {
    const summary = document.querySelector("#chat-check-summary")
    return {
      note: document.querySelector("#chat-budget-note").textContent,
      summary: summary.textContent,
      problem: summary.classList.contains("problem"),
      findings: [...document.querySelectorAll("#chat-check-list li")].map((li) => li.textContent),
      sendDisabled: document.querySelector("#chat-send").getAttribute("aria-disabled"),
    }
  })
  await page.evaluate(() => { chatSetBudget(chatBudget.spend, null); chatRender() })
  await review(Q.q1)
  out.priceList = await readCheck()
  await shot("price-list")
  await page.evaluate(() => { status.ai.ask_configured = false; chatRender() })
  out.noKey = await readCheck()
  await page.evaluate((worst) => {
    status.ai.ask_configured = true
    chatSetBudget(chatBudget.spend, worst)
    chatRender()
  }, worstBefore)
  await page.waitForFunction(() => document.querySelector("#chat-budget-note").textContent.startsWith("This question can cost"))

  // ----- 429 after a send (built), 502 (real), 503 without `sent` (real), connection lost
  out.errors.capSent = await failing(Q.q1, { fulfill: data.built.capSent })
  await control({ mode: "fail" })
  out.errors.provider = await failing(Q.q1, {})
  await control({ mode: "boom" })
  out.errors.internal = await failing(Q.q1, {})
  await control({ mode: "ok", medicine_list_broken: true })
  out.errors.medicineList = await failing(Q.q1, {})
  await control({ medicine_list_broken: false })
  out.errors.network = await failing(Q.q1, { abort: true })
  await shot("network")
  out.words = await page.evaluate(() => ({
    historyTooLarge: chatErrorText({ status: 413, body: { research: "history_too_large", max_chars: 16000 } }),
    turnLimit: chatErrorText({ status: 409, body: { research: "turn_limit", max_turns: 8 } }),
    sentAbsent: chatErrorText({ status: 504, body: { research: "provider_timeout" } }),
  }))

  // ----- Switched off while the page is open: the server's 403
  await control({ chat_enabled: false })
  out.errors.off = await failing(Q.q1, {})
  await shot("off-by-server")
  out.csp.push(...await page.evaluate(() => window.__csp))

  // ----- Reload ends the conversation; the browser asks first
  await control({ reset: true })
  await load()
  await turn(Q.q1, false)
  const turnsBefore = await turnCount()
  await page.reload()
  await page.waitForSelector("#research-layout:not([hidden])")
  await page.waitForFunction(() => !document.querySelector("#chat-compose").hidden)
  out.reload = { dialogs: [...dialogs], turnsBefore, turnsAfter: await turnCount() }

  // ----- Off (the default) and not available
  for (const [name, body] of [["off", { chat_enabled: false }], ["missing", { chat_missing: true }]]) {
    await control({ reset: true })
    await control(body)
    await load()
    const before = out.chatBodies.length
    await page.click("#chat-check", { force: true }).catch(() => {})
    out[name] = await page.evaluate(() => ({
      text: document.querySelector("#chat-unavailable").textContent,
      isOff: document.querySelector("#chat-unavailable").classList.contains("is-off"),
      composeHidden: document.querySelector("#chat-compose").hidden,
    }))
    out[name].requests = out.chatBodies.length - before
    out[name].chatFact = await chatFact()
    await shot(name)
  }
  out.csp.push(...await page.evaluate(() => window.__csp))
  await control({ reset: true })
  await context.close()
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
