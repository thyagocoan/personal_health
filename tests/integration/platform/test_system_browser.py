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
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
for folder in (CHECKOUT / "tests" / "unit" / "platform", CHECKOUT / "tests" / "integration"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import test_askme_browser as askme_case
import test_system_routes as routes_case

from api.platform import backup_jobs, jobs, research_jobs, system_routes, trust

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
            # One Pause uploads per width run (SYSTEM-TABS round 2): the one-a-minute limit
            # per service would refuse the second width with 429.
            limits = system_routes.RateLimits(
                limits={**system_routes.RateLimits.LIMITS, "service": (10, 60.0)}
            )
            return routes_case.make_context(
                ctx_dir, ops, local_port=local_port, revision=lambda: REVISION, limits=limits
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
    # Read-only views queue nothing; the only command is Pause uploads from the Receiver tab
    # (SYSTEM-TABS round 2), one per width run so far.
    assert harness["ops"].queued == []
    assert set(harness["ops"].services_queued) == {("receiver", "pause_uploads")}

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


TABS = ("overview", "setup", "migration", "services", "jobs", "backups", "storage", "keys",
        "askme", "receiver", "updates")  # fmt: skip
TAB_LABELS = ["Overview", "Set-up", "Data move", "Services", "Jobs", "Backups", "Storage",
              "Keys and spend", "Ask me and sharing", "Receiver", "Updates"]  # fmt: skip


BACKUP_FOLDER_TEXT = "The backup folder cannot be reached. Check that its drive is connected."
GENERAL_TEXT = "Something unexpected was reported. The code is shown for the lead."
PENDING_TEXT = (
    "A new recovery key is pending until confirmed. A pending key is dropped after 24 hours."
)


def _selected(state: dict) -> list[str]:
    return [tab["id"] for tab in state["tabs"] if tab["selected"] == "true"]


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_system_tabs_keyboard_links_and_addresses(harness, width):
    """SYSTEM-TABS: eleven tabs, Overview first; arrows, Home and End; each tab shows only its
    own panel without overflow; Back; Overview warnings link to their tab; old addresses."""
    r = run_driver(harness, width)
    assert r["pageErrors"] == [] and r.get("error") is None, r
    tabs = r["tabs"]

    loaded = tabs["loaded"]
    assert [tab["label"] for tab in loaded["tabs"]] == TAB_LABELS
    assert [tab["controls"] for tab in loaded["tabs"]] == [f"panel-{n}" for n in TABS]
    assert _selected(loaded) == ["tab-overview"] and loaded["shown"] == ["panel-overview"]
    # Roving tabindex: only the chosen tab is in the Tab order.
    assert [tab["tabindex"] for tab in loaded["tabs"]] == ["0"] + ["-1"] * 10
    # The tab list wraps inside the page: no tab past the right edge, nothing to scroll.
    assert loaded["listOverflow"] <= 0 and loaded["listRight"] <= loaded["viewport"]
    assert max(tab["right"] for tab in loaded["tabs"]) <= loaded["viewport"]

    # Overview: the summary and the set-up warning, which links to its tab; the tab shows the count.
    overview = r["overview"]
    facts = overview["facts"]
    assert list(facts) == ["Running build", "Services", "Jobs running now", "Newest backup",
                           "Set-up", "Sharing with AI"]  # fmt: skip
    assert facts["Running build"] == REVISION
    # The same states as the service cards: here every card reads Running or Finished.
    tones = [card["tone"] for card in r["services"]]
    assert set(tones) == {"ok"} and facts["Services"] == f"{len(tones)} running or finished"
    assert facts["Jobs running now"] == "None listed yet"
    assert facts["Newest backup"].endswith(" ago)")
    assert facts["Sharing with AI"] == "On"
    setup = [alert for alert in overview["alerts"] if alert["href"] == "#setup"]
    assert len(setup) == 1 and setup[0]["link"] == "Go to Set-up", overview["alerts"]
    assert setup[0]["text"].startswith("Set-up is not finished: ")
    total = len(overview["alerts"]) + overview["banners"]
    assert overview["count"] == str(total)
    assert overview["tabName"] == f"Overview{total}, {total} warning{'s' if total != 1 else ''}"

    # Keyboard: arrows wrap, Home and End; focus is visible; Enter opens the focused tab.
    keyboard = tabs["keyboard"]
    assert keyboard["keys"] == ["tab-setup", "tab-updates", "tab-overview", "tab-updates",
                                "tab-overview"]  # fmt: skip
    ring = keyboard["ring"]
    assert ring["id"] == "tab-updates" and ring["focusVisible"]
    assert ring["outline"] != "none" and ring["width"] > 0
    assert _selected(keyboard["beforeEnter"]) == ["tab-overview"]
    assert _selected(keyboard["afterEnter"]) == ["tab-updates"]
    assert keyboard["afterEnter"]["hash"] == "#updates"

    # Each tab shows its own panel only, with its heading, and the address names it.
    for name in TABS:
        state = tabs["each"][name]
        assert _selected(state) == [f"tab-{name}"] and state["shown"] == [f"panel-{name}"], name
        assert state["hash"] == f"#{name}" and state["headings"], (name, state)
    assert tabs["each"]["keys"]["headings"] == ["OpenRouter keys", "Spend"]
    assert tabs["each"]["askme"]["headings"] == ["Ask me", "Sharing"]
    # Set-up and Data move always say something: the harness has no data move.
    assert tabs["each"]["migration"]["headings"] == ["Data move"]
    assert {step: px for step, px in r["overflow"].items() if px > 0} == {}

    # Back returns to the tab shown before.
    assert tabs["back"]["hash"] == "#receiver" and _selected(tabs["back"]) == ["tab-receiver"]

    # A warning's link opens its tab and moves focus to the section heading.
    link = tabs["link"]
    assert _selected(link) == ["tab-setup"] and link["hash"] == "#setup"
    assert link["focus"] == "setup-title"

    # Set-up finished: the tab stays, says so, keeps focus on its heading, and links to the key.
    done = tabs["setupDone"]
    assert done["setupHidden"] and not done["noneHidden"]
    assert done["text"] == "Set-up is finished: every step is done or skipped."
    assert done["focus"] == "setup-none-title" and _selected(done) == ["tab-setup"]
    recovery = tabs["recoveryLink"]
    assert _selected(recovery) == ["tab-backups"] and recovery["hash"] == "#recovery-card-title"

    # Banners link to their tab; codes the page says in more detail are not repeated.
    banners = tabs["banners"]
    texts = [item["text"] for item in banners["items"]]
    assert texts[0] == "Restore incomplete" and banners["items"][0]["links"] == ["#backups"]
    assert banners["items"][1]["links"] == ["#services"]
    assert banners["items"][2:] == [
        {"text": "Three or more runs of a job in a row did not finish.", "links": ["#jobs"]},
        {"text": "The migration scratch volume still holds private copies of your old data. It "
                 "is emptied and removed once the move has been checked.",
         "links": ["#migration"]},
    ], texts  # fmt: skip
    assert not any("A restore stopped before it finished" in text for text in texts)
    assert banners["migration"].startswith("The migration scratch volume still holds")
    # Set-up is finished in this state, so the banners are the only warnings.
    assert int(banners["count"]) == len(banners["items"])
    opened = tabs["bannerLink"]
    assert _selected(opened) == ["tab-migration"] and opened["focus"] == "migration-none-title"

    # M1: every Backups reason code is a warning linked to Backups, in words or the general
    # sentence with its code. L1: a pending recovery key links to the card. L2: links are keyed
    # by their target and condition, not their words.
    round2 = r["round2"]
    codes = round2["codes"]
    backup = [(a["text"], a["key"]) for a in codes["alerts"] if a["href"] == "#backups"]
    assert backup == [
        (BACKUP_FOLDER_TEXT, "overview:#backups:backup-code:backup_folder_unavailable"),
        ("The newest backup is more than 36 hours old.", "overview:#backups:backup-code:backup_stale"),
        ("Less than 10 GB is free on the disk.", "overview:#backups:backup-code:disk_low"),
        (GENERAL_TEXT + " (made_up_code)", "overview:#backups:backup-code:made_up_code"),
    ], codes["alerts"]  # fmt: skip
    assert all(a["link"] == "Go to Backups" for a in codes["alerts"] if a["href"] == "#backups")
    pending = [a for a in codes["alerts"] if a["href"] == "#recovery-card-title"]
    assert pending == [{"text": PENDING_TEXT, "href": "#recovery-card-title",
                        "link": "Go to the recovery key under Backups",
                        "key": "overview:#recovery-card-title:recovery-pending"}]  # fmt: skip
    # L3: "Recovery key replaced" is a notice: shown, but not counted.
    assert [b["notice"] for b in codes["banners"]] == [True]
    assert codes["count"] == str(len(codes["alerts"]))
    # When the page says the age and the disk space itself, those two codes are not repeated.
    said = [a["key"] for a in round2["said"]["alerts"] if a["href"] == "#backups"]
    assert said == ["overview:#backups:backup-age", "overview:#backups:backup-disk",
                    "overview:#backups:backup-code:backup_folder_unavailable",
                    "overview:#backups:backup-code:made_up_code"]  # fmt: skip
    assert _selected(round2["pendingLink"]) == ["tab-backups"]

    # M2: Pause uploads on the Receiver tab, with the Services card's handler and status.
    assert ["receiver:pause_uploads", "Pause uploads"] in round2["receiverButtons"]
    assert not any(key == "receiver:resume_uploads" for key, _ in round2["receiverButtons"])
    pause = round2["pause"]
    assert pause["sent"] == [
        ["/v1/system/services/receiver/commands", '{"action":"pause_uploads"}']
    ]
    service_lines = [s for s in pause["status"] if s.startswith("Receiver service: ")]
    assert len(service_lines) == 1 and pause["servicesCard"] == service_lines[0].split(": ", 1)[1]
    assert pause["focus"] in ("receiver:pause_uploads", "receiver-title")

    # Addresses: a tab's own name, older section anchors and headings open the tab holding them.
    deep = tabs["deep"]
    expected = {
        "jobs": ("tab-jobs", None),
        "spend": ("tab-keys", "spend-title"),
        "sharing": ("tab-askme", "sharing-title"),
        "recovery-card-title": ("tab-backups", "recovery-card-title"),
        "updates-title": ("tab-updates", "updates-title"),
        "no-such-place": ("tab-overview", None),
    }
    for name, (tab, focus) in expected.items():
        assert _selected(deep[name]) == [tab], (name, deep[name])
        if focus:
            assert deep[name]["focus"] == focus, (name, deep[name]["focus"])
    assert _selected(tabs["sharingTab"]) == ["tab-askme"]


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
  // Drawn, though on the Services tab, which is not the one shown first (SYSTEM-TABS).
  await page.waitForSelector("#services:not([hidden])", { state: "attached" })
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

  // ----- Tabs (SYSTEM-TABS) -----
  const tabState = () => page.evaluate(() => {
    const tabs = [...document.querySelectorAll("#sys-tabs [role=tab]")]
    const list = document.querySelector("#sys-tabs").getBoundingClientRect()
    return {
      tabs: tabs.map((tab) => ({
        id: tab.id, label: tab.firstChild.textContent, selected: tab.getAttribute("aria-selected"),
        tabindex: tab.getAttribute("tabindex"), controls: tab.getAttribute("aria-controls"),
        right: Math.ceil(tab.getBoundingClientRect().right),
      })),
      shown: [...document.querySelectorAll("[role=tabpanel]")].filter((panel) => !panel.hidden && panel.getClientRects().length > 0).map((panel) => panel.id),
      hash: location.hash,
      focus: document.activeElement?.id ?? null,
      listRight: Math.ceil(list.right), listWidth: Math.ceil(list.width), viewport: window.innerWidth,
      listOverflow: document.querySelector("#sys-tabs").scrollWidth - document.querySelector("#sys-tabs").clientWidth,
    }
  })
  const areaShown = () => page.waitForFunction(() => !document.querySelector("#sys-tabs-area").hidden && document.querySelectorAll("#services-list > li h3").length >= 5)
  out.tabs = { loaded: await tabState() }
  out.overview = await page.evaluate(() => ({
    facts: Object.fromEntries([...document.querySelectorAll("#overview-body .sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])),
    alerts: [...document.querySelectorAll("#overview-body .sys-alerts > li")].map((li) => ({ text: li.querySelector("p").textContent, href: li.querySelector("a").getAttribute("href"), link: li.querySelector("a").textContent })),
    banners: document.querySelector("#banners").childElementCount,
    count: document.querySelector("#tab-overview-count").hidden ? "" : document.querySelector("#tab-overview-count [aria-hidden=true]").textContent,
    tabName: document.querySelector("#tab-overview").textContent,
  }))

  step = "tabs-keyboard"
  await page.focus("#tab-overview")
  const keys = []
  for (const key of ["ArrowRight", "End", "Home", "ArrowLeft", "ArrowRight"]) {
    await page.keyboard.press(key)
    keys.push(await page.evaluate(() => document.activeElement.id))
  }
  await page.keyboard.press("ArrowLeft")
  const ring = await page.evaluate(() => {
    const style = getComputedStyle(document.activeElement)
    return { id: document.activeElement.id, focusVisible: document.activeElement.matches(":focus-visible"), outline: style.outlineStyle, width: parseFloat(style.outlineWidth) }
  })
  // Arrows only move focus (manual activation); Enter opens the focused tab.
  const beforeEnter = await tabState()
  await page.keyboard.press("Enter")
  out.tabs.keyboard = { keys, ring, beforeEnter, afterEnter: await tabState() }

  step = "tabs-each"
  out.tabs.each = {}
  for (const name of ["overview", "setup", "migration", "services", "jobs", "backups", "storage", "keys", "askme", "receiver", "updates"]) {
    await page.click("#tab-" + name)
    out.tabs.each[name] = await tabState()
    out.tabs.each[name].headings = await page.evaluate((n) => [...document.querySelectorAll("#panel-" + n + " h2")].filter((h) => h.getClientRects().length > 0).map((h) => h.textContent), name)
    await overflow("tab-" + name)
  }

  step = "tabs-back"
  await page.goBack()
  await page.waitForFunction(() => location.hash === "#receiver")
  out.tabs.back = await tabState()

  step = "overview-link"
  await page.click("#tab-overview")
  await page.click('#overview-body a[href="#setup"]')
  await page.waitForFunction(() => document.activeElement?.id === "setup-title")
  out.tabs.link = await tabState()

  // States the fake backend does not reach, drawn by the page's own render() over its own
  // overview (classic script globals); the next page load below starts afresh.
  step = "setup-finished"
  await page.evaluate(() => {
    overview = { ...overview, setup: { ...overview.setup, complete: true } }
    render()
  })
  out.tabs.setupDone = {
    ...(await tabState()),
    setupHidden: await hidden("#setup"),
    noneHidden: await hidden("#setup-none"),
    text: await textOf("#setup-none-text"),
  }
  await overflow("setup-finished")
  await page.click('#setup-none a[href="#recovery-card-title"]')
  await page.waitForFunction(() => document.activeElement?.id === "recovery-card-title")
  out.tabs.recoveryLink = await tabState()

  step = "banners"
  await page.click("#tab-overview")
  await page.evaluate(() => {
    overview = {
      ...overview,
      revision: { ...overview.revision, agree: false },
      restore: { state: "incomplete", at: overview.generated_at, code: null },
      warnings: ["restore_incomplete", "job_failing", "migration_scratch_not_empty"],
    }
    render()
  })
  out.tabs.banners = await page.evaluate(() => ({
    items: [...document.querySelectorAll("#banners > *")].map((box) => ({
      text: box.querySelector("p")?.textContent ?? box.textContent,
      links: [...box.querySelectorAll("a")].map((a) => a.getAttribute("href")),
    })),
    count: document.querySelector("#tab-overview-count [aria-hidden=true]")?.textContent ?? "",
    migration: document.querySelector("#migration-warnings").textContent,
  }))
  await overflow("banners")
  await page.click('#banners a[href="#migration"]')
  await page.waitForFunction(() => location.hash === "#migration" && document.activeElement?.id === "migration-none-title")
  out.tabs.bannerLink = await tabState()

  // Round 2: every Backups reason code (M1), a pending recovery key (L1), and a notice that the
  // tab count leaves out (L3).
  const alertsNow = () => page.evaluate(() => ({
    alerts: [...document.querySelectorAll("#overview-body .sys-alerts > li")].map((li) => ({
      text: li.querySelector("p").textContent, href: li.querySelector("a").getAttribute("href"),
      link: li.querySelector("a").textContent, key: li.querySelector("a").dataset.key,
    })),
    banners: [...document.querySelectorAll("#banners > *")].map((box) => ({ notice: box.dataset.notice === "true", title: box.querySelector("p")?.textContent ?? box.textContent })),
    count: document.querySelector("#tab-overview-count").hidden ? "" : document.querySelector("#tab-overview-count [aria-hidden=true]").textContent,
  }))
  step = "backup-codes"
  await page.click("#tab-overview")
  await page.evaluate(() => {
    overview = {
      ...overview, warnings: [], restore: null, revision: { ...overview.revision, agree: true },
      backups: { ...overview.backups, newest_at: overview.generated_at, free_bytes: 500e9,
        reason_codes: ["backup_folder_unavailable", "backup_stale", "disk_low", "made_up_code"] },
      recovery: { ...overview.recovery, pending: true, pending_since: overview.generated_at, replaced_at: overview.generated_at },
    }
    render()
  })
  out.round2 = { codes: await alertsNow() }
  await overflow("backup-codes")
  step = "backup-codes-said"
  await page.evaluate(() => {
    const old = new Date(Date.parse(overview.generated_at) - 3 * 86400000).toISOString()
    overview = { ...overview, backups: { ...overview.backups, newest_at: old, free_bytes: 5e9 } }
    render()
  })
  out.round2.said = await alertsNow()
  await page.click('#overview-body a[href="#recovery-card-title"]')
  await page.waitForFunction(() => document.activeElement?.id === "recovery-card-title")
  out.round2.pendingLink = await tabState()

  // M2: Pause uploads on the Receiver tab sends the receiver service's command, as on Services.
  step = "receiver-pause"
  await page.click("#tab-receiver")
  out.round2.receiverButtons = await page.evaluate(() => [...document.querySelectorAll("#receiver-body button")].map((b) => [b.dataset.key, b.textContent]))
  const sent = []
  const onRequest = (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.startsWith("/v1/system/services/")) sent.push([new URL(request.url()).pathname, request.postData()])
  }
  page.on("request", onRequest)
  await page.click('#receiver-body [data-key="receiver:pause_uploads"]')
  await page.waitForFunction(() => [...document.querySelectorAll("#receiver-body .sys-command-status")].some((p) => p.textContent.startsWith("Receiver service: ")))
  page.off("request", onRequest)
  out.round2.pause = {
    sent,
    status: await page.evaluate(() => [...document.querySelectorAll("#receiver-body .sys-command-status")].map((p) => p.textContent)),
    servicesCard: await page.evaluate(() => document.querySelector("#services-list li:has(#service-receiver) .sys-command-status")?.textContent ?? null),
    focus: await page.evaluate(() => document.activeElement?.dataset.key ?? document.activeElement?.id ?? null),
  }
  await overflow("receiver-pause")

  step = "deep-links"
  out.tabs.deep = {}
  for (const name of ["jobs", "spend", "sharing", "recovery-card-title", "updates-title", "no-such-place"]) {
    await page.goto("about:blank")
    await page.goto(base.origin + "/system#" + name)
    await areaShown()
    if (!["jobs", "no-such-place"].includes(name)) await page.waitForFunction(() => document.activeElement && document.activeElement !== document.body)
    out.tabs.deep[name] = await tabState()
  }
  await page.goto("about:blank")
  await page.goto(base.origin + "/system#askme")
  await areaShown()
  await waitTag("Sharing is on")
  await page.waitForFunction(() => document.querySelector("#askme-load").textContent === "")
  out.tabs.sharingTab = await tabState()
  await overflow("sharing-tab")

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


# --------------------------------------------------------------------------- SYSTEM-LIVE

# The command that started the research run, with a cap on new papers (SYSTEM-LIVE caps).
LIVE_COMMAND = 9001
# research.daily's real params, but with a wider new-papers bound on the page than on the server
# (a newer page over an older build), so the server's own 422 invalid_params can be reached.
DAILY_SPEC = next(spec for spec in research_jobs.JOBS if spec.kind == "research.daily")
CAPS_SCHEMA = {**DAILY_SPEC.params_schema(),
               "max_new_items": {"type": "int", "min": 1, "max": 200000}}  # fmt: skip
LIVE_IDS = {"research.daily": 501, "research.model_fetch": 502, "backup.manual": 503,
            "research.prices": 504}  # fmt: skip


def live_jobs() -> tuple[list[dict], dict[int, dict], dict[str, list[int]]]:
    """Four synthetic running jobs, one per estimate: the first research run (c), a model
    download with a bytes and files pair (a), a backup with three earlier runs (b) and a price
    refresh past its one earlier run's time (b, passed)."""

    def run(kind: str, minutes: int, progress: dict) -> dict:
        return {"id": LIVE_IDS[kind], "kind": kind, "state": "running", "trigger": "run_now",
                "command_id": LIVE_COMMAND if kind == "research.daily" else None,
                "started_at": _iso(NOW - timedelta(minutes=minutes)), "finished_at": None,
                "heartbeat_at": _iso(NOW), "error_codes": [], "exit_code": None,
                "progress": progress, "log": []}  # fmt: skip

    runs = {
        "research.daily": run("research.daily", 12, {
            "phase": "sources.batch", "step": 0, "steps": 4,
            "counts": {"requests": 40, "fetched": 12, "new_items": 5, "sources_ok": 3,
                       "sources_failed": 0}}),
        "research.model_fetch": run("research.model_fetch", 5, {
            "phase": "download", "step": 0, "steps": 1,
            "counts": {"files_total": 4, "files_done": 1, "bytes_total": 1_000_000_000,
                       "bytes_done": 250_000_000}}),
        "backup.manual": run("backup.manual", 10, {"phase": "dump"}),
        "research.prices": run("research.prices", 40, {"phase": "fetch", "counts": {
            "models_total": 300, "models_compliant": 120}}),
    }  # fmt: skip
    workers = {"backup.manual": "health"}
    jobs_ = [{"kind": kind, "worker": workers.get(kind, "research"), "web_allowed": True,
              "schedulable": False, "schedule": None, "failing": False,
              "params_schema": CAPS_SCHEMA if kind == "research.daily" else {},
              "last_run": None if kind in ("research.daily", "research.model_fetch") else {
                  "state": "succeeded", "started_at": _iso(NOW - timedelta(days=1)),
                  "finished_at": _iso(NOW - timedelta(days=1) + timedelta(minutes=30))},
              "active_run": {k: v for k, v in item.items() if k != "log"}}
             for kind, item in runs.items()]  # fmt: skip
    durations = {"backup.manual": [1800, 1700, 1900], "research.prices": [600]}
    return jobs_, {item["id"]: item for item in runs.values()}, durations


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_system_running_now_live_progress_and_estimates(harness, width):
    """SYSTEM-LIVE: Running now on Overview and the same detail on Jobs, for each estimate."""
    ops = harness["ops"]
    saved = (ops.overview, ops.runs, ops.durations, dict(ops.command_params), ops.registry)
    ops.overview, ops.runs, ops.durations = live_jobs()
    ops.registry = jobs.Registry({**ops.registry.jobs, DAILY_SPEC.kind: DAILY_SPEC})
    ops.command_params[LIVE_COMMAND] = {"max_new_items": 50}
    try:
        config = {"base": harness["base"], "packageJson": str(askme_case.WEB_PACKAGE),
                  "width": width, "ids": LIVE_IDS,
                  "screenshots": str(Path(os.environ[LOG_DIR]).resolve())
                  if os.environ.get(LOG_DIR) else None}  # fmt: skip
        r = askme_case.run_node(harness["work"], LIVE_DRIVER, config, f"system-live-{width}")
    finally:
        ops.overview, ops.runs, ops.durations, ops.command_params, ops.registry = saved
        sent = [entry for entry in ops.queued if entry[0] == "research.daily"]
        ops.queued[:] = [entry for entry in ops.queued if entry[0] != "research.daily"]
    assert r["pageErrors"] == [] and r["external"] == [], r
    # The only refusal is the dashboard's 422 for a cap the current job does not take.
    refused = "caps-refused: 422 /v1/system/jobs/research.daily/commands"
    assert r["statuses"] == [refused], r["statuses"]
    assert [line for line in r["console"] if "status of 422" not in line] == [], r["console"]
    assert {step: px for step, px in r["overflow"].items() if px > 0} == {}

    blocks = {block["name"]: block for block in r["blocks"]}
    assert list(blocks) == ["Daily research update", "Download the search model", "Backup now",
                            "Refresh model prices"]  # fmt: skip
    daily = blocks["Daily research update"]
    assert daily["line"] == "Step 1 of 4 · Reading sources"
    assert daily["facts"]["Time so far"] == "12 min"
    assert daily["facts"]["Estimated finish"] == "Not known yet: this is the first run"
    # The cap the run was started with, beside its count; the other cap was not set.
    assert daily["facts"]["Papers this run"] == "5 of 50"
    assert "Chunks vectorised this run" not in daily["facts"]
    assert [k for k in daily["facts"] if k not in ("Time so far", "Estimated finish")] == [
        "Papers this run", "Requests", "Downloaded", "New papers", "Chunks", "Vectorised", "Summaries",
        "Sources OK", "Sources failed"]  # fmt: skip
    assert daily["facts"]["Requests"] == "40" and daily["facts"]["Sources failed"] == "0"
    assert daily["facts"]["Chunks"] == "Not reported yet"  # not zero
    assert daily["note"] is None and daily["link"] == "#job-research-daily"
    assert daily["bar"] == {"value": 0, "max": 4, "text": "Step 1 of 4"}

    fetch = blocks["Download the search model"]  # (a): 250 MB of 1 GB in 5 minutes
    assert fetch["line"] == "Step 1 of 1 · Downloading"
    assert re.fullmatch(r"About .+, in about 15 minutes", fetch["facts"]["Estimated finish"]), fetch
    assert fetch["note"] == "An estimate from the progress so far. It changes as the job goes on."
    assert fetch["facts"]["Downloaded so far"] == "250 MB" and fetch["facts"]["Files done"] == "1"
    assert fetch["bar"]["max"] == 1 and abs(fetch["bar"]["value"] - 0.25) < 1e-9

    backup = blocks["Backup now"]  # (b): median 1800 s of 3 runs, 10 minutes so far
    assert backup["line"] == "Copying the databases"
    assert re.fullmatch(r"About .+, in about 20 minutes", backup["facts"]["Estimated finish"])
    assert backup["note"] == "An estimate from the middle time of the last 3 finished runs."
    assert backup["bar"] is None  # no measure of progress, so no bar
    prices = blocks["Refresh model prices"]  # (b) passed: 600 s, 40 minutes so far
    assert prices["facts"]["Estimated finish"] == "Taking longer than estimated"
    assert prices["note"] == "An estimate from how long the last finished run took."

    # Live: a newer progress from the run poll reaches Overview within a few seconds, and the
    # overview itself is read again while jobs run.
    assert r["live"]["requests"] == "140", r["live"]
    assert r["live"]["overviewReads"] >= 2, r["live"]

    # The link opens Jobs on the job's card, which shows the same detail.
    jobs_tab = r["jobs"]
    assert jobs_tab["selected"] == "tab-jobs" and jobs_tab["focus"] == "job-research-daily"
    assert jobs_tab["head"].startswith("Running · Step 1 of 4 · Reading sources · started ")
    assert jobs_tab["facts"]["Estimated finish"] == "Not known yet: this is the first run"
    assert jobs_tab["facts"]["Requests"] == "140"
    assert jobs_tab["facts"]["Chunks"] == "Not reported yet"
    assert list(jobs_tab["facts"])[:3] == ["Time so far", "Estimated finish", "Papers this run"]

    # The Run dialog: both limits optional and blank; a bad number is caught on the page; a
    # refused cap is said in the dialog; blank limits are not sent.
    caps = r["caps"]
    assert caps["fields"] == [
        ["Years to fill in", "0", "From 0 to 6."],
        ["Most new papers this run", "", "Leave blank for no limit. From 1 to 200,000."],
        ["Most text chunks to vectorise this run", "",
         "Leave blank for no limit. From 1 to 1,000,000."],
        # RESEARCH-BATCH-2: the enrichment limit (research_jobs MAX_ENRICH).
        ["Most papers each licence and open-access check covers this run", "",
         "Leave blank for no limit. From 1 to 100,000."],
    ], caps["fields"]  # fmt: skip
    assert caps["local"] == {"error": "Enter a whole number from 1 to 200000. Or leave it blank "
                             "for no limit.", "invalid": "true", "posts": 0}  # fmt: skip
    assert caps["refused"]["posts"] == [{"action": "run_now", "params": {
        "backfill_years": 0, "max_new_items": 150000}}]  # fmt: skip
    assert caps["refused"]["error"] == (
        "The dashboard did not accept these options, so nothing was started. Check the limits, "
        "or leave them blank for no limit."
    )
    assert caps["refused"]["open"] and caps["refused"]["focus"] == "run-param-max_new_items"
    assert caps["accepted"]["posts"] == [{"action": "run_now", "params": {
        "backfill_years": 0, "max_new_items": 50}}]  # fmt: skip
    assert not caps["accepted"]["open"]
    assert caps["blank"]["fields"] == ["0", "", "", ""]  # a new dialog starts blank again
    assert caps["blank"]["posts"] == [{"action": "run_now", "params": {"backfill_years": 0}}]
    assert not caps["blank"]["open"]
    assert sent == [("research.daily", "run_now", {"backfill_years": 0, "max_new_items": 50}),
                    ("research.daily", "run_now", {"backfill_years": 0})]  # fmt: skip


LIVE_DRIVER = r"""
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
try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  let bump = false
  let overviewReads = 0
  await context.route("**/*", async (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin) {
      out.external.push(url.href)
      return route.abort()
    }
    if (url.pathname === "/v1/system/overview") overviewReads += 1
    // A newer progress for the research run, as the worker would write it.
    if (bump && url.pathname === "/v1/system/runs/" + config.ids["research.daily"]) {
      const response = await route.fetch()
      const body = await response.json()
      body.run.progress.counts.requests = 140
      body.progress = body.run.progress
      return route.fulfill({ response, json: body })
    }
    return route.continue()
  })
  const page = await context.newPage()
  page.on("console", (message) => { if (message.type() === "error") out.console.push(step + ": " + message.text()) })
  page.on("pageerror", (error) => out.pageErrors.push(step + ": " + String(error)))
  page.on("response", (response) => {
    const url = new URL(response.url())
    if (url.pathname.startsWith("/v1/") && response.status() >= 400) out.statuses.push(step + ": " + response.status() + " " + url.pathname)
  })
  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    if (config.screenshots) await page.screenshot({ path: join(config.screenshots, `system-live-${config.width}-${name}.png`), fullPage: true, style: ".health-skip-link{display:none!important}" })
  }
  const blocks = () => page.evaluate(() => [...document.querySelectorAll("#running-now .sys-live")].map((block) => ({
    name: block.querySelector("h4").textContent,
    line: block.querySelector(".sys-run-head").textContent,
    facts: Object.fromEntries([...block.querySelectorAll(".sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])),
    note: block.querySelector(".sys-estimate-note")?.textContent ?? null,
    link: block.querySelector("a").getAttribute("href"),
    bar: (() => { const bar = block.querySelector("progress"); return bar ? { value: bar.value, max: bar.max, text: bar.getAttribute("aria-valuetext") } : null })(),
  })))

  step = "loaded"
  await page.goto(base.origin + "/system")
  await page.waitForFunction(() => !document.querySelector("#running-now").hidden && document.querySelectorAll("#running-now .sys-live").length === 4)
  out.blocks = await blocks()
  await overflow("overview")

  step = "live"
  const before = overviewReads
  bump = true
  await page.waitForFunction(() => [...(document.querySelectorAll("#running-now .sys-live")[0]?.querySelectorAll(".sys-facts") ?? [])].some((dl) => dl.textContent.includes("Requests140")), null, { timeout: 15000 })
  await page.waitForTimeout(9000)
  out.live = {
    requests: (await blocks())[0].facts.Requests,
    overviewReads: overviewReads - before,
  }

  step = "jobs"
  await page.click('#running-now a[href="#job-research-daily"]')
  await page.waitForFunction(() => document.activeElement?.id === "job-research-daily")
  out.jobs = await page.evaluate(() => {
    const card = document.querySelector("#job-research-daily").closest("li")
    return {
      selected: document.querySelector("[role=tab][aria-selected=true]").id,
      focus: document.activeElement.id,
      head: card.querySelector(".sys-run-head").textContent,
      facts: Object.fromEntries([...card.querySelectorAll(".sys-run-counts .sys-facts > div")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent])),
    }
  })
  await overflow("jobs")

  // Run dialog limits (SYSTEM-LIVE caps).
  const posts = []
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/v1/system/jobs/research.daily/commands") posts.push(JSON.parse(request.postData()))
  })
  const dialogOpen = () => page.evaluate(() => document.querySelector("#run-dialog").open)
  step = "caps-dialog"
  await page.click('[data-key="job:research.daily:run_now"]')
  await page.waitForFunction(() => document.querySelector("#run-dialog").open)
  out.caps = {
    fields: await page.evaluate(() => [...document.querySelectorAll("#run-fields .field")].map((field) => [
      field.querySelector("label").textContent, field.querySelector("input").value, field.querySelector(".hint").textContent,
    ])),
  }
  await overflow("caps-dialog")
  step = "caps-local"
  await page.fill("#run-param-max_new_items", "0")
  await page.click("#run-start")
  await page.waitForFunction(() => document.querySelector("#run-param-max_new_items-error").textContent !== "")
  out.caps.local = {
    error: await page.evaluate(() => document.querySelector("#run-param-max_new_items-error").textContent),
    invalid: await page.evaluate(() => document.querySelector("#run-param-max_new_items").getAttribute("aria-invalid")),
    posts: posts.length,
  }
  step = "caps-refused"
  await page.fill("#run-param-max_new_items", "150000")
  await page.click("#run-start")
  await page.waitForFunction(() => document.querySelector("#run-error").textContent !== "")
  out.caps.refused = {
    posts: [...posts],
    error: await page.evaluate(() => document.querySelector("#run-error").textContent),
    open: await dialogOpen(),
    focus: await page.evaluate(() => document.activeElement?.id ?? null),
  }
  await overflow("caps-refused")
  step = "caps-accepted"
  await page.fill("#run-param-max_new_items", "50")
  await page.click("#run-start")
  await page.waitForFunction(() => !document.querySelector("#run-dialog").open)
  out.caps.accepted = { posts: posts.slice(1), open: await dialogOpen() }
  step = "caps-blank"
  // The page polls quickly while the command waits; the button is drawn again, so find it anew.
  await page.click('[data-key="job:research.daily:run_now"]')
  await page.waitForFunction(() => document.querySelector("#run-dialog").open)
  const blankFields = await page.evaluate(() => [...document.querySelectorAll("#run-fields input")].map((input) => input.value))
  await page.click("#run-start")
  await page.waitForFunction(() => !document.querySelector("#run-dialog").open)
  out.caps.blank = { fields: blankFields, posts: posts.slice(2), open: await dialogOpen() }
} catch (error) {
  out.error = String(error?.stack ?? error)
  out.step = step
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
