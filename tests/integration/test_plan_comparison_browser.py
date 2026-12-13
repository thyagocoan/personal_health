"""Planned and recorded training, by week, on the Training view (EXT-22; HEALTH_RECORD_EXTENSIONS.md
7.2, 7.3, P-1).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_plan_comparison_browser.py``. They need Node and the Playwright package
under ``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a
channel). ``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and step results.

The harness:

- A stdlib HTTP server on an ephemeral loopback port serves only the Overview page files, with
  the owner app's DEFAULT_CSP. It never answers ``/v1/`` itself and records any request that
  reaches it.
- Playwright answers every ``/v1/`` request. The plan comparison and workout list answers are
  byte for byte what the real ``create_training_router`` sends over a temporary profile whose
  ``SyncStore`` holds SYNTHETIC workouts and step totals, with synthetic plan revisions in the
  ``plan_revisions()`` shape. The storage 503 goes through the owner app's own handler
  (``local_sync._unavailable``). The clock is fixed: Wednesday 9 December 2026, 13:00 in Sydney.
- Any request to another host is aborted and recorded. Nothing contacts ports 3110, 8743 or
  8745, and no profile, ``.env`` or service is touched.
"""

from __future__ import annotations

import asyncio
import html.parser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlencode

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
    "/": ("sync_ui.html", "text/html; charset=utf-8"),
    "/sync.js": ("sync_ui.js", "text/javascript; charset=utf-8"),
    "/vitals.js": ("vitals_ui.js", "text/javascript; charset=utf-8"),
    "/body-explorer.js": ("body_explorer.js", "text/javascript; charset=utf-8"),
    "/workout-icons.js": ("workout_icons.js", "text/javascript; charset=utf-8"),
    "/theme.js": ("theme_ui.js", "text/javascript; charset=utf-8"),
    "/health-ui.css": ("health_ui.css", "text/css; charset=utf-8"),
}
BLOCK_START = "// ----- Planned and recorded training, by week (EXT-22"
BLOCK_END = "window.setInterval(() => {"
CSS_START = "/* Planned and recorded training, by week (EXT-22"

# Design section 12 ("Plan" row) and 7.3.
NO_PLAN = "No weekly training plan saved"
NO_DATA = "No data synced for this week"
BASIS_HEAD = "Compared with the plan saved on "
BASIS_TAIL = "; your plan may have been different then."

# Design section 12: banned in these features' UI strings, as whole words or phrases.
BANNED = (
    "normal", "abnormal", "healthy", "unhealthy", "elevated", "hypertension", "hypotension",
    "stage 1", "stage 2", "optimal", "good", "bad", "poor", "excellent", "improve", "improving",
    "worsening", "risk", "safe", "unsafe", "dangerous", "recommended", "should", "missed",
    "overdue", "due", "next dose", "adherence", "compliance", "on track", "behind", "ahead",
    "achieved", "failed", "goal met", "well done", "interaction", "too high", "too low",
    "days since", "interval",
)  # fmt: skip
BANNED_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(word).replace(r"\ ", r"\s+") for word in BANNED) + r")\b",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- static checks


def _overview_script() -> str:
    return (UI / "sync_ui.js").read_text(encoding="utf-8")


def _block() -> str:
    source = _overview_script()
    assert source.count(BLOCK_START) == 1
    start = source.index(BLOCK_START)
    return source[start : source.index(BLOCK_END, start)]


def _code(source: str) -> str:
    return re.sub(r"(?m)^\s*//.*$", "", source)


def _string_literals(source: str) -> list[str]:
    """Double-quoted and template string literals (comments are not page text)."""
    code = _code(source)
    return re.findall(r'"((?:[^"\\\n]|\\.)*)"', code) + re.findall(r"`((?:[^`\\]|\\.)*)`", code)


def _css_block() -> str:
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    assert css.count(CSS_START) == 1
    return css[css.index(CSS_START) :]


