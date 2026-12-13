"""Medicine lane on Blood panels (EXT-21; HEALTH_RECORD_EXTENSIONS.md 3.5, 12 and OD5).

The static checks run whenever this file is named on the command line. The browser checks are
opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_medicine_lane_browser.py``.
They need Node and the Playwright package under ``src/web/node_modules`` with its Chromium
(``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel). ``PHI_TEST_BROWSER_LOG`` may name a folder
for screenshots and step results.

The harness:

- A stdlib HTTP server on an ephemeral loopback port serves only the page files, with the owner
  app's DEFAULT_CSP. It never answers ``/v1/`` itself and records any request that reaches it.
- ``/v1/medicines/lane`` answers are built by the real ``api.medicines.MedicineStore.lane`` over
  a synthetic store in a temporary folder, serialised as the route sends them (JSONResponse), and
  keyed by the window the page asks for. The 503 bodies are the route's own
  (``HTTPException(503, UNAVAILABLE)``) and the app's storage answer (``local_sync._unavailable``).
- The clinical routes the page also reads answer with small synthetic payloads in their existing
  shapes. SYNTHETIC values only; nothing contacts ports 3110, 8743 or 8745, and no profile,
  ``.env`` or service is touched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
UI = CHECKOUT / "src" / "api"
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"

needs_browser = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

DEFAULT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
PAGES = {
    "/panels": ("panels_ui.html", "text/html; charset=utf-8"),
    "/panels.js": ("panels_ui.js", "text/javascript; charset=utf-8"),
    "/exam-plan.js": ("exam_plan_ui.js", "text/javascript; charset=utf-8"),
    "/theme.js": ("theme_ui.js", "text/javascript; charset=utf-8"),
    "/health-ui.css": ("health_ui.css", "text/css; charset=utf-8"),
}
SCRIPT = "panels_ui.js"
LANE_START = "// ----- Medicines you entered, on a chart's dates"
LANE_END = "// ----- Plan next exams"

# Design section 12, fixed texts (health-safety reviewed).
CAPTION = (
    "Dates you entered. Shown for reference only; the chart does not link a medicine to this "
    "result."
)
NO_STOP = "No stop date entered"
NO_START = "Start date not set"

# Section 12 banned words and phrases, plus the Health page's judgement words.
BANNED = (
    "normal", "abnormal", "healthy", "unhealthy", "elevated", "hypertension", "hypotension",
    "stage 1", "stage 2", "optimal", "good", "bad", "poor", "excellent", "improve", "improving",
    "worsening", "risk", "safe", "unsafe", "dangerous", "recommended", "should", "missed",
    "overdue", "due", "next dose", "adherence", "compliance", "on track", "behind", "ahead",
    "achieved", "failed", "goal met", "well done", "interaction", "interactions", "too high",
    "too low", "days since", "last injection was", "interval", "effect", "caused", "because of",
)  # fmt: skip
BANNED_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(word).replace(r"\ ", r"\s+") for word in BANNED) + r")\b",
    re.IGNORECASE,
)

TODAY = date(2026, 12, 10)
HOSTILE = '<img src=x onerror="window.__xss=1">Example C'
FERRITIN = ("2025-11-01", "2026-11-01")
TSH_LAST = "2026-01-01"
TSH_FROM = (date.fromisoformat(TSH_LAST) - timedelta(days=3659)).isoformat()


# --------------------------------------------------------------------------- static checks


def _lane_source() -> str:
    source = (UI / SCRIPT).read_text(encoding="utf-8")
    assert source.count(LANE_START) == 1 and source.count(LANE_END) == 1
    return source[source.index(LANE_START) : source.index(LANE_END)]


def _string_literals(source: str) -> list[str]:
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    return re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)


def test_lane_texts_are_the_reviewed_ones_and_avoid_the_banned_words():
    literals = _string_literals(_lane_source())
    for text in (CAPTION, NO_STOP, NO_START):
        assert text in literals, text
    found = sorted(
        {match.group(0).lower() for match in BANNED_PATTERN.finditer(" ".join(literals))}
    )
    assert found == [], found


def test_lane_builds_the_dom_with_text_only_and_reads_only_the_lane_route():
    source = _lane_source()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in source, banned
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert api not in source, api
    whole = (UI / SCRIPT).read_text(encoding="utf-8")
    assert 'const medicineLanePath = "/v1/medicines/lane"' in whole
    # Dates only: no amount, schedule, notes or pairing of a medicine with a test.
    for field in ("amount_text", "schedule_text", "notes", "exam_key"):
        assert field not in source, field


# --------------------------------------------------------------------------- harness


class _Handler(BaseHTTPRequestHandler):
    reached: ClassVar[list[str]] = []

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/v1/"):
            _Handler.reached.append(self.path)
        found = PAGES.get(path)
        if found is None:
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        name, content_type = found
        self._send(200, (UI / name).read_bytes(), content_type)

    def do_POST(self):
        _Handler.reached.append(self.path)
        self._send(404, b"Not found", "text/plain; charset=utf-8")

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", DEFAULT_CSP)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _seed(home: Path):
    """A synthetic medicines store: eight entries overlap the ferritin chart's dates."""
    from api.medicines import MedicineStore

    home.mkdir(parents=True)
    (home / "store-key").write_bytes(bytes(range(32)))
    store = MedicineStore(home, today=lambda: TODAY)

    def entry(name, kind, form, start, stop, doses=()):
        created = store.create(
            {
                "kind": kind,
                "name": name,
                "form": form,
                "amount_text": "Synthetic amount",
                "schedule_text": "Synthetic schedule",
                "start_date": start,
                "stop_date": stop,
                "notes": "Synthetic note",
            }
        )
        for day in doses:
            store.add_dose(
                created["id"], {"taken_on": day, "time": None, "amount_text": "", "note": ""}
            )
        return created["id"]

    # One dose date lies after the chart, so the lane route leaves it out.
    entry("Example medicine A", "medicine", "tablet", "2026-01-01", None,
          ("2026-01-05", "2026-02-05", "2026-03-05", "2026-11-20"))  # fmt: skip
    entry("Example supplement B", "supplement", "capsule", "2024-01-01", "2026-02-01")
    entry(HOSTILE, "medicine", "other", "2026-03-01", "2026-04-01")
    entry("Example D", "supplement", "drops", None, None)
    for index, form in enumerate(("liquid", "patch", "inhaler", "powder")):
        start = date(2026, 5 + index, 1)
        entry(f"Example {'EFGH'[index]}", "medicine", form, start.isoformat(),
              (start + timedelta(days=20)).isoformat())  # fmt: skip
    # Starts after the chart's newest date: never in the ferritin lane.
    entry("Example later", "medicine", "tablet", "2026-12-01", None)
    return store


