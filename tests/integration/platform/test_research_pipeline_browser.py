"""PIPELINE-VIEW: the research pipeline picture on the System and Research pages, in a browser.

Opt-in, like the other browser tests: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/platform/test_research_pipeline_browser.py``. Needs Node and Playwright under
``src/web/node_modules`` with Chromium. ``PHI_TEST_BROWSER_LOG`` may name a folder for element
screenshots (light and dark) and the raw observations.

The harness is ``test_system_browser.py``'s: a throwaway profile and the real owner app
(``create_app(home, config, owner=True)``) on an ephemeral loopback port, in container mode over
the unit tests' ``FakeOps``, so both pages get the real Content-Security-Policy. The System
overview and run poll carry one synthetic ``research.daily`` run; the driver swaps its progress
(sources step, then vectors step, then finished) in the answers. ``/v1/research/*`` is answered
with synthetic JSON in the shape ``routes.research_library`` sends. Every other host is aborted
and recorded; nothing contacts ports 3110, 8743 or 8745.

Checked at 320 and 1280 px: the picture is aria-hidden and the text counts beside it are
unchanged; the active step is highlighted and the finished ones carry a check; counts, parts of a
queue and per-item times; a count not reported is not shown as zero; packets flow only into the
active step; horizontal at 1280 px and stacked at 320 px (on the narrow Research side column,
stacked at both); the last finished run's picture on Overview and on Research; no animation at all
with reduced motion; animations paused while the page is hidden; no console error, no CSP
violation and no horizontal overflow.
"""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
for folder in (HERE, CHECKOUT / "tests" / "unit" / "platform", CHECKOUT / "tests" / "integration"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import test_askme_browser as askme_case
import test_research_library_browser as library_case
import test_system_browser as system_case
from test_research_browser import STATUS, TOPICS

from api.platform import jobs

needs_browser = askme_case.needs_browser
LOG_DIR = askme_case.LOG_DIR
VIEWS = (320, 1280)
NOW = system_case.NOW
RUN_ID = 777

# Obviously synthetic counts.
SOURCES = {"phase": "sources.batch", "step": 0, "steps": 4, "counts": {
    "requests": 120, "fetched": 432, "new_items": 123, "windows_done": 12, "windows_total": 40,
    "sources_ok": 12, "sources_failed": 0, "ms_per_new_item": 420}}  # fmt: skip
# RESEARCH-BATCH-2's licence and open-access checks, after the sources step.
ENRICH = {"phase": "sources.enrich", "step": 0, "steps": 4, "counts": {
    **SOURCES["counts"], "windows_done": 40, "enrich_done": 12, "enrich_total": 40}}  # fmt: skip
VECTORS = {"phase": "index.batch", "step": 1, "steps": 4, "counts": {
    "requests": 400, "fetched": 4321, "new_items": 1234, "windows_done": 40, "windows_total": 40,
    "sources_ok": 40, "sources_failed": 0, "chunks_written": 12345, "vectors_queue": 12345,
    "vectors_upserted": 6789, "ms_per_new_item": 420, "ms_per_vector": 80}}  # fmt: skip
FINISHED = {"phase": "run.done", "step": 4, "steps": 4, "counts": {
    **VECTORS["counts"], "vectors_upserted": 12345, "summaries_queue": 100,
    "summaries_written": 0, "ms_per_summary": 2500}}  # fmt: skip


def daily_run() -> dict:
    return {"id": RUN_ID, "kind": "research.daily", "state": "running", "trigger": "run_now",
            "command_id": None, "started_at": (NOW - timedelta(minutes=20)).isoformat(),
            "finished_at": None, "heartbeat_at": NOW.isoformat(), "error_codes": [],
            "exit_code": None, "progress": SOURCES, "log": []}  # fmt: skip


def daily_job(run: dict) -> dict:
    return {"kind": "research.daily", "worker": "research", "web_allowed": True,
            "schedulable": False, "schedule": None, "failing": False,
            "params_schema": system_case.DAILY_SPEC.params_schema(), "last_run": None,
            "active_run": {k: v for k, v in run.items() if k != "log"}}  # fmt: skip


LAST_RUN = {"id": RUN_ID, "kind": "research.daily", "state": "succeeded", "trigger": "run_now",
            "started_at": (NOW - timedelta(minutes=50)).isoformat(),
            "finished_at": (NOW - timedelta(minutes=8)).isoformat(), "error_codes": [],
            "exit_code": 0, "progress": FINISHED}  # fmt: skip

LIBRARY = [
    library_case.running("vectors", 250, **VECTORS["counts"]),
    {**library_case.TOTALS, "current_run": None, "last_run": {
        "state": "done", "started_at": "2026-12-13T04:25:00+00:00",
        "finished_at": "2026-12-13T04:35:10+00:00", "updated_at": None, "elapsed_seconds": 610,
        "stage": None, "counts": library_case.counts(**FINISHED["counts"])}},
]  # fmt: skip


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("pipeline-browser")
    backend = askme_case.AskMeBackend(work)
    ops = system_case.routes_case.FakeOps()
    ops.heartbeats = system_case.heartbeats()
    run = daily_run()
    ops.overview = [daily_job(run)]
    ops.runs = {RUN_ID: run}
    ops.registry = jobs.Registry(
        {**ops.registry.jobs, system_case.DAILY_SPEC.kind: system_case.DAILY_SPEC}
    )
    ctx_dir = work / "system-ctx"
    ctx_dir.mkdir()

    def context_factory(port):
        def default_context(home, storage, *, local_port, root_key):
            return system_case.routes_case.make_context(
                ctx_dir, ops, local_port=local_port, revision=lambda: system_case.REVISION
            )

        return default_context

    patches = [(system_case.system_routes, "default_context", context_factory)]
    for base, _app in askme_case.serve_owner_app(
        work, backend, peer_rule=system_case.edge_rule, patches=patches
    ):
        yield {"base": base, "work": work}


_RESULTS: dict[int, dict] = {}


def run_driver(harness: dict, width: int) -> dict:
    if width not in _RESULTS:
        log_dir = os.environ.get(LOG_DIR)
        config = {
            "base": harness["base"], "packageJson": str(askme_case.WEB_PACKAGE), "width": width,
            "runId": RUN_ID, "scenes": {"sources": SOURCES, "enrich": ENRICH, "vectors": VECTORS},
            "lastRun": LAST_RUN, "library": LIBRARY, "status": STATUS, "topics": TOPICS,
            "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
        }  # fmt: skip
        _RESULTS[width] = askme_case.run_node(harness["work"], DRIVER, config, f"pipeline-{width}")
    return _RESULTS[width]


def _steps(picture: dict) -> dict:
    return {step["key"]: step for step in picture["steps"]}


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_the_pipeline_follows_a_live_run_on_system(harness, width):
    r = run_driver(harness, width)
    assert r["pageErrors"] == [] and r["external"] == [] and r["console"] == [], r
    assert r["csp"] == [] and r["statuses"] == [], r
    assert {name: px for name, px in r["overflow"].items() if px > 0} == {}

    first = r["sources"]
    assert first["hidden"] == "true" and first["mode"] == "live" and first["stage"] == "sources"
    assert first["focusables"] == 0
    assert first["direction"] == ("row" if width == 1280 else "column")
    assert first["tiles"] == ["PubMed", "Europe PMC", "ClinicalTrials.gov", "medRxiv and bioRxiv",
                              "Crossref", "OpenAlex"]  # fmt: skip
    assert first["tileState"] == "active"
    # Packets flow from every source into Download, and nowhere else yet.
    assert first["stubPackets"] == [1] * 6
    steps = _steps(first)
    assert [steps[key]["state"] for key in ("download", "chunks", "vectors", "summaries", "ready")] == [
        "active", "wait", "wait", "wait", "wait"]  # fmt: skip
    assert [steps[key]["packetsIn"] for key in steps] == [3, 0, 0, 0, 0]
    download = steps["download"]
    assert download["now"] and not download["check"]
    assert download["amount"] == "123 new papers" and not download["missing"]
    assert download["sub"] == ["12 of 40 source windows"] and download["meter"] == 0.3
    assert download["rate"] == "0.42 s per paper"
    # Not reported yet is not zero.
    assert steps["chunks"]["amount"] == "Not reported yet" and steps["chunks"]["missing"]
    assert steps["ready"]["amount"] == "Waiting"
    # The text counts beside the picture are unchanged.
    assert first["facts"]["New papers"] == "123" and first["facts"]["Chunks"] == "Not reported yet"
    assert first["animated"] > 0
    assert first["packetAnimation"] == ("rp-flow-x" if width == 1280 else "rp-flow-y")

    # Licence and open-access checks: only the sources asked again flow, still into Download.
    enrich = r["enrich"]
    assert enrich["stage"] == "enrich" and enrich["stubPackets"] == [0, 1, 1, 0, 1, 1]
    assert enrich["tileStates"] == ["done", "active", "active", "done", "active", "active"]
    steps = _steps(enrich)
    assert steps["download"]["state"] == "active" and steps["download"]["packetsIn"] == 3
    assert steps["download"]["sub"] == [
        "40 of 40 source windows",
        "12 of 40 checked for licence and open access",
    ]

    mid = r["vectors"]
    assert (
        mid["stage"] == "vectors" and mid["tileState"] == "done" and mid["stubPackets"] == [0] * 6
    )
    steps = _steps(mid)
    assert [steps[key]["state"] for key in steps] == ["done", "done", "active", "wait", "wait"]
    assert [steps[key]["check"] for key in steps] == [True, True, False, False, False]
    assert [steps[key]["packetsIn"] for key in steps] == [0, 0, 3, 0, 0]
    assert steps["download"]["amount"] == "1,234 new papers"
    assert steps["chunks"]["amount"] == "12,345 chunks"
    assert steps["vectors"]["amount"] == "6,789 vectors" and steps["vectors"]["now"]
    assert steps["vectors"]["sub"] == ["6,789 of 12,345 in the queue"]
    assert steps["vectors"]["rate"] == "0.08 s per vector"
    assert steps["vectors"]["title"] == "Vectorise Qdrant"
    assert steps["summaries"]["amount"] == "Not reported yet"
    assert mid["facts"]["Vectorised"] == "6,789"

    # Hidden page: animations paused; shown again: running.
    assert r["paused"] == {"hidden": True, "shown": False}

    # Finished: Running now goes, Overview shows the last run's picture, all steps checked.
    last = r["finished"]
    assert last["runningHidden"] is True and last["mode"] == "last"
    assert last["heading"] == "Last daily research update"
    assert last["line"] == "Finished · took 42 min"
    steps = _steps(last)
    assert all(step["state"] == "done" and step["check"] for step in steps.values())
    assert sum(step["packetsIn"] for step in steps.values()) == 0 and last["animated"] == 0
    assert steps["summaries"]["amount"] == "0 summaries" and not steps["summaries"]["missing"]
    assert steps["ready"]["amount"] == "Ready"
    assert last["summary"] == ("Download: 1,234 new papers. Split into chunks: 12,345 chunks. "
                               "Vectorise: 12,345 vectors. AI summaries: 0 summaries.")  # fmt: skip
    assert last["link"] == "#job-research-daily"


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_reduced_motion_shows_a_still_picture(harness, width):
    r = run_driver(harness, width)
    still = r["reduced"]
    assert still["stage"] == "sources" and still["packetsShown"] == 0
    assert still["animated"] == 0 and still["ringAnimation"] == "none"
    steps = _steps(still)
    assert (
        steps["download"]["state"] == "active" and steps["download"]["amount"] == "123 new papers"
    )


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_the_research_library_panel_shows_the_live_and_the_last_run(harness, width):
    r = run_driver(harness, width)
    live = r["library"]["live"]
    assert live["mode"] == "live" and live["stage"] == "vectors" and live["hidden"] == "true"
    # The library panel is a narrow side column at 1280 px too: stacked.
    assert live["direction"] == "column"
    steps = _steps(live)
    assert [steps[key]["state"] for key in steps] == ["done", "done", "active", "wait", "wait"]
    assert steps["vectors"]["amount"] == "6,789 vectors"
    # The research counts (zeros included) show 0, a count, never "Not reported yet".
    assert steps["summaries"]["amount"] == "0 summaries"
    assert r["library"]["liveFacts"]["Vectorised for meaning search"] == "6,789 of 12,345"
    assert r["library"]["lastWhileRunning"] is True
    done = r["library"]["last"]
    assert done["mode"] == "last" and done["liveHidden"] is True
    steps = _steps(done)
    assert all(step["state"] == "done" for step in steps.values())
    assert steps["ready"]["amount"] == "Ready" and steps["ready"]["sub"] == [
        "1,200 papers searchable"
    ]
    assert steps["summaries"]["rate"] == "2.5 s per summary"


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], external: [], statuses: [], overflow: {}, csp: [] }
let step = "start"
let scene = "sources"
let finished = false
let libraryCalls = 0
const hide = ".health-skip-link{display:none!important}"