class _Section(html.parser.HTMLParser):
    """The plan comparison card: its attributes, its text and where it sits in the view."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.attrs: dict = {}
        self.inner: list[tuple[str, dict]] = []
        self.depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if values.get("id") == "plan-comparison":
            self.attrs = values
            self.depth = 1
            return
        if self.depth:
            self.inner.append((tag, values))
            self.depth += 1

    def handle_endtag(self, tag):
        if self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if self.depth and data.strip():
            self.parts.append(data.strip())


def _section() -> _Section:
    parser = _Section()
    parser.feed((UI / "sync_ui.html").read_text(encoding="utf-8"))
    return parser


def test_the_card_sits_below_imported_daily_activity_in_the_training_view():
    markup = (UI / "sync_ui.html").read_text(encoding="utf-8")
    training = markup.index('data-health-view="training"')
    daily = markup.index('id="daily-title"')
    card = markup.index('id="plan-comparison"')
    latest = markup.index('id="latest-workout"')
    assert training < daily < card < latest
    section = _section()
    assert section.attrs["aria-labelledby"] == "plan-comparison-title"
    assert "hidden" not in section.attrs, "the card hides itself only when the route is missing"
    inner = {values.get("id"): (tag, values) for tag, values in section.inner if values.get("id")}
    assert inner["plan-comparison-title"][0] == "h2"
    assert inner["plan-comparison-status"][1]["role"] == "status"
    assert inner["plan-comparison-weeks"][0] == "div"
    links = [values["href"] for tag, values in section.inner if tag == "a"]
    assert links == ["/profile#training-plan"]
    assert section.parts[0] == "Planned and recorded, by week"
    # No new script tag: the card is part of sync_ui.js.
    assert "plan_comparison" not in markup and "plan-comparison.js" not in markup


def test_the_block_fetches_by_the_dashboard_rules_and_reports_storage_on_the_page_notice():
    block = _block()
    assert _code(block).count("fetch(") == 1
    call = block[block.index("fetch(") : block.index("})", block.index("fetch("))]
    for rule in (
        'mode: "same-origin"',
        'credentials: "omit"',
        'cache: "no-store"',
        'redirect: "error"',
        "AbortSignal.timeout(",
    ):
        assert rule in call, rule
    assert 'const comparisonRoute = "/v1/training/plan-comparison"' in block
    assert "storage.report(response)" in block and "storage.recovered()" in block
    assert "response.status === 404" in block
    source = _overview_script()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in source, banned
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert api not in block, api
    # The hooks that keep it current: shown views, status refreshes, Refresh and storage retries.
    assert "showPlanComparison(currentView)" in source
    assert "planComparisonRefreshed(status)" in source
    assert source.count("comparison.stale = true\n") >= 3


def test_the_design_texts_are_used():
    literals = set(_string_literals(_block()))
    for text in (
        "Planned", "Recorded", "Not in the plan", NO_DATA, NO_PLAN, BASIS_HEAD, BASIS_TAIL,
        "Rest days planned", "Rest", " (so far)", "Week of ",
    ):  # fmt: skip
        assert text in literals, text


def test_texts_avoid_judgement_and_timing_words():
    texts = {
        "sync_ui.js (plan comparison)": " ".join(_string_literals(_block())),
        "sync_ui.html (plan comparison)": " ".join(_section().parts),
    }
    for name, value in texts.items():
        found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(value)})
        assert found == [], (name, found)


def test_no_visual_scoring_in_the_code_or_the_styles():
    """P-1: no ticks, crosses, progress bars, ratios, streaks or per-day colours."""
    code = _code(_block()).lower()
    style = re.sub(r"/\*.*?\*/", "", _css_block(), flags=re.DOTALL).lower()
    for mark in (
        "progress", "meter", "streak", "ratio", "percent", "%", "✓", "✔", "✗", "✘", "×",
        "svg", "canvas", "tick", "cross",
    ):  # fmt: skip
        assert mark not in code, mark
    for mark in ("nth-", "background", "--cat-", "--status-attention", "progress", "meter"):
        assert mark not in style, mark


def test_css_is_one_appended_block_on_shared_tokens():
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    block = _css_block()
    assert css.rstrip().endswith(block.rstrip())
    assert "@import" not in block and "url(" not in block
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", block), "colours come from tokens"


# --------------------------------------------------------------------------- payloads

ZONE_NAME = "Australia/Sydney"
NOW = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # Wednesday 9 December 2026, 13:00 in Sydney
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HOSTILE_NAME = '<img src=x onerror="window.__xss=1">Synthetic session'


def _day(kind: str = "rest", minutes: int | None = None) -> dict:
    return {"type": kind, "minutes": minutes, "intensity": None, "start_time": None}


def _plan(**days: dict) -> dict:
    return {weekday: days.get(weekday, _day()) for weekday in WEEKDAYS}


PLAN_A = _plan(
    mon=_day("run", 50), wed=_day("strength", 45), fri=_day("run", 40), sat=_day("run", 60)
)
PLAN_C = _plan(
    mon=_day("run", 45), wed=_day("strength", 40), thu=_day("cycle", 60), sat=_day("run", 70)
)
REVISIONS = [
    {"saved_at": "2026-11-04T09:00:00+11:00", "plan": PLAN_A, "seeded": True},
    {"saved_at": "2026-11-25T09:00:00+11:00", "plan": None, "seeded": False},  # cleared
    {"saved_at": "2026-12-02T09:00:00+11:00", "plan": PLAN_C, "seeded": False},
]


def _workout(identifier: str, name: str, start: str, seconds: int) -> dict:
    begin = datetime.fromisoformat(start)
    end = datetime.fromtimestamp(begin.timestamp() + seconds, begin.tzinfo)
    return {
        "kind": "workout", "id": identifier, "name": name, "start": begin.isoformat(),
        "end": end.isoformat(), "duration_seconds": seconds,
    }  # fmt: skip


def _steps(day: str, value: int) -> dict:
    stamp = f"{day}T08:00:00+11:00"
    return {
        "kind": "metric", "name": "step_count", "unit": "count", "start": stamp, "end": stamp,
        "value": value,
    }  # fmt: skip


def _records() -> list[dict]:
    """Eight weeks to 13 December 2026, each reaching a different display state."""
    return [
        # 7 Dec (so far): plan C in force; a run, a walk not in the plan, steps.
        _workout("syn-run-1207", "Outdoor Run", "2026-12-07T07:00:00+11:00", 2544),
        _workout("syn-walk-1208", "Outdoor Walk", "2026-12-08T18:00:00+11:00", 1800),
        _steps("2026-12-07", 7100),
        _steps("2026-12-08", 6400),
        # 30 Nov: the plan was cleared; one swim of 20.5 minutes.
        _workout("syn-swim-1202", "Pool Swim", "2026-12-02T06:30:00+11:00", 1230),
        _steps("2026-12-01", 5200),
        # 23 Nov: plan A, steps but no workout (none recorded).
        _steps("2026-11-24", 4800),
        # 16 Nov: plan A, nothing synced (no data).
        # 9 Nov: plan A; two runs with fractional minutes, a 20-second session with a hostile name.
        _workout("syn-run-1109", "Outdoor Run", "2026-11-09T07:00:00+11:00", 3030),
        _workout("syn-run-1114", "Outdoor Run", "2026-11-14T07:00:00+11:00", 3570),
        _workout("syn-other-1111", HOSTILE_NAME, "2026-11-11T12:00:00+11:00", 20),
        # 2 Nov: before the first saved plan (earliest_saved); a run and strength.
        _workout("syn-run-1102", "Outdoor Run", "2026-11-02T07:00:00+11:00", 2400),
        _workout("syn-strength-1104", "Traditional Strength Training", "2026-11-04T17:00:00+11:00", 2700),
        # 26 Oct: earliest_saved, no data. 19 Oct: earliest_saved, steps only.
        _steps("2026-10-20", 3900),
    ]  # fmt: skip


class _Revisions:
    """`plan_revisions()` as ProfileStoreContract returns it, or a failure."""

    def __init__(self, revisions=(), error: BaseException | None = None) -> None:
        self.revisions, self.error = list(revisions), error

    def plan_revisions(self):
        if self.error is not None:
            raise self.error
        return self.revisions


async def _asgi(app, path: str, query: dict) -> tuple[int, dict, bytes]:
    events = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        events.append(message)

    await app(
        {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
            "query_string": urlencode(query).encode(),
            "headers": [(b"host", b"127.0.0.1:3110")],
            "client": ("127.0.0.1", 25137), "server": ("127.0.0.1", 3110),
        },
        receive,
        send,
    )  # fmt: skip
    head = events[0]
    body = b"".join(message.get("body", b"") for message in events[1:])
    headers = {key.decode(): value.decode() for key, value in head["headers"]}
    headers.pop("content-length", None)
    return head["status"], headers, body


def plan_payloads() -> dict:
    """Status, headers and body bytes exactly as the routes answer them."""
    from zoneinfo import ZoneInfo

    from fastapi import FastAPI
    from starlette.responses import JSONResponse

    from api import local_sync
    from api.local_sync import create_profile
    from api.localdb.contracts import STARTING, LocalStorageError, LocalStorageUnavailable
    from api.sync_store import SyncStore
    from api.training_preferences import TrainingPreferenceStore
    from api.training_routes import LIST_ROUTE, PLAN_ROUTE, create_training_router

    query = {"timezone": ZONE_NAME, "weeks": "8"}

    def app_for(home, store, revisions):
        app = FastAPI()
        app.include_router(
            create_training_router(
                store,
                TrainingPreferenceStore(home),
                tile_csp="default-src 'none'",
                profile=revisions,
                clock=lambda: NOW,
            )
        )
        # The owner app's own handler for the storage 503 (LOCAL_STORAGE.md 1.4).
        app.add_exception_handler(
            LocalStorageError, lambda _r, error: local_sync._unavailable(error)
        )
        return app

    def answer(app, path, params) -> dict:
        status, headers, body = asyncio.run(_asgi(app, path, params))
        return {"status": status, "headers": headers, "raw": body.decode("utf-8")}

    def ok(payload) -> dict:
        response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        headers = {key.decode(): value.decode() for key, value in response.raw_headers}
        headers.pop("content-length", None)
        return {"status": 200, "headers": headers, "raw": response.body.decode("utf-8")}

    zone = ZoneInfo(ZONE_NAME)

    def status(store) -> dict:
        payload = store.status(
            zone, None, require_interval_consistency=True, include_metric_trend=True, now=NOW
        )
        # The fields the owner app adds around the store's status (local_sync.py).
        return ok({
            "upload_url": "https://receiver.example.invalid/v1/apple", **payload,
            "reference_age_band": None, "goals": {}, "day_goals": {},
            "certificate_expires": None,
        })  # fmt: skip

    with tempfile.TemporaryDirectory() as folder:
        full_home, empty_home = Path(folder) / "full", Path(folder) / "empty"
        create_profile(full_home, "127.0.0.1/32", 8743)
        create_profile(empty_home, "127.0.0.1/32", 8743)
        full_store, empty_store = SyncStore(full_home), SyncStore(empty_home)
        full_store.save("apple", _records())
        full = app_for(full_home, full_store, _Revisions(REVISIONS))
        empty = app_for(empty_home, empty_store, _Revisions())
        list_query = {"limit": "30", "timezone": ZONE_NAME}
        payloads = {
            "full": answer(full, PLAN_ROUTE, query),
            "empty": answer(empty, PLAN_ROUTE, query),
            "badQuery": answer(full, PLAN_ROUTE, {"weeks": "27"}),
            "storageStarting": answer(
                app_for(
                    empty_home, empty_store, _Revisions(error=LocalStorageUnavailable(STARTING))
                ),
                PLAN_ROUTE,
                query,
            ),
            "unreadable": answer(
                app_for(empty_home, empty_store, _Revisions(error=sqlite3.Error())),
                PLAN_ROUTE,
                query,
            ),
            "status": status(full_store),
            "statusEmpty": status(empty_store),
            "workouts": answer(full, LIST_ROUTE, list_query),
            "workoutsEmpty": answer(empty, LIST_ROUTE, list_query),
        }
        # A later upload: a yoga session today. Status and comparison both change.
        full_store.save(
            "apple", [_workout("syn-yoga-1209", "Yoga", "2026-12-09T07:30:00+11:00", 1500)]
        )
        payloads["later"] = answer(full, PLAN_ROUTE, query)
        payloads["statusLater"] = status(full_store)
        payloads["workoutsLater"] = answer(full, LIST_ROUTE, list_query)
    assert payloads["badQuery"]["status"] == 422
    assert payloads["storageStarting"]["status"] == 503
    assert json.loads(payloads["storageStarting"]["raw"]).get("storage") == "starting"
    assert payloads["unreadable"]["status"] == 503
    assert "storage" not in json.loads(payloads["unreadable"]["raw"])
    # A workout without a duration: the real payload shape with `minutes` null (the parser
    # always sets a duration, so the synthetic store cannot hold one).
    untimed = json.loads(payloads["full"]["raw"])
    first = untimed["weeks"][0]
    walk = next(item for day in first["days"] for item in day["recorded"] if item["type"] == "walk")
    walk["minutes"] = None
    first["recorded"]["by_type"]["walk"]["minutes"] = 0
    payloads["untimed"] = ok(untimed)
    payloads["clinical"] = ok({"documents": [], "results": [], "followup": [], "reminder": None})
    return payloads


def test_the_synthetic_store_reaches_every_display_state():
    """The intercepts come from the real route; check they hold the cases the page shows."""
    payloads = plan_payloads()
    for name in ("full", "empty", "later", "status", "statusLater", "workouts"):
        assert payloads[name]["status"] == 200, name
    weeks = json.loads(payloads["full"]["raw"])["weeks"]
    assert [week["start"] for week in weeks] == [
        "2026-12-07", "2026-11-30", "2026-11-23", "2026-11-16",
        "2026-11-09", "2026-11-02", "2026-10-26", "2026-10-19",
    ]  # fmt: skip
    assert [week["complete"] for week in weeks] == [False] + [True] * 7
    assert [week["plan"] and week["plan"]["basis"] for week in weeks] == [
        "in_force", None, "in_force", "in_force", "in_force",
        "earliest_saved", "earliest_saved", "earliest_saved",
    ]  # fmt: skip
    assert [week["recorded"]["state"] for week in weeks] == [
        "recorded", "recorded", "none_recorded", "no_data",
        "recorded", "recorded", "no_data", "none_recorded",
    ]  # fmt: skip
    assert weeks[0]["recorded"]["by_type"]["run"] == {"count": 1, "minutes": 42.4}
    assert weeks[1]["recorded"]["by_type"] == {"swim": {"count": 1, "minutes": 20.5}}
    assert weeks[4]["recorded"]["by_type"]["other"] == {"count": 1, "minutes": 0.33}
    assert HOSTILE_NAME not in payloads["full"]["raw"], "the comparison carries types, not names"
    assert {"type": "rest", "minutes": None} in [day["planned"] for day in weeks[0]["days"]]
    empty = json.loads(payloads["empty"]["raw"])["weeks"]
    assert all(week["plan"] is None and week["recorded"]["state"] == "no_data" for week in empty)
    assert (
        json.loads(payloads["status"]["raw"])["last_upload"]
        != json.loads(payloads["statusLater"]["raw"])["last_upload"]
    )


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
            "now": NOW.isoformat(),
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
        return result


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("plan-comparison-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    assert port not in {3110, 8743, 8745}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.reached = []
    try:
        yield Harness(f"http://127.0.0.1:{port}", work, plan_payloads())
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
    assert result["unknown"] == [], result["unknown"]
    assert result["xss"] is None, result["xss"]
    assert set(result["timezones"]) <= {ZONE_NAME}, result["timezones"]


def assert_no_banned(texts: list[str]) -> None:
    joined = " ".join(texts)
    found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(joined)})
    assert found == [], found


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
IDS = [f"{width}-{scheme}" for width, scheme in VIEWS]
NONE = "—None recorded"
WEEK_TITLES = [
    "Week of 7 Dec (so far)", "Week of 30 Nov", "Week of 23 Nov", "Week of 16 Nov",
    "Week of 9 Nov", "Week of 2 Nov", "Week of 26 Oct", "Week of 19 Oct",
]  # fmt: skip
BASIS = BASIS_HEAD + "4 Nov 2026" + BASIS_TAIL

# Wide cards: one table per week (header row, then the body rows).
TABLES = {
    "2026-12-07": [
        ["Runs", "2 · 115 min", "1 · 42 min"],
        ["Cycling sessions", "1 · 60 min", NONE],
        ["Strength sessions", "1 · 40 min", NONE],
        ["Not in the plan", "", "1 walk · 30 min"],
        ["Rest days planned", "3", ""],
    ],
    "2026-11-30": [["Swims", NO_PLAN, "1 · 21 min"]],
    "2026-11-23": [
        ["Runs", "3 · 150 min", NONE],
        ["Strength sessions", "1 · 45 min", NONE],
        ["Rest days planned", "3", ""],
    ],
    "2026-11-16": [
        ["Runs", "3 · 150 min", NO_DATA],
        ["Strength sessions", "1 · 45 min"],
        ["Rest days planned", "3"],
    ],
    "2026-11-09": [
        ["Runs", "3 · 150 min", "2 · 110 min"],
        ["Strength sessions", "1 · 45 min", NONE],
        ["Not in the plan", "", "1 other session · under 1 min"],
        ["Rest days planned", "3", ""],
    ],
    "2026-11-02": [
        ["Runs", "3 · 150 min", "1 · 40 min"],
        ["Strength sessions", "1 · 45 min", "1 · 45 min"],
        ["Rest days planned", "3", ""],
    ],
    "2026-10-26": [
        ["Runs", "3 · 150 min", NO_DATA],
        ["Strength sessions", "1 · 45 min"],
        ["Rest days planned", "3"],
    ],
    "2026-10-19": [
        ["Runs", "3 · 150 min", NONE],
        ["Strength sessions", "1 · 45 min", NONE],
        ["Rest days planned", "3", ""],
    ],
}
# Narrow cards: a "Planned" block, then a "Recorded" block.
BLOCKS = {
    "2026-12-07": [
        "Planned", "Runs: 2 · 115 min", "Cycling sessions: 1 · 60 min",
        "Strength sessions: 1 · 40 min", "Rest days planned: 3",
        "Recorded", "Runs: 1 · 42 min", "Cycling sessions: " + NONE,
        "Strength sessions: " + NONE, "Not in the plan: 1 walk · 30 min",
    ],
    "2026-11-30": ["Planned", NO_PLAN, "Recorded", "Swims: 1 · 21 min"],
    "2026-11-23": [
        "Planned", "Runs: 3 · 150 min", "Strength sessions: 1 · 45 min", "Rest days planned: 3",
        "Recorded", "No workouts recorded",
    ],
    "2026-11-16": [
        "Planned", "Runs: 3 · 150 min", "Strength sessions: 1 · 45 min", "Rest days planned: 3",
        "Recorded", NO_DATA,
    ],
}  # fmt: skip
DAYS_THIS_WEEK = [
    "Mon, 7 Dec|Planned Run 45 min|Recorded Run 42 min",
    "Tue, 8 Dec|Planned Rest|Recorded Walk 30 min",
    "Wed, 9 Dec|Planned Strength training 40 min|Recorded None recorded",
    "Thu, 10 Dec|Planned Cycle 60 min",
    "Fri, 11 Dec|Planned Rest",
    "Sat, 12 Dec|Planned Run 70 min",
    "Sun, 13 Dec|Planned Rest",
]


# --------------------------------------------------------------------------- browser checks


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_every_week_state_at_each_width_and_theme(harness, width, scheme):
    result = harness.run("view", width=width, scheme=scheme)
    steps = result["steps"]
    assert steps["theme"] == scheme
    for name, overflow in steps["overflow"].items():
        assert overflow <= 0, (name, overflow)
    weeks = steps["weeks"]
    assert [week["title"] for week in weeks] == WEEK_TITLES
    assert [week["basis"] for week in weeks] == [""] * 5 + [BASIS] * 3
    if width >= 1280:
        assert all(week["layout"] == "table" for week in weeks), [w["layout"] for w in weeks]
        for week in weeks:
            assert week["head"] == ["Session type", "Planned", "Recorded"], week["head"]
            assert week["rows"] == TABLES[week["start"]], (week["start"], week["rows"])
    else:
        assert all(week["layout"] == "blocks" for week in weeks), [w["layout"] for w in weeks]
        for start, expected in BLOCKS.items():
            week = next(w for w in weeks if w["start"] == start)
            assert week["blocks"] == expected, (start, week["blocks"])
    # Days: keyboard opens the disclosure; days to come show the plan only; workouts link.
    days = steps["days"]
    assert days["expanded"] is True and days["focus"] == "Days, Week of 7 Dec (so far)"
    assert days["items"] == DAYS_THIS_WEEK
    assert days["links"] == steps["refs"]
    assert steps["daysNoPlan"] == ["Mon, 30 Nov|Recorded None recorded", "Tue, 1 Dec|Recorded None recorded",
                                   "Wed, 2 Dec|Recorded Swim 21 min", "Thu, 3 Dec|Recorded None recorded",
                                   "Fri, 4 Dec|Recorded None recorded", "Sat, 5 Dec|Recorded None recorded",
                                   "Sun, 6 Dec|Recorded None recorded"]  # fmt: skip
    assert steps["daysNoData"][0] == "Mon, 16 Nov|Planned Run 50 min|Recorded No data synced"
    # P-1: plain text in one colour per role, no scoring elements, no per-day colours.
    scoring = steps["scoring"]
    assert scoring["elements"] == 0
    assert scoring["dayColours"] == 1 and scoring["cellColours"] <= 1
    assert scoring["symbols"] == []
    assert steps["link"] == "/profile#training-plan"
    assert_no_banned(steps["texts"])
    assert HOSTILE_NAME not in " ".join(steps["texts"])
    assert_quiet(result)


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_loading_empty_error_storage_and_missing_states(harness, width):
    result = harness.run("states", width=width)
    steps = result["steps"]
    for name, overflow in steps["overflow"].items():
        assert overflow <= 0, (name, overflow)

    lazy = steps["lazy"]
    assert lazy["onOverview"] == 0, "nothing is fetched until the Training view is shown"
    assert lazy["onTraining"] == 1 and lazy["queries"] == [{"timezone": ZONE_NAME, "weeks": "8"}]

    loading = steps["loading"]
    assert loading["status"] == "Loading planned and recorded training…"
    assert loading["busy"] == "true" and loading["weeks"] == 0
    assert steps["released"]["weeks"] == 8 and steps["released"]["status"] == ""
    assert steps["released"]["busy"] is None

    # A status refresh with the same upload leaves the weeks alone: the open Days and the focus
    # stay. A new upload reloads them, keeps Days open and returns focus to the same summary.
    quiet = steps["quiet"]
    assert quiet["requests"] == 1 and quiet["open"] == ["2026-12-07"]
    assert quiet["focus"] == "Days, Week of 7 Dec (so far)"
    later = steps["later"]
    assert later["requests"] == 2 and later["open"] == ["2026-12-07"]
    assert later["focus"] == "Days, Week of 7 Dec (so far)"
    assert "1 walk · 30 min, 1 yoga session · 25 min" in later["firstWeek"]
    assert later["status"] == ""

    empty = steps["empty"]
    assert empty["weeks"] == 8 and empty["tables"] == 0
    assert empty["plainBlocks"] == 8
    assert all(text == f"Planned{NO_PLAN}Recorded{NO_DATA}" for text in empty["blocks"]), empty
    assert empty["days"][-1].startswith("Wed, 9 Dec|Recorded No data synced")
    assert empty["days"][0] == "Mon, 7 Dec|Recorded No data synced"

    untimed = steps["untimed"]
    assert "1 walk · time not recorded" in untimed["firstWeek"]
    assert "Walk (time not recorded)" in untimed["days"]

    failed = steps["failed"]
    assert (
        failed["status"]
        == "Could not load planned and recorded training. Use Refresh to try again."
    )
    assert failed["visible"] and failed["notice"] == [] and failed["weeks"] == 0

    unreadable = steps["unreadable"]
    assert unreadable["status"] == "Planned and recorded training could not be read on this PC."
    assert unreadable["visible"] and unreadable["notice"] == []

    storage = steps["storage"]
    assert storage["notice"][0] == "The database is starting. Docker Desktop may still be loading."
    assert storage["visible"] is False, "the card's own line steps aside for the notice"
    assert storage["status"].startswith("Could not load")
    recovered = steps["recovered"]
    assert recovered["notice"] == [] and recovered["weeks"] == 8 and recovered["status"] == ""

    missing = steps["missing"]
    assert missing["hidden"] is True and missing["requests"] == 1
    assert missing["afterRefresh"] == 1, "a missing route is not asked again"

    assert steps["xss"] is None
    assert_quiet(result, allow=("status of 404", "status of 500", "status of 503"))


# --------------------------------------------------------------------------- Node driver

DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync, mkdirSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const P = config.payloads
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const log = { console: [], pageErrors: [], external: [], unknown: [], timezones: new Set() }
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const notFound = { status: 404, headers: { "content-type": "application/json" }, raw: '{"detail":"Not Found"}' }

function comparisonAnswer(state) {
  const mode = state.comparison
  if (mode === "missing") return notFound
  if (mode === "storage") return P.storageStarting
  if (mode === "unreadable") return P.unreadable
  if (mode === "server") return { status: 500, headers: { "content-type": "text/plain" }, raw: "Internal Server Error" }
  return P[mode]
}

function answerFor(state, url) {
  if (state.everything === "storage") return P.storageStarting
  if (url.pathname === "/v1/training/plan-comparison") {
    log.timezones.add(url.searchParams.get("timezone"))
    state.requests.push(Object.fromEntries(url.searchParams))
    return comparisonAnswer(state)
  }
  if (url.pathname === "/v1/sync/status") {
    log.timezones.add(url.searchParams.get("timezone"))
    return P[state.status]
  }
  if (url.pathname === "/v1/clinical/status") return P.clinical
  if (url.pathname === "/v1/training/workouts") return P[state.workouts]
  return null
}

async function session({ width = 1280, scheme = "light", comparison = "full", status = "status", workouts = "workouts", everything = "", hold = false } = {}) {
  const context = await browser.newContext({
    viewport: { width, height: 900 }, colorScheme: scheme, locale: "en-AU", timezoneId: "Australia/Sydney",
    serviceWorkers: "block",
  })
  const state = { comparison, status, workouts, everything, hold, held: [], requests: [] }
  await context.addInitScript(() => { window.__xss = null })
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== base.origin) {
      log.external.push(request.url())
      return route.abort()
    }
    if (!url.pathname.startsWith("/v1/")) return route.continue()
    const answer = answerFor(state, url)
    if (!answer) {
      log.unknown.push(url.pathname + url.search)
      return route.fulfill({ status: 404, contentType: "application/json", body: '{"detail":"Not Found"}' })
    }
    if (state.hold && url.pathname === "/v1/training/plan-comparison") {
      await new Promise((resolve) => state.held.push(resolve))
    }
    try {
      return await route.fulfill({ status: answer.status, headers: answer.headers, body: answer.raw })
    } catch {
      return undefined
    }
  })
  const page = await context.newPage()
  await page.clock.setFixedTime(new Date(config.now))
  page.on("console", (message) => {
    if (message.type() === "error") log.console.push({ text: message.text(), url: message.location()?.url ?? "" })
  })
  page.on("pageerror", (error) => log.pageErrors.push(String(error)))
  return { context, page, state }
}

async function waitFor(predicate, timeout = 15000) {
  const start = Date.now()
  while (Date.now() - start < timeout) {
    if (await predicate()) return true
    await sleep(50)
  }
  throw new Error("Timed out waiting")
}

async function shot(page, name) {
  if (!config.shots) return
  mkdirSync(config.shots, { recursive: true })
  await page.locator("#plan-comparison").screenshot({ path: join(config.shots, name + ".png"), style: ".health-skip-link{display:none!important}" })
}

const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
const weekCount = (page) => page.evaluate(() => document.querySelectorAll("#plan-comparison-weeks .plan-week").length)

async function showView(page, hash) {
  await page.evaluate((value) => { location.hash = value }, hash)
  await waitFor(() => page.evaluate((value) => !document.querySelector(`[data-health-view="${value}"]`)?.hidden, hash.slice(1)))
}

const visibleText = (node) => node.textContent.replace(/\s+/g, " ").trim()

const weekFacts = (page) => page.evaluate(() => {
  const shown = (node) => node && node.getClientRects().length > 0
  const text = (node) => node.textContent.replace(/\s+/g, " ").trim()
  return [...document.querySelectorAll("#plan-comparison-weeks .plan-week")].map((week) => {
    const table = week.querySelector(".plan-week-table")
    const blocks = week.querySelector(".plan-week-blocks")
    const facts = {
      start: week.dataset.week,
      title: text(week.querySelector("h3")),
      basis: week.querySelector(".plan-week-basis") ? text(week.querySelector(".plan-week-basis")) : "",
      layout: shown(table) && !shown(blocks) ? "table" : shown(blocks) && !shown(table) ? "blocks" : "both or neither",
    }
    if (table) {
      facts.head = [...table.querySelectorAll("thead th")].map(text)
      facts.rows = [...table.querySelectorAll("tbody tr")].map((row) => [...row.children].map(text))
    }
    facts.blocks = [...blocks.querySelectorAll("h4, p, dl > div")].map((node) =>
      node.matches("div") ? text(node.querySelector("dt")) + ": " + text(node.querySelector("dd")) : text(node))
    return facts
  })
})

const dayItems = (page, start) => page.evaluate((value) => {
  const week = [...document.querySelectorAll(".plan-week")].find((node) => node.dataset.week === value)
  return [...week.querySelectorAll(".plan-week-days li")].map((item) =>
    [...item.children].map((node) => node.textContent.replace(/\s+/g, " ").trim()).join("|"))
}, start)

async function openDays(page, start) {
  await page.locator(`.plan-week[data-week="${start}"] .plan-week-days > summary`).click()
  await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)))
}

const cardTexts = (page) => page.evaluate(() => {
  const card = document.getElementById("plan-comparison")
  const parts = [card.textContent.replace(/\s+/g, " ").trim()]
  for (const node of card.querySelectorAll("[aria-label], [title]")) parts.push(node.getAttribute("aria-label") ?? node.getAttribute("title"))
  return parts
})

const openWeeks = (page) => page.evaluate(() => [...document.querySelectorAll(".plan-week-days[open]")].map((node) => node.closest(".plan-week").dataset.week))
const focusName = (page) => page.evaluate(() => document.activeElement?.textContent.replace(/\s+/g, " ").trim() ?? "")

const cardState = (page) => page.evaluate(() => {
  const status = document.getElementById("plan-comparison-status")
  return {
    status: status.textContent,
    visible: status.getClientRects().length > 0,
    busy: document.getElementById("plan-comparison-weeks").getAttribute("aria-busy"),
    weeks: document.querySelectorAll("#plan-comparison-weeks .plan-week").length,
    notice: [...document.querySelectorAll(".storage-notice p")].map((node) => node.textContent),
    hidden: document.getElementById("plan-comparison").hidden,
  }
})

const scenarios = {
  async view({ width, scheme }) {
    const steps = { overflow: {}, texts: [] }
    const { context, page } = await session({ width, scheme })
    await page.goto(base.origin + "/#training")
    await waitFor(async () => (await weekCount(page)) === 8)
    steps.theme = await page.evaluate(() => document.documentElement.dataset.theme)
    steps.weeks = await weekFacts(page)
    steps.link = await page.evaluate(() => document.querySelector("#plan-comparison .activity-heading a").getAttribute("href"))
    steps.overflow.closed = await overflow(page)
    await shot(page, `plan-comparison-${width}-${scheme}`)

    // Keyboard: Tab order reaches the summary; Enter opens it.
    const summary = page.locator('.plan-week[data-week="2026-12-07"] .plan-week-days > summary')
    await summary.focus()
    await page.keyboard.press("Enter")
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)))
    steps.days = {
      expanded: await page.evaluate(() => document.querySelector('.plan-week[data-week="2026-12-07"] .plan-week-days').open),
      focus: await focusName(page),
      items: await dayItems(page, "2026-12-07"),
      links: await page.evaluate(() => [...document.querySelectorAll('.plan-week[data-week="2026-12-07"] .plan-week-days a')].map((node) => node.getAttribute("href"))),
    }
    steps.refs = JSON.parse(P.full.raw).weeks[0].days.flatMap((day) => day.recorded.map((item) => "/training/workouts/" + item.ref))
    for (const start of ["2026-11-30", "2026-11-16", "2026-11-09"]) await openDays(page, start)
    steps.daysNoPlan = await dayItems(page, "2026-11-30")
    steps.daysNoData = await dayItems(page, "2026-11-16")
    steps.overflow.open = await overflow(page)
    await shot(page, `plan-comparison-days-${width}-${scheme}`)

    steps.scoring = await page.evaluate(() => {
      const card = document.getElementById("plan-comparison")
      const colours = (selector) => new Set([...card.querySelectorAll(selector)].filter((node) => node.getClientRects().length > 0)
        .map((node) => getComputedStyle(node).color + "|" + getComputedStyle(node).backgroundColor)).size
      return {
        elements: card.querySelectorAll("progress, meter, svg, canvas, img, [role=progressbar], [role=meter]").length,
        dayColours: colours(".plan-week-days li"),
        cellColours: colours(".plan-week-table tbody td:not(.plan-missing)"),
        symbols: [...card.textContent.matchAll(/[✓✔✗✘×%]/g)].map((match) => match[0]),
      }
    })
    steps.texts.push(...await cardTexts(page))
    steps.xss = await page.evaluate(() => window.__xss)
    await context.close()
    return steps
  },

  async states({ width }) {
    const steps = { overflow: {} }

    // Lazy: nothing is fetched on Overview; showing Training loads once.
    let s = await session({ width })
    await s.page.goto(base.origin + "/")
    await waitFor(() => s.page.evaluate(() => document.getElementById("sync-state")?.textContent.trim() !== ""))
    await sleep(300)
    steps.lazy = { onOverview: s.state.requests.length }
    await showView(s.page, "#training")
    await waitFor(async () => (await weekCount(s.page)) === 8)
    steps.lazy.onTraining = s.state.requests.length
    steps.lazy.queries = [...s.state.requests]

    // A status refresh with nothing new: quiet. Then a new upload: reloaded, state kept.
    await openDays(s.page, "2026-12-07")
    await s.page.locator('.plan-week[data-week="2026-12-07"] .plan-week-days > summary').focus()
    await s.page.evaluate(() => refresh())
    await sleep(400)
    steps.quiet = { requests: s.state.requests.length, open: await openWeeks(s.page), focus: await focusName(s.page) }
    s.state.status = "statusLater"
    s.state.workouts = "workoutsLater"
    s.state.comparison = "later"
    await s.page.evaluate(() => refresh())
    await waitFor(() => s.page.evaluate(() => document.querySelector(".plan-week").textContent.includes("yoga")))
    steps.later = {
      requests: s.state.requests.length,
      open: await openWeeks(s.page),
      focus: await focusName(s.page),
      firstWeek: await s.page.evaluate(() => document.querySelector(".plan-week").textContent),
      status: (await cardState(s.page)).status,
    }
    await s.context.close()

    // Loading: the comparison answer is held.
    s = await session({ width, hold: true })
    await s.page.goto(base.origin + "/#training")
    await waitFor(() => s.page.evaluate(() => document.getElementById("plan-comparison-status").textContent !== ""))
    steps.loading = await cardState(s.page)
    steps.overflow.loading = await overflow(s.page)
    s.state.hold = false
    for (const resolve of s.state.held.splice(0)) resolve()
    await waitFor(async () => (await weekCount(s.page)) === 8)
    steps.released = await cardState(s.page)
    await s.context.close()

    // No plan and no data at all.
    s = await session({ width, comparison: "empty", status: "statusEmpty", workouts: "workoutsEmpty" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(async () => (await weekCount(s.page)) === 8)
    await openDays(s.page, "2026-12-07")
    steps.empty = await s.page.evaluate(() => ({
      weeks: document.querySelectorAll(".plan-week").length,
      tables: document.querySelectorAll(".plan-week-table").length,
      plainBlocks: [...document.querySelectorAll(".plan-week-plain .plan-week-blocks")].filter((node) => node.getClientRects().length > 0).length,
      blocks: [...document.querySelectorAll(".plan-week-blocks")].map((node) => node.textContent),
    }))
    steps.empty.days = await dayItems(s.page, "2026-12-07")
    steps.overflow.empty = await overflow(s.page)
    await shot(s.page, `plan-comparison-empty-${width}`)
    await s.context.close()

    // A workout without a duration: missing time, never 0 min.
    s = await session({ width, comparison: "untimed" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(async () => (await weekCount(s.page)) === 8)
    await openDays(s.page, "2026-12-07")
    steps.untimed = await s.page.evaluate(() => ({
      firstWeek: [...document.querySelector(".plan-week").querySelectorAll(".plan-week-table, .plan-week-blocks")].filter((node) => node.getClientRects().length > 0).map((node) => node.textContent).join(" "),
      days: document.querySelector(".plan-week .plan-week-days").textContent,
    }))
    await s.context.close()

    // A server error that is not a storage outage: the card's line shows.
    s = await session({ width, comparison: "server" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(() => s.page.evaluate(() => document.getElementById("plan-comparison-status").textContent.startsWith("Could not")))
    steps.failed = await cardState(s.page)
    steps.overflow.failed = await overflow(s.page)
    await s.context.close()

    // A 503 without a storage reason: a saved plan or workout could not be read.
    s = await session({ width, comparison: "unreadable" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(() => s.page.evaluate(() => document.getElementById("plan-comparison-status").textContent.includes("could not be read")))
    steps.unreadable = await cardState(s.page)
    await s.context.close()

    // A storage outage on every route: the page notice explains it; Refresh recovers.
    s = await session({ width, everything: "storage" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(() => s.page.evaluate(() => document.getElementById("plan-comparison-status").textContent.startsWith("Could not")))
    await waitFor(() => s.page.evaluate(() => document.querySelectorAll(".storage-notice p").length > 0))
    steps.storage = await cardState(s.page)
    steps.overflow.storage = await overflow(s.page)
    await shot(s.page, `plan-comparison-storage-${width}`)
    s.state.everything = ""
    await s.page.locator("#refresh").click()
    await waitFor(async () => (await weekCount(s.page)) === 8)
    steps.recovered = await cardState(s.page)
    await s.context.close()

    // The route is not there (404): the card is hidden and not asked again.
    s = await session({ width, comparison: "missing" })
    await s.page.goto(base.origin + "/#training")
    await waitFor(() => s.page.evaluate(() => document.getElementById("plan-comparison").hidden))
    steps.missing = { ...(await cardState(s.page)), requests: s.state.requests.length }
    await s.page.locator("#refresh").click()
    await sleep(400)
    steps.missing.afterRefresh = s.state.requests.length
    steps.overflow.missing = await overflow(s.page)
    steps.xss = await s.page.evaluate(() => window.__xss)
    await s.context.close()
    return steps
  },
}

let output
try {
  const steps = await scenarios[config.scenario](config)
  output = { steps, xss: steps.xss ?? null, ...log, timezones: [...log.timezones] }
} catch (error) {
  output = { error: String(error?.stack ?? error), ...log, timezones: [...log.timezones] }
}
await browser.close()
console.log(JSON.stringify(output))
"""
