"""Opt-in browser acceptance tests for the research page (RESEARCH-14).

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_research_browser.py``.
Without that variable every test is skipped, and ``tests/integration`` is outside the default
``testpaths`` anyway. Needs Node and the Playwright package under ``src/web/node_modules`` with
its Chromium installed (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel instead). Setting
``PHI_TEST_BROWSER_LOG`` to a directory keeps the raw observations and screenshots.

The harness follows ``test_workout_browser.py``:

- A throwaway profile from ``create_profile`` in a temporary directory and the real owner app
  from ``create_app(home, config, owner=True)``, served by uvicorn on an ephemeral loopback port,
  so the page gets the real Content-Security-Policy, ``/theme.js`` and ``/health-ui.css``.
  ``api.local_sync.LOCAL_PORT`` is set to that port. OpenRouter is isolated: ``OPENROUTER_*``
  variables are removed and ``openrouter_client.DEFAULT_ENV_FILE`` points at an empty file.
- The app mounts the page and the research routes (RESEARCH-13); this test keeps the routes
  out of the way: Playwright answers every ``/v1/research/*`` request with SYNTHETIC JSON built
  here, so each outcome and error case can be shown. Item labels, badges, answer labels and the
  fixed texts come from ``api.research.ask`` and ``ai_summary``, so the page is checked against
  the backend's own wording. The Ask AI panel was handed to the research chat (CHAT-05), which
  ``tests/integration/test_research_chat_browser.py`` covers. ``tests/integration/research/test_research_browser_live.py`` runs
  the same page against the real routes and a synthetic research database.
- Every other host is aborted and recorded. Nothing contacts ports 3110, 8743 or 8745, and
  no model or OpenRouter endpoint is called.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from api.research import ai_summary, ask, routes, ui_store

CHECKOUT = Path(__file__).resolve().parents[2]
UI = CHECKOUT / "src" / "api"
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"

pytestmark = [
    pytest.mark.skipif(
        os.environ.get(OPT_IN) != "1", reason=f"browser tests run only with {OPT_IN}=1"
    ),
    pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed"),
    pytest.mark.skipif(not PLAYWRIGHT.is_dir(), reason="Playwright is not installed in src/web"),
]

SUMMARY_MODEL = "anthropic/claude-haiku-5.5"
ANSWER_MODEL = "anthropic/claude-sonnet-5.5"
SUMMARY_HEADING = "AI-written summary of a public paper. Not checked by a person."
ROW_TAIL = (
    "Open the paper to read its abstract, and talk to your clinician about any question it raises."
)
# Review F11: the search hint, exactly (CHAT-05: the chat has its own question box).
SEARCH_HINT = (
    "Search runs on this PC: your words are not sent anywhere, saved or put in the address bar. "
    "The research chat, below, has its own question box and uses the filters chosen here."
)
CHAT_MISSING = "The research chat is not available on this PC yet. Search still works on this PC."
XSS_TITLE = (
    'Synthetic <img src=x onerror="window.__xss=1"> iron review <script>window.__xss=2</script>'
)


# --------------------------------------------------------------------------- synthetic data


def _id(n: int) -> str:
    return str(uuid.UUID(int=0x5E5E_0000_0000_4000_8000_0000_0000_0000 + n))


def _item(n: int, **fields) -> dict:
    """A result row as the real routes build it: `ui_store._result` over a database row, then
    the search snippet, the collapsed summary and the owner's mark (`ui_store.attach`)."""
    item = ui_store._result(
        (
            uuid.UUID(_id(n)),
            fields.pop("kind", "article"),
            f"Synthetic paper {n} on iron stores in adults",
            "Journal of Synthetic Examples",
            date(2025, 6, 1),
            ["systematic_review"],
            "human",
            "active",
            [],
            10_000_000 + n,
            None,
            None,
            fields.pop("nct_id", None),
            ["exam:ferritin"],
        )
    )
    item["snippet"] = "Synthetic snippet: the authors pooled invented cohorts for this test."
    item["mark"] = None
    item.update(fields)
    return item


