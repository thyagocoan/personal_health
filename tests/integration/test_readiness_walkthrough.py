"""QA-FINAL-1: an end-to-end walkthrough of the real owner app with synthetic data only.

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_readiness_walkthrough.py``.
Without that variable every test is skipped, and ``tests/integration`` is outside the default
``testpaths`` anyway. Needs Node and the Playwright package under ``src/web/node_modules`` with
its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel). ``PHI_TEST_BROWSER_LOG=<dir>``
writes the raw observations of each driver run there.

Unlike the per-page browser tests, nothing here is intercepted: every page and ``/v1/`` request
goes to ``create_app(home, config, owner=True)`` from ``api.local_sync`` with its lifespan on,
served by uvicorn on an ephemeral loopback port (``api.local_sync.LOCAL_PORT`` patched so
same-origin writes are accepted). The profile comes from ``create_profile`` in a temporary
directory; Apple Health data is posted to the real receiver app in-process; OpenRouter is
isolated (``OPENROUTER_*`` removed, an empty env file). The food library is built by the real
``scripts.food_library`` write path from the synthetic inputs of ``tests/unit/test_food_library``
into a research home outside the checkout and the profile. The browser may reach only the app's
origin: any other request is aborted and recorded. Nothing contacts ports 3110, 8743 or 8745.

Dates are relative to today in Australia/Sydney (the browser's zone), so the walkthrough runs on
any day. The tests in this module share one harness and run in file order: the walkthrough
writes the data, then every page is visited at 320 and 1280 px in light and dark.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"
ZONE_NAME = "Australia/Sydney"
ZONE = ZoneInfo(ZONE_NAME)
LIVE_PORTS = {3110, 8743, 8745}

pytestmark = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

# The nav of every dashboard page, in order (the shared sidebar).
NAV = [
    "/#overview", "/health", "/#cardiovascular", "/panels", "/#training", "/#sleep",
    "/#body-composition", "/nutrition", "/records", "/timeline", "/medicines", "/research",
    "/askme", "/#data-sources", "/profile", "/system",
]  # fmt: skip
# Research is not configured in this profile, so its status route answers 503 on the pages that
# ask for it. That is the only console error allowed.
RESEARCH_503 = "503 GET /v1/research/status"
# Ask me needs PostgreSQL and the System page the container platform; neither is set up in this
# profile, so their data routes answer 404 or 503 on those two pages (ASKME-11, CONT-10b).
NOT_SET_UP = {"/askme": ("/v1/askme/",), "/system": ("/v1/system/", "/v1/askme/")}


def _not_set_up(entry: str, prefixes: tuple[str, ...]) -> bool:
    """A 404 or 503 from a route the page's feature needs and this profile does not have."""
    status, _, rest = entry.partition(" ")
    path = rest.partition(" ")[2]
    return bool(prefixes) and status in {"404", "503"} and path.startswith(prefixes)


MEDICINE = "Example medicine A"
NOTE = "Synthetic journal note for QA, slept late."
TAG = "qa-tag"
LAB = "Example analyte"


def _today() -> date:
    return datetime.now(ZONE).date()


def _stamp(day: date, clock: str) -> str:
    """An HAE date string with the Sydney offset that applies on that day."""
    hour, minute = (int(part) for part in clock.split(":"))
    moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE)
    offset = moment.strftime("%z")
    return f"{day.isoformat()} {clock}:00 {offset}"


def _apple_payloads(today: date) -> list[dict]:
    vitals = json.loads((CHECKOUT / "tests/fixtures/apple/hae_v2_vitals.json").read_text("utf-8"))
    raw = (CHECKOUT / "tests/fixtures/hae-workout-strength.json").read_text("utf-8")
    workout_day = (today - timedelta(days=3)).isoformat()
    workout = json.loads(raw.replace("2026-03-01", workout_day))
    workout["id"] = "qa-readiness-strength-1"
    recent = [today - timedelta(days=offset) for offset in range(1, 11)]
    metrics = [
        {"name": "step_count", "units": "count",
         "data": [{"date": _stamp(day, "00:00"), "qty": 4000 + day.day * 10,
                   "source": "Synthetic Watch"} for day in recent]},
        {"name": "resting_heart_rate", "units": "count/min",
         "data": [{"date": _stamp(day, "08:00"), "qty": 55 + day.day % 4,
                   "source": "Synthetic Watch"} for day in recent]},
    ]  # fmt: skip
    return [vitals, {"data": {"workouts": [workout]}}, {"data": {"metrics": metrics}}]


