"""System page in a real browser (CONT-16 browser row, CONT-18-FIX-E; CONTAINER_PLATFORM.md 6).

Opt-in, like the other browser tests: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/platform/test_system_browser.py``. It needs Node and the Playwright package
under ``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a
channel). ``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and the raw observations.

The harness (no Docker, no rehearsal stack):

- A throwaway profile from ``create_profile`` and the real owner app from
  ``create_app(home, config, owner=True)``, served by uvicorn on an ephemeral loopback port with
  ``api.local_sync.LOCAL_PORT`` patched. The System API answers only in container mode, so the
  app is given a container (``edge``) peer rule whose trusted peer is 127.0.0.1 and whose
  public port is the ephemeral port; the Host, Origin and ``Sec-Fetch-Site`` checks are the
  real ones.
- ``system_routes.default_context`` returns the unit tests' context (``make_context``) over
  ``FakeOps`` (``tests/unit/platform/test_system_routes.py``): synthetic heartbeats, no jobs, no
  ``phi_ops``. Sharing stop and resume go through the real routes, a private ``StopLatch`` and
  the in-memory Ask me store of ``tests/integration/test_askme_browser.py`` (whose Ask me router
  also answers the page's ``/v1/askme/*`` reads).
- Every request to another host is aborted and recorded. Nothing contacts ports 3110, 8743 or
  8745, and no ``.env``, profile or service of the owner is touched.

Not covered here (CONT-16 rehearsal rows): jobs with progress, log tail and cancel, the set-up
wizard, key entry, recovery-key and token reveals, and anything that needs the real stack.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
for folder in (CHECKOUT / "tests" / "unit" / "platform", CHECKOUT / "tests" / "integration"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import test_askme_browser as askme_case
import test_system_routes as routes_case

from api.platform import backup_jobs, system_routes, trust

needs_browser = askme_case.needs_browser
LOG_DIR = askme_case.LOG_DIR
VIEWS = (320, 1280)
NOW = routes_case.NOW
REVISION = "abc1234"
STOP_NOT_SAVED_TEXT = (
    "Sharing is stopped for now, but the stop could not be saved, so it ends when the dashboard "
    "restarts, which can happen after an update or a crash. Try again in a moment. If this keeps "
    "happening, the database that keeps the stop is not available."
)


def _iso(value: datetime) -> str:
    return value.isoformat()


def heartbeats() -> dict:
    """Synthetic heartbeats: four running services, and ``init`` that finished hours ago (its
    heartbeat is old and marked stale, as a one-shot's always is)."""
    started = _iso(datetime(2026, 12, 12, 6, 0, tzinfo=UTC))
    base = {"state": "ok", "stale": False, "started_at": started, "image_revision": REVISION,
            "reason_codes": [], "counters": {}, "heartbeat_at": _iso(NOW)}  # fmt: skip
    return {
        "dashboard": {**base, "service": "dashboard"},
        "receiver": {**base, "service": "receiver", "counters": {"uploads_paused": 0}},
        "research-worker": {**base, "service": "research-worker"},
        "health-worker": {**base, "service": "health-worker", "counters": {
            "recovery_key_active": 1, "recovery_key_pending": 0,
            "recovery_key_issued": 20261201093015,
            "backup_sets": 3, "backup_newest_stamp": 20261211130000,
            "backup_newest_kind": backup_jobs.SET_KINDS.index("manual"),
            "backup_newest_bytes": 52400000, "backup_bytes": 1234567890}},
        "init": {**base, "service": "init", "stale": True,
                 "started_at": _iso(datetime(2026, 12, 12, 5, 58, tzinfo=UTC)),
                 "heartbeat_at": _iso(datetime(2026, 12, 12, 5, 59, tzinfo=UTC))},
    }  # fmt: skip


def edge_rule(port: int) -> trust.PeerRule:
    # The edge gateway is 127.0.0.1 here; the owner origin is the ephemeral port.
    return trust.PeerRule(
        "dashboard", "edge", peers=frozenset({ipaddress.IPv4Address("127.0.0.1")}),
        public_port=port,
    )  # fmt: skip


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("system-browser")
    backend = askme_case.AskMeBackend(work)
    ops = routes_case.FakeOps()
    ops.heartbeats = heartbeats()
    ctx_dir = work / "system-ctx"
    ctx_dir.mkdir()

    def context_factory(port):
        def default_context(home, storage, *, local_port, root_key):
            return routes_case.make_context(
                ctx_dir, ops, local_port=local_port, revision=lambda: REVISION
            )

        return default_context

    patches = [(system_routes, "default_context", context_factory)]
    for base, _app in askme_case.serve_owner_app(
        work, backend, peer_rule=edge_rule, patches=patches
    ):
        yield {"base": base, "work": work, "backend": backend, "ops": ops}


_RESULTS: dict[int, dict] = {}


def run_driver(harness: dict, width: int) -> dict:
    """One browser run per width, shared by the tests below."""
    if width not in _RESULTS:
        _RESULTS[width] = _run(harness, width)
    return _RESULTS[width]


def _run(harness: dict, width: int) -> dict:
    log_dir = os.environ.get(LOG_DIR)
    config = {
        "base": harness["base"],
        "packageJson": str(askme_case.WEB_PACKAGE),
        "width": width,
        "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
    }
    return askme_case.run_node(harness["work"], DRIVER, config, f"system-{width}")


# --------------------------------------------------------------------------- browser tests


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_system_services_backups_and_sharing_stop(harness, width):
    r = run_driver(harness, width)

    # Quiet: the only refused request and console line are the deliberate 503 stop_not_saved.
    assert r["pageErrors"] == [] and r["external"] == [], r
    assert r["statuses"] == ["stop-not-saved: 503 POST /v1/system/sharing/stop"], r["statuses"]
    unexpected = [line for line in r["console"]
                  if not (line.startswith("stop-not-saved: ") and "status of 503" in line)]  # fmt: skip
    assert unexpected == [], r["console"]
    assert {step: px for step, px in r["overflow"].items() if px > 0} == {}
    assert r["final"]["refused"] == []
    # Read-only views queue nothing.
    assert harness["ops"].queued == [] and harness["ops"].services_queued == []

    # Services: init is a one-shot that reads Finished with its finish time; never stale.
    ids = [card["id"] for card in r["services"]]
    assert ids[:5] == [f"service-{name}" for name in system_routes.HEARTBEAT_SERVICES], ids
    init = next(card for card in r["services"] if card["id"] == "service-init")
    assert init["state"] == "Finished" and init["tone"] == "ok"
    assert "Started" in init["facts"] and "Finished" in init["facts"]
    assert init["facts"]["Finished"] not in ("", "Not recorded")
    assert "Not heard from in the last minute" not in init["text"]
    assert "heartbeat" not in init["text"].lower()
    worker = next(card for card in r["services"] if card["id"] == "service-health-worker")
    assert worker["state"] == "Running" and worker["facts"]["Build"] == REVISION

    # Backups: the newest set with its kind and size in plain words.
    backups = r["backups"]
    assert backups["Newest backup"].endswith(" · made by hand · 52.4 MB"), backups
    assert backups["Backup sets"].startswith("3")

    # Sharing: on, then stopped from this page, then resumed behind the typed words.
    assert r["loaded"]["tag"] == "Sharing is on"
    assert r["loaded"]["stopVisible"] and not r["loaded"]["resumeVisible"]
    stopped = r["stopped"]
    assert stopped["status"] == (
        "Sharing stopped. Nothing is sent to AI with your health data until you resume it."
    )
    assert stopped["tag"] == "Sharing is stopped" and stopped["resumeVisible"]
    assert not stopped["stopVisible"] and stopped["error"] == ""
    assert stopped["state"]["latch"] and stopped["state"]["stored_stop"]
    resume = r["resumeDialog"]
    assert resume["title"] == "Resume sharing?" and resume["typedVisible"]
    assert resume["typedLabel"] == 'To confirm, type "resume sharing"'
    assert r["resumeWrong"]["error"] == 'Type "resume sharing" to confirm. Nothing was changed.'
    assert r["resumeWrong"]["state"]["latch"]
    resumed = r["resumed"]
    assert resumed["status"] == "Sharing resumed." and resumed["tag"] == "Sharing is on"
    assert not resumed["state"]["latch"] and not resumed["state"]["stored_stop"]

    # A stop that could not be saved: its own wording; the stop still holds in memory.
    # (Whether it stays on screen is checked below.)
    not_saved = r["notSaved"]
    assert not_saved["errorTexts"][0] == STOP_NOT_SAVED_TEXT, not_saved["errorTexts"]
    assert not_saved["status"] == ""
    assert not_saved["tag"] == "Sharing is stopped"
    assert not_saved["state"]["latch"] and not not_saved["state"]["stored_stop"]


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_system_stop_not_saved_text_stays_on_screen(harness, width):
    r = run_driver(harness, width)
    assert r["notSaved"]["error"] == STOP_NOT_SAVED_TEXT, r["notSaved"]["errorTexts"]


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
const out = { console: [], pageErrors: [], external: [], statuses: [], overflow: {} }
let step = "start"

const control = async (body) => {
  const response = await fetch(base.origin + "/__test/control", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error("control failed " + response.status)
  return response.json()
}
const state = async () => (await fetch(base.origin + "/__test/state")).json()

try {
  await control({ reset: true })
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin) {
      out.external.push(url.href)
      return route.abort()
    }
    return route.continue()
  })
  const page = await context.newPage()
  page.on("console", (message) => { if (message.type() === "error") out.console.push(step + ": " + message.text()) })
  page.on("pageerror", (error) => out.pageErrors.push(step + ": " + String(error)))
  page.on("response", (response) => {
    const url = new URL(response.url())
    if (url.pathname.startsWith("/v1/") && response.status() >= 400) out.statuses.push(step + ": " + response.status() + " " + response.request().method() + " " + url.pathname)
  })
  page.on("dialog", (dialog) => dialog.dismiss())

  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => {
      let worst = document.documentElement.scrollWidth - window.innerWidth
      for (const dialog of document.querySelectorAll("dialog[open]")) {
        const rect = dialog.getBoundingClientRect()
        worst = Math.max(worst, Math.ceil(rect.right - window.innerWidth), Math.ceil(-rect.left), dialog.scrollWidth - dialog.clientWidth)
      }
      return worst
    })
    if (config.screenshots) await page.screenshot({ path: join(config.screenshots, `system-${config.width}-${name}.png`), fullPage: true, style: ".health-skip-link{display:none!important}" })
  }
  const textOf = (selector) => page.evaluate((s) => document.querySelector(s)?.textContent ?? null, selector)
  const hidden = (selector) => page.evaluate((s) => document.querySelector(s).hidden, selector)
  const confirmOpen = (open) => page.waitForFunction((o) => document.querySelector("#confirm-dialog").open === o, open)
  const sharing = async () => ({
    tag: await textOf("#sharing-body .sys-state"),
    stopVisible: !(await hidden("#sharing-stop")),
    resumeVisible: !(await hidden("#sharing-resume")),
    status: await textOf("#sharing-status"),
    error: await textOf("#sharing-error"),
    state: await state(),
  })
  const waitTag = (words) => page.waitForFunction((w) => document.querySelector("#sharing-body .sys-state")?.textContent === w, words)

  step = "loaded"
  await page.goto(base.origin + "/system")
  await page.waitForSelector("#services:not([hidden])")
  await page.waitForFunction(() => document.querySelectorAll("#services-list > li h3").length >= 5)
  await waitTag("Sharing is on")
  await page.waitForFunction(() => document.querySelector("#askme-load").textContent === "")
  out.services = await page.evaluate(() => [...document.querySelectorAll("#services-list > li")].map((li) => ({
    id: li.querySelector("h3")?.id ?? null,
    name: li.querySelector("h3")?.textContent ?? null,
    state: li.querySelector(".sys-state")?.textContent ?? null,
    tone: li.querySelector(".sys-state")?.dataset.tone ?? null,
    facts: Object.fromEntries([...li.querySelectorAll(".sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])),
    text: li.textContent,
  })))
  out.backups = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll("#backups-body .sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])))
  out.loaded = await sharing()
  await overflow("loaded")

  step = "stop"
  await page.click("#sharing-stop")
  await page.waitForFunction(() => document.querySelector("#sharing-status").textContent !== "")
  await waitTag("Sharing is stopped")
  out.stopped = await sharing()
  await overflow("stopped")

  step = "resume"
  await page.click("#sharing-resume")
  await confirmOpen(true)
  out.resumeDialog = await page.evaluate(() => ({
    title: document.querySelector("#confirm-title").textContent,
    typedVisible: !document.querySelector("#confirm-typed-field").hidden,
    typedLabel: document.querySelector("#confirm-typed-label").textContent,
  }))
  await overflow("resume-dialog")
  await page.fill("#confirm-typed", "resume")
  await page.click("#confirm-yes")
  await page.waitForFunction(() => document.querySelector("#confirm-typed-error").textContent !== "")
  out.resumeWrong = { error: await textOf("#confirm-typed-error"), state: await state() }
  await page.fill("#confirm-typed", "resume sharing")
  await page.click("#confirm-yes")
  await confirmOpen(false)
  await waitTag("Sharing is on")
  out.resumed = await sharing()

  step = "stop-not-saved"
  await control({ fail_only: true })
  // Every text the error line shows, in order, so a message replaced at once is still seen.
  await page.evaluate(() => {
    const node = document.querySelector("#sharing-error")
    window.__errorTexts = []
    new MutationObserver(() => window.__errorTexts.push(node.textContent)).observe(node, { childList: true, characterData: true, subtree: true })
  })
  await page.click("#sharing-stop")
  await page.waitForFunction(() => document.querySelector("#sharing-stop").getAttribute("aria-busy") !== "true" && window.__errorTexts.length > 0)
  await waitTag("Sharing is stopped")
  // The stop's own handler reloads the sharing state after the request; let it settle.
  await page.waitForTimeout(1000)
  out.notSaved = { ...(await sharing()), errorTexts: await page.evaluate(() => window.__errorTexts) }
  await overflow("stop-not-saved")
  step = "done"
  await control({ unfail: true })
  out.final = await state()
} catch (error) {
  out.error = String(error?.stack ?? error)
  out.step = step
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