SUMMARY_CREATED = datetime(2026, 12, 10, 5, 0, tzinfo=UTC)
# A `research.ai_summary` row as `ui_store._summary_rows` reads it (16 columns).
SUMMARY_ROW = (
    uuid.UUID(_id(1)),
    "passed",
    SUMMARY_MODEL,
    SUMMARY_CREATED,
    "abstract",
    "The authors report a synthetic pooled analysis made up for this test.",
    "unclear",
    True,
    "Invented adults in a synthetic fixture.",
    "1,234 synthetic participants",
    None,
    None,
    "The authors report an invented association for testing.",
    ["Synthetic data only."],
    True,
    "summary_v2",
)
PASSED_SUMMARY = ui_store._collapsed(SUMMARY_ROW)
REJECTED_ROW = (uuid.UUID(_id(2)), "rejected", SUMMARY_MODEL, SUMMARY_CREATED, "abstract", None)

ITEMS = {
    "flagged": _item(
        1,
        title=XSS_TITLE,
        status="corrected",
        journal_flags=["suspected_hijacked"],
        summary=PASSED_SUMMARY,
    ),
    "preprint": _item(
        2,
        kind="preprint",
        journal=None,
        study_type=["preprint"],
        summary=ui_store._collapsed(REJECTED_ROW),
    ),
    "trial": _item(3, kind="trial", study_type=[], nct_id="NCT00000003", snippet=None),
    "concern": _item(4, status="concern", population_tag="animal"),
    "plain": _item(5),
}
FLAGGED = ITEMS["flagged"]

# The item view's fields (ui_store.item_detail): abstract parts are `{section_label, body}`
# lists, and the status history is the current status only, with no date.
ITEM_DETAIL = {
    **FLAGGED,
    "canonical_key": "pmid:10000001",
    "pmid": 10_000_001,
    "pmcid": None,
    "doi": None,
    "nct_id": None,
    "preprint_server": None,
    "published_version_key": None,
    "published_version": None,
    "preprint_version": None,
    "language": "eng",
    "licence": "CC BY 4.0",
    "trial_status": None,
    "trial_phase": None,
    "entry_date": "2025-06-03",
    "first_seen_at": "2026-12-10T05:00:00+00:00",
    "last_seen_at": "2026-12-10T05:00:00+00:00",
    "retrieved_at": "2026-12-10T05:00:00+00:00",
    "attribution": "Courtesy of the U.S. National Library of Medicine",
    "abstract": [
        {"section_label": "Background", "body": "Synthetic abstract background sentence."},
        {"section_label": None, "body": "Synthetic abstract paragraph without a label."},
    ],
    "trial_summary": None,
    "status_history": [{"status": "corrected", "at": None, "source": "crossref, pubmed"}],
    "mark": None,
    "marked_at": None,
    "summary": ui_store._full(SUMMARY_ROW),
    "notice": ui_store.NOTICE,
}

# The status card as `ui_store.status` builds it. Ask AI has its own two settings.
STATUS = {
    "enabled": True,
    "notice": ui_store.NOTICE,
    "last_run": {
        "run_id": 7,
        "started_at": "2026-12-11T05:00:00+00:00",
        "finished_at": "2026-12-11T05:30:00+00:00",
        "outcome": "done",
        "new_items": 23,
    },
    "consecutive_failures": 0,
    "counts": {"items": 1234, "new_30d": 56},
    "index": {
        "collection": "public_literature__me5l1024__v1",
        "alias": "public_literature",
        "finished_at": "2026-12-11T05:25:00+00:00",
    },
    "model": {
        "embedding": "intfloat/multilingual-e5-large",
        "summary": SUMMARY_MODEL,
        "expand": SUMMARY_MODEL,
        "rerank": SUMMARY_MODEL,
        "answer": ANSWER_MODEL,
    },
    "ai": {
        "enabled": True,
        "ask_enabled": True,
        "ask_configured": True,
        "spend": {"today_usd": "0.12", "month_usd": "1.50", "ask_today_usd": "0.05"},
        "caps": {"daily_usd": "2.00", "monthly_usd": "20.00", "ask_daily_usd": "1.00"},
        "queue": 3,
        "paused_reason": None,
        "limit_remaining_usd": "8.00",
        "limit_checked_at": "2026-12-11T05:01:00+00:00",
    },
    "outbound_30d": [{"host": "eutils.ncbi.nlm.nih.gov", "requests": 900}],
    "model_requests_30d": [{"feature": "summary", "requests": 1500}],
}


def _status(**ai) -> dict:
    return {**STATUS, "ai": {**STATUS["ai"], **ai}}


# Page loads with another status: Ask AI off (the default), or on without its key.
STATUS_VARIANTS = {
    "ask-off": _status(ask_enabled=False),
    "ask-no-key": _status(ask_configured=False),
    "research-off": {"enabled": False},
}