def _energy_payload(today: date) -> dict:
    """28 days of resting and active energy: enough recorded days for an energy target."""
    days = [today - timedelta(days=offset) for offset in range(1, 29)]
    return {
        "data": {
            "metrics": [
                {"name": "basal_energy_burned", "units": "kcal",
                 "data": [{"date": _stamp(day, "00:00"), "qty": 1650,
                           "source": "Synthetic Watch"} for day in days]},
                {"name": "active_energy", "units": "kcal",
                 "data": [{"date": _stamp(day, "00:00"), "qty": 450,
                           "source": "Synthetic Watch"} for day in days]},
            ]
        }
    }  # fmt: skip


async def _asgi_post(app, path: str, body: bytes, headers: dict) -> tuple[int, bytes]:
    events = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        events.append(message)

    await app(
        {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "https", "path": path,
            "raw_path": path.encode(), "query_string": b"",
            "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
            "client": ("127.0.0.1", 40123), "server": ("127.0.0.1", 8743),
        },
        receive,
        send,
    )  # fmt: skip
    return events[0]["status"], b"".join(event.get("body", b"") for event in events[1:])


def _build_food_library(work: Path) -> Path:
    """The real build path with the synthetic AFCD and FDC inputs of the NUT-02 unit tests."""
    for entry in (str(CHECKOUT), str(CHECKOUT / "tests" / "unit")):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    fixtures = importlib.import_module("test_food_library")
    tool = importlib.import_module("scripts.food_library")
    files = fixtures.synthetic_inputs()
    register = fixtures.synthetic_register(files)
    register_path = work / "register.json"
    register_path.write_text(json.dumps(register), encoding="utf-8")
    downloads = work / "downloads"
    downloads.mkdir()
    research_home = work / "research-home"
    summary = tool.run_build(
        register_path=register_path,
        fetch=fixtures.FakeFetch(files, register),
        home=research_home,
        checkout=CHECKOUT,
        temp_root=downloads,
    )
    assert summary["outcome"] == "built", summary
    return research_home


@dataclass
class Harness:
    base: str
    home: Path
    work: Path
    receiver: object
    token: str
    route: str
    today: date
    results: dict = field(default_factory=dict)

    def upload(self, payload: dict) -> dict:
        body = json.dumps(payload).encode()
        status, answer = asyncio.run(
            _asgi_post(
                self.receiver,
                self.route,
                body,
                {
                    "host": "127.0.0.1",
                    "content-type": "application/json",
                    "authorization": f"Bearer {self.token}",
                    "content-length": str(len(body)),
                },
            )
        )
        assert status == 200, answer
        return json.loads(answer)

    def get(self, path: str) -> tuple[int, dict, bytes]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=15) as response:  # loopback
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def point_research_home(self, research_home: Path) -> None:
        # research-ui.json needs a postgres section; this one names a closed loopback port, so
        # research stays unavailable while the food library is found through research_home.
        storage = self.home / "storage"
        storage.mkdir(exist_ok=True)
        (storage / "research-ui.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "postgres": {"host": "127.0.0.1", "port": 9, "database": "phi_research"},
                    "research_home": str(research_home),
                }
            ),
            encoding="utf-8",
        )

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "scenario": scenario,
            "zone": ZONE_NAME,
            "today": self.today.isoformat(),
            "nav": NAV,
            "medicine": MEDICINE,
            "note": NOTE,
            "tag": TAG,
            "lab": LAB,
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
def harness(tmp_path_factory):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("readiness")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in LIVE_PORTS
    today = _today()

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        receiver = create_app(home, config)
        token = (home / "upload-token").read_text(encoding="utf-8").strip()
        harness = Harness(
            base=f"http://127.0.0.1:{port}",
            home=home,
            work=work,
            receiver=receiver,
            token=token,
            route=local_sync.ROUTE,
            today=today,
        )
        for payload in _apple_payloads(today):
            assert harness.upload(payload)["stored"] >= 1
        app = create_app(home, config, owner=True)
        # The lifespan runs, as in production: it loads the medicine names for research.
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        try:
            yield harness
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


# --------------------------------------------------------------------------- calendar parsing


