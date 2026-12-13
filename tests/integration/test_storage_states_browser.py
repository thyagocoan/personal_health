"""Opt-in browser acceptance tests for the local storage notice (STORAGE-11).

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_storage_states_browser.py``.
Without that variable every test is skipped, and ``tests/integration`` is outside the default
``testpaths`` anyway. Needs Node and the Playwright package under ``src/web/node_modules`` with
its Chromium installed (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel instead).

The contract (LOCAL_STORAGE.md 1.4): while the database cannot be used, data routes answer
``503 {"detail": "Local storage unavailable", "storage": <reason>}``, with ``Retry-After: 5``
for ``starting``. Each page shows one calm message per reason, retries with back-off (5, 10,
20, 40, then 60 s, never sooner than Retry-After), and clears the message once a data route
answers again.

The harness follows ``test_workout_browser.py``:

- A throwaway profile from ``create_profile`` in a temporary directory and the real owner app
  from ``create_app(home, config, owner=True)`` on the SQLite stores, served by uvicorn on an
  ephemeral loopback port. ``api.local_sync.LOCAL_PORT`` is set to that port.
- OpenRouter is isolated: ``OPENROUTER_*`` variables are removed and
  ``openrouter_client.DEFAULT_ENV_FILE`` points at an empty temporary file.
- SYNTHETIC data only: one invented workout so the workout page has a real reference.
- Playwright (Node) intercepts every request. The storage outage is simulated in the browser by
  answering data routes with the 503 above; everything else reaches the harness. Any other host
  is aborted and recorded. Nothing contacts ports 3110, 8743 or 8745.
- Back-off timing uses Playwright's fake clock, so no test waits for real minutes.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"
SHOTS = "PHI_TEST_BROWSER_SHOTS"

pytestmark = [
    pytest.mark.skipif(
        os.environ.get(OPT_IN) != "1", reason=f"browser tests run only with {OPT_IN}=1"
    ),
    pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed"),
    pytest.mark.skipif(not PLAYWRIGHT.is_dir(), reason="Playwright is not installed in src/web"),
]

PAGES = ("overview", "records", "profile", "panels", "workout")
RETRY_NOTE = "This page tries again by itself and updates when the database is ready."
MESSAGES = {
    "starting": ["The database is starting. Docker Desktop may still be loading.", RETRY_NOTE],
    "schema_behind": [
        (
            "The database needs an update before your data can be shown. Stop the Personal Health "
            "Dashboard and Receiver tasks, run this command in the project folder (it makes a "
            "backup first), then start them again. The steps are in the user guide, "
            'docs/USER_GUIDE.md, under "Updating the database".'
        ),
        "uv run --locked python -m src.api.localdb.migrate apply",
        RETRY_NOTE,
    ],
    "key_mismatch": [
        (
            "The database was set up with a different store key from the one in this profile, so the "
            "dashboard cannot read it. Check that the dashboard is using your usual profile folder. "
            "This command shows the storage details:"
        ),
        "uv run --locked python -m scripts.local_storage status",
        RETRY_NOTE,
    ],
    "wrong_database": [
        (
            "The dashboard is connected to a database that is not set up as your health store. This "
            "command shows which database it uses:"
        ),
        "uv run --locked python -m scripts.local_storage status",
        RETRY_NOTE,
    ],
}
SQLITE_STORAGE_TEXT = "Local storage is unavailable right now. Try again in a moment."
WORKOUT_UNREADABLE_TEXT = "The details of this workout could not be read on this PC."
# Page-level load lines that the notice replaces while storage is unavailable.
PAGE_LINES = {
    "overview": "refreshError",
    "records": "recordsStatus",
    "profile": "profileError",
    "workout": "pageError",
}


# --------------------------------------------------------------------------- harness


@dataclass
class Harness:
    base: str
    work: Path
    ref: str

    def get(self, path: str) -> tuple[int, bytes]:
        request = urllib.request.Request(self.base + path)
        with urllib.request.urlopen(request, timeout=15) as response:  # loopback only
            return response.status, response.read()

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "ref": self.ref,
            "scenario": scenario,
            "shots": os.environ.get(SHOTS) or None,
            **options,
        }
        path = self.work / f"config-{scenario}-{time.monotonic_ns()}.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        # A fixed program and a temporary file argument; nothing comes from the network.
        completed = subprocess.run(
            ["node", str(self.work / "driver.mjs"), str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=600,
            check=False,
        )
        lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
        assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
        result = json.loads(lines[-1])
        if os.environ.get(LOG_DIR):
            (Path(os.environ[LOG_DIR]) / path.name.replace("config-", "result-")).write_text(
                json.dumps(result, indent=1), encoding="utf-8"
            )
        assert "error" not in result, result["error"]
        return result


@pytest.fixture(scope="module")
def h(tmp_path_factory):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile
    from api.sync_store import SyncStore

    work = tmp_path_factory.mktemp("storage-browser")
    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    # One invented workout, so the workout page has a reference the owner app knows.
    SyncStore(home).save(
        "apple",
        [
            {
                "kind": "workout",
                "id": "synthetic-storage-walk",
                "name": "Walking",
                "start": "2026-03-09T07:00:00+11:00",
                "end": "2026-03-09T07:30:00+11:00",
                "duration_seconds": 1800,
            }
        ],
    )
    # Invented step counts for the last three days, so Overview has daily totals on screen
    # before an outage begins.
    now = datetime.now(UTC).replace(microsecond=0)
    SyncStore(home).save(
        "apple",
        [
            {
                "kind": "metric",
                "name": "step_count",
                "unit": "count",
                "start": (now - timedelta(days=days, hours=1)).isoformat(),
                "end": (now - timedelta(days=days, hours=1)).isoformat(),
                "value": 1000 + days,
            }
            for days in range(3)
        ],
    )

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        options = {"owner": True}
        if "storage" in inspect.signature(create_app).parameters:
            options["storage"] = "sqlite"  # the outage is simulated in the browser
        app = create_app(home, config, **options)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        harness = Harness(base=f"http://127.0.0.1:{port}", work=work, ref="")
        status, raw = harness.get("/v1/training/workouts?limit=5&timezone=UTC")
        assert status == 200
        workouts = json.loads(raw)["workouts"]
        assert len(workouts) == 1
        harness.ref = workouts[0]["ref"]
        try:
            yield harness
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


def assert_quiet(result: dict, allow: tuple = ("503",)) -> None:
    """No page errors and no other host; the only console errors are the deliberate answers."""
    errors = [
        entry for entry in result["console"] if not any(code in entry["text"] for code in allow)
    ]
    assert errors == [], errors
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]


def assert_notice(facts: dict, reason: str, page: str) -> None:
    assert facts["count"] == 1 and facts["role"] == "status", facts
    assert facts["lines"] == MESSAGES[reason], (page, facts["lines"])
    command = MESSAGES[reason][1] if len(MESSAGES[reason]) == 3 else None
    assert facts["code"] == command, (page, facts["code"])
    # Calm and readable: AA contrast for every line in both themes, inside the viewport.
    assert facts["contrast"] and min(facts["contrast"]) >= 4.5, (page, facts["contrast"])
    assert facts["overflow"] <= 0, (page, facts["overflow"])
    assert facts["left"] >= 0 and facts["right"] <= facts["viewport"] + 0.5, (page, facts)
    if page in PAGE_LINES:
        assert facts[PAGE_LINES[page]] == "", (page, facts[PAGE_LINES[page]])
    # No "Could not load…" line is visible beside the notice anywhere on the page.
    assert facts["visibleFailures"] == [], (page, facts["visibleFailures"])


# --------------------------------------------------------------------------- tests


@pytest.mark.parametrize(
    ("width", "scheme", "reasons"),
    [
        (1280, "light", tuple(MESSAGES)),
        (320, "light", tuple(MESSAGES)),
        (1280, "dark", ("starting", "key_mismatch")),
        (320, "dark", ("schema_behind", "wrong_database")),
    ],
)
def test_each_reason_shows_its_own_calm_message(h, width, scheme, reasons):
    result = h.run("reasons", width=width, scheme=scheme, reasons=list(reasons))
    for page in PAGES:
        for reason in reasons:
            facts = result["facts"][f"{page}:{reason}"]
            assert facts["theme"] == scheme, facts["theme"]
            assert_notice(facts, reason, page)
            # A storage outage never reads as "the saved setting could not be read".
            if page == "profile":
                assert facts["trainingUnreadableHidden"] and not facts["retryHidden"]
                assert facts["trainingError"] == "" and not facts["trainingRetryHidden"]
            if page == "records":
                assert facts["recordsInert"] and not facts["retryHidden"]
            if page == "workout":
                assert facts["pageStatus"] == "" and not facts["pageRetryHidden"]
            if page == "overview":
                assert facts["syncState"] == "Waiting for local storage"
                # The cards' lines are kept, only out of sight, so they can come back.
                assert "Could not load. Use Refresh to try again." in facts["hiddenFailures"]
            if page == "panels":
                assert {
                    "Could not load your saved lab reports.",
                    "Could not load your results.",
                    "Could not load the send log.",
                } <= set(facts["hiddenFailures"]), facts["hiddenFailures"]
    assert_quiet(result)


def test_other_answers_keep_their_own_handling_and_the_empty_notice_takes_no_space(h):
    result = h.run("others")
    for page in PAGES:
        facts = result["facts"][f"{page}:normal"]
        assert facts["count"] == 1 and facts["role"] == "status" and facts["lines"] == []
        assert facts["height"] == 0, (page, facts["height"])
    unreadable = result["facts"]["profile:unreadable"]
    assert unreadable["lines"] == [] and not unreadable["trainingUnreadableHidden"]
    sqlite = result["facts"]["workout:sqlite"]
    assert sqlite["lines"] == [] and sqlite["pageError"] == SQLITE_STORAGE_TEXT
    detail = result["facts"]["workout:detail"]
    assert detail["lines"] == [] and detail["pageStatus"] == WORKOUT_UNREADABLE_TEXT
    unknown = result["facts"]["records:unknown"]
    assert unknown["lines"] == [] and unknown["recordsStatus"] == "Could not load medical records."
    assert_quiet(result)


# (page, first reason, Retry-After of the first answers, reason after the first retry,
#  expected waits in seconds before each of three retries; storage is back for the third).
RECOVERY = [
    ("overview", "starting", 7, "schema_behind", [7, 10, 20]),
    ("records", "starting", 5, None, [5, 10, 20]),
    ("records", "starting", 30, None, [30, 30, 30]),
    ("profile", "key_mismatch", None, None, [5, 10, 20]),
    ("panels", "wrong_database", None, None, [5, 10, 20]),
    ("workout", "schema_behind", None, None, [5, 10, 20]),
]


@pytest.mark.parametrize(("page", "reason", "retry_after", "switch", "waits"), RECOVERY)
def test_retries_back_off_honour_retry_after_and_clear_on_recovery(
    h, page, reason, retry_after, switch, waits
):
    result = h.run(
        "recovery", page=page, reason=reason, retryAfter=retry_after, switchTo=switch, waits=waits
    )
    steps = {step["label"]: step for step in result["steps"]}
    assert steps["loaded"]["primary"] == 1
    assert_notice(steps["loaded"], reason, page)
    expected = 1
    for index in range(3):
        before, after = steps[f"before {index + 1}"], steps[f"retry {index + 1}"]
        assert before["primary"] == expected, (index, before["primary"], waits)
        expected += 1
        assert after["primary"] == expected, (index, after["primary"], waits)
    shown = switch or reason
    assert steps["retry 2"]["lines"] == MESSAGES[shown]
    recovered = steps["retry 3"]
    assert recovered["lines"] == [] and recovered["count"] == 1 and recovered["height"] == 0
    # The page shows its data again, and focus was not moved.
    assert recovered["active"] == "BODY", recovered["active"]
    if page == "overview":
        assert (
            recovered["syncState"] != "Waiting for local storage"
            and recovered["refreshError"] == ""
        )
    if page == "records":
        assert not recovered["recordsInert"] and recovered["retryHidden"]
        assert recovered["recordsStatus"] == ""
    if page == "profile":
        assert not recovered["profileFormHidden"] and recovered["retryHidden"]
        assert not recovered["trainingFormHidden"] and recovered["trainingRetryHidden"]
    if page == "panels":
        assert recovered["documentsRetryHidden"] and recovered["resultsRetryHidden"]
        assert recovered["egressRetryHidden"]
    if page == "workout":
        assert not recovered["workoutBodyHidden"] and recovered["pageRetryHidden"]
        assert recovered["pageError"] == ""
    assert_quiet(result)


def test_failure_lines_step_aside_during_an_outage_and_return_when_the_notice_clears(h):
    result = h.run("restore")
    facts = result["facts"]
    # Daily totals were on screen when the outage began: the refresh-error variant is kept but
    # hidden while the notice shows, and goes once a refresh succeeds.
    shown = facts["overview:shown"]
    assert shown["lines"] == [] and shown["refreshError"] == "" and shown["visibleFailures"] == []
    down = facts["overview:down"]
    assert down["lines"] == MESSAGES["starting"]
    assert down["refreshError"].startswith(
        "Could not refresh health data. Showing daily totals for "
    )
    assert not down["refreshErrorVisible"] and down["visibleFailures"] == []
    back = facts["overview:back"]
    assert back["lines"] == [] and back["refreshError"] == "" and back["visibleFailures"] == []
    # Storage is back but the lab route fails for another reason: the cards' lines return.
    during = facts["overview:cards-down"]
    assert during["visibleFailures"] == [] and during["lines"] == MESSAGES["starting"]
    cards = facts["overview:cards-back"]
    assert cards["lines"] == []
    assert cards["visibleFailures"].count("Could not load. Use Refresh to try again.") == 2
    # Panels: the send log still fails after storage is back, so its line shows again.
    panels_down = facts["panels:down"]
    assert panels_down["visibleFailures"] == [] and panels_down["lines"] == MESSAGES["starting"]
    panels = facts["panels:back"]
    assert panels["lines"] == [] and panels["visibleFailures"] == ["Could not load the send log."]
    assert_quiet(result, allow=("503", "500"))


def test_a_hidden_tab_waits_until_it_is_shown(h):
    result = h.run("hidden")
    assert result["hiddenCount"] == 1, result
    assert result["shownCount"] == 2, result
    assert result["lines"] == MESSAGES["starting"]
    assert_quiet(result)


# --------------------------------------------------------------------------- Node driver


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const DETAIL = "Local storage unavailable"
// Routes that do not read local storage answer normally during an outage, as on the server.
const NOT_STORAGE = [/^\/v1\/panels\/(explanations|booking)$/, /^\/v1\/clinical\/crosscheck\/config$/]
// The request each page's first load and every retry make, counted per page.
const PRIMARY = {
  overview: /^\/v1\/sync\/status$/,
  records: /^\/v1\/clinical\/status$/,
  profile: /^\/v1\/profile$/,
  panels: /^\/v1\/clinical\/status$/,
  workout: /^\/v1\/training\/workouts\/[0-9a-f]{32}$/,
}
const PATHS = {
  overview: "/",
  records: "/records",
  profile: "/profile",
  panels: "/panels",
  workout: `/training/workouts/${config.ref}`,
}
const log = { console: [], pageErrors: [], external: [] }

async function session({ width = 1280, height = 900, scheme = "light", hidden = false } = {}) {
  const context = await browser.newContext({
    viewport: { width, height }, colorScheme: scheme, locale: "en-AU", timezoneId: "Australia/Sydney",
    serviceWorkers: "block",
  })
  const state = { page: "overview", mode: "ok", reason: "starting", retryAfter: null, body: null, only: null, status: 503, primary: 0 }
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== base.origin) {
      log.external.push(request.url())
      return route.abort()
    }
    const data = url.pathname.startsWith("/v1/") && !NOT_STORAGE.some((pattern) => pattern.test(url.pathname))
    if (data && request.method() === "GET" && PRIMARY[state.page].test(url.pathname)) state.primary += 1
    if (!data || state.mode === "ok" || (state.only && !state.only.test(url.pathname))) return route.continue()
    const headers = state.retryAfter === null ? {} : { "Retry-After": String(state.retryAfter) }
    const body = state.body ?? { detail: DETAIL, storage: state.reason }
    return route.fulfill({ status: state.status, contentType: "application/json", headers, body: JSON.stringify(body) })
  })
  if (hidden) {
    await context.addInitScript(() => {
      window.__hidden = false
      Object.defineProperty(Document.prototype, "hidden", { configurable: true, get() { return window.__hidden } })
      Object.defineProperty(Document.prototype, "visibilityState", {
        configurable: true, get() { return window.__hidden ? "hidden" : "visible" },
      })
    })
  }
  const page = await context.newPage()
  page.on("console", (message) => {
    if (message.type() === "error") log.console.push({ text: message.text(), url: message.location()?.url ?? "" })
  })
  page.on("pageerror", (error) => log.pageErrors.push(String(error)))
  return { context, page, state }
}

async function waitFor(predicate, timeout = 10000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (await predicate()) return true
    await sleep(100)
  }
  return false
}

function facts(page) {
  return page.evaluate(() => {
    const notice = document.querySelector(".storage-notice")
    const parse = (colour) => (colour.match(/[0-9.]+/g) ?? []).map(Number)
    const channel = (value) => {
      const v = value / 255
      return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
    }
    const luminance = ([r, g, b]) => 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
    const background = (node) => {
      for (let item = node; item; item = item.parentElement) {
        const colour = parse(getComputedStyle(item).backgroundColor)
        if (colour.length === 3 || (colour.length === 4 && colour[3] > 0)) return colour.slice(0, 3)
      }
      return [255, 255, 255]
    }
    const ratio = (node) => {
      const a = luminance(parse(getComputedStyle(node).color).slice(0, 3))
      const b = luminance(background(node))
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
    }
    const text = (id) => document.getElementById(id)?.textContent ?? null
    const hidden = (id) => document.getElementById(id)?.hidden ?? null
    const rect = notice?.getBoundingClientRect()
    // Elements whose own text is a "Could not load" or "Could not refresh" line.
    const failureLines = [...document.querySelectorAll("main *")].filter((item) => !notice?.contains(item) &&
      [...item.childNodes].some((child) => child.nodeType === 3 && /^\s*Could not (load|refresh)/.test(child.textContent)))
    const visible = (item) => item.getClientRects().length > 0 && getComputedStyle(item).visibility !== "hidden"
    return {
      count: document.querySelectorAll(".storage-notice").length,
      role: notice?.getAttribute("role") ?? null,
      lines: notice ? [...notice.querySelectorAll("p")].map((line) => line.textContent) : [],
      code: notice?.querySelector("code")?.textContent ?? null,
      contrast: notice ? [...notice.querySelectorAll("p, code")].map(ratio) : [],
      height: rect ? rect.height : null,
      left: rect ? rect.left : null,
      right: rect ? rect.right : null,
      viewport: document.documentElement.clientWidth,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      active: document.activeElement?.id || document.activeElement?.tagName || null,
      theme: document.documentElement.dataset.theme ?? null,
      refreshError: text("refresh-error"),
      syncState: text("sync-state"),
      recordsStatus: text("refresh-status"),
      recordsInert: document.getElementById("records-layout")?.inert ?? null,
      retryHidden: hidden("retry"),
      profileError: text("profile-load-error"),
      trainingError: text("training-load-error"),
      profileFormHidden: hidden("profile-form"),
      trainingFormHidden: hidden("training-form"),
      trainingRetryHidden: hidden("training-retry"),
      trainingUnreadableHidden: hidden("training-unreadable"),
      documentsRetryHidden: hidden("documents-retry"),
      resultsRetryHidden: hidden("results-retry"),
      egressRetryHidden: hidden("egress-retry"),
      pageStatus: text("page-status"),
      pageError: text("page-error"),
      pageRetryHidden: hidden("page-retry"),
      workoutBodyHidden: hidden("workout-body"),
      visibleFailures: failureLines.filter(visible).map((item) => item.textContent.trim()),
      hiddenFailures: failureLines.filter((item) => !visible(item)).map((item) => item.textContent.trim()),
      refreshErrorVisible: document.getElementById("refresh-error") ? visible(document.getElementById("refresh-error")) : null,
    }
  })
}

async function pauseClock(page) {
  const start = Date.now()
  await page.clock.install({ time: start })
  await page.clock.pauseAt(start + 1000)
}

const noticeShown = (page) => page.evaluate(() => Boolean(document.querySelector(".storage-notice p")))
const noticeEmpty = (page) => page.evaluate(() => document.querySelector(".storage-notice")?.childElementCount === 0)

async function open(s, name) {
  s.state.page = name
  s.state.primary = 0
  await s.page.goto("about:blank")
  await s.page.goto(base.origin + PATHS[name])
}

const scenarios = {
  async reasons({ width, scheme, reasons, shots }) {
    const s = await session({ width, scheme })
    const out = {}
    for (const name of Object.keys(PATHS)) {
      for (const reason of reasons) {
        Object.assign(s.state, { mode: "down", reason, retryAfter: reason === "starting" ? 5 : null, body: null, only: null })
        await open(s, name)
        await s.page.waitForSelector(".storage-notice p", { timeout: 15000 })
        await s.page.waitForLoadState("networkidle")
        await sleep(300)
        out[name + ":" + reason] = await facts(s.page)
        if (shots) {
          await s.page.screenshot({
            path: `${shots}/${name}-${reason}-${width}-${scheme}.png`,
            style: ".health-skip-link{display:none!important}",
          })
        }
      }
    }
    await s.context.close()
    return { facts: out }
  },

  async others() {
    const s = await session()
    const out = {}
    for (const name of Object.keys(PATHS)) {
      Object.assign(s.state, { mode: "ok", body: null, only: null, retryAfter: null })
      await open(s, name)
      await s.page.waitForLoadState("networkidle")
      await sleep(300)
      out[name + ":normal"] = await facts(s.page)
    }
    // A saved training setting that cannot be read: the SQLite answer without `storage`.
    Object.assign(s.state, { mode: "down", body: { detail: DETAIL }, only: /^\/v1\/training\/preferences$/ })
    await open(s, "profile")
    await waitFor(() => s.page.evaluate(() => !document.getElementById("training-unreadable").hidden))
    out["profile:unreadable"] = await facts(s.page)
    // The workout page's two existing 503 messages stay as they were.
    Object.assign(s.state, { mode: "down", body: { detail: DETAIL }, only: PRIMARY.workout })
    await open(s, "workout")
    await waitFor(() => s.page.evaluate(() => document.getElementById("page-error").textContent !== ""))
    out["workout:sqlite"] = await facts(s.page)
    Object.assign(s.state, { mode: "down", body: { detail: "Workout details could not be read" }, only: PRIMARY.workout })
    await open(s, "workout")
    await waitFor(() => s.page.evaluate(() => document.getElementById("page-status").textContent !== "Loading workout…"))
    out["workout:detail"] = await facts(s.page)
    // A reason outside the allowlist is never shown.
    Object.assign(s.state, { mode: "down", body: { detail: DETAIL, storage: "something_else" }, only: null })
    await open(s, "records")
    await waitFor(() => s.page.evaluate(() => !document.getElementById("retry").hidden))
    out["records:unknown"] = await facts(s.page)
    await s.context.close()
    return { facts: out }
  },

  async recovery({ page: name, reason, retryAfter, switchTo, waits }) {
    const s = await session()
    Object.assign(s.state, { mode: "down", reason, retryAfter, body: null, only: null })
    // Time stands still between the steps, so only runFor moves the page's timers.
    await pauseClock(s.page)
    s.state.page = name
    await s.page.goto(base.origin + PATHS[name])
    await waitFor(() => noticeShown(s.page), 15000)
    await sleep(500)
    const steps = []
    const snap = async (label) => steps.push({ label, primary: s.state.primary, ...(await facts(s.page)) })
    await snap("loaded")
    for (let index = 0; index < 3; index += 1) {
      if (index === 1 && switchTo) Object.assign(s.state, { reason: switchTo, retryAfter: null })
      if (index === 2) s.state.mode = "ok"
      const target = s.state.primary + 1
      await s.page.clock.runFor(waits[index] * 1000 - 500)
      await sleep(500)
      await snap(`before ${index + 1}`)
      await s.page.clock.runFor(1000)
      await waitFor(() => s.state.primary >= target)
      if (index === 2) await waitFor(() => noticeEmpty(s.page))
      await s.page.waitForLoadState("networkidle")
      await sleep(600)
      await snap(`retry ${index + 1}`)
    }
    await s.context.close()
    return { steps }
  },

  async restore() {
    const out = {}
    const settle = async (page) => {
      await page.waitForLoadState("networkidle")
      await sleep(600)
    }
    // 1. Overview with daily totals on screen, then an outage met by Refresh, then recovery.
    {
      const s = await session()
      await pauseClock(s.page)
      Object.assign(s.state, { page: "overview", mode: "ok" })
      await s.page.goto(base.origin + PATHS.overview)
      await waitFor(() => s.page.evaluate(() => document.getElementById("sync-state").dataset.state !== "loading"), 15000)
      await settle(s.page)
      out["overview:shown"] = await facts(s.page)
      Object.assign(s.state, { mode: "down", reason: "starting", retryAfter: 5, body: null, only: null, status: 503 })
      await s.page.click("#refresh")
      await waitFor(() => noticeShown(s.page))
      await waitFor(() => s.page.evaluate(() => document.getElementById("refresh-error").textContent !== ""))
      await settle(s.page)
      out["overview:down"] = await facts(s.page)
      s.state.mode = "ok"
      await s.page.clock.runFor(5500)
      await waitFor(() => noticeEmpty(s.page))
      await settle(s.page)
      out["overview:back"] = await facts(s.page)
      await s.context.close()
    }
    // 2. Overview loaded during an outage; storage comes back but the lab route then fails for
    //    another reason, so the cards' lines, kept out of sight, show again.
    {
      const s = await session()
      await pauseClock(s.page)
      Object.assign(s.state, { page: "overview", mode: "down", reason: "starting", retryAfter: 5, body: null, only: null, status: 503 })
      await s.page.goto(base.origin + PATHS.overview)
      await waitFor(() => noticeShown(s.page), 15000)
      await settle(s.page)
      out["overview:cards-down"] = await facts(s.page)
      Object.assign(s.state, { only: /^\/v1\/clinical\/status$/, status: 500, body: { detail: "Synthetic failure" }, retryAfter: null })
      await s.page.clock.runFor(5500)
      await waitFor(() => noticeEmpty(s.page))
      await settle(s.page)
      out["overview:cards-back"] = await facts(s.page)
      await s.context.close()
    }
    // 3. Panels: storage comes back but the send log fails for another reason.
    {
      const s = await session()
      await pauseClock(s.page)
      Object.assign(s.state, { page: "panels", mode: "down", reason: "starting", retryAfter: 5, body: null, only: null, status: 503 })
      await s.page.goto(base.origin + PATHS.panels)
      await waitFor(() => noticeShown(s.page), 15000)
      await settle(s.page)
      out["panels:down"] = await facts(s.page)
      Object.assign(s.state, { only: /^\/v1\/clinical\/egress$/, status: 500, body: { detail: "Synthetic failure" }, retryAfter: null })
      await s.page.clock.runFor(5500)
      await waitFor(() => noticeEmpty(s.page))
      await waitFor(() => s.page.evaluate(() => document.getElementById("egress-status").textContent !== ""))
      await settle(s.page)
      out["panels:back"] = await facts(s.page)
      await s.context.close()
    }
    return { facts: out }
  },

  async hidden() {
    const s = await session({ hidden: true })
    Object.assign(s.state, { mode: "down", reason: "starting", retryAfter: 5, body: null, only: null })
    // Time stands still between the steps, so only runFor moves the page's timers.
    await pauseClock(s.page)
    s.state.page = "records"
    await s.page.goto(base.origin + PATHS.records)
    await waitFor(() => noticeShown(s.page), 15000)
    await sleep(500)
    await s.page.evaluate(() => {
      window.__hidden = true
      document.dispatchEvent(new Event("visibilitychange"))
    })
    await s.page.clock.runFor(30000)
    await sleep(800)
    const hiddenCount = s.state.primary
    await s.page.evaluate(() => {
      window.__hidden = false
      document.dispatchEvent(new Event("visibilitychange"))
    })
    await waitFor(() => s.state.primary >= 2)
    await sleep(500)
    const shownCount = s.state.primary
    const { lines } = await facts(s.page)
    await s.context.close()
    return { hiddenCount, shownCount, lines }
  },
}

let output
try {
  output = { ...(await scenarios[config.scenario](config)), ...log }
} catch (error) {
  output = { error: String(error?.stack ?? error), ...log }
} finally {
  await browser.close()
}
console.log(JSON.stringify(output))
"""