def lane_payloads(work: Path) -> dict:
    """Status, headers and body exactly as the lane route sends them, keyed by window."""
    from fastapi import HTTPException
    from starlette.responses import JSONResponse

    from api import local_sync, medicines
    from api.localdb.contracts import STARTING, LocalStorageUnavailable

    def answer(response) -> dict:
        headers = {key.decode(): value.decode() for key, value in response.raw_headers}
        headers.pop("content-length", None)
        return {"status": response.status_code, "headers": headers, "raw": response.body.decode()}

    store = _seed(work / "home")
    empty = _seed_empty(work / "empty")
    windows = {}
    for first, last in (FERRITIN, (TSH_FROM, TSH_LAST)):
        windows[f"{first}|{last}"] = answer(
            JSONResponse(store.lane(date.fromisoformat(first), date.fromisoformat(last)))
        )
    unreadable = HTTPException(503, medicines.UNAVAILABLE)
    return {
        "windows": windows,
        "empty": answer(JSONResponse(empty.lane(*(date.fromisoformat(day) for day in FERRITIN)))),
        "unreadable": answer(
            JSONResponse({"detail": unreadable.detail}, status_code=unreadable.status_code)
        ),
        "storage": answer(local_sync._unavailable(LocalStorageUnavailable(STARTING))),
    }