def parse_ics(text: str) -> list[dict]:
    """A strict reading of the feed: CRLF lines, unfolded, balanced blocks, required fields."""
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n"), text[-80:]
    lines: list[str] = []
    for raw in text.split("\r\n")[:-1]:
        if raw.startswith((" ", "\t")):
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n")), "unfolded long line"
    events: list[dict] = []
    current: dict | None = None
    depth = 0
    for line in lines:
        name, _, value = line.partition(":")
        if name == "BEGIN":
            depth += 1
            if value == "VEVENT":
                assert current is None
                current = {}
        elif name == "END":
            depth -= 1
            if value == "VEVENT":
                assert current is not None
                events.append(current)
                current = None
        elif current is not None:
            current[name.split(";", 1)[0]] = (name, value)
    assert depth == 0 and current is None
    for event in events:
        assert {"UID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY"} <= set(event), event
    return events


def local_start(event: dict) -> datetime:
    name, value = event["DTSTART"]
    if value.endswith("Z"):
        moment = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        return moment.astimezone(ZONE)
    assert "TZID=" in name, name
    zone = ZoneInfo(name.split("TZID=", 1)[1].split(";", 1)[0])
    return datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=zone).astimezone(ZONE)


def assert_private(feed: str) -> None:
    lowered = feed.lower()
    for text in (MEDICINE, NOTE, TAG, LAB, "dose", "journal", "medicine", "supplement"):
        assert text.lower() not in lowered, text


def _without_stamps(feed: str) -> str:
    return "\r\n".join(line for line in feed.split("\r\n") if not line.startswith("DTSTAMP:"))


