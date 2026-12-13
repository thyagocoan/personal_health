"""RESEARCH-13: the research page in a browser against the real routes and a synthetic research
database (the variant of tests/integration/test_research_browser.py, which mocks the routes).

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q --postgres --qdrant
tests/integration/research/test_research_browser_live.py``. Needs Node and Playwright under
``src/web/node_modules`` with Chromium, a disposable PostgreSQL and a disposable Qdrant.

The owner app comes from ``create_app(home, config, owner=True)`` on an ephemeral loopback port
(``api.local_sync.LOCAL_PORT`` patched), with the research routes mounted as in production. The
profile's ``research-ui.json`` points at the disposable database (as ``phi_research_ui``) and
Qdrant (read-only key). ``routes.RUNTIME_FACTORY`` injects the word-hashing embedder and a fake
OpenRouter transport with a canary key. The browser may reach only the app's origin; every
other request is aborted and recorded. Nothing contacts ports 3110, 8743 or 8745.

QA-FINAL-1: the Ask AI panel was replaced by the research chat (CHAT-05, ``research_chat.js``),
so the questions now go through the chat panel (``#chat-*``) and ``/v1/research/chat``, with
the chat switched on in ``research-ui.json`` and the ``ChatRouter`` stand-in of
``test_routes`` as the transport.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_index import FAKE, NOW, job, qdrant_clients, seed
from test_routes import CANARY, ChatRouter, fill, query, write_profile

from api.research import ask, index, routes

CHECKOUT = Path(__file__).resolve().parents[3]
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.qdrant,
    pytest.mark.skipif(
        os.environ.get(OPT_IN) != "1", reason=f"browser tests run only with {OPT_IN}=1"
    ),
    pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed"),
    pytest.mark.skipif(not PLAYWRIGHT.is_dir(), reason="Playwright is not installed in src/web"),
]

SEARCH = "ferritin cut-off to diagnose iron deficiency"
GENERAL = "What do studies report about serum ferritin and iron deficiency?"
PERSONAL = "Is my ferritin too low?"
PRESEND = "my ferritin was 23 ng/mL on 4 March 2025"


@pytest.fixture
def qdrant(qdrant_server):
    yield from qdrant_clients(qdrant_server)


@pytest.fixture
def live(research_db, qdrant, tmp_path, monkeypatch):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    ids = seed(research_db)
    assert index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW).run()
    items = fill(research_db, ids)
    home = tmp_path / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    write_profile(tmp_path, research_db, qdrant, chat={"enabled": True})
    router = ChatRouter()
    monkeypatch.setattr(
        routes,
        "RUNTIME_FACTORY",
        lambda profile: routes.ResearchRuntime(
            profile, embedder=FAKE, model_transport=router, now=lambda: NOW
        ),
    )
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}
    monkeypatch.setattr(local_sync, "LOCAL_PORT", port)
    app = create_app(home, config, owner=True)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    (tmp_path / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    try:
        yield {
            "base": f"http://127.0.0.1:{port}",
            "work": tmp_path,
            "db": research_db,
            "items": items,
            "router": router,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def run_driver(live: dict, width: int) -> dict:
    config = {
        "base": live["base"],
        "packageJson": str(WEB_PACKAGE),
        "width": width,
        "search": SEARCH,
        "general": GENERAL,
        "personal": PERSONAL,
        "presend": PRESEND,
    }
    path = live["work"] / f"config-{width}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(live["work"] / "driver.mjs"), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
    result = json.loads(lines[-1])
    assert "error" not in result, result["error"]
    return result


@pytest.mark.parametrize("width", [320, 1280])
def test_the_page_searches_marks_and_asks_through_the_real_routes(live, width):
    r = run_driver(live, width)
    router = live["router"]

    assert r["pageErrors"] == [] and r["external"] == [] and r["csp"] == []
    assert all("status of 422" in entry for entry in r["console"]), r["console"]
    assert {name: value for name, value in r["overflow"].items() if value > 0} == {}
    assert all(doc["csp"] and "script-src 'self'" in doc["csp"][0] for doc in r["documents"])

    # Status and topics come from the database.
    assert (
        r["statusLine"].startswith("Updated") and "some sources did not update" in r["statusLine"]
    )
    assert "the OpenRouter account has no credit left" in r["statusWarning"]
    # The job key's figure from the last run's key check; the fixture records no time.
    assert r["creditLeft"] == "$7.50, as checked by the last daily update (time not reported)"
    assert r["askFact"].startswith("Switched on")
    assert r["chatFact"].startswith("Switched on"), r["chatFact"]
    assert r["chatUnavailableHidden"] is True and r["chatComposeHidden"] is False
    assert r["topicOptions"] > 1

    # Search: hybrid over the read-only Qdrant key, the AI summary label on the first row.
    assert r["results"] >= 1 and r["mode"] == ""
    assert any(title for title in r["titles"])
    assert "STALE VERSION TEXT" not in r["resultsText"]

    # Item view: the stored abstract parts and the source's attribution.
    assert "Synthetic background sentence." in r["itemText"]
    assert "Synthetic" in r["itemCredit"]

    # Save: the PUT reached the database as the UI role.
    assert r["saved"] == "true"
    rows = query(live["db"], "SELECT mark FROM research.owner_mark")
    assert ("saved",) in rows

    # Chat, turn 1: a general question runs the three steps through the fake transport and
    # the answer is drawn with its AI label, sentences and citations.
    general = r["turns"][0]
    assert general["state"] == "answered", general
    assert general["sentences"] and general["cited"], general
    assert general["labels"], general

    # Turn 2: a personal question is refused by the server and nothing more is sent.
    personal = r["turns"][1]
    assert personal["state"] == "personal_question", personal
    assert personal["heading"] == "Not answered: a question about one person's health"
    assert personal["body"] == ask.REFUSAL_TEXT
    assert personal["sentences"] == [] and personal["cited"] == []

    # The pre-send check on the server blocks the value and the date; no text is echoed and
    # no turn is added.
    assert r["presend"]["error"] == ask.PRESEND_MESSAGE
    assert r["presend"]["reasons"] and "23 ng/mL" not in r["presend"]["reasonsText"]
    assert r["presend"]["turns"] == 2
    # Only turn 1 reached the transport: its three steps, nothing from turn 2 or the blocked one.
    assert router.names() == ["chat_expand", "chat_rerank", "chat_answer"]
    questions = json.dumps(router.bodies)
    assert PERSONAL not in questions and "23 ng/mL" not in questions
    rows = query(
        live["db"], "SELECT count(*) FROM research.model_request WHERE feature LIKE 'chat_%%'"
    )
    assert rows == [(3,)]
    assert CANARY not in json.dumps(r)


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], external: [], documents: [], overflow: {} }
try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", async (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin) {
      out.external.push(route.request().url())
      return route.abort()
    }
    return route.continue()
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
    out.documents.push({ csp: headers.filter((h) => h.name.toLowerCase() === "content-security-policy").map((h) => h.value) })
  })
  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  }
  const textOf = (selector) => page.evaluate((s) => document.querySelector(s)?.textContent.trim() ?? null, selector)

  await page.goto(`${base.origin}/research`)
  await page.waitForSelector("#research-layout:not([hidden])")
  await page.waitForSelector("#filter-topic option[value='exam:ferritin']", { state: "attached" })
  out.statusLine = await textOf("#research-status-line")
  out.statusWarning = await textOf("#status-warning")
  const fact = (term) => page.evaluate((t) => {
    const row = [...document.querySelectorAll("#status-spend > div")].find((div) => div.querySelector("dt")?.textContent === t)
    return row?.querySelector("dd")?.textContent ?? null
  }, term)
  out.creditLeft = await fact("Credit left on the daily update’s key")
  out.askFact = await fact("Ask AI")
  out.chatFact = await fact("Research chat")
  await page.waitForFunction(() => !document.querySelector("#chat-compose").hidden || document.querySelector("#chat-unavailable").textContent !== "Loading the research chat…")
  out.chatUnavailableHidden = await page.evaluate(() => document.querySelector("#chat-unavailable").hidden)
  out.chatComposeHidden = await page.evaluate(() => document.querySelector("#chat-compose").hidden)
  out.topicOptions = await page.evaluate(() => document.querySelectorAll("#filter-topic option").length)
  await overflow("loaded")

  await page.fill("#search-q", config.search)
  await page.click("#search-submit")
  await page.waitForSelector("#results > li")
  Object.assign(out, await page.evaluate(() => ({
    results: document.querySelectorAll("#results > li").length,
    titles: [...document.querySelectorAll("#results .item-open")].map((n) => n.textContent),
    mode: document.querySelector("#results-mode")?.textContent.trim() ?? "",
    resultsText: document.querySelector("#results").textContent,
  })))
  await overflow("results")

  await page.click("#results > li:first-child .item-open")
  await page.waitForSelector("#item-body .fact-columns")
  out.itemText = await textOf("#item-body")
  out.itemCredit = await page.evaluate(() => {
    const row = [...document.querySelectorAll("#item-body .facts > div")].find((div) => div.querySelector("dt")?.textContent === "Credit")
    return row?.querySelector("dd")?.textContent ?? ""
  })
  await overflow("item")
  await page.click("#item-back")
  await page.waitForSelector("#results-panel:not([hidden])")

  const save = "#results > li:first-child button[data-mark='saved']"
  await page.click(save)
  await page.waitForFunction((s) => document.querySelector(s)?.getAttribute("aria-pressed") === "true" && !document.querySelector(s)?.hasAttribute("aria-busy"), save)
  out.saved = await page.getAttribute(save, "aria-pressed")

  const turnCount = () => page.evaluate(() => document.querySelectorAll("#chat-log > li").length)
  const review = async (q) => {
    await page.fill("#chat-q", q)
    await page.click("#chat-check")
    await page.waitForSelector("#chat-review:not([hidden])")
  }
  const turn = async (q) => {
    await review(q)
    const before = await turnCount()
    await page.click("#chat-send")
    await page.waitForFunction((n) => document.querySelectorAll("#chat-log > li").length > n, before, { timeout: 60000 })
    await page.waitForFunction(() => document.querySelector("#chat-status").textContent.includes("finished"), null, { timeout: 60000 })
  }
  await turn(config.general)
  await overflow("chat-answered")
  await turn(config.personal)
  await overflow("chat-refused")
  await review(config.presend)
  await page.click("#chat-send")
  await page.waitForFunction(() => document.querySelector("#chat-error").textContent.length > 0)
  out.presend = await page.evaluate(() => ({
    reasons: [...document.querySelectorAll("#chat-check-list li")].map((li) => li.textContent),
    reasonsText: document.querySelector("#chat-check-list").textContent,
    error: document.querySelector("#chat-error").textContent,
    turns: document.querySelectorAll("#chat-log > li").length,
  }))
  await overflow("presend")
  out.turns = await page.evaluate(() => [...document.querySelectorAll("#chat-log > li")].map((li) => {
    const answer = li.querySelector(".chat-answer")
    return {
      state: li.dataset.state,
      heading: answer?.querySelector(".chat-answer-title")?.textContent ?? null,
      body: answer?.querySelector(".chat-answer-body")?.textContent ?? null,
      labels: [...(answer?.querySelectorAll(":scope > .ai-label") ?? [])].map((p) => p.textContent),
      sentences: [...(answer?.querySelectorAll(".chat-sentence") ?? [])].map((p) => p.textContent),
      cited: [...(answer?.querySelectorAll(".citations > li .item-open") ?? [])].map((b) => b.textContent),
    }
  }))
  out.csp = await page.evaluate(() => window.__csp)
  await context.close()
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