// One picture's observations: mode, stage, layout, tiles and each step.
function readPicture(selector) {
  const root = document.querySelector(selector)
  if (!root) return null
  const plane = root.querySelector(".rp-plane")
  const steps = [...root.querySelectorAll(".rp-step")].map((node) => {
    const link = node.previousElementSibling
    const fill = node.querySelector(".rp-fill")
    return {
      key: node.dataset.step,
      state: node.dataset.state,
      title: node.querySelector(".rp-title").textContent,
      amount: node.querySelector(".rp-amount").textContent,
      missing: node.querySelector(".rp-amount").classList.contains("rp-missing"),
      sub: [...node.querySelectorAll(".rp-sub")].map((line) => line.textContent),
      rate: node.querySelector(".rp-rate")?.textContent ?? null,
      meter: fill ? Number(fill.style.getPropertyValue("--rp-fill")) : null,
      check: Boolean(node.querySelector(".rp-check")),
      now: Boolean(node.querySelector(".rp-now")),
      packetsIn: link?.classList.contains("rp-link") ? link.querySelectorAll(".rp-packet").length : -1,
    }
  })
  const packet = root.querySelector(".rp-packet")
  return {
    hidden: root.getAttribute("aria-hidden"),
    mode: root.dataset.mode,
    stage: root.dataset.stage ?? null,
    direction: getComputedStyle(plane).flexDirection,
    tiles: [...root.querySelectorAll(".rp-name")].map((name) => name.textContent),
    tileState: root.querySelector(".rp-sources").dataset.state,
    tileStates: [...root.querySelectorAll(".rp-tile")].map((tile) => tile.dataset.state),
    stubPackets: [...root.querySelectorAll(".rp-stub")].map((stub) => stub.querySelectorAll(".rp-packet").length),
    steps,
    packetsShown: [...root.querySelectorAll(".rp-packet")].filter((node) => getComputedStyle(node).display !== "none").length,
    packetAnimation: packet ? getComputedStyle(packet).animationName : null,
    ringAnimation: getComputedStyle(root.querySelector(".rp-step"), "::after").animationName,
    animated: document.getAnimations().filter((animation) => root.contains(animation.effect?.target ?? null)).length,
    focusables: root.querySelectorAll("a, button, input, [tabindex]").length,
  }
}

