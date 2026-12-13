"""RESEARCH-LIVE: the research page's "Research library" panel in a browser, while a synthetic
daily update runs and then finishes.

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_research_library_browser.py``. Needs Node and Playwright under
``src/web/node_modules`` with Chromium. Skipped without the variable.

The harness follows ``test_research_browser.py``: a throwaway profile, the real owner app from
``create_app(home, config, owner=True)`` on an ephemeral loopback port (``LOCAL_PORT`` patched),
so the page gets the real Content-Security-Policy. Playwright answers ``/v1/research/*`` with
SYNTHETIC JSON: ``/library`` steps through a running update (three answers) and then a finished
one, in the shape ``routes.research_library`` sends. Every other host is aborted and recorded.
Nothing contacts ports 3110, 8743 or 8745.

Checked at 320 and 1280 px: the live section, its stage, elapsed time and counts, the update
between polls (every 3 to 5 s), no polling while the page is hidden and an immediate refresh when
it is shown again, the switch to the finished run, idle polling afterwards (none within 6 s),
that zero, "Not recorded" and "Unknown" look different, and no overflow. The page script is
also checked for text-only output and no storage API.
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
from test_research_browser import STATUS, TOPICS

from api.research import run_progress

CHECKOUT = Path(__file__).resolve().parents[2]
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


RATES = ("ms_per_new_item", "ms_per_vector", "ms_per_summary")
BUDGET = 512 * 1024 * 1024


def counts(**values) -> dict[str, int]:
    """Every live key; `summaries_skipped_no_key` left out so it shows "Not recorded", and the
    per-document rates only when given (the job leaves them out until one was measured)."""
    found = {key: values.get(key, 0) for key in run_progress.RUN_PROGRESS_KEYS}
    found.pop("summaries_skipped_no_key")
    found["download_cap_bytes"] = values.get("download_cap_bytes", BUDGET)
    for rate in RATES:
        if rate not in values:
            found.pop(rate)
    return found


TOTALS = {
    "enabled": True,
    "generated_at": "2026-12-13T04:30:00+00:00",
    "totals_at": "2026-12-13T04:30:00+00:00",
    "items": {"total": 1234, "article": 1000, "preprint": 200, "trial": 34, "searchable": 1200,
              "hidden": 0, "retracted": 34},
    "chunks": {"total": 40000, "vectorised": 5000, "waiting": 35000},
    "summaries": {"written": 900, "waiting": 300},
    "used": {"days": 30, "papers_30d": 0, "papers_total": 17, "answers_30d": 0,
             "counted": ["ask_ai", "chat"], "not_counted": ["askme"]},
    "qdrant": {"state": "unavailable", "collection": "public_literature", "points": None},
    "search": {"mode": "full_text", "model": "present"},
}  # fmt: skip


def running(stage: str, elapsed: int, updated: str = "04:30", **values) -> dict:
    return {
        **TOTALS,
        "current_run": {
            "state": "running", "started_at": "2026-12-13T04:25:00+00:00",
            "finished_at": None, "updated_at": f"2026-12-13T{updated}:00+00:00",
            "elapsed_seconds": elapsed, "stage": stage, "counts": counts(**values),
        },
        "last_run": None,
    }  # fmt: skip


LIBRARY = [
    running("sources", 125, requests=40, fetched=120, new_items=12, known_items=100,
            changed_items=8, new_items_cap=50, windows_done=5, windows_total=40,
            download_bytes=3 * 1024 * 1024, ms_per_new_item=2500, enrich_done=40,
            enrich_total=100),
    running("vectors", 250, requests=90, fetched=340, new_items=30, known_items=290,
            changed_items=20, chunks_written=75, vectors_queue=50, vectors_upserted=20,
            new_items_cap=50, vectorise_cap=30, ms_per_new_item=2400, ms_per_vector=80),
    # Counts last written 15 min before `generated_at`, and more vectors than were waiting.
    running("summaries", 300, "04:15", requests=90, fetched=340, new_items=30,
            chunks_written=75, vectors_queue=50, vectors_upserted=60, summaries_queue=40,
            summaries_written=3),
    {
        **TOTALS,
        "current_run": None,
        "last_run": {
            "state": "done", "started_at": "2026-12-13T04:25:00+00:00",
            "finished_at": "2026-12-13T04:35:10+00:00", "updated_at": None,
            "elapsed_seconds": 610, "stage": None,
            "counts": counts(requests=90, fetched=340, new_items=30, chunks_written=75,
                             vectors_queue=50, vectors_upserted=50, summaries_queue=40,
                             summaries_written=38, summaries_rejected=2, failures=1,
                             capped=1, sources_skipped_cap=3, windows_done=37,
                             windows_total=40, download_bytes=BUDGET + 1000,
                             stage_seconds_sources=125, stage_seconds_vectors=20,
                             ms_per_new_item=4167, ms_per_vector=250, ms_per_summary=12000),
        },
    },
]  # fmt: skip


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("research-library-browser")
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


def run_driver(harness: dict, width: int) -> dict:
    work = harness["work"]
    log_dir = os.environ.get(LOG_DIR)
    config = {
        "base": harness["base"],
        "packageJson": str(WEB_PACKAGE),
        "width": width,
        "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
        "data": {"status": STATUS, "topics": TOPICS, "library": LIBRARY},
    }
    path = work / f"config-{width}-{time.monotonic_ns()}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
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
        (Path(log_dir) / f"research-library-{width}.json").write_text(
            json.dumps(result, indent=1), encoding="utf-8"
        )
    assert "error" not in result, result["error"]
    return result


def test_the_page_script_uses_text_only_and_no_storage():
    source = (CHECKOUT / "src" / "api" / "research_ui.js").read_text("utf-8")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "localStorage", "sessionStorage", "indexedDB", "document.cookie"):  # fmt: skip
        assert unsafe not in source, unsafe


@pytest.mark.parametrize("width", [320, 1280])
def test_the_library_panel_follows_a_running_update_and_stops_polling_when_hidden(harness, width):
    r = run_driver(harness, width)
    assert r["console"] == [] and r["pageErrors"] == [] and r["external"] == []
    assert r["csp"] == []
    assert {name: value for name, value in r["overflow"].items() if value > 0} == {}

    first = r["first"]
    assert first["liveHidden"] is False
    assert first["liveTitle"] == "Daily update running now"
    assert first["liveLine"].startswith("Now: Downloading from the public databases · running for")
    assert "2 min 05 s" in first["liveLine"]
    live = first["live"]
    assert live["Downloaded"] == {"text": "120", "kind": "value"}
    assert live["New papers found"] == {"text": "12", "kind": "value"}
    assert live["Retractions flagged"] == {"text": "0", "kind": "value"}  # zero is a count
    assert live["AI summaries skipped, no key"] == {"text": "Not recorded", "kind": "missing"}
    assert live["Vectorised for meaning search"] == {"text": "0", "kind": "value"}
    totals = first["totals"]
    assert totals["Papers"] == {"text": "1,234", "kind": "value"}
    assert totals["Used in answers (30 days)"] == {"text": "0", "kind": "value"}
    assert totals["Used in answers (all time)"] == {"text": "17", "kind": "value"}
    assert totals["Vectors in the search index"] == {
        "text": "Unknown the search index did not answer", "kind": "unknown"
    }  # fmt: skip
    assert totals["Search mode"] == {"text": "Basic text search only", "kind": "value"}
    # RESEARCH-BATCH: the run's limits and per-document times.
    assert live["Papers this run"] == {"text": "12 of 50", "kind": "value"}
    assert live["Source windows"] == {"text": "5 of 40", "kind": "value"}
    assert live["Checking licences and open access"] == {
        "text": "40 of 100 papers", "kind": "value"}  # fmt: skip
    assert live["Skipped"] == {"text": "0", "kind": "value"}
    assert live["Downloaded this run"] == {"text": "3.0 MB of the 512 MB limit", "kind": "value"}
    assert live["Time per paper downloaded"] == {
        "text": "about 2.5 s per paper downloaded", "kind": "value"}  # fmt: skip
    assert live["Time per chunk vectorised"] == {"text": "Not measured yet", "kind": "missing"}
    assert totals["Waiting to be vectorised"] == {"text": "35,000", "kind": "value"}  # no rate
    assert "Time downloading" not in live  # step times are shown for finished runs
    assert first["last"]["Finished"] == {
        "text": "No daily update has finished yet", "kind": "missing"
    }  # fmt: skip
    assert first["status"].startswith("The daily update is running.")

    second = r["second"]
    assert second["liveLine"].startswith("Now: Vectorising text chunks for meaning search")
    assert second["live"]["Downloaded"]["text"] == "340"
    # The vectorise cap (30) bounds the total shown, not the queue (50).
    assert second["live"]["Vectorised for meaning search"]["text"] == "20 of 30"
    assert (
        second["live"]["Time per chunk vectorised"]["text"] == "about 0.08 s per chunk vectorised"
    )
    # 35,000 chunks at 80 ms: about 47 minutes.
    assert second["totals"]["Waiting to be vectorised"]["text"] == (
        "35,000, about 47 min at the last measured rate"
    )
    # Polls while running: every 3 to 5 seconds.
    assert 3000 <= r["gaps"][0] <= 5500, r["gaps"]

    # Hidden: no request at all; shown again: one at once.
    assert r["hidden"]["before"] == r["hidden"]["after"], r["hidden"]
    assert r["resumeMs"] < 1500, r["resumeMs"]

    third = r["third"]
    assert third["liveLine"].startswith("Now: Writing AI summaries")
    assert "No progress reported for 15 min" in third["liveLine"]
    assert "No progress reported" not in first["liveLine"] + second["liveLine"]
    # More written than were waiting: the count alone, never "60 of 50" (review L6).
    assert third["live"]["Vectorised for meaning search"]["text"] == "60"
    assert third["live"]["AI summaries written"]["text"] == "3 of 40"

    done = r["done"]
    assert done["liveHidden"] is True
    assert done["status"] == "The daily update has finished."
    assert done["last"]["Outcome"] == {"text": "Completed", "kind": "value"}
    assert done["last"]["Took"] == {"text": "10 min 10 s", "kind": "value"}
    assert done["last"]["AI summaries written"]["text"] == "38 of 40"
    assert done["last"]["Problems recorded"]["text"] == "1"
    assert done["last"]["Skipped"]["text"] == (
        "3 windows: this run's download limit reached (continues next run)"
    )
    assert done["last"]["Source windows"]["text"] == "37 of 40"
    assert done["last"]["Time downloading"]["text"] == "2 min 05 s"
    assert done["last"]["Time vectorising"]["text"] == "20 s"
    assert done["last"]["Time per AI summary"]["text"] == "about 12 s per AI summary"
    # From the finished run's rate: 35,000 chunks at 0.25 s, about 2.4 h.
    assert done["totals"]["Waiting to be vectorised"]["text"] == (
        "35,000, about 2.4 h at the last measured rate"
    )
    assert done["statusRefreshed"] is True  # the status card is read again after the update
    # Idle afterwards: no new request within 6 seconds.
    assert r["idle"]["before"] == r["idle"]["after"], r["idle"]
    # Only the "Refresh counts" button asks the server to skip its 15 s copy (review L4).
    headers = r["refreshHeaders"]
    assert headers[-1] == "1" and set(headers[:-1]) == {None}, headers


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
const out = { console: [], pageErrors: [], external: [], overflow: {}, gaps: [] }
const libraryTimes = []
const libraryRefresh = []
let statusCalls = 0
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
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
    const json = (body) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) })
    if (path === "/status") { statusCalls += 1; return json(data.status) }
    if (path === "/topics") return json(data.topics)
    if (path === "/library") {
      libraryTimes.push(Date.now())
      libraryRefresh.push(request.headers()["x-research-refresh"] ?? null)
      return json(data.library[Math.min(libraryTimes.length - 1, data.library.length - 1)])
    }
    return route.fulfill({ status: 404, contentType: "application/json", body: "{}" })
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
  const until = async (check, timeout, what) => {
    const deadline = Date.now() + timeout
    while (!check()) {
      if (Date.now() > deadline) throw new Error("timed out waiting for " + what)
      await sleep(50)
    }
  }
  const snapshot = () => page.evaluate(() => {
    const facts = (id) => {
      const found = {}
      for (const row of document.querySelectorAll("#" + id + " > div")) {
        const term = row.querySelector("dt").textContent.trim()
        const detail = row.querySelector("dd")
        const kind = detail.querySelector(".badge-inline") ? "unknown"
          : detail.querySelector(".missing") ? "missing" : "value"
        found[term] = { text: detail.textContent.trim().replace(/\s+/g, " "), kind }
      }
      return found
    }
    return {
      liveHidden: document.querySelector("#library-live").hidden,
      liveTitle: document.querySelector("#library-live-title").textContent.trim(),
      liveLine: document.querySelector("#library-live-line").textContent.trim(),
      live: facts("library-live-facts"),
      totals: facts("library-facts"),
      last: facts("library-last-facts"),
      status: document.querySelector("#library-status").textContent.trim(),
    }
  })
  const setHidden = (hidden) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value })
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value ? "hidden" : "visible" })
    document.dispatchEvent(new Event("visibilitychange"))
  }, hidden)
  const shot = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    if (config.screenshots) {
      await page.locator("#library-panel").screenshot({
        path: join(config.screenshots, `research-library-${config.width}-${name}.png`),
        style: ".health-skip-link{display:none!important}",
      })
    }
  }

  await page.goto(`${base.origin}/research`)
  await page.waitForSelector("#research-layout:not([hidden])")
  await page.waitForSelector("#library-live:not([hidden])")
  await page.waitForFunction(() => document.querySelector("#library-live-facts").children.length > 0)
  out.first = await snapshot()
  await shot("running")

  await until(() => libraryTimes.length >= 2, 7000, "the second poll")
  await page.waitForFunction(() => document.querySelector("#library-live-line").textContent.includes("Vectorising"))
  out.second = await snapshot()
  out.gaps.push(libraryTimes[1] - libraryTimes[0])

  await setHidden(true)
  const before = libraryTimes.length
  await sleep(9000)
  out.hidden = { before, after: libraryTimes.length }
  const shownAt = Date.now()
  await setHidden(false)
  await until(() => libraryTimes.length > before, 3000, "the refresh when shown")
  out.resumeMs = libraryTimes[before] - shownAt
  await page.waitForFunction(() => document.querySelector("#library-live-line").textContent.includes("Writing AI summaries"))
  out.third = await snapshot()

  const statusBefore = statusCalls
  await until(() => libraryTimes.length > before + 1, 7000, "the finished run")
  await page.waitForSelector("#library-live", { state: "hidden" })
  await page.waitForFunction(() => document.querySelector("#library-status").textContent.includes("finished"))
  await sleep(500)
  out.done = await snapshot()
  out.done.statusRefreshed = statusCalls > statusBefore
  await shot("finished")
  const idleBefore = libraryTimes.length
  await sleep(6000)
  out.idle = { before: idleBefore, after: libraryTimes.length }
  await page.click("#library-refresh")
  await until(() => libraryTimes.length > idleBefore, 3000, "the button's request")
  await page.waitForFunction(() => document.querySelector("#library-status").textContent === "Library counts refreshed.")
  out.refreshHeaders = libraryRefresh

  out.csp = await page.evaluate(() => window.__csp)
} catch (error) {
  out.error = String(error?.stack ?? error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