def next_monday(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


# --------------------------------------------------------------------------- the walkthrough


def test_owner_walkthrough_records_nutrition_and_calendar(harness):
    today = harness.today
    monday = next_monday(today)

    # 1. Records: synthetic labs, a medicine with a dose, a journal note, a training plan.
    records = harness.run(
        "records",
        width=1280,
        scheme="light",
        labs=[(today - timedelta(days=20)).isoformat(), (today - timedelta(days=4)).isoformat()],
        medicineStart=(today - timedelta(days=15)).isoformat(),
        doseDay=(today - timedelta(days=10)).isoformat(),
        noteDay=(today - timedelta(days=9)).isoformat(),
    )
    steps = records["steps"]
    assert records["pageErrors"] == [] and records["external"] == []
    assert [entry for entry in records["bad"] if entry != RESEARCH_503] == [], records["bad"]
    assert [status for status, _ in steps["labs"]] == [201, 201]
    assert steps["medicineSaved"] and MEDICINE in steps["medicineList"]
    # The count line's wording is still being edited; the count and the caveat are what matter.
    assert "(may be incomplete): 1" in steps["medicineAfterDose"]
    assert steps["printUrl"] == "/medicines/print" and MEDICINE in steps["printText"]
    assert steps["printOverflow"] <= 0
    # The timeline shows the dose and the start date, then the new note with its tag.
    assert f"{MEDICINE} · Tablet · Dose logged" in steps["timelineBefore"]
    assert steps["composerStatus"].startswith("Note saved")
    assert NOTE in steps["timelineAfter"] and TAG in steps["timelineAfter"]
    # Blood panels: the medicine lane under the test with a chart.
    assert steps["laneText"] and MEDICINE in steps["laneText"]
    assert "Dose dates you logged in this period: 1" in steps["laneText"]
    assert "does not link a medicine to this result" in steps["laneText"]
    # Profile: the training plan with start times saves.
    assert steps["planStatus"] == "Your training plan is saved.", steps
    assert steps["planErrors"] == []
    assert steps["routineStatus"] == "Your weekly routine is saved."

    # 2. Nutrition without a food library: the calm not-built state, and the feed.
    empty = harness.run("nutrition-empty", width=1280, scheme="light")
    assert empty["pageErrors"] == [] and empty["external"] == [] and empty["bad"] == []
    assert empty["steps"]["libraryHidden"] is False
    assert "not built yet" in empty["steps"]["libraryText"]
    assert "Your profile, bounds and targets work without it." in empty["steps"]["libraryText"]
    assert empty["steps"]["feedHref"] == "/v1/calendar/feed.ics?timezone=Australia%2FSydney"
    status, headers, raw = harness.get("/v1/calendar/feed.ics?timezone=Australia/Sydney")
    assert status == 200 and headers["content-type"].startswith("text/calendar")
    # A subscription without the zone must not silently fall back to UTC times.
    for query in ("", "?timezone=Not/AZone", "?timezone=UTC&timezone=Australia/Sydney"):
        assert harness.get("/v1/calendar/feed.ics" + query)[0] == 422, query
    feed = raw.decode("utf-8")
    # The page's download is the same feed (DTSTAMP is the time of each request).
    assert _without_stamps(feed) == _without_stamps(empty["steps"]["download"])
    events = parse_ics(feed)
    assert_private(feed)
    summaries = {event["SUMMARY"][1] for event in events}
    assert summaries == {"Workout", "Training session"}, summaries
    sessions = [local_start(event) for event in events if event["SUMMARY"][1] == "Training session"]
    assert sessions and all(moment.strftime("%H:%M") == "06:30" for moment in sessions), sessions
    assert {moment.weekday() for moment in sessions} == {0, 3}
    assert all(moment.date() >= today for moment in sessions)

    # 3. Health page inventory, including the medicine and journal counts.
    health = harness.run("health", width=1280, scheme="light")
    assert health["pageErrors"] == [] and health["external"] == []
    inventory = health["steps"]["inventory"]
    assert inventory["medicines"] == {"listed": 1, "current": 1, "doses_logged": 1}
    assert inventory["journal"]["entries"] == 1
    assert inventory["results"]["total"] == 2 and inventory["workouts"]["total"] == 1
    page = health["steps"]["text"]
    assert "Medicines and supplements\n1 listed" in page and "Journal notes\n1 note" in page

    # 4. Food library built by the real script, found through research_home.
    harness.point_research_home(_build_food_library(harness.work))
    refused = harness.run("nutrition-a", width=1280, scheme="light")
    steps = refused["steps"]
    assert refused["pageErrors"] == [] and refused["external"] == []
    assert steps["libraryHidden"] is True
    assert steps["profileStatus"] == "Saved." and steps["profileError"] == ""
    # No recorded energy days yet: the energy target is refused with the requirement.
    assert steps["targetsEnergy"]["error"] == "These targets were not saved."
    assert "Not enough recorded days." in steps["targetsEnergy"]["messages"]
    assert [entry for entry in refused["bad"]] == [
        "422 POST /v1/nutrition/targets?timezone=Australia%2FSydney"
    ]

    # 5. With 28 recorded days: energy target, a plan for next week, solve, accept, calendar.
    assert harness.upload(_energy_payload(today))["stored"] == 56
    accepted = harness.run("nutrition-b", width=1280, scheme="dark", monday=monday.isoformat())
    steps = accepted["steps"]
    assert accepted["pageErrors"] == [] and accepted["external"] == []
    assert steps["targets"]["status"].startswith("Targets saved as version"), steps["targets"]
    assert all(add["results"] for add in steps["adds"]), steps["adds"]
    assert steps["planSave"]["error"] == "" and steps["planSave"]["status"] == "Plan saved."
    assert steps["planSolve"]["status"] == "Solved. Amounts were set against your targets."
    assert "passes the app's checks" in steps["planSolve"]["acceptance"]
    assert steps["planAccept"]["status"] == "Plan accepted.", steps["planAccept"]
    assert steps["planHead"].startswith("Accepted")
    assert steps["overflow"] <= 0
    # The breakfast moves after Monday's 06:30 session (30 min, then 45 min spacing).
    assert steps["breakfastTime"] == "07:45" and steps["breakfastMoved"]
    feed = steps["feed"]
    assert feed["status"] == 200
    events = parse_ics(feed["body"])
    assert_private(feed["body"])
    meals = sorted(local_start(event) for event in events if event["SUMMARY"][1] == "Meal")
    assert [moment.strftime("%Y-%m-%d %H:%M") for moment in meals] == [
        f"{monday.isoformat()} 07:45",
        f"{monday.isoformat()} 12:30",
        f"{monday.isoformat()} 18:30",
    ]
    assert all(event["CLASS"][1] == "PRIVATE" for event in events)
    harness.results["walkthrough"] = True


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]