def _seed_empty(home: Path):
    from api.medicines import MedicineStore

    home.mkdir(parents=True)
    (home / "store-key").write_bytes(bytes(range(32)))
    return MedicineStore(home, today=lambda: TODAY)


class Harness:
    def __init__(self, base: str, work: Path, payloads: dict) -> None:
        self.base = base
        self.work = work
        self.payloads = payloads

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "scenario": scenario,
            "shots": os.environ.get(LOG_DIR, ""),
            "payloads": self.payloads,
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
            timeout=300,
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
        return result["steps"]


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("medicine-lane-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    assert port not in {3110, 8743, 8745}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.reached = []
    try:
        yield Harness(f"http://127.0.0.1:{port}", work, lane_payloads(work))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    # Every data request was answered by the in-browser fake, none by the page server.
    assert _Handler.reached == [], _Handler.reached


def assert_quiet(result: dict, *, allow: tuple = ()) -> None:
    errors = [
        entry for entry in result["console"] if not any(text in entry["text"] for text in allow)
    ]
    assert errors == [], errors
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]
    assert result["unknownWindows"] == [], result["unknownWindows"]
    assert result["xss"] is None, result["xss"]
    assert result["images"] == 0


def assert_no_banned(texts: list[str]) -> None:
    joined = " ".join(texts)
    found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(joined)})
    assert found == [], found


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
IDS = [f"{width}-{scheme}" for width, scheme in VIEWS]


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_lane_collapsed_expanded_hide_and_more_at_each_width_and_theme(harness, width, scheme):
    result = harness.run("view", width=width, scheme=scheme)
    assert result["theme"] == scheme
    # Nothing is asked for until a test is opened, and only a test with a chart has a lane.
    assert result["laneRequestsBefore"] == 0
    assert result["lanes"] == {"ferritin": True, "sodium": False, "tsh": True}
    assert result["query"] == f"?first={FERRITIN[0]}&last={FERRITIN[1]}"

    collapsed = result["collapsed"]
    assert collapsed["summary"] == "Medicines and supplements you entered: 8 · Synthetic ferritin"
    assert collapsed["open"] is False and collapsed["rowsShown"] == 0

    opened = result["opened"]
    names = [row["name"] for row in opened["rows"]]
    # Server order (by start date); six rows, then "+1 more".
    assert names == [
        "Example supplement B", "Example medicine A", HOSTILE, "Example E", "Example F",
        "Example G",
    ]  # fmt: skip
    assert opened["more"] == "+1 more · show every medicine for Synthetic ferritin"
    supplement, medicine, hostile = opened["rows"][:3]
    assert supplement["kind"] == "Capsule · Supplement"
    assert supplement["dates"] == ("From 1 Jan 2024 to 1 Feb 2026 · started before this chart")
    assert supplement["bar"]["classes"] == ["lane-bar", "cut-start"]
    assert supplement["bar"]["left"] == "0%"
    assert medicine["kind"] == "Tablet · Medicine"
    assert medicine["dates"] == (
        f"From 1 Jan 2026 · {NO_STOP} · Dose dates you logged in this period: 3"
    )
    assert medicine["bar"]["classes"] == ["lane-bar", "open-end"]
    assert float(medicine["bar"]["left"].rstrip("%")) == pytest.approx(16.71, abs=0.05)
    assert float(medicine["bar"]["width"].rstrip("%")) == pytest.approx(83.29, abs=0.05)
    assert medicine["ticks"] == 3 and supplement["ticks"] == 0
    assert hostile["kind"] == "Other form · Medicine"
    assert opened["axis"] == ["1 Nov 2025", "1 Nov 2026"]
    assert opened["undated"] == [
        f"{NO_START}, so not drawn:",
        f"Example D · Drops · Supplement · {NO_STOP}",
    ]
    assert opened["caption"] == CAPTION
    assert opened["hideLabel"] == "Hide · Example supplement B, for this visit only"

    hidden = result["hidden"]
    assert hidden["names"][0] == "Example medicine A" and HOSTILE in hidden["names"]
    assert hidden["names"][-1] == "Example H"  # the seventh row moves up into view
    assert hidden["hiddenLine"] == "Hidden for this visit: 1 Show hidden · Synthetic ferritin"
    assert hidden["focused"] == "Example medicine A"
    assert result["restored"]["names"][0] == "Example supplement B"
    assert result["restored"]["focused"] == "Example supplement B"
    every = result["every"]
    assert every["count"] == 7 and every["more"] is False and every["focused"] == "Example H"
    # Hide and the opened state are page memory only: a reload starts collapsed with all rows.
    assert result["reloaded"] == {"open": False, "hiddenLine": False}

    tsh = result["tsh"]
    assert tsh["summary"].startswith("Medicines and supplements you entered: 3")
    looked_up = date.fromisoformat(TSH_FROM)
    assert tsh["intro"] == (
        "Bars run along the dates of this test’s chart, from 1 Jan 2013 to 1 Jan 2026. "
        f"Medicines are looked up from {looked_up.day} {looked_up:%b %Y} only, because the "
        "chart covers more than ten years."
    )
    assert tsh["query"] == f"?first={TSH_FROM}&last={TSH_LAST}"

    for name, value in result["overflow"].items():
        assert value <= 0, (name, value)
    assert result["laneRequests"] == 2  # one per window, reused when a lane is redrawn
    assert_no_banned(result["texts"])
    assert_quiet(result)


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_lane_loading_empty_error_retry_and_storage_states(harness, width):
    result = harness.run("states", width=width)
    assert result["loading"] == "Loading the medicines you entered for this period…"
    assert result["empty"] == "No medicines or supplements you entered overlap this chart’s dates."
    error = result["error"]
    assert error["text"] == "Could not load the medicines you entered for this period."
    assert error["retry"] is True and error["summary"] is False
    recovered = result["recovered"]
    assert recovered["summary"].startswith("Medicines and supplements you entered: 8")
    assert recovered["focused"] == "SUMMARY" and recovered["retry"] is False
    storage = result["storage"]
    assert storage["notice"].startswith("The database is starting.")
    # The lane's own line steps aside while the shared notice explains the outage.
    assert storage["lineShown"] is False and storage["retry"] is True
    for name, value in result["overflow"].items():
        assert value <= 0, (name, value)
    assert_quiet(result, allow=("Failed to load resource",))