def _raw(response) -> dict:
    headers = {
        key: value for key, value in response.headers.items() if key.lower() != "content-length"
    }
    return {"status": response.status_code, "headers": headers, "raw": response.body.decode()}


# Each research 503 exactly as `routes.unavailable_response` sends it.
STORAGE_REASONS = (
    routes.NOT_CONFIGURED,
    routes.CONFIG_INVALID,
    routes.DISABLED,
    routes.STARTING,
    routes.SCHEMA_BEHIND,
    routes.WRONG_DATABASE,
    routes.UNAVAILABLE,
)
STORAGE_RESPONSES = {
    reason: _raw(routes.unavailable_response(reason)) for reason in STORAGE_REASONS
}
SETUP_REASONS = {routes.NOT_CONFIGURED, routes.CONFIG_INVALID, routes.DISABLED}

TOPICS = {
    "topics": [
        {
            "topic_key": "exam:ferritin",
            "label": "Ferritin",
            "group_key": "iron",
            "group_label": "Iron studies",
            "enabled": True,
            "new_30d": 4,
            "mine": True,
        },
        {
            "topic_key": "activity:running",
            "label": "Running",
            "group_key": "activity",
            "group_label": "Activities",
            "enabled": True,
            "new_30d": 0,
            "mine": False,
        },
    ]
}

SEARCH = {
    "notice": "Public research, not advice.",
    "mode": "sparse_only",
    "index": {"collection": "public_literature", "fallback": "dense-load-failed"},
    "results": list(ITEMS.values()),
}


