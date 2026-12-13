"""Opt-in browser checks for ASKME-11, CONT-10b and EXAMS-12.

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_nav_records_browser.py``.
Without that variable every test is skipped. Needs Node and the Playwright package under
``src/web/node_modules`` with its Chromium installed.

* ASKME-11 and CONT-10b: the shared sidebar on every dashboard page lists **Ask me** after
  **Research** and **System** after **Profile**, each with its icon, marks only the current page,
  fits at 320 px and 1280 px, and reaches both links by keyboard (through the Menu button at
  320 px).
* EXAMS-12: Medical records no longer holds the exam plan or the appointment reminder. A link
  card names where they are, and the old addresses ``/records#followup-title`` and
  ``/records#plan-title`` open the Plan next exams tab on Blood panels, replacing the address.

The harness follows ``test_storage_states_browser.py``: a throwaway profile, the real owner app
on an ephemeral loopback port with ``LOCAL_PORT`` set to it and OpenRouter isolated, and a Node
driver that aborts any other host. No data is seeded; nothing contacts ports 3110, 8743 or 8745.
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

NAV = [
    "/#overview", "/health", "/#cardiovascular", "/panels", "/#training", "/#sleep",
    "/#body-composition", "/nutrition", "/records", "/timeline", "/medicines", "/research",
    "/askme", "/#data-sources", "/profile", "/system",
]  # fmt: skip
# Page address and the nav link it marks as current.
PAGES = {
    "/records": "/records",
    "/askme": "/askme",
    "/system": "/system",
    "/panels": "/panels",
    "/profile": "/profile",
    "/research": "/research",
}
CARD_LINK = "Plan next exams is on Blood panels"
CARD_HINT = (
    "Test requests you save here still add their tests to it. Your appointment reminder is set "
    "there too."
)
# Pages whose data routes are not set up in this profile answer 4xx or 5xx; the browser logs
# "Failed to load resource" for each. Nothing else may reach the console.
LOAD_FAILURE = "Failed to load resource"


@pytest.fixture(scope="module")
def h(tmp_path_factory):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("nav-records-browser")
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


def run(h: dict, scenario: str, **options) -> dict:
    config = {"base": h["base"], "packageJson": str(WEB_PACKAGE), "scenario": scenario, "nav": NAV,
              "pages": PAGES, **options}  # fmt: skip
    path = h["work"] / f"config-{scenario}-{time.monotonic_ns()}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    # A fixed program and a temporary file argument; nothing comes from the network.
    completed = subprocess.run(
        ["node", str(h["work"] / "driver.mjs"), str(path)],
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
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]
    other = [text for text in result["console"] if LOAD_FAILURE not in text]
    assert other == [], other
    return result


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [320, 1280])
def test_every_page_lists_ask_me_and_system_and_reaches_them_by_keyboard(h, width, scheme):
    result = run(h, "nav", width=width, scheme=scheme)
    for path, current in PAGES.items():
        seen = result["pages"][path]
        assert seen["hrefs"] == NAV, (path, seen["hrefs"])
        assert seen["current"] == [current], (path, seen["current"])
        assert seen["texts"]["/askme"] == "Ask me" and seen["texts"]["/system"] == "System"
        # theme.js drew the neutral icon chip on both new links.
        assert seen["icons"] == {"/askme": "neutral", "/system": "neutral"}, (path, seen["icons"])
        assert seen["overflow"] <= 0, (path, width, seen["overflow"])
        # Both links lie inside the viewport once shown, and Tab reaches them in nav order.
        for href in ("/askme", "/system"):
            box = seen["boxes"][href]
            assert box and box["left"] >= 0 and box["right"] <= width + 0.5, (path, href, box)
        tabbed = seen["tabbed"]
        assert "/askme" in tabbed and "/system" in tabbed, (path, tabbed)
        assert tabbed.index("/research") + 1 == tabbed.index("/askme"), (path, tabbed)
        assert tabbed.index("/profile") + 1 == tabbed.index("/system"), (path, tabbed)
        # Enter on the focused link opens the page.
        assert seen["followed"] == "/system", (path, seen["followed"])


@pytest.mark.parametrize("width", [320, 1280])
def test_records_shows_a_link_card_where_the_plan_was(h, width):
    result = run(h, "records", width=width)
    facts = result["records"]
    assert facts["loaded"] is True and facts["overflow"] <= 0, facts
    assert facts["sidebarHeadings"] == ["Plan next exams", "Exam coverage"], facts
    assert facts["card"] == {"link": CARD_LINK, "href": "/panels#plan", "hint": CARD_HINT}
    assert facts["intro"] == [
        ["Documents", "#documents-title"],
        ["Lab results", "#results-title"],
        ["Plan next exams (Blood panels)", "/panels#plan"],
    ]
    # Nothing of the old plan or reminder cards is left on the page.
    assert facts["leftovers"] == [], facts["leftovers"]
    assert facts["requests"] == [], facts["requests"]
    # Following the card opens the Plan next exams tab on Blood panels.
    assert facts["followed"] == {
        "url": "/panels#plan",
        "planSelected": "true",
        "planHidden": False,
        "allTestsHidden": True,
    }


def test_old_records_addresses_open_the_plan_tab_on_blood_panels(h):
    result = run(h, "moved", width=1280)
    moved = result["moved"]
    assert moved["followup-title"] == {
        "url": "/panels#plan", "planSelected": "true", "planHidden": False, "back": "about:blank",
        "focus": "plan",
    }  # fmt: skip
    assert moved["plan-title"] == {
        "url": "/panels#reminder-title", "planSelected": "true", "planHidden": False,
        "back": "about:blank", "focus": "reminder-title",
    }  # fmt: skip
    # A hash change on an open records page is caught too, and other addresses stay.
    assert moved["hashchange"] == "/panels#plan"
    assert moved["kept"] == "/records#documents-title"


# --------------------------------------------------------------------------- Node driver


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const origin = new URL(config.base).origin
const out = { console: [], pageErrors: [], external: [] }
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const local = (url) => url.startsWith(origin) ? url.slice(origin.length) : url

async function session(width = 1280, scheme = "light") {
  const context = await browser.newContext({
    viewport: { width, height: 900 }, colorScheme: scheme, locale: "en-AU", serviceWorkers: "block",
  })
  const requests = []
  await context.route("**/*", (route) => {
    const url = route.request().url()
    if (new URL(url).origin !== origin) {
      out.external.push(url)
      return route.abort()
    }
    requests.push(route.request().method() + " " + local(url))
    return route.continue()
  })
  const page = await context.newPage()
  page.on("console", (m) => { if (m.type() === "error") out.console.push(local(page.url()) + " " + m.text()) })
  page.on("pageerror", (e) => out.pageErrors.push(String(e)))
  return { context, page, requests }
}

async function settle(page) {
  await page.waitForLoadState("networkidle")
  await sleep(300)
}

try {
  if (config.scenario === "nav") {
    const { context, page } = await session(config.width, config.scheme)
    out.pages = {}
    for (const path of Object.keys(config.pages)) {
      await page.goto(origin + path)
      await settle(page)
      const facts = await page.evaluate(() => {
        const links = [...document.querySelectorAll(".health-category-links a")]
        const texts = {}
        const icons = {}
        for (const link of links) {
          const href = link.getAttribute("href")
          texts[href] = link.textContent.trim()
          if (href === "/askme" || href === "/system") {
            const chip = link.querySelector(".health-nav-icon")
            icons[href] = chip && chip.querySelector("svg") ? chip.dataset.category : null
          }
        }
        return {
          hrefs: links.map((link) => link.getAttribute("href")),
          current: links.filter((link) => link.getAttribute("aria-current") === "page").map((link) => link.getAttribute("href")),
          texts, icons,
          overflow: document.documentElement.scrollWidth - window.innerWidth,
        }
      })
      // Keyboard: from the wordmark, Tab (opening the Menu first when it is shown).
      await page.focus(".health-wordmark")
      const toggle = page.locator(".health-menu-toggle")
      if (await toggle.isVisible()) {
        await page.keyboard.press("Tab")
        facts.toggleFocused = await page.evaluate(() => document.activeElement?.classList.contains("health-menu-toggle"))
        await page.keyboard.press("Enter")
      }
      facts.tabbed = []
      for (let step = 0; step < 30; step += 1) {
        await page.keyboard.press("Tab")
        const href = await page.evaluate(() => document.activeElement?.closest(".health-category-links") ? document.activeElement.getAttribute("href") : null)
        if (href === null) { if (facts.tabbed.length) break; continue }
        facts.tabbed.push(href)
        if (href === "/system") break
      }
      facts.boxes = await page.evaluate(() => Object.fromEntries(["/askme", "/system"].map((href) => {
        const rect = document.querySelector(`.health-category-links a[href="${href}"]`)?.getBoundingClientRect()
        return [href, rect && rect.width > 0 ? { left: rect.left, right: rect.right } : null]
      })))
      facts.overflow = Math.max(facts.overflow, await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth))
      await Promise.all([page.waitForURL("**/system"), page.keyboard.press("Enter")])
      facts.followed = local(page.url())
      out.pages[path] = facts
    }
    await context.close()
  }

  if (config.scenario === "records") {
    const { context, page, requests } = await session(config.width)
    await page.goto(origin + "/records")
    await page.waitForFunction(() => !document.getElementById("records-layout").inert)
    await settle(page)
    const facts = await page.evaluate(() => {
      const card = document.querySelector(".sidebar .plan-moved")
      const leftovers = ["followup", "followup-form", "followup-title", "booking-note", "followup-calendar",
        "reminder-form", "reminder-entry", "next-test", "calendar-link", "remove-reminder", "plan-title", "next-date"]
        .filter((id) => document.getElementById(id))
      for (const text of ["Blood-test reminder", "Add to checklist", "Exam checklist", "Mark complete"]) {
        if (document.body.textContent.includes(text)) leftovers.push(text)
      }
      return {
        loaded: document.getElementById("refresh-status").textContent === "",
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        sidebarHeadings: [...document.querySelectorAll(".sidebar h2")].map((node) => node.textContent.trim()),
        card: card && {
          link: card.querySelector("a").textContent.trim(),
          href: card.querySelector("a").getAttribute("href"),
          hint: card.querySelector(".hint").textContent.trim(),
        },
        intro: [...document.querySelectorAll(".intro-actions a")].map((a) => [a.textContent.trim(), a.getAttribute("href")]),
        leftovers,
      }
    })
    // The page no longer asks for the order-form lines or anything of the plan.
    facts.requests = requests.filter((line) => /\/v1\/(panels\/booking|clinical\/(followup|reminder))/.test(line))
    await Promise.all([page.waitForURL("**/panels#plan"), page.click(".plan-moved a")])
    await settle(page)
    facts.followed = await page.evaluate(() => ({
      url: location.pathname + location.hash,
      planSelected: document.getElementById("tab-plan").getAttribute("aria-selected"),
      planHidden: document.getElementById("plan").hidden,
      allTestsHidden: document.getElementById("all-tests").hidden,
    }))
    out.records = facts
    await context.close()
  }

  if (config.scenario === "moved") {
    const { context, page } = await session(config.width)
    out.moved = {}
    for (const name of ["followup-title", "plan-title"]) {
      await page.goto("about:blank")
      await page.goto(origin + "/records#" + name)
      await page.waitForURL("**/panels#*")
      await settle(page)
      const seen = await page.evaluate(() => ({
        url: location.pathname + location.hash,
        planSelected: document.getElementById("tab-plan").getAttribute("aria-selected"),
        planHidden: document.getElementById("plan").hidden,
        focus: document.activeElement?.id ?? null,
      }))
      await page.goBack()
      seen.back = page.url()
      out.moved[name] = seen
    }
    await page.goto(origin + "/records#documents-title")
    await page.waitForFunction(() => !document.getElementById("records-layout").inert)
    await settle(page)
    out.moved.kept = local(page.url())
    await Promise.all([page.waitForURL("**/panels#plan"), page.evaluate(() => { location.hash = "followup-title" })])
    out.moved.hashchange = local(page.url())
    await context.close()
  }
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