# --------------------------------------------------------------------------- Node driver

DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const ZONE = "Australia/Sydney"
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const hex = (short) => short.padStart(32, "0")
const P = config.payloads

// ----- synthetic clinical payloads (existing shapes) ---------------------------------------
function result(id, date, value, numeric, unit, extra = {}) {
  return { id: hex(id), date, value, unit, numeric, reference: null, reference_low: null, reference_high: null,
    flag: null, verification: "owner", document_id: hex("d1"), source_page: 1, ...extra }
}
function panels() {
  return { groups: [
    { key: "iron_studies", label: "Iron studies", tests: [
      { exam_key: "ferritin", name: "Synthetic ferritin", unit: "ug/L", results: [
        result("a1", "2026-11-01", "250", 250, "ug/L"),
        result("a2", "2026-05-01", "180", 180, "ug/L"),
        result("a3", "2025-11-01", "120", 120, "ug/L"),
      ] },
    ] },
    { key: "renal_panel", label: "Kidney", tests: [
      { exam_key: "sodium", name: "Synthetic sodium", unit: "mmol/L", results: [result("b1", "2026-11-01", "140", 140, "mmol/L")] },
      { exam_key: "tsh", name: "Synthetic TSH", unit: "mIU/L", results: [
        result("c1", "2026-01-01", "2.1", 2.1, "mIU/L"),
        result("c2", "2013-01-01", "1.9", 1.9, "mIU/L"),
      ] },
    ] },
  ] }
}
const statusPayload = { documents: [{ id: hex("d1"), category: "lab", title: "Synthetic report", date: "2026-11-01", candidate_count: 0, pending_count: 0 }], followup: [] }
const answers = {
  "/v1/clinical/crosscheck/config": () => ({ status: 200, body: { configured: false, reason: "key-missing" } }),
  "/v1/clinical/status": () => ({ status: 200, body: statusPayload }),
  "/v1/clinical/panels": () => ({ status: 200, body: panels() }),
  "/v1/clinical/egress": () => ({ status: 200, body: { sends: [] } }),
  // Next dates (EXAMS-11): no plan, request or pending value in this harness.
  "/v1/clinical/exam-plan": () => ({ status: 200, body: { today: "2026-12-10", tests: {}, changes: {}, variation: {}, checklist: [], calendar: { has_tests: false } } }),
  "/v1/panels/explanations": () => ({ status: 200, body: { explanations: {}, review: "" } }),
  "/v1/panels/booking": () => ({ status: 200, body: {} }),
}