# --------------------------------------------------------------------------- harness


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    import uvicorn
    from fastapi.responses import FileResponse

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("research-browser")
    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        app = create_app(home, config, owner=True)
        # RESEARCH-13 mounts these; the fallback only serves the files if a route is missing.
        mounted = {getattr(route, "path", None) for route in app.routes}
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
            yield {"base": f"http://127.0.0.1:{port}", "work": work}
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
            "status": STATUS,
            "statusVariants": STATUS_VARIANTS,
            "storage": STORAGE_RESPONSES,
            "topics": TOPICS,
            "search": SEARCH,
            "item": ITEM_DETAIL,
            "recent": {
                "topic_key": "exam:ferritin",
                "notice": ui_store.NOTICE,
                "items": [ITEMS["plain"]],
            },
        },
        "storageReasons": [*STORAGE_REASONS, "research-off"],
    }
    path = work / f"config-{width}-{scheme}-{time.monotonic_ns()}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    # A fixed program and a temporary file argument; nothing comes from the network.
    completed = subprocess.run(
        ["node", str(work / "driver.mjs"), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
    result = json.loads(lines[-1])
    if log_dir:
        (Path(log_dir) / f"research-{width}-{scheme}.json").write_text(
            json.dumps(result, indent=1), encoding="utf-8"
        )
    assert "error" not in result, result["error"]
    return result


# --------------------------------------------------------------------------- tests

VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
# Only the intentional 503 answers of the status cases may reach the console.
EXPECTED_CONSOLE = ("status of 503",)


@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=[f"{w}-{s}" for w, s in VIEWS])
def test_research_page_labels_status_and_setup_states(harness, width, scheme):
    r = run_driver(harness, width, scheme)

    # Theme, CSP and quiet console.
    assert r["theme"] == scheme
    assert all(doc["csp"] and "script-src 'self'" in doc["csp"][0] for doc in r["documents"]), r[
        "documents"
    ]
    errors = [
        entry for entry in r["console"] if not any(text in entry for text in EXPECTED_CONSOLE)
    ]
    assert errors == [], errors
    assert r["pageErrors"] == [] and r["external"] == [] and r["csp"] == []
    assert r["hints"] == {"search": SEARCH_HINT}

    # Status card: Ask AI's own setting, and the job key's credit labelled with its time.
    facts = r["statusFacts"]
    assert facts["AI summaries"] == "On in the daily update"
    assert facts["Ask AI"] == "Switched on"
    # N4: the daily questions cap covers Ask AI, the chat and nutrition requests.
    assert "Questions today (Ask AI, chat and nutrition)" in facts and "Ask AI today" not in facts
    assert facts["Credit left on the daily update’s key"].startswith(
        "$8.00, as checked by the daily update on 11 Dec 2026"
    )
    assert "OpenRouter credit left" not in facts
    # This status has no `chat` object (an older dashboard): the chat panel says so calmly.
    assert facts["Research chat"] == "Not reported"
    assert r["chat"] == {"text": CHAT_MISSING, "isOff": True, "composeHidden": True}
    assert r["recentTopic"].startswith("The newest journal articles indexed for this topic")
    assert r["recentRows"] == 1

    # No horizontal overflow in any state.
    assert {name: value for name, value in r["overflow"].items() if value > 0} == {}

    # Search: the request follows search.parse_filters, the text stays text.
    assert r["searchBodies"] == [
        {"q": "iron and fatigue", "filters": {"topics": ["exam:ferritin"]}}
    ]
    search = r["search"]
    assert search["xss"] is None and search["images"] == 0
    assert search["titles"][0] == XSS_TITLE
    assert search["mode"].startswith("Keyword search only.")
    badges = search["badges"]
    assert badges[0] == [
        "Corrected",
        "Journal flagged as possibly hijacked (OpenAlex)",
        "Not curated",
    ]
    assert badges[1] == ["Preprint: not peer reviewed", "Not curated"]
    assert badges[2] == [ask.TRIAL_LABEL, "Not curated"]
    assert badges[3] == [ask.CONCERN_LABEL, "Animal study", "Not curated"]
    assert badges[4] == ["Not curated"]
    assert all("Not reviewed" not in row for row in badges)
    # Review F14: every label has the server's hint, on the badge and in the key.
    shown = {label for row in badges for label in row}
    assert search["badgeTitles"] == {label: ask.LABEL_HINTS[label] for label in shown}
    key = search["labelKey"]
    for label in shown:
        assert ask.LABEL_HINTS[label] in key, label
    # The collapsed summary: its heading, the caution labels beside it, and the row note.
    assert search["summaryHead"] == (
        SUMMARY_HEADING + " Corrected Journal flagged as possibly hijacked (OpenAlex)"
    )
    assert search["summaryInline"] == [
        "Corrected",
        "Journal flagged as possibly hijacked (OpenAlex)",
    ]
    assert search["summaryNote"] == (
        f"Written by {SUMMARY_MODEL} on 10 Dec 2026 from the abstract only. It may be wrong or "
        f"leave things out. {ROW_TAIL}"
    )
    assert search["rejectedRow"] == "AI summary unavailable. Open the paper to read its abstract."

    # Item view: labels from ai_summary, design disagreement, badges beside the heading.
    item = r["item"]
    assert item["focus"] == "item-title"
    assert item["summaryHeading"] == SUMMARY_HEADING
    assert item["summaryBadges"] == ["Corrected", "Journal flagged as possibly hijacked (OpenAlex)"]
    label = PASSED_SUMMARY["label"]
    assert item["summaryNote"] == label[len(SUMMARY_HEADING) :].strip()
    assert item["machineHeading"] == ai_summary.extracted_label("abstract")
    assert item["design"] == "unclear" + ai_summary.DESIGN_DISAGREES_NOTE
    assert item["indexedType"] == "Indexed by PubMed as systematic review"
    assert item["hints"] == [
        f"{label}: {ask.LABEL_HINTS[label]}"
        for label in (ask.CORRECTED_LABEL, ask.JOURNAL_FLAG_LABEL, ask.NOT_CURATED_LABEL)
    ]
    assert "not reviewed" not in item["text"].lower()
    # Abstract parts are `{section_label, body}`; a part without a label has none.
    assert item["abstract"] == [
        "Background. Synthetic abstract background sentence.",
        "Synthetic abstract paragraph without a label.",
    ]
    # The status history has no date (`at: null`), so none is shown.
    assert item["history"] == ["Corrected · reported by crossref, pubmed"]

    # The status card still reports the AI switch for questions and its key.
    assert r["variants"]["ask-off"]["askFact"] == "Switched off"
    assert r["variants"]["ask-no-key"]["askFact"] == "Switched on, but no OpenRouter key for Ask AI"

    # Each research 503 reason: the calm set-up view for three, a short message for the rest.
    setup = r["setup"]
    titles = {
        routes.NOT_CONFIGURED: "Research is not set up yet",
        routes.CONFIG_INVALID: "Research settings could not be read",
        routes.DISABLED: "Research is turned off",
        "research-off": "Research is turned off",
    }
    for reason, title in titles.items():
        seen = setup[reason]
        assert seen["setupHidden"] is False and seen["layoutHidden"] is True, (reason, seen)
        assert seen["title"] == title and seen["error"] == "", (reason, seen)
        assert "Nothing" in seen["text"], (reason, seen)
    messages = {}
    for reason in set(STORAGE_REASONS) - SETUP_REASONS:
        seen = setup[reason]
        assert seen["setupHidden"] is True and seen["layoutHidden"] is True, (reason, seen)
        assert seen["error"] and seen["retryHidden"] is False, (reason, seen)
        messages[reason] = seen["error"]
    assert len(set(messages.values())) == len(messages), messages
    assert "starting" in messages[routes.STARTING]
    assert "migrate apply --schema research" in messages[routes.SCHEMA_BEHIND]


# --------------------------------------------------------------------------- driver

DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const data = config.data
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], external: [], documents: [], overflow: {}, searchBodies: [], chatRequests: 0, variants: {}, setup: {} }
const state = { status: "ok" }

