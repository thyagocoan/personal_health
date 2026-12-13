"""RESEARCH-LIBRARY-LIST: the Research page's Library list tab in a browser, against the real
routes and a synthetic research database.

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q --postgres
tests/integration/research/test_research_library_list_browser.py``. Needs Node and Playwright
under ``src/web/node_modules`` with Chromium and a disposable PostgreSQL. No Qdrant is configured
and no AI key is written, so the page makes no index or model request.

The owner app comes from ``create_app(home, config, owner=True)`` on an ephemeral loopback port
(``api.local_sync.LOCAL_PORT`` patched), with the research routes mounted as in production. The
browser may reach only the app's origin; every other request is aborted and recorded. Nothing
contacts ports 3110, 8743 or 8745.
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
from test_index import NOW, seed
from test_library_list import fill_large, raw_rows, shape, write_profile

from api.research import routes

CHECKOUT = Path(__file__).resolve().parents[3]
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
EXTRA = 15  # synthetic articles on top of the 50-record corpus, so a second page exists

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get(OPT_IN) != "1", reason=f"browser tests run only with {OPT_IN}=1"
    ),
    pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed"),
    pytest.mark.skipif(not PLAYWRIGHT.is_dir(), reason="Playwright is not installed in src/web"),
]


@pytest.fixture
def live(research_db, tmp_path, monkeypatch):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    marks = shape(research_db, seed(research_db))
    fill_large(research_db, EXTRA)
    with research_db.connect() as admin:  # RESEARCH-LIBRARY-DETAILS: two papers read already
        admin.execute(
            "UPDATE research.item SET authors = '{Fixture A,Sample B}', details_at = %s,"
            " details_state = 'found'"
            " WHERE item_id = %s", (NOW, marks.first))  # fmt: skip
        admin.execute(
            "UPDATE research.item SET sponsor = 'Synthetic Sponsor', details_at = %s,"
            " details_state = 'found'"
            " WHERE nct_id = (SELECT min(nct_id) FROM research.item WHERE kind = 'trial')",
            (NOW,),
        )
        # One the source did not return, and one whose record lists no authors.
        admin.execute(
            "UPDATE research.item SET details_state = 'not_found', details_tries = 1"
            " WHERE item_id = %s", (marks.second,))  # fmt: skip
        admin.execute(
            "UPDATE research.item SET details_state = 'none_listed', details_at = %s"
            " WHERE item_id = %s", (NOW, marks.saved))  # fmt: skip
    home = tmp_path / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    write_profile(tmp_path, research_db)
    monkeypatch.setattr(
        routes, "RUNTIME_FACTORY", lambda profile: routes.ResearchRuntime(profile, now=lambda: NOW)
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
        yield {"base": f"http://127.0.0.1:{port}", "work": tmp_path, "db": research_db,
               "marks": marks}  # fmt: skip
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def run_driver(live: dict, width: int) -> dict:
    config = {"base": live["base"], "packageJson": str(WEB_PACKAGE), "width": width}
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
def test_the_library_list_tab_lists_filters_pages_and_opens_papers(live, width):
    r = run_driver(live, width)
    raw = raw_rows(live["db"])
    total = len(raw)
    assert total == 50 + EXTRA

    assert r["pageErrors"] == [] and r["external"] == [] and r["csp"] == []
    # The one console error is the stubbed 503 of the timeout check below.
    assert r["console"] == [
        "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    ], r["console"]
    assert {name: value for name, value in r["overflow"].items() if value > 0} == {}
    assert all(doc["csp"] and "script-src 'self'" in doc["csp"][0] for doc in r["documents"])

    # #library in the address opens the tab; the first page and the totals come from the DB.
    assert r["selected"] == "true" and r["searchHidden"] is True
    assert r["firstRows"] == 50 and r["moreVisible"] is True
    assert r["count"] == f"{total} papers match these filters."
    assert r["status"] == f"Showing 50 of {total} papers."
    assert r["stageTerms"] == ["Downloaded", "Licence check", "Text chunks",
                               "Vectors for meaning search", "AI summary", "Searchable"]  # fmt: skip
    # A zero is shown as 0, never as a blank or "Not recorded".
    assert any(line.startswith("0 ") for line in r["stageLines"])
    assert "Not recorded" not in " ".join(r["stageLines"]) and "Unknown" not in r["tableText"]

    # Rows of both pages: labels, pills, source links, missing values as text, processing lines.
    assert "Preprint: not peer reviewed" in r["labels"]
    assert "Retracted" in r["labels"] and "Withdrawn" in r["labels"]
    assert "Hidden by you" in r["labels"] and "Not curated" not in r["labels"]
    assert "Journal article" in r["pills"] and "PubMed" in r["pills"]
    assert "ClinicalTrials.gov" in r["pills"]
    assert any(link.startswith("https://pubmed.ncbi.nlm.nih.gov/") for link in r["links"])
    # Not asked yet, not returned by the source, and returned with none listed look different.
    assert "No date" in r["missing"] and "Not recorded" in r["missing"]
    assert "Not found at the source" in r["missing"] and "No authors listed" in r["missing"]
    assert (
        "Fixture A et al." in r["responsible"] and "Sponsor: Synthetic Sponsor" in r["responsible"]
    )
    assert any(line.startswith("AI summary written") for line in r["chips"])
    assert any(line.startswith("Not searchable: hidden by you") for line in r["chips"])
    assert any(line.startswith("Vectorised: ") and " of " in line for line in r["chips"])
    assert r["labelKey"] is True

    # Narrow screens show one card per paper; wide ones the table.
    assert r["cellDisplay"] == ("block" if width == 320 else "table-cell")

    # Load more: the second page was appended and focus moved to its first paper.
    more = r["afterMore"]
    assert (more["rows"], more["moreHidden"]) == (total, True)
    assert more["status"] == f"Showing {total} of {total} papers."
    assert more["focus"] == more["firstNew"] != "missing"

    # Filters: trial registrations only; the totals follow.
    trials = sum(1 for row in raw.values() if row["kind"] == "trial")
    assert r["trialRows"] == trials and r["trialCount"] == f"{trials} papers match these filters."
    assert r["badYear"] == ("Enter dates and years between 1900 and 2100, with the first no later "
                            "than the second.")  # fmt: skip

    # A stage filter past the server's time limit says so and offers to try again.
    assert r["timeout"]["error"].startswith("Listing papers with these filters took too long.")
    assert r["timeout"]["retry"] is True

    # A title opens the item view in place of the list; Back returns to the same title.
    assert r["item"]["listHidden"] is True and r["item"]["back"] == "Back to the library list"
    assert r["item"]["title"] == r["item"]["opened"]
    assert r["item"]["returned"] is True and r["item"]["listShown"] is True

    # The Search tab still works and keeps its own panel.
    assert r["searchTab"] == {"searchShown": True, "libraryHidden": True, "hash": "#search"}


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
  const rows = () => page.evaluate(() => document.querySelectorAll("#catalogue-rows > tr").length)

  await page.goto(`${base.origin}/research#library`)
  await page.waitForSelector("#research-tabs:not([hidden])")
  await page.waitForSelector("#catalogue-rows > tr")
  await page.waitForFunction(() => document.querySelector("#catalogue-status").textContent.startsWith("Showing"))
  out.selected = await page.getAttribute("#tab-library", "aria-selected")
  out.searchHidden = await page.evaluate(() => document.querySelector("#panel-search").hidden)
  out.firstRows = await rows()
  out.moreVisible = await page.isVisible("#catalogue-more")
  out.count = await textOf("#catalogue-count")
  out.status = await textOf("#catalogue-status")
  const collect = () => page.evaluate(() => {
    const all = (selector) => [...document.querySelectorAll(selector)].map((n) => n.textContent.trim())
    return {
      stageTerms: all("#catalogue-stage-totals dt"),
      stageLines: all("#catalogue-stage-totals li"),
      labels: [...new Set(all("#catalogue-rows .badges li"))],
      pills: [...new Set(all("#catalogue-rows .pills li"))],
      links: [...document.querySelectorAll("#catalogue-rows .source-links a")].map((a) => a.href),
      missing: [...new Set(all("#catalogue-rows .missing"))],
      responsible: [...new Set(all("#catalogue-rows .responsible-line"))],
      chips: all("#catalogue-rows .chips li"),
      tableText: document.querySelector("#catalogue-table").textContent,
      labelKey: Boolean(document.querySelector("#catalogue-key details")),
      cellDisplay: getComputedStyle(document.querySelector("#catalogue-rows td")).display,
    }
  })
  await overflow("first page")

  await page.click("#catalogue-more")
  await page.waitForFunction((n) => document.querySelectorAll("#catalogue-rows > tr").length > n, out.firstRows)
  await page.waitForFunction(() => !document.querySelector("#catalogue-rows").hasAttribute("aria-busy"))
  out.afterMore = await page.evaluate(() => ({
    rows: document.querySelectorAll("#catalogue-rows > tr").length,
    moreHidden: document.querySelector("#catalogue-more").hidden,
    status: document.querySelector("#catalogue-status").textContent,
    focus: document.activeElement?.textContent ?? null,
    firstNew: document.querySelectorAll("#catalogue-rows > tr")[50]?.querySelector(".item-open")?.textContent ?? "missing",
  }))
  await overflow("second page")
  Object.assign(out, await collect())

  await page.selectOption("#catalogue-kind", "trial")
  await page.click("#catalogue-apply")
  await page.waitForFunction(() => document.querySelector("#catalogue-count").textContent.includes("papers match") && !document.querySelector("#catalogue-rows").hasAttribute("aria-busy") && document.querySelector("#catalogue-status").textContent.startsWith("Showing"))
  await page.waitForFunction(() => document.querySelectorAll("#catalogue-rows > tr").length < 10)
  out.trialRows = await rows()
  out.trialCount = await textOf("#catalogue-count")
  await page.fill("#catalogue-year-from", "2030")
  await page.fill("#catalogue-year-to", "2020")
  await page.click("#catalogue-apply")
  out.badYear = await textOf("#catalogue-dates-error")
  // A stage filter that takes too long: the server's 503 list_timeout, stubbed here.
  const slowStage = (url) => url.pathname === "/v1/research/library/items" && url.searchParams.has("stage")
  await page.route(slowStage, (route) => route.fulfill({ status: 503, contentType: "application/json",
    body: JSON.stringify({ detail: "Research library list took too long", research: "list_timeout" }) }))
  await page.fill("#catalogue-year-from", "")
  await page.fill("#catalogue-year-to", "")
  await page.selectOption("#catalogue-stage", "searchable:no")
  await page.click("#catalogue-apply")
  await page.waitForFunction(() => document.querySelector("#catalogue-error").textContent.length > 0)
  out.timeout = { error: await textOf("#catalogue-error"), retry: await page.isVisible("#catalogue-retry") }
  await page.unroute(slowStage)
  await page.click("#catalogue-clear")
  await page.waitForFunction(() => document.querySelectorAll("#catalogue-rows > tr").length === 50)

  const opener = "#catalogue-rows > tr:nth-child(2) .item-open"
  const opened = await textOf(opener)
  await page.click(opener)
  await page.waitForSelector("#item-body .fact-columns")
  out.item = await page.evaluate(() => ({
    listHidden: document.querySelector("#catalogue-panel").hidden,
    back: document.querySelector("#item-back").textContent,
    title: document.querySelector("#item-title").textContent,
  }))
  out.item.opened = opened
  await overflow("item")
  await page.click("#item-back")
  out.item.returned = await page.evaluate((s) => document.activeElement === document.querySelector(s), opener)
  out.item.listShown = await page.evaluate(() => !document.querySelector("#catalogue-panel").hidden)

  await page.click("#tab-search")
  out.searchTab = await page.evaluate(() => ({
    searchShown: !document.querySelector("#panel-search").hidden,
    libraryHidden: document.querySelector("#panel-library").hidden,
    hash: location.hash,
  }))
  await overflow("search tab")
  out.csp = await page.evaluate(() => window.__csp)
  await context.close()
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