async function session({ width = 1280, height = 900, scheme = "light" } = {}) {
  const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme, locale: "en-AU", timezoneId: ZONE, serviceWorkers: "block" })
  const backend = { log: [], lane: null, hold: null, unknown: [] }
  const log = { console: [], pageErrors: [], external: [] }
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin === base.origin && url.pathname.startsWith("/v1/")) {
      backend.log.push({ path: url.pathname, query: url.search })
      if (url.pathname === "/v1/medicines/lane") {
        if (backend.hold) await backend.hold
        const key = url.searchParams.get("first") + "|" + url.searchParams.get("last")
        const built = backend.lane ? P[backend.lane] : P.windows[key]
        if (!built) {
          backend.unknown.push(key)
          return route.fulfill({ status: 500, body: "" }).catch(() => {})
        }
        return route.fulfill({ status: built.status, headers: built.headers, body: built.raw }).catch(() => {})
      }
      const answer = answers[url.pathname]?.() ?? { status: 404, body: { detail: "Not Found" } }
      return route.fulfill({ status: answer.status, contentType: "application/json", headers: { "cache-control": "no-store" }, body: JSON.stringify(answer.body) }).catch(() => {})
    }
    if (url.origin === base.origin) return route.continue()
    log.external.push(request.url())
    return route.abort()
  })
  const page = await context.newPage()
  page.on("console", (message) => {
    if (message.type() === "error") log.console.push({ text: message.text(), url: message.location()?.url ?? "" })
  })
  page.on("pageerror", (error) => log.pageErrors.push(String(error)))
  return { context, page, backend, log }
}

async function waitFor(predicate, timeout = 10000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (await predicate()) return true
    await sleep(50)
  }
  throw new Error("timed out waiting: " + predicate.toString().slice(0, 160))
}

const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
const laneRequests = (backend) => backend.log.filter((entry) => entry.path === "/v1/medicines/lane")
const row = (key) => `#test-${key === "ferritin" ? "iron_studies" : "renal_panel"}-${key}`