@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=[f"{w}-{s}" for w, s in VIEWS])
def test_every_page_through_the_nav_at_each_width_and_theme(harness, width, scheme):
    if not harness.results.get("walkthrough"):
        pytest.skip("the walkthrough did not finish, so the pages have no data")
    result = harness.run("crawl", width=width, scheme=scheme)
    assert result["external"] == [], result["external"]
    assert set(NAV) | {"/medicines/print", "/training/workouts"} <= set(result["pages"])
    for target, seen in result["pages"].items():
        assert seen.get("missingLink") is None, target
        assert seen["pageErrors"] == [], (target, seen["pageErrors"])
        if "theme" in seen:
            assert seen["theme"] == scheme, (target, seen["theme"])
            assert seen["overflow"] <= 0, (target, seen["overflow"], seen.get("wide"))
        allowed = [RESEARCH_503] if target in {"/health", "/research"} else []
        unset = NOT_SET_UP.get(target, ())
        assert [
            entry for entry in seen["bad"] if entry not in allowed and not _not_set_up(entry, unset)
        ] == [], (target, seen["bad"])
        errors = [
            text
            for text in seen["console"]
            if ("status of 503" not in text or not allowed)
            and not (unset and re.search(r"status of (404|503)\b", text))
        ]
        assert errors == [], (target, errors)
    # One shared sidebar on every page, each of its links (and the print and workout pages
    # reached from the pages) answering 200.
    assert all(hrefs == NAV for hrefs in result["navSets"].values()), result["navSets"]
    assert result["linkStatus"], result
    assert {href: code for href, code in result["linkStatus"].items() if code != 200} == {}
    assert "/medicines/print" in result["linkStatus"]
    assert any(href.startswith("/training/workouts/") for href in result["linkStatus"])


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const origin = new URL(config.base).origin
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], bad: [], external: [], steps: {} }
let page
try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, colorScheme: config.scheme, locale: "en-AU",
    timezoneId: config.zone, serviceWorkers: "block", acceptDownloads: true,
  })
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) {
      out.external.push(route.request().url())
      return route.abort()
    }
    return route.continue()
  })
  page = await context.newPage()
  let current = "start"
  const crawl = { pages: {}, navSets: {}, linkStatus: {} }
  const rec = () => crawl.pages[current] ??= { console: [], pageErrors: [], bad: [] }
  page.on("console", (m) => {
    if (m.type() !== "error") return
    out.console.push(page.url().replace(origin, "") + " " + m.text())
    rec().console.push(m.text())
  })
  page.on("pageerror", (e) => { out.pageErrors.push(String(e)); rec().pageErrors.push(String(e)) })
  page.on("response", (r) => {
    if (r.status() < 400) return
    const line = r.status() + " " + r.request().method() + " " + r.url().replace(origin, "")
    out.bad.push(line)
    rec().bad.push(line)
  })
  const nav = async (href) => {
    const toggle = page.locator(".health-menu-toggle")
    if (await toggle.isVisible().catch(() => false) && (await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click()
    const link = page.locator(`#health-nav-panel nav a[href="${href}"]`)
    if (await link.count() === 0) return false
    await link.first().click()
    await page.waitForLoadState("networkidle")
    await page.waitForTimeout(600)
    return true
  }
  const text = (s) => page.evaluate((s) => document.querySelector(s)?.innerText ?? null, s)
  const overflow = () => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  const api = (method, path, body) => page.evaluate(async ([method, path, body]) => {
    const r = await fetch(path, { method, headers: body ? { "content-type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined })
    return [r.status, await r.text()]
  }, [method, path, body])

  await page.goto(origin + "/")
  await page.waitForLoadState("networkidle")
  const s = out.steps

  if (config.scenario === "records") {
    // Synthetic lab results through the owner route (the PDF import needs a real document).
    s.labs = []
    for (const [day, value] of [[config.labs[0], "42"], [config.labs[1], "48"]]) {
      s.labs.push(await api("POST", "/v1/clinical/results", { date: day, name: config.lab, value, unit: "ug/L", reference_range: "30-300" }))
    }
    await nav("/medicines")
    await page.click("#add-medicine")
    await page.waitForSelector("#editor[open]")
    if (await page.locator("input[name=kind][value=medicine]").isVisible()) await page.check("input[name=kind][value=medicine]")
    else await page.selectOption("#kind-select", "medicine")
    await page.fill("#med-name", config.medicine)
    if (await page.locator("input[name=form][value=tablet]").isVisible()) await page.check("input[name=form][value=tablet]")
    else await page.selectOption("#form-select", "tablet")
    await page.fill("#med-amount", "1 unit (synthetic)")
    await page.fill("#med-schedule", "Once daily (synthetic)")
    await page.fill("#med-start", config.medicineStart)
    await page.click("#editor-save")
    await page.waitForFunction(() => !document.querySelector("#editor").open, null, { timeout: 10000 })
    s.medicineSaved = true
    await page.waitForFunction((name) => document.querySelector("#med-groups").textContent.includes(name), config.medicine, { timeout: 10000 })
    s.medicineList = await text("#med-groups")
    // The list renders again after the save; at narrow widths the card folds behind Details.
    await page.waitForSelector(".med-card-toggle", { state: "attached" })
    await page.waitForTimeout(300)
    const log = page.getByRole("button", { name: /Log a dose/ }).first()
    if (!(await log.isVisible())) await page.locator(".med-card-toggle").first().click()
    await log.click()
    await page.waitForSelector("#dose-editor[open]")
    await page.fill("#dose-date", config.doseDay)
    await page.fill("#dose-time", "08:00")
    await page.click("#dose-save")
    await page.waitForFunction(() => !document.querySelector("#dose-editor").open, null, { timeout: 10000 })
    await page.waitForFunction(() => /incomplete\): 1/.test(document.querySelector("#med-groups").textContent), null, { timeout: 10000 })
    s.medicineAfterDose = await text("#med-groups")
    await page.click("#print-link")
    await page.waitForLoadState("networkidle")
    await page.waitForTimeout(500)
    s.printUrl = page.url().replace(origin, "")
    s.printText = await page.evaluate(() => document.body.innerText)
    s.printOverflow = await overflow()
    await page.goBack()
    await page.waitForLoadState("networkidle")

    await nav("/timeline")
    s.timelineBefore = await text("#timeline-days")
    if (!(await page.evaluate(() => document.querySelector("#composer").open))) await page.click("#composer-summary")
    await page.fill("#note-date", config.noteDay)
    await page.fill("#note-time", "21:15")
    await page.fill("#note-text", config.note)
    await page.fill("#note-tag", config.tag)
    await page.click("#note-tag-add")
    await page.click("#composer-save")
    await page.waitForFunction(() => document.querySelector("#composer-status").textContent.startsWith("Note saved"), null, { timeout: 10000 })
    await page.waitForTimeout(800)
    s.composerStatus = await text("#composer-status")
    s.timelineAfter = await text("#timeline-days")

    await nav("/panels")
    const row = page.locator("li.test", { hasText: config.lab }).first()
    await row.locator(".test-toggle").click()
    const lane = row.locator(".lane").first()
    await page.waitForFunction(() => document.querySelector(".lane .lane-content")?.textContent.length > 0, null, { timeout: 10000 })
    // The lane is collapsed by default (design: shown on request).
    const laneOpen = lane.locator("summary").first()
    if (await laneOpen.count()) await laneOpen.click()
    await page.waitForTimeout(500)
    s.laneText = await lane.innerText()

    await nav("/profile")
    await page.waitForSelector("#plan-form:not([hidden])", { timeout: 15000 })
    for (const key of ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]) {
      await page.selectOption(`#plan-${key}-type`, key === "mon" || key === "thu" ? "run" : "rest")
      await page.selectOption(`#routine-${key}-type`, ["sat", "sun"].includes(key) ? "free" : "work")
      await page.fill(`#routine-${key}-wake`, "06:00")
      await page.fill(`#routine-${key}-bed`, "22:30")
    }
    for (const key of ["mon", "thu"]) {
      await page.fill(`#plan-${key}-minutes`, "30")
      await page.selectOption(`#plan-${key}-intensity`, "easy")
      await page.fill(`#plan-${key}-start`, "06:30")
    }
    await page.click("#routine-save")
    await page.waitForFunction(() => /saved/.test(document.querySelector("#routine-save-status").textContent) || document.querySelector("#routine-save-error").textContent, null, { timeout: 10000 })
    s.routineStatus = await text("#routine-save-status")
    await page.click("#plan-save")
    await page.waitForFunction(() => /saved/.test(document.querySelector("#plan-save-status").textContent) || document.querySelector("#plan-save-error").textContent, null, { timeout: 10000 })
    s.planStatus = await text("#plan-save-status")
    s.planErrors = await page.evaluate(() => [...document.querySelectorAll("#plan-form .field-error")].map((n) => n.textContent).filter(Boolean))
  }

  if (config.scenario === "nutrition-empty") {
    await nav("/nutrition")
    await page.waitForSelector("#nut-sections:not([hidden])", { timeout: 15000 })
    s.libraryHidden = await page.evaluate(() => document.querySelector("#library-section").hidden)
    s.libraryText = await text("#library-section")
    s.feedHref = await page.getAttribute("#feed-download", "href")
    const [download] = await Promise.all([page.waitForEvent("download", { timeout: 10000 }), page.click("#feed-download")])
    s.download = readFileSync(await download.path(), "utf8")
  }

  if (config.scenario === "health") {
    await nav("/health")
    await page.waitForTimeout(1200)
    s.text = await text("main")
    s.inventory = JSON.parse((await api("GET", "/v1/health/inventory?timezone=" + encodeURIComponent(config.zone)))[1])
  }

  if (config.scenario === "nutrition-a" || config.scenario === "nutrition-b") {
    await nav("/nutrition")
    await page.waitForSelector("#nut-sections:not([hidden])", { timeout: 15000 })
    await page.waitForTimeout(600)
    s.libraryHidden = await page.evaluate(() => document.querySelector("#library-section").hidden)
  }

  if (config.scenario === "nutrition-a") {
    for (const day of ["work", "free"]) {
      await page.fill(`#time-${day}-breakfast`, "07:00")
      await page.fill(`#time-${day}-lunch`, "12:30")
      await page.fill(`#time-${day}-dinner`, "18:30")
    }
    await page.fill("#gap-before", "60")
    await page.fill("#gap-after", "45")
    await page.check("input[name=clinician_flag][value=no]")
    await page.click("#profile-save")
    await page.waitForFunction(() => document.querySelector("#profile-status").textContent === "Saved." || document.querySelector("#profile-error").textContent, null, { timeout: 10000 })
    s.profileStatus = await text("#profile-status")
    s.profileError = await text("#profile-error")
    await page.fill("#target-energy_kcal", "2000")
    if (await page.locator("#targets-confirm").isVisible()) await page.check("#targets-confirm")
    await page.click("#targets-save")
    await page.waitForFunction(() => /^Targets saved/.test(document.querySelector("#targets-status").textContent) || document.querySelector("#targets-error").textContent, null, { timeout: 10000 })
    s.targetsEnergy = { status: await text("#targets-status"), error: await text("#targets-error"), messages: await text("#targets-messages") }
  }

  if (config.scenario === "nutrition-b") {
    await page.fill("#target-energy_kcal", "2000")
    if (await page.locator("#targets-confirm").isVisible()) await page.check("#targets-confirm")
    await page.click("#targets-save")
    await page.waitForFunction(() => /^Targets saved/.test(document.querySelector("#targets-status").textContent) || document.querySelector("#targets-error").textContent, null, { timeout: 10000 })
    s.targets = { status: await text("#targets-status"), error: await text("#targets-error") }
    // Next week, so every planned meal is in the future and reaches the calendar.
    const label = await text("#week-label")
    await page.click("#week-next")
    await page.waitForFunction((before) => document.querySelector("#week-label").textContent !== before, label)
    await page.waitForSelector(`.nut-add[data-day="${config.monday}"]`)
    const addFood = async (slot, query, grams) => {
      await page.click(`.nut-add[data-day="${config.monday}"][data-slot="${slot}"]`)
      await page.waitForSelector("#food-dialog[open]")
      await page.fill("#food-query", query)
      await page.fill("#food-grams", String(grams))
      await page.click("#food-search")
      await page.waitForFunction(() => { const t = document.querySelector("#food-status").textContent; return t && !t.startsWith("Searching") })
      const results = await page.evaluate(() => [...document.querySelectorAll("#food-results > li")].map((li) => li.innerText))
      const button = page.locator("#food-results > li button").first()
      if (await button.count()) await button.click()
      await page.waitForTimeout(300)
      if (await page.locator("#food-dialog[open]").count()) await page.click("#food-close")
      return { slot, query, results }
    }
    s.adds = [
      await addFood("breakfast", "biscuit", 150),
      await addFood("breakfast", "milk", 300),
      await addFood("lunch", "biscuit", 150),
      await addFood("dinner", "biscuit", 150),
    ]
    const lines = async () => ({ status: await text("#plan-status"), error: await text("#plan-error"), messages: await text("#plan-messages"), acceptance: await text("#plan-acceptance") })
    await page.click("#plan-save")
    await page.waitForFunction(() => document.querySelector("#plan-status").textContent.startsWith("Plan saved") || document.querySelector("#plan-error").textContent, null, { timeout: 10000 })
    s.planSave = await lines()
    await page.click("#plan-solve")
    await page.waitForFunction(() => document.querySelector("#plan-status").textContent.startsWith("Solved") || document.querySelector("#plan-error").textContent, null, { timeout: 20000 })
    s.planSolve = await lines()
    await page.click("#plan-accept")
    await page.waitForFunction(() => document.querySelector("#plan-status").textContent === "Plan accepted." || document.querySelector("#plan-error").textContent, null, { timeout: 10000 })
    s.firstAccept = await lines()
    if (!(await page.evaluate(() => document.querySelector("#plan-confirm-box").hidden)) && s.firstAccept.status !== "Plan accepted.") {
      await page.check("#plan-confirm")
      await page.click("#plan-accept")
      await page.waitForFunction(() => document.querySelector("#plan-status").textContent === "Plan accepted.", null, { timeout: 10000 }).catch(() => {})
    }
    s.planAccept = await lines()
    s.planHead = await text("#plan-head")
    const day = page.locator(`section.nut-day[aria-labelledby="day-${config.monday}"]`)
    const breakfast = day.locator(".nut-meal").first()
    s.breakfastTime = await breakfast.locator(".nut-meal-time").innerText()
    s.breakfastMoved = (await breakfast.innerText()).includes("Moved for training")
    s.overflow = await overflow()
    const href = await page.getAttribute("#feed-download", "href")
    const feed = await context.request.get(origin + href)
    s.feed = { href, status: feed.status(), body: await feed.text() }
  }

  if (config.scenario === "crawl") {
    for (const target of config.nav) {
      current = target
      const found = await nav(target)
      const p = rec()
      if (!found) { p.missingLink = true; continue }
      p.url = page.url().replace(origin, "")
      p.theme = await page.evaluate(() => document.documentElement.dataset.theme ?? null)
      p.overflow = await overflow()
      p.wide = await page.evaluate(() => [...document.querySelectorAll("body *")].filter((n) => {
        const r = n.getBoundingClientRect()
        return r.width > 0 && r.right > window.innerWidth + 1 && !n.closest("[class*=scroll], .nut-table-wrap")
      }).slice(0, 5).map((n) => n.tagName + "#" + n.id + "." + n.className))
      crawl.navSets[target] = await page.evaluate(() => [...document.querySelectorAll("#health-nav-panel nav a")].map((a) => a.getAttribute("href")))
      p.links = await page.evaluate(() => [...document.querySelectorAll("a[href]")].filter((a) => a.offsetParent !== null || a.closest("#health-nav-panel")).map((a) => a.getAttribute("href")))
    }
    // The print page and the workout page, reached by their links.
    current = "/medicines/print"
    await nav("/medicines")
    await page.click("#print-link")
    await page.waitForLoadState("networkidle")
    rec().theme = await page.evaluate(() => document.documentElement.dataset.theme ?? null)
    rec().overflow = await overflow()
    current = "/training/workouts"
    await page.goBack()
    await page.waitForLoadState("networkidle")
    await nav("/#training")
    const workout = page.locator("a[href^='/training/workouts/']:visible").first()
    await workout.click()
    await page.waitForLoadState("networkidle")
    await page.waitForTimeout(800)
    rec().theme = await page.evaluate(() => document.documentElement.dataset.theme ?? null)
    rec().overflow = await overflow()
    const all = new Set(Object.values(crawl.pages).flatMap((p) => p.links ?? []).filter((href) => href.startsWith("/")))
    for (const href of all) {
      const r = await context.request.get(origin + href.split("#")[0], { maxRedirects: 0 })
      crawl.linkStatus[href] = r.status()
    }
    for (const p of Object.values(crawl.pages)) delete p.links
    Object.assign(out, crawl)
  }
  await context.close()
} catch (error) {
  out.error = String(error && error.stack || error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