try {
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
    const json = (status, body) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) })
    if (path === "/status") {
      if (state.status === "ok") return json(200, data.status)
      if (data.statusVariants[state.status]) return json(200, data.statusVariants[state.status])
      const stored = data.storage[state.status]
      return route.fulfill({ status: stored.status, headers: stored.headers, body: stored.raw })
    }
    if (path === "/topics") return json(200, data.topics)
    // RESEARCH-LIVE: the library panel's counts, idle (test_research_library_browser.py).
    if (path === "/library") return json(200, { enabled: true, current_run: null, last_run: null })
    if (/^\/topics\/[^/]+\/recent$/.test(path)) return json(200, data.recent)
    if (path === "/search" && request.method() === "POST") {
      out.searchBodies.push(JSON.parse(request.postData()))
      return json(200, data.search)
    }
    if (path === "/chat" || path === "/ask") {
      out.chatRequests += 1
      return json(403, { research: "chat_off" })
    }
    if (/^\/items\/[^/]+$/.test(path)) return json(200, data.item)
    return json(404, { detail: "Not found" })
  })
  await context.addInitScript(() => {
    window.__csp = []
    document.addEventListener("securitypolicyviolation", (event) => {
      window.__csp.push({ blocked: event.blockedURI, directive: event.effectiveDirective })
    })
  })
  const page = await context.newPage()
  page.on("console", (message) => { if (message.type() === "error") out.console.push(message.text()) })
  page.on("pageerror", (error) => out.pageErrors.push(String(error)))
  page.on("response", async (response) => {
    if (response.request().resourceType() !== "document") return
    const headers = await response.headersArray()
    out.documents.push({ url: response.url(), csp: headers.filter((h) => h.name.toLowerCase() === "content-security-policy").map((h) => h.value) })
  })
  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    if (config.screenshots) {
      await page.screenshot({
        path: join(config.screenshots, `research-${config.width}-${config.scheme}-${name}.png`),
        fullPage: true, style: ".health-skip-link{display:none!important}",
      })
      const panel = name.startsWith("item") ? "#item-view" : name === "results" ? "#results-panel"
        : name.startsWith("status-") ? "#research-content" : "#chat-panel"
      await page.locator(panel).screenshot({
        path: join(config.screenshots, `research-${config.width}-${config.scheme}-${name}-panel.png`),
        style: ".health-skip-link{display:none!important}",
      })
    }
  }
  const textOf = (selector) => page.evaluate((s) => document.querySelector(s)?.textContent.trim() ?? null, selector)
  const focusId = () => page.evaluate(() => document.activeElement?.id ?? null)

  await page.goto(`${base.origin}/research`)
  await page.waitForSelector("#research-layout:not([hidden])")
  await page.waitForSelector("#filter-topic option[value='exam:ferritin']", { state: "attached" })
  out.theme = await page.evaluate(() => document.documentElement.dataset.theme)
  out.hints = { search: await textOf("#search-q-hint") }
  out.chat = await page.evaluate(() => ({
    text: document.querySelector("#chat-unavailable").textContent,
    isOff: document.querySelector("#chat-unavailable").classList.contains("is-off"),
    composeHidden: document.querySelector("#chat-compose").hidden,
  }))
  out.statusFacts = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll("#status-spend > div")]
    .map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])))
  await overflow("loaded")

  // ----- Recent articles for a topic
  await page.click("#topic-groups details:has(button[data-topic='exam:ferritin']) > summary")
  await page.click("button[data-topic='exam:ferritin']")
  await page.waitForSelector("#recent > li")
  out.recentTopic = await textOf("#recent-topic")
  out.recentRows = await page.evaluate(() => document.querySelectorAll("#recent > li").length)

  // ----- Search
  await page.fill("#search-q", "iron and fatigue")
  await page.selectOption("#filter-topic", "exam:ferritin")
  await page.click("#search-submit")
  await page.waitForSelector("#results > li")
  await page.click("#results > li:first-child details.ai-summary > summary")
  out.search = await page.evaluate(() => {
    const rows = [...document.querySelectorAll("#results > li")]
    const first = rows[0]
    const titles = {}
    for (const li of document.querySelectorAll("#results .badges li")) if (li.title) titles[li.textContent] = li.title
    return {
      xss: window.__xss ?? null,
      images: document.querySelectorAll("#results img, #results script").length,
      titles: rows.map((row) => row.querySelector(".item-open").textContent),
      mode: document.querySelector("#results-mode").textContent,
      badges: rows.map((row) => [...row.querySelectorAll(":scope > .badges li")].map((li) => li.textContent)),
      badgeTitles: titles,
      labelKey: document.querySelector("#results-key").textContent,
      summaryHead: first.querySelector("details.ai-summary > summary").textContent,
      summaryInline: [...first.querySelectorAll("details.ai-summary > summary .badge-inline")].map((n) => n.textContent),
      summaryNote: first.querySelector("details.ai-summary .ai-label").textContent,
      rejectedRow: rows[1].querySelector(".unavailable")?.textContent ?? null,
    }
  })
  await overflow("results")

  // ----- Item view
  await page.click("#results > li:first-child .item-open")
  await page.waitForSelector("#item-body .fact-columns")
  out.item = await page.evaluate(() => {
    const body = document.querySelector("#item-body")
    const head = body.querySelector(".summary-head")
    const machine = body.querySelector(".fact-box.machine")
    const design = [...machine.querySelectorAll(".facts > div")].find((row) => row.querySelector("dt").textContent === "Design")
    const indexed = [...body.querySelectorAll(".fact-box:not(.machine) .facts > div")].find((row) => row.querySelector("dt").textContent === "Study type")
    return {
      focus: document.activeElement?.id ?? null,
      summaryHeading: head.querySelector("h3").textContent,
      summaryBadges: [...head.querySelectorAll(".badges li")].map((li) => li.textContent),
      summaryNote: body.querySelector(".ai-block .ai-label").textContent,
      machineHeading: machine.querySelector("h3").textContent,
      design: design.querySelector("dd").textContent,
      indexedType: indexed.querySelector("dd").textContent,
      hints: [...body.querySelectorAll(".badge-hints p")].map((p) => p.textContent),
      abstract: [...body.querySelectorAll(".abstract p")].map((p) => p.textContent),
      history: [...body.querySelectorAll(".history li")].map((li) => li.textContent),
      text: body.textContent,
    }
  })
  await overflow("item")
  await page.click("#item-back")
  await page.waitForSelector("#results-panel:not([hidden])")

  // ----- The status card's Ask AI settings: switched off (the default), or on without its key
  const reload = async () => {
    await page.goto("about:blank")
    await page.goto(`${base.origin}/research`)
    await page.waitForFunction(() => document.querySelector("#page-status").textContent === "")
  }
  for (const name of ["ask-off", "ask-no-key"]) {
    state.status = name
    await reload()
    await page.waitForSelector("#research-layout:not([hidden])")
    out.variants[name] = await page.evaluate(() => {
      const row = [...document.querySelectorAll("#status-spend > div")].find((div) => div.querySelector("dt").textContent === "Ask AI")
      return { askFact: row?.querySelector("dd").textContent ?? null }
    })
    await overflow("status-" + name)
  }

  // ----- Each research 503 reason, and research switched off
  for (const reason of config.storageReasons) {
    state.status = reason
    await reload()
    out.setup[reason] = await page.evaluate(() => ({
      setupHidden: document.querySelector("#setup-panel").hidden,
      layoutHidden: document.querySelector("#research-layout").hidden,
      title: document.querySelector("#setup-title").textContent,
      text: document.querySelector("#setup-text").textContent,
      error: document.querySelector("#page-error").textContent,
      retryHidden: document.querySelector("#page-retry").hidden,
    }))
    await overflow("status-" + reason)
  }
  out.csp = await page.evaluate(() => window.__csp)
  await context.close()
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