async function open(s) {
  await s.page.goto("about:blank")
  await s.page.goto(new URL("/panels", base).href)
  await waitFor(async () => (await s.page.evaluate(() => document.querySelectorAll(".test").length)) === 3)
}
async function openDetails(page, key) {
  await page.click(row(key) + " .test-toggle")
}
async function laneSettled(page, key) {
  await waitFor(async () => page.evaluate((selector) => {
    const lane = document.querySelector(selector + " .lane")
    return Boolean(lane) && !lane.querySelector(".lane-status").textContent.startsWith("Loading")
  }, row(key)))
}
async function laneFacts(page, key) {
  return page.evaluate((selector) => {
    const lane = document.querySelector(selector + " .lane")
    const details = lane?.querySelector(".lane-details")
    return {
      summary: details?.querySelector("summary").textContent ?? null,
      open: details?.open ?? null,
      rowsShown: [...(lane?.querySelectorAll(".lane-rows > li") ?? [])].filter((node) => node.checkVisibility()).length,
      rows: [...(lane?.querySelectorAll(".lane-rows > li") ?? [])].map((item) => {
        const bar = item.querySelector(".lane-bar")
        return {
          name: item.querySelector(".lane-label strong").textContent,
          kind: item.querySelector(".lane-kind").textContent,
          dates: item.querySelector(".lane-dates").textContent,
          bar: { classes: [...bar.classList], left: bar.style.left, width: bar.style.width },
          ticks: item.querySelectorAll(".lane-tick").length,
        }
      }),
      more: lane?.querySelector(".lane-more")?.textContent ?? null,
      axis: [...(lane?.querySelectorAll(".lane-axis-dates time") ?? [])].map((node) => node.textContent),
      undated: [...(lane?.querySelectorAll(".lane-undated p, .lane-undated li") ?? [])].map((node) => node.textContent),
      caption: lane?.querySelector(".lane-caption")?.textContent ?? null,
      intro: lane?.querySelector(".lane-intro")?.textContent ?? null,
      hideLabel: lane?.querySelector(".lane-hide")?.textContent ?? null,
      hiddenLine: lane?.querySelector(".lane-hidden-line")?.textContent ?? null,
      names: [...(lane?.querySelectorAll(".lane-rows > li strong") ?? [])].map((node) => node.textContent),
      focused: document.activeElement?.closest(".lane-row")?.querySelector("strong")?.textContent ?? document.activeElement?.tagName ?? null,
    }
  }, row(key))
}

async function pageTexts(page) {
  return page.evaluate(() => {
    const parts = []
    const walker = document.createTreeWalker(document.querySelector(".lane") ?? document.body, NodeFilter.SHOW_TEXT)
    while (walker.nextNode()) {
      const node = walker.currentNode
      if (node.textContent.trim()) parts.push(node.textContent.trim())
    }
    return parts.filter((part) => !/example|synthetic/i.test(part))
  })
}

async function finish(s, extra = {}) {
  const images = await s.page.evaluate(() => document.querySelectorAll("main img, main script, main iframe").length)
  const xss = await s.page.evaluate(() => window.__xss ?? null)
  const result = { console: s.log.console, pageErrors: s.log.pageErrors, external: s.log.external, unknownWindows: s.backend.unknown, images, xss, ...extra }
  await s.context.close()
  return result
}

async function shot(page, name, selector) {
  if (!config.shots) return
  const target = selector ? page.locator(selector) : page
  await target.screenshot({ path: join(config.shots, name + ".png"), ...(selector ? {} : { fullPage: true }), style: ".health-skip-link{display:none!important}" })
}