try {
  const route = async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== base.origin) {
      out.external.push(url.href)
      return route.abort()
    }
    if (url.pathname === "/v1/system/overview") {
      const response = await route.fetch()
      const body = await response.json()
      for (const job of body.jobs ?? []) {
        if (job.kind !== "research.daily") continue
        if (finished) {
          job.active_run = null
          job.last_run = config.lastRun
        } else if (job.active_run) {
          job.active_run.progress = config.scenes[scene]
        }
      }
      return route.fulfill({ response, json: body })
    }
    if (url.pathname === "/v1/system/runs/" + config.runId) {
      const response = await route.fetch()
      const body = await response.json()
      body.run.progress = config.scenes[scene]
      body.progress = config.scenes[scene]
      return route.fulfill({ response, json: body })
    }
    if (url.pathname.startsWith("/v1/research/")) {
      const path = url.pathname.slice("/v1/research".length)
      const json = (value) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(value) })
      if (path === "/status") return json(config.status)
      if (path === "/topics") return json(config.topics)
      if (path === "/library") {
        libraryCalls += 1
        return json(config.library[Math.min(libraryCalls - 1, config.library.length - 1)])
      }
      return route.fulfill({ status: 404, contentType: "application/json", body: "{}" })
    }
    return route.continue()
  }
  const open = async (options = {}) => {
    const context = await browser.newContext({
      viewport: { width: config.width, height: 900 }, locale: "en-AU",
      timezoneId: "Australia/Sydney", serviceWorkers: "block", ...options,
    })
    await context.route("**/*", route)
    await context.addInitScript(() => {
      window.__csp = []
      document.addEventListener("securitypolicyviolation", (event) => window.__csp.push(event.effectiveDirective + " " + event.blockedURI))
    })
    const page = await context.newPage()
    page.on("console", (message) => { if (message.type() === "error") out.console.push(step + ": " + message.text()) })
    page.on("pageerror", (error) => out.pageErrors.push(step + ": " + String(error)))
    page.on("response", (response) => {
      const url = new URL(response.url())
      if (url.pathname.startsWith("/v1/") && response.status() >= 400) out.statuses.push(step + ": " + response.status() + " " + url.pathname)
    })
    return { context, page }
  }
  const measure = async (page, name, selector) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    out.csp.push(...await page.evaluate(() => window.__csp))
    if (config.screenshots && selector) {
      await page.locator(selector).first().screenshot({ path: join(config.screenshots, `pipeline-${config.width}-${name}.png`), style: hide })
    }
  }
  const facts = (page) => page.evaluate(() => {
    const block = document.querySelector("#running-now .sys-live")
    return Object.fromEntries([...block.querySelectorAll(".sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent]))
  })

  step = "sources"
  const { context, page } = await open()
  await page.goto(base.origin + "/system")
  await page.waitForSelector("#running-now .rp[data-stage=sources]")
  out.sources = { ...await page.evaluate(readPicture, "#running-now .rp"), facts: await facts(page) }
  await measure(page, "sources", "#running-now .rp")

  step = "enrich"
  scene = "enrich"
  await page.waitForSelector("#running-now .rp[data-stage=enrich]", { timeout: 15000 })
  out.enrich = await page.evaluate(readPicture, "#running-now .rp")
  await measure(page, "enrich", "#running-now .rp")

  step = "vectors"
  scene = "vectors"
  await page.waitForSelector("#running-now .rp[data-stage=vectors]", { timeout: 15000 })
  await page.waitForFunction(() => [...document.querySelectorAll("#running-now .sys-live .sys-facts")].some((dl) => dl.textContent.includes("Vectorised6,789")))
  out.vectors = { ...await page.evaluate(readPicture, "#running-now .rp"), facts: await facts(page) }
  await measure(page, "vectors", "#running-now .rp")

  step = "paused"
  const setHidden = (hidden) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value })
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value ? "hidden" : "visible" })
    document.dispatchEvent(new Event("visibilitychange"))
  }, hidden)
  const playState = () => page.evaluate(() => getComputedStyle(document.querySelector("#running-now .rp-packet")).animationPlayState)
  await setHidden(true)
  const hiddenState = await playState()
  await setHidden(false)
  out.paused = { hidden: hiddenState === "paused", shown: (await playState()) === "paused" }

  if (config.screenshots) {
    step = "dark"
    await page.emulateMedia({ colorScheme: "dark" })
    await page.reload()
    await page.waitForSelector("#running-now .rp[data-stage=vectors]")
    await page.waitForTimeout(300)
    await measure(page, "vectors-dark", "#running-now .rp")
    await page.emulateMedia({ colorScheme: "light" })
  }

  step = "finished"
  finished = true
  await page.waitForSelector("#research-flow:not([hidden]) .rp", { timeout: 15000 })
  out.finished = {
    ...await page.evaluate(readPicture, "#research-flow .rp"),
    ...await page.evaluate(() => ({
      runningHidden: document.querySelector("#running-now").hidden,
      heading: document.querySelector("#research-flow h3").textContent,
      line: document.querySelector("#research-flow p.sys-small").textContent,
      summary: document.querySelector("#research-flow .visually-hidden").textContent,
      link: document.querySelector("#research-flow a").getAttribute("href"),
    })),
  }
  await measure(page, "finished", "#research-flow")
  await context.close()

  step = "reduced"
  finished = false
  scene = "sources"
  const still = await open({ reducedMotion: "reduce" })
  await still.page.goto(base.origin + "/system")
  await still.page.waitForSelector("#running-now .rp[data-stage=sources]")
  out.reduced = await still.page.evaluate(readPicture, "#running-now .rp")
  await measure(still.page, "reduced", null)
  await still.context.close()

  step = "library"
  const research = await open()
  await research.page.goto(base.origin + "/research")
  await research.page.waitForSelector("#library-live-picture .rp[data-stage=vectors]")
  out.library = {
    live: await research.page.evaluate(readPicture, "#library-live-picture .rp"),
    liveFacts: await research.page.evaluate(() => Object.fromEntries([...document.querySelectorAll("#library-live-facts > div")].map((row) => [row.querySelector("dt").textContent.trim(), row.querySelector("dd").textContent.trim()]))),
    lastWhileRunning: await research.page.evaluate(() => document.querySelector("#library-last-picture").hidden),
  }
  await measure(research.page, "library-live", "#library-panel")
  step = "library-last"
  await research.page.waitForSelector("#library-last-picture:not([hidden]) .rp", { timeout: 15000 })
  out.library.last = {
    ...await research.page.evaluate(readPicture, "#library-last-picture .rp"),
    liveHidden: await research.page.evaluate(() => document.querySelector("#library-live").hidden),
  }
  await measure(research.page, "library-last", "#library-panel")
  await research.context.close()
} catch (error) {
  out.error = String(error?.stack ?? error)
  out.step = step
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