const scenarios = {
  async view({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    const result = { overflow: {} }
    await open(s)
    await sleep(300)
    result.theme = await page.evaluate(() => document.documentElement.dataset.theme)
    result.laneRequestsBefore = laneRequests(backend).length

    await openDetails(page, "ferritin")
    await laneSettled(page, "ferritin")
    await openDetails(page, "sodium").catch(() => {})
    await openDetails(page, "tsh")
    await laneSettled(page, "tsh")
    result.lanes = await page.evaluate(() => Object.fromEntries(["ferritin", "sodium", "tsh"].map((key) => [key,
      Boolean(document.querySelector(`#test-${key === "ferritin" ? "iron_studies" : "renal_panel"}-${key} .lane`))])))
    result.query = laneRequests(backend)[0].query
    result.tsh = { ...(await laneFacts(page, "tsh")), query: laneRequests(backend).at(-1).query }
    await page.click(row("tsh") + " .lane summary")
    result.tsh.intro = (await laneFacts(page, "tsh")).intro

    result.collapsed = await laneFacts(page, "ferritin")
    result.overflow.collapsed = await overflow(page)
    await shot(page, `lane-collapsed-${width}-${scheme}`, row("ferritin"))
    await page.click(row("ferritin") + " .lane summary")
    await sleep(80)
    result.opened = await laneFacts(page, "ferritin")
    result.overflow.opened = await overflow(page)
    result.texts = await pageTexts(page)
    await shot(page, `lane-open-${width}-${scheme}`, row("ferritin"))

    // Hide the first row: focus moves to the row that took its place.
    await page.focus(row("ferritin") + " .lane-hide")
    await page.keyboard.press("Enter")
    result.hidden = await laneFacts(page, "ferritin")
    result.overflow.hidden = await overflow(page)
    await page.click(row("ferritin") + " .lane-restore")
    result.restored = await laneFacts(page, "ferritin")
    await page.click(row("ferritin") + " .lane-more")
    const every = await laneFacts(page, "ferritin")
    result.every = { count: every.rows.length, more: every.more !== null, focused: every.focused }
    result.overflow.every = await overflow(page)
    await shot(page, `lane-every-${width}-${scheme}`, row("ferritin"))
    result.laneRequests = laneRequests(backend).length

    await open(s)
    await openDetails(page, "ferritin")
    await laneSettled(page, "ferritin")
    const reloaded = await laneFacts(page, "ferritin")
    result.reloaded = { open: reloaded.open, hiddenLine: reloaded.hiddenLine !== null }
    return finish(s, result)
  },

  async states({ width }) {
    const s = await session({ width })
    const { page, backend } = s
    const result = { overflow: {} }

    let release
    backend.hold = new Promise((resolve) => { release = resolve })
    await open(s)
    await openDetails(page, "ferritin")
    await waitFor(async () => laneRequests(backend).length === 1)
    result.loading = await page.textContent(row("ferritin") + " .lane-status")
    backend.hold = null
    release()
    await laneSettled(page, "ferritin")

    backend.lane = "empty"
    await open(s)
    await openDetails(page, "ferritin")
    await laneSettled(page, "ferritin")
    result.empty = await page.textContent(row("ferritin") + " .lane-empty")
    result.overflow.empty = await overflow(page)

    backend.lane = "unreadable"
    await open(s)
    await openDetails(page, "ferritin")
    await laneSettled(page, "ferritin")
    result.error = await page.evaluate((selector) => ({
      text: document.querySelector(selector + " .lane-status").textContent,
      retry: !document.querySelector(selector + " .lane-retry").hidden,
      summary: Boolean(document.querySelector(selector + " .lane summary")),
    }), row("ferritin"))
    result.overflow.error = await overflow(page)
    await shot(page, `lane-error-${width}`, row("ferritin"))
    backend.lane = null
    await page.click(row("ferritin") + " .lane-retry")
    await waitFor(async () => page.evaluate((selector) => Boolean(document.querySelector(selector + " .lane summary")), row("ferritin")))
    result.recovered = await page.evaluate((selector) => ({
      summary: document.querySelector(selector + " .lane summary").textContent,
      focused: document.activeElement?.tagName ?? null,
      retry: !document.querySelector(selector + " .lane-retry").hidden,
    }), row("ferritin"))

    backend.lane = "storage"
    await open(s)
    await openDetails(page, "ferritin")
    await laneSettled(page, "ferritin")
    result.storage = await page.evaluate((selector) => ({
      notice: document.querySelector(".storage-notice")?.textContent ?? "",
      lineShown: document.querySelector(selector + " .lane-status").getClientRects().length > 0,
      retry: !document.querySelector(selector + " .lane-retry").hidden,
    }), row("ferritin"))
    result.overflow.storage = await overflow(page)
    backend.lane = null
    return finish(s, result)
  },
}

let output
try {
  const steps = await scenarios[config.scenario](config)
  output = { steps }
} catch (error) {
  output = { error: String(error?.stack ?? error) }
} finally {
  await browser.close()
}
console.log(JSON.stringify(output))
"""
