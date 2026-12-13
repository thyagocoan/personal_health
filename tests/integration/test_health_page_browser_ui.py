"""Health stats page (HEALTH-06; HEALTH_PAGE_AND_CHAT.md sections 1, 3, 4 and 6).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_health_page_browser_ui.py``. They need Node and the Playwright package
under ``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a
channel). ``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and step results.

The harness:

- The page's routes are mounted later (HEALTH-07) and ``/v1/health/*`` and
  ``/v1/research/usage`` are built by other tasks (HEALTH-04, HEALTH-05), so a stdlib HTTP server
  on an ephemeral loopback port serves only the page files, with the owner app's DEFAULT_CSP. It
  never answers ``/v1/`` itself and records any request that reaches it.
- Playwright answers every ``/v1/`` request from synthetic payloads that follow the section 3
  contracts (and the existing ``/v1/clinical/panels`` and ``/egress`` shapes). SYNTHETIC values
  only.
- Any request to another host is aborted and recorded. Nothing contacts ports 3110, 8743 or
  8745, and no profile, ``.env`` or service is touched.
"""

from __future__ import annotations

import html.parser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import UTC, date, datetime, timedelta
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
    "/health": ("health_page.html", "text/html; charset=utf-8"),
    "/health-page.js": ("health_page.js", "text/javascript; charset=utf-8"),
    "/health-page.css": ("health_page.css", "text/css; charset=utf-8"),
    "/theme.js": ("theme_ui.js", "text/javascript; charset=utf-8"),
    "/health-ui.css": ("health_ui.css", "text/css; charset=utf-8"),
}
HTML = "health_page.html"
SCRIPT = "health_page.js"
STYLE = "health_page.css"

# Design section 4 and 1.1 texts (HP-1 to HP-5), as the page must show them.
NOTICE = (
    "Counts and history from the records on this PC. Nothing on this page is sent anywhere. "
    "Ranges come only from your own reports; above, within or below is placed on this PC "
    "against each report's printed range."
)
NO_RANGE = "No range was saved from the report."
UNREADABLE = "This range could not be read as numbers, so the result is not placed against it."
DIFFER = "The mark printed on the report and this PC's placement differ. Check the source page."
MACHINE = (
    "Machine-checked: two automated readings, at least one by AI, agreed. Not verified by you."
)
UNITS = (
    "This test was reported in more than one unit. Each unit has its own chart; values are "
    "not converted."
)
NO_UNIT = "Unit not printed on the report"
OWN_RANGES = "Each report printed its own range."
ZONES = "Zone times use the heart-rate zones saved in your profile now, applied to past workouts."
NO_ZONES = "No heart-rate zones set. Add your own in Profile."
OSM = (
    "Map images for workout routes are fetched by your browser from OpenStreetMap and are not "
    "recorded here."
)
WITHIN = "Within the range printed on the report"
ABOVE = "Above the range printed on the report"
BELOW = "Below the range printed on the report"
STORAGE_START = "// ----- Local storage state (LOCAL_STORAGE.md 1.4, STORAGE-11)"
STORAGE_END = "// ----- End of local storage state"

# Health content rules: no judgement, trend or test-timing words in the page's own text.
BANNED = (
    "normal", "abnormal", "healthy", "unhealthy", "elevated", "optimal", "good", "bad", "poor",
    "excellent", "improve", "improving", "improvement", "worsening", "worse", "better", "risk",
    "safe", "unsafe", "dangerous", "concerning", "worrying", "alarming", "reassuring",
    "recommended", "should", "overdue", "due", "too high", "too low", "on track", "warning",
)  # fmt: skip
BANNED_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(word).replace(r"\ ", r"\s+") for word in BANNED) + r")\b",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- static checks


class _PageText(html.parser.HTMLParser):
    """Visible text and the text attributes a screen reader reads, outside script and style."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.inline_scripts = 0
        self.handlers: list[str] = []
        self.resources: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag in {"script", "style"}:
            self.skip += 1
            if tag == "script" and not values.get("src"):
                self.inline_scripts += 1
        for name, value in attrs:
            if name.startswith("on"):
                self.handlers.append(name)
            if name in {"aria-label", "title", "placeholder", "alt"} and value:
                self.parts.append(value)
            if name in {"src", "href"} and value and tag in {"script", "link", "img", "iframe"}:
                self.resources.append(value)

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data)


def _page() -> _PageText:
    parser = _PageText()
    parser.feed((UI / HTML).read_text(encoding="utf-8"))
    return parser


def _script() -> str:
    return (UI / SCRIPT).read_text(encoding="utf-8")


def _string_literals(source: str) -> list[str]:
    """Double-quoted and template string literals of a script (comments are not page text)."""
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    quoted = re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)
    template = re.findall(r"`((?:[^`\\]|\\.)*)`", without_comments)
    return quoted + template


def test_page_builds_the_dom_without_html_strings_inline_code_or_storage():
    source = _script()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in source, banned
    assert "new Function" not in source
    # Design 1 and HEALTH-06: no browser storage of any kind on this page.
    for api in (
        "localStorage",
        "sessionStorage",
        "indexedDB",
        "document.cookie",
        "caches.",
        "serviceWorker",
    ):
        assert api not in source, api
    page = _page()
    assert page.inline_scripts == 0
    assert page.handlers == []


def test_page_loads_only_its_own_same_origin_files():
    page = _page()
    assert sorted(page.resources) == [
        "/health-page.css",
        "/health-page.js",
        "/health-ui.css",
        "/theme.js",
    ]
    for name in (HTML, STYLE):
        text = (UI / name).read_text(encoding="utf-8")
        assert not re.search(r"https?://|@import|url\(", text), name
    # The only absolute URL in the script is the SVG namespace, which is never fetched.
    assert re.findall(r"https?://[^\s\"']+", _script()) == ["http://www.w3.org/2000/svg"]


def test_fetches_follow_the_dashboard_rules():
    source = _script()
    assert source.count("fetch(") == 1
    call = source[source.index("fetch(") : source.index("})", source.index("fetch("))]
    for rule in (
        'mode: "same-origin"',
        'credentials: "omit"',
        'cache: "no-store"',
        'redirect: "error"',
        "AbortSignal.timeout(requestTimeout)",
    ):
        assert rule in call, rule
    # Same-origin paths only, under /v1/.
    paths = re.findall(r'request\("([^"?]+)', source)
    assert paths and all(path.startswith("/v1/") for path in paths), paths


def test_fixed_texts_of_design_sections_1_and_4():
    page = " ".join(" ".join(_page().parts).split())
    assert NOTICE in page
    assert OSM in page
    literals = set(_string_literals(_script()))
    for text in (
        NO_RANGE,
        UNREADABLE,
        DIFFER,
        MACHINE,
        UNITS,
        NO_UNIT,
        OWN_RANGES,
        ZONES,
        NO_ZONES,
        WITHIN,
        ABOVE,
        BELOW,
    ):
        assert text in literals, text


def test_storage_notice_block_matches_the_shared_copy():
    def block(name: str) -> str:
        source = (UI / name).read_text(encoding="utf-8")
        assert source.count(STORAGE_START) == 1 and source.count(STORAGE_END) == 1, name
        return source[source.index(STORAGE_START) : source.index(STORAGE_END)]

    assert block(SCRIPT) == block("panels_ui.js")


def test_research_reasons_are_the_research_routes_own():
    """The page reads a research 503's reason from `storage` (routes.unavailable_response)."""
    from api.research import routes

    assert set(RESEARCH_REASONS) == {
        routes.NOT_CONFIGURED, routes.CONFIG_INVALID, routes.DISABLED, routes.STARTING,
        routes.SCHEMA_BEHIND, routes.WRONG_DATABASE, routes.UNAVAILABLE,
    }  # fmt: skip
    body = json.loads(routes.unavailable_response(routes.STARTING).body)
    assert body == {
        "detail": routes.UNAVAILABLE_DETAIL,
        "research": "store-unavailable",
        "storage": routes.STARTING,
    }
    source = _script()
    assert 'body?.research === "store-unavailable"' in source
    for reason in RESEARCH_REASONS:
        assert re.search(rf"\b{reason}:", source), reason
    assert "index_unavailable" not in source


def test_page_texts_avoid_judgement_trend_and_timing_words():
    texts = {HTML: " ".join(_page().parts), SCRIPT: " ".join(_string_literals(_script()))}
    for name, value in texts.items():
        found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(value)})
        assert found == [], (name, found)
    assert BANNED_PATTERN.search("looks GOOD") and BANNED_PATTERN.search("too  high")
    assert not BANNED_PATTERN.search("goods and duet")


def test_the_page_never_works_out_a_range_or_a_flag():
    """Ranges and flags come only from the report data the server sends (design 2.2 and 4)."""
    source = _script()
    assert not re.search(r"numeric\s*[<>]=?\s*[\w.]*(reference|low|high)", source)
    assert not re.search(r"(reference|low|high)\w*\s*[<>]=?\s*[\w.]*numeric", source)
    assert "parseFloat(" not in source and "parseInt(" not in source
    # No average or trend line over lab results; activity means come from the server.
    for word in ("regression", "slope", "average(", "trendLine"):
        assert word not in source, word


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
    work = tmp_path_factory.mktemp("health-page-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    assert port not in {3110, 8743, 8745}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.reached = []
    try:
        yield Harness(f"http://127.0.0.1:{port}", work, health_payloads())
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
    assert result["xss"] is None, result["xss"]
    assert result["images"] == 0
    assert result["cookies"] == [], result["cookies"]


def assert_no_banned(texts: list[str]) -> None:
    joined = " ".join(texts)
    found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(joined)})
    assert found == [], found


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
IDS = [f"{width}-{scheme}" for width, scheme in VIEWS]
HOSTILE_TEST = '<img src=x onerror="window.__xss=1">Probe test'
HOSTILE_GROUP = '<b onmouseover="window.__xss=2">Other</b>'
HOSTILE_SECTION = '<svg onload="window.__xss=3">'
HOSTILE_REPORT = '<img src=x onerror="window.__xss=4">Synthetic report'
HOSTILE_MODEL = "<script>window.__xss=5</script>"


# --------------------------------------------------------------------------- health payloads
# The /v1/health/* answers come from the built HEALTH-04 code (api.health_stats.HealthStats and
# its 503 and 422 bodies) over small synthetic fake stores, so the intercepts are byte for byte
# what the routes send. The clock is fixed: Thursday 10 December 2026, 13:00 in Sydney.

RESEARCH_REASONS = (
    "not_configured", "config_invalid", "disabled", "starting", "schema_behind",
    "wrong_database", "unavailable",
)  # fmt: skip
NOW = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
TODAY = date(2026, 12, 10)
UPPER = [120, 140, 160, 175]
HEART = {"heart_rate": {"points": [[0, 100], [60, 130], [120, 150], [180, 165], [240, 182]]}}


class _Sync:
    def __init__(self, workouts=(), days=None, status=None):
        self.workouts = sorted(workouts, key=lambda item: item["start"], reverse=True)
        self.days = days or {}
        self.status_payload = status or {"last_upload": None, "counts": {}, "sections": {}}

    def status(self, timezone=None, day=None, **options):
        return json.loads(json.dumps(self.status_payload))

    def list_workouts(self, cursor=None, limit=30, timezone=None):
        offset = int(cursor) if cursor else 0
        more = offset + limit < len(self.workouts)
        return {
            "total": len(self.workouts),
            "next_cursor": str(offset + limit) if more else None,
            "unmapped_names": 0,
            "workouts": self.workouts[offset : offset + limit],
        }

    def daily_history(self, timezone, first, last):
        rows, day = [], first
        while day <= last:
            row = {
                "day": day.isoformat(),
                "steps": None,
                "active_energy_kcal": None,
                "exercise_minutes": None,
                "distance_km": None,
                "basal_energy_kcal": None,
                "sleep_hours": None,
                "workout_count": 0,
            }
            rows.append({**row, **self.days.get(day.isoformat(), {})})
            day += timedelta(days=1)
        return rows

    def workout_detail(self, ref, timezone=None):
        return {"ref": ref, "series": HEART, "elapsed_seconds": 240, "duration_seconds": 240}


class _Clinical:
    def __init__(self, documents=(), results=(), followup=(), tests=0):
        self.payload = {
            "documents": list(documents),
            "results": list(results),
            "followup": list(followup),
            "reminder": None,
        }
        self.tests = tests

    def status(self):
        return json.loads(json.dumps(self.payload))

    def panels(self):
        tests = [{"name": f"Synthetic test {index}"} for index in range(self.tests)]
        return {"groups": [{"key": "other", "tests": tests}] if tests else []}


class _Preferences:
    def __init__(self, upper):
        self.upper = upper

    def get(self):
        return {
            "map_mode": "auto",
            "map_max_zoom": 15,
            "hr_zone_upper": self.upper,
            "hr_zone_note": None,
            "updated_at": "2026-11-01T00:00:00+00:00" if self.upper else None,
            "saved": self.upper is not None,
        }


def _workout(index: int, start: str, **changes) -> dict:
    return {
        "ref": f"{index:032x}",
        "start": start,
        "duration_seconds": 2700,
        "distance": {"value": 5000.0, "unit": "m", "converted": True},
        "detail": "ready",
        "has_heart_rate_series": True,
        **changes,
    }


def _full_stores():
    documents = []
    for category, day, count in (
        ("lab", "2026-03-01", 4), ("request", "2026-04-01", 1), ("prescription", "2026-05-01", 1),
        ("other", "2026-06-01", 2), ("lab", "2025-03-01", 3), ("request", "2025-04-01", 1),
        ("other", None, 1),
    ):  # fmt: skip
        documents += [{"category": category, "date": day} for _ in range(count)]
    for document, pending in zip(documents, (20, 20, 12), strict=False):
        document["pending_count"] = pending
        document["pending_model_count"] = 0
    results = [
        {"date": f"2025-{1 + index % 12:02d}-01" if index < 10 else f"2026-{1 + index % 11:02d}-01",
         "verification": "owner" if index < 48 else "machine-checked"}
        for index in range(86)
    ]  # fmt: skip
    statuses = ["recommended"] * 2 + ["requested"] * 2 + ["discuss"] * 2 + ["completed"] * 3
    followup = [
        {"exam_key": f"synthetic_{index}", "status": status}
        for index, status in enumerate(statuses)
    ]
    days = {}
    day = date(2026, 9, 28)
    while day <= TODAY:
        # 5 to 11 October: no step or sleep totals, but one workout (below).
        if not date(2026, 10, 5) <= day <= date(2026, 10, 11):
            offset = (day - date(2026, 9, 28)).days
            days[day.isoformat()] = {
                "steps": 6000 + 25 * offset,
                "sleep_hours": 7.0,
                "exercise_minutes": 20 + offset % 9,
            }
        day += timedelta(days=1)
    workouts = [_workout(1, "2026-10-06T22:00:00+00:00", distance=None)]
    index = 2
    week = date(2026, 10, 12)
    while week <= TODAY:
        if week == date(2026, 11, 16):
            # This week's only workout has no heart-rate series: nothing counted for zones.
            workouts.append(
                _workout(index, "2026-11-17T21:00:00+00:00", has_heart_rate_series=False)
            )
            index += 1
        else:
            for extra in range(1 + index % 3):
                start = datetime(week.year, week.month, week.day, 20, 0, tzinfo=UTC)
                start += timedelta(days=extra)
                if start <= NOW:
                    workouts.append(_workout(index, start.isoformat()))
                    index += 1
        week += timedelta(days=7)
    workouts[-1]["detail"] = "pending"
    status = {
        "last_upload": "2026-12-10T00:30:00+00:00",
        "counts": {"step_count": 120000, "heart_rate": 345, "sleep": 0},
        "sections": {"ecg": 3, HOSTILE_SECTION: 1},
    }
    clinical = _Clinical(documents, results, followup, tests=5)
    return _Sync(workouts, days, status), clinical, _Preferences(UPPER)


def _limited_stores():
    workouts = [
        _workout(index, (NOW - timedelta(hours=6 * (index + 1))).isoformat())
        for index in range(160)
    ]
    return _Sync(workouts), _Clinical(), _Preferences(UPPER)


PLAN = {
    "mon": {"type": "run", "minutes": 50, "intensity": "easy"},
    "tue": {"type": "rest"},
    "wed": {"type": "strength", "minutes": 45, "intensity": "moderate"},
    "thu": {"type": "run", "minutes": 50, "intensity": "easy"},
    "sat": {"type": "run", "minutes": 50, "intensity": "moderate"},
    "sun": {"type": "rest"},
}


def _plan_inputs():
    """Revisions, workouts and daily rows for plan_comparison.compare (EXT-14 shapes).

    The plan was first saved on 2 November 2026, so earlier weeks use it as `earliest_saved`.
    The week of 23 November has no daily totals and no workouts (`no_data`); the week of
    30 November has daily totals but no workouts (`none_recorded`).
    """
    revisions = [{"saved_at": "2026-11-02T00:00:00+11:00", "plan": PLAN, "seeded": False}]
    workouts = [
        {"ref": f"{index:032x}", "local_date": day, "name": name, "duration_seconds": seconds}
        for index, (day, name, seconds) in enumerate(
            (
                ("2026-12-09", "Outdoor Run", 3180),
                ("2026-12-08", "Outdoor Walk", 1800),
                ("2026-12-07", "Outdoor Run", 2520),
                ("2026-11-17", "Traditional Strength Training", 2700),
                # HS-FINAL SF-3: workouts with no recorded duration are not shown as 0 min.
                ("2026-11-11", "Outdoor Walk", None),
                ("2026-11-05", "Outdoor Walk", None),
                ("2026-11-04", "Outdoor Run", 1200),
                ("2026-10-28", "Outdoor Run", 1500),
            ),
            start=1,
        )
    ]
    daily, day = [], date(2026, 9, 21)
    while day <= TODAY:
        synced = not date(2026, 11, 23) <= day <= date(2026, 11, 29)
        daily.append(
            {"day": day.isoformat(), "steps": 7000 if synced else None, "sleep_hours": None}
        )
        day += timedelta(days=1)
    return revisions, workouts, daily


def health_payloads() -> dict:
    """Status, headers and body bytes exactly as the HEALTH-04 routes answer them."""
    from zoneinfo import ZoneInfo

    from starlette.responses import JSONResponse

    from api import health_stats
    from api.localdb.contracts import STARTING, LocalStorageUnavailable, StorageFailure

    zone = ZoneInfo("Australia/Sydney")
    no_store = {"Cache-Control": "no-store"}

    def answer(response) -> dict:
        headers = {key.decode(): value.decode() for key, value in response.raw_headers}
        headers.pop("content-length", None)
        body = response.body.decode("utf-8")
        return {"status": response.status_code, "headers": headers, "raw": body}

    def ok(payload) -> dict:
        return answer(JSONResponse(payload, headers=no_store))

    def stats(stores):
        return health_stats.HealthStats(*stores, clock=lambda: NOW)

    from api.research import routes as research_routes

    full = stats(_full_stores())
    empty = stats((_Sync(), _Clinical(), _Preferences(None)))
    rejected = JSONResponse({"detail": health_stats.BAD_PERIOD}, status_code=422, headers=no_store)
    # Research 503s exactly as the research routes send them:
    # {"detail", "research": "store-unavailable", "storage": <reason>}, Retry-After for starting.
    research = {
        f"research-{reason}": answer(research_routes.unavailable_response(reason))
        for reason in RESEARCH_REASONS
    }
    # A reason this page does not know gets the general message.
    research["research-unknown"] = answer(
        JSONResponse(
            {
                "detail": research_routes.UNAVAILABLE_DETAIL,
                "research": "store-unavailable",
                "storage": "synthetic_future_reason",
            },
            status_code=503,
        )
    )
    # EXT-26: the plan comparison from the built EXT-14 code (plan_comparison.compare, as the
    # route returns it), the route's own 503 (HTTPException(503, UNAVAILABLE)), the app's
    # storage 503 (local_sync._unavailable) and FastAPI's 404 for an unmounted route.
    from api import local_sync, plan_comparison, training_routes

    revisions, workouts, daily = _plan_inputs()
    compared = plan_comparison.compare(revisions, workouts, daily, zone=zone, today=TODAY, weeks=12)
    unplanned = plan_comparison.compare([], workouts, daily, zone=zone, today=TODAY, weeks=12)
    # EXT-25: HEALTH-04 does not send the medicines and journal blocks yet (reported to the
    # lead), so these follow the section 10 contract on top of the real inventory payload.
    inventory = full.inventory(zone)
    extended = {
        **inventory,
        "medicines": {"listed": 3, "current": 2, "doses_logged": 0},
        "journal": {"entries": 14, "newest_date": "2026-12-09"},
    }
    unknown = {
        **inventory,
        "medicines": {"listed": None, "current": None, "doses_logged": None},
        "journal": {"entries": 0, "newest_date": None},
    }
    extensions = {
        "plan": ok(compared),
        "planNone": ok(unplanned),
        "planUnreadable": answer(
            JSONResponse({"detail": training_routes.UNAVAILABLE}, status_code=503)
        ),
        "planStorage": answer(local_sync._unavailable(LocalStorageUnavailable(STARTING))),
        "planNotFound": answer(JSONResponse({"detail": "Not Found"}, status_code=404)),
        "inventoryExtended": ok(extended),
        "inventoryUnknown": ok(unknown),
    }
    return {
        **research,
        **extensions,
        "inventory": ok(full.inventory(zone)),
        "activityWeek": ok(full.activity(zone, "week", 12)),
        "activityMonth": ok(full.activity(zone, "month", 12)),
        "zones": ok(full.zones(zone, 12)),
        "zonesLimited": ok(stats(_limited_stores()).zones(zone, 12)),
        "inventoryEmpty": ok(empty.inventory(zone)),
        "activityEmpty": ok(empty.activity(zone, "week", 12)),
        "zonesNone": ok(empty.zones(zone, 12)),
        "storageStarting": answer(health_stats._storage_error(LocalStorageUnavailable(STARTING))),
        "unreadable": answer(health_stats._storage_error(sqlite3.Error())),
        "badPeriod": answer(rejected),
        "storageFailure": answer(health_stats._storage_error(StorageFailure("57014"))),
    }


# --------------------------------------------------------------------------- full page


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_every_section_and_chart_case_at_each_width_and_theme(harness, width, scheme):
    result = harness.run("view", width=width, scheme=scheme)
    assert result["theme"] == scheme
    assert result["notice"] == NOTICE
    assert result["navCurrent"] == "Health stats"
    assert result["overflow"] <= 0, result["overflow"]

    # Section 5 lazy loading: zones and section 4 wait until scrolled near.
    assert result["lazyBefore"] == [
        "/v1/clinical/panels",
        "/v1/health/activity",
        "/v1/health/inventory",
        "/v1/research/status",
    ]
    assert result["queries"]["/v1/health/inventory"] == "?timezone=Australia%2FSydney"
    assert (
        result["queries"]["/v1/health/activity"]
        == "?timezone=Australia%2FSydney&period=week&count=12"
    )
    assert result["queries"]["/v1/health/activity/zones"] == "?timezone=Australia%2FSydney&weeks=12"
    assert result["queries"]["/v1/research/usage"] == "?days=30"
    # EXT-26: the plan line loads with the zones, once.
    assert result["queries"]["/v1/training/plan-comparison"] == (
        "?timezone=Australia%2FSydney&weeks=12"
    )
    # One request per section, no polling; the ninth is the Ask me sends card (CONT-18-FIX-L)
    # and the tenth its "Show older" page (HS-BATCH-4 m5, pressed once below).
    assert result["requestCount"] == 10
    assert result["plan"]["shown"] is True and len(result["plan"]["weeks"]) == 12

    cards = result["cards"]
    assert [card["key"] for card in cards] == [
        "documents",
        "results",
        "review",
        "requests",
        "apple",
        "workouts",
        "research",
        "ask",
    ]
    by_key = {card["key"]: card for card in cards}
    assert all(card["open"] is (width >= 1280) for card in cards)
    assert by_key["documents"]["figure"] == "13"
    assert by_key["documents"]["facts"]["Imaging"] == "0"
    assert by_key["documents"]["facts"]["Newest document date"] == "1 June 2026"
    # HEALTH-04 stores no added time yet: `last_added_at` is null and no line is shown at all.
    assert "Last added" not in by_key["documents"]["facts"]
    assert by_key["results"]["figure"] == "86 saved"
    assert by_key["results"]["facts"]["Oldest result date"] == "1 Jan 2025"
    assert by_key["results"]["missing"] == []
    assert by_key["review"]["facts"]["AI drafts waiting"] == "0"
    assert by_key["requests"]["facts"] == {
        "Tests listed": "9",
        "Requested": "4",
        "To discuss": "2",
        "Completed": "3",
    }
    assert by_key["apple"]["facts"]["Archived: " + HOSTILE_SECTION] == "1"
    assert by_key["workouts"]["figure"] == "21"
    assert by_key["workouts"]["facts"]["Details unavailable"] == "0"
    assert by_key["workouts"]["facts"]["Details waiting"] == "1"
    assert by_key["research"]["figure"] == "9,812 papers"
    ask = by_key["ask"]
    assert ask["figure"] == "$2.58 left"
    assert ask["facts"]["Questions today"] == "$0.42 of $3.00"
    assert ask["facts"]["This month (all research AI)"] == "$6.10 of $20.00"
    assert ask["facts"]["Questions this month"] == "$4.10 of $15.00"
    assert (
        "A question can cost up to $0.05, so at least 51 more questions fit within the spending "
        "limits now." in ask["notes"]
    )
    assert result["years"] == [
        ["2026", "4", "1", "1", "0", "2"],
        ["2025", "3", "1", "0", "0", "0"],
        ["Date not set", "0", "0", "0", "0", "1"],
    ]
    if width == 320:
        assert result["narrowCard"] == {"before": False, "after": True}

    tests = {test["name"]: test for test in result["tests"]}
    ferritin = tests["Synthetic ferritin"]
    assert ferritin["note"] is None
    [unit] = ferritin["units"]
    assert unit["heading"] == "In ug/L"
    # Within and the HP-1 disagreement: filled dots; above and below: hollow diamonds.
    assert (unit["dots"], unit["diamonds"], unit["ticks"], unit["bars"], unit["machine"]) == (
        2,
        3,
        1,
        5,
        1,
    )
    assert unit["axis"] == ["2026-01-01", "2026-11-01"]
    assert "0" in unit["yLabels"]  # a recorded zero is plotted at 0 and the axis includes it
    assert OWN_RANGES in unit["caption"] and "small changes can look large" in unit["caption"]
    values = unit["values"]
    assert len(values) == 7
    assert (
        WITHIN in values[0]
        and "Range on the report: 30 - 400" in values[0]
        and "You verified" in values[0]
    )
    assert ABOVE + " · Printed after the range: H" in values[1]
    assert BELOW in values[2] and "Range on the report: 30 - 300" in values[2]
    assert "<5 ug/L (not a plain number, not plotted)" in values[3]
    assert "0 ug/L" in values[4] and MACHINE in values[4]
    assert (
        "Printed after the range: H · This PC: within the range printed on the report." in values[5]
    )
    assert DIFFER in values[5]
    assert values[6].startswith("Date unconfirmed") and "(not plotted: no date)" in values[6]
    assert unit["sourceLinks"][0] == "/records#clinical-document-" + "d1".rjust(32, "0")
    assert "Source report, page 2" in values[0]

    vitamin = tests["Synthetic vitamin D"]
    assert vitamin["note"] == UNITS
    assert [entry["heading"] for entry in vitamin["units"]] == ["In nmol/L", NO_UNIT, "In ng/mL"]
    # HP-3: one time axis shared by every chart of the test.
    assert {tuple(entry["axis"]) for entry in vitamin["units"]} == {("2026-04-01", "2026-10-01")}
    nmol = vitamin["units"][0]
    assert (nmol["dots"], nmol["diamonds"], nmol["bars"]) == (2, 0, 1)
    assert "Range on the report: Desirable > 75; borderline 50-75" in nmol["values"][1]
    assert UNREADABLE in nmol["values"][1]
    assert NO_RANGE in vitamin["units"][2]["values"][0]
    assert NO_RANGE in vitamin["units"][1]["values"][0]

    sodium = tests["Synthetic sodium"]["units"][0]
    assert (sodium["dots"], sodium["axis"]) == (1, ["2026-11-01", "2026-11-01"])
    # N6: "You verified" only for owner rows; a row with no verification recorded says so.
    assert "Verification not recorded" in sodium["values"][0]
    assert "You verified" not in sodium["values"][0]
    potassium = tests["Synthetic potassium"]["units"][0]
    assert potassium["diamonds"] == 1 and "Printed after the range: *" in potassium["values"][0]
    # S6: a lone "a" or "b" is not a plain mark, so it is shown but never compared.
    assert "Printed after the range: a" in potassium["values"][2]
    assert "Printed after the range: B" in potassium["values"][3]
    assert DIFFER not in " ".join(potassium["values"])
    assert "No source document linked." in potassium["values"][1]

    probe = tests[HOSTILE_TEST + " Printed under (read by AI): " + HOSTILE_SECTION]
    assert probe["group"] == HOSTILE_GROUP
    assert probe["units"][0]["chart"] is False
    assert "Negativo IU (not a plain number, not plotted)" in probe["units"][0]["values"][0]
    assert result["groupOptions"] == [
        "All groups",
        "Iron studies",
        "Vitamins",
        "Kidney",
        HOSTILE_GROUP,
    ]
    assert result["filters"] == {
        "group": ["Showing 1 of 5 tests.", 1],
        "search": ["Showing 1 of 5 tests.", 1],
        "none": ["No tests match. Change the group or the search words.", 0],
        "cleared": ["", 5],
    }

    activity = result["activity"]
    # Week 1: nothing synced (workouts null). Week 2: daily data, no workouts (a recorded 0).
    # Week 3: a workout but no step or sleep totals, so workouts show while steps are missing.
    assert activity["workouts"]["states"] == ["none", "zero"] + ["value"] * 10
    assert activity["workouts"]["soFar"] == 1
    assert activity["steps"]["states"][:4] == ["none", "value", "none", "value"]
    assert activity["distance"]["states"][:3] == ["none", "missing", "missing"]
    assert activity["workouts"]["values"][0].endswith("No data synced")
    assert activity["workouts"]["values"][1].endswith("0 workouts")
    assert activity["workouts"]["values"][2].endswith("1 workout")
    assert activity["distance"]["values"][1].endswith("No workouts")
    assert activity["distance"]["values"][2].endswith("No distance for 1 workout")
    # The current week counts days up to and including today (Thursday).
    assert "4 of 4 days recorded" in activity["steps"]["values"][11]
    assert (
        activity["steps"]["values"][11].startswith("Week of")
        and "(so far)" in activity["steps"]["values"][11]
    )
    if width == 320:
        assert activity["shown"] == ["workouts"]
        assert activity["shownAfterPick"] == ["sleep"]
    else:
        assert activity["shown"] == ["workouts", "time", "distance", "steps", "sleep", "exercise"]
    months = result["months"]
    assert months["pressed"] == {"week": "false", "month": "true"}
    assert months["query"] == "?timezone=Australia%2FSydney&period=month&count=12"
    assert months["first"] == "January 2026: No data synced"

    zones = result["zones"]
    assert ZONES in zones["captions"]
    assert (
        "1 workout had no heart-rate series. They are counted apart, not as zero."
        in zones["captions"]
    )
    assert "A dashed box marks a week with nothing counted." in zones["captions"]
    assert zones["key"] == [
        "Zone 1 (up to 120 bpm)", "Zone 2 (up to 140 bpm)", "Zone 3 (up to 160 bpm)",
        "Zone 4 (up to 175 bpm)", "Zone 5 (above 175 bpm)",
    ]  # fmt: skip
    # A week with no counted workout has `seconds: null`: nothing counted, never 0 s.
    assert (zones["noneWeeks"], zones["zeroWeeks"]) == (3, 0) and zones["segments"] > 0
    assert zones["weekValues"][8] == (
        "Week of 16 Nov 2026: nothing counted · 0 workouts counted · 1 without a heart-rate series"
    )

    usage = result["usage"]
    assert usage["lines"][:3] == [
        "Questions today: $0.42 of $3.00",
        "This month, all research AI: $6.10 of $20.00",
        "Questions this month: $4.10 of $15.00",
    ]
    assert usage["resets"].startswith("Daily figures reset at ") and "UTC)" in usage["resets"]
    assert usage["groups"] == [
        ["Questions (Ask AI and chat)", "6", "$0.12"],
        ["Paper summaries", "40", "$0.30"],
        ["Search embeddings", "2", "$0.01"],
    ]
    assert usage["recent"][0][1:] == [
        "Ask AI, answer",
        "example/model-a",
        "Example Provider",
        "9,000 in · 800 out",
        "$0.0260",
        "8",
        "64 characters",
        "None",
        "ok",
    ]
    assert usage["recent"][1][2] == HOSTILE_MODEL
    assert usage["recent"][1][4] == "Not recorded" and usage["recent"][1][7] == "No question"
    sends = result["sends"]
    assert sends["rows"][0][1:] == [
        HOSTILE_REPORT,
        "1, 2",
        "example/vision-model",
        "Completed",
        "not recorded",
    ]
    # S5: outcomes say whether the pages may have left this PC.
    assert sends["rows"][1][4] == "Sent; the reading could not be stored, so nothing was saved"
    assert sends["rows"][2][4] == "Did not complete. The pages may have been sent."
    assert sends["link"] == "/records#clinical-document-" + "d1".rjust(32, "0")
    # CONT-18-FIX-L: the Ask me sends card loads with section 4, never before it.
    assert result["askmeBefore"]["shown"] is False
    askme = result["askme"]
    assert askme["shown"] is True and askme["title"] == "Ask me sends"
    assert askme["heads"] == ASKME_HEADS
    assert askme["labels"] == ASKME_HEADS * 3
    assert askme["status"] == "" and askme["line"] is None
    first_page = [
        ["Blood results, Medicines and supplements", "3", "Example Provider", "1", "$0.0012",
         "Sent"],
        ["Journal notes", "1", "Not recorded", "0", "Not recorded",
         "Not sent; nothing left this PC"],
        ["Sleep", "Not recorded", HOSTILE_MODEL, "Not recorded", "Not recorded",
         "No outcome recorded. Your data may have been sent."],
    ]  # fmt: skip
    assert [row[1:] for row in askme["rows"]] == first_page
    assert askme["missing"] == 5  # not recorded never reads as zero
    assert askme["older"] == {"shown": True, "text": "Show older"}
    assert askme["overflow"] <= 0, askme["overflow"]
    # HS-BATCH-4 m5: the older page is added under the first; the button goes after the last.
    older = result["askmeOlder"]
    assert older["query"] == ["?days=30", "?before=synthetic-older"]
    assert [row[1:] for row in older["rows"]] == first_page + [
        ["None of your records", "0", "Example Provider", "1", "$0.0002", "Sent"],
        ["Profile", "1", "Not recorded", "Not known", "Not recorded",
         "Outcome not known. Your data may have been sent."],
    ]  # fmt: skip
    assert older["labels"] == ASKME_HEADS * 5
    assert older["older"] == {"shown": False, "text": "Show older"}
    assert older["focus"] == 3 and older["status"] == ""
    assert older["overflow"] <= 0, older["overflow"]
    assert result["notLogged"] == OSM
    assert result["overflowAfter"] <= 0, result["overflowAfter"]
    assert_no_banned(result["texts"])
    assert_quiet(result)


# --------------------------------------------------------------------------- states


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_loading_empty_error_and_recovery_states(harness, width):
    result = harness.run("states", width=width)
    loading = result["loading"]
    assert loading == {
        "inventory": "Loading your data…",
        "trends": "Loading your results…",
        "activity": "Loading 12 weeks…",
        "cards": 0,
    }

    empty = result["empty"]
    assert empty["trendsEmpty"].startswith("No results saved yet.")
    assert empty["filtersShown"] is False
    assert empty["cards"]["documents"]["figure"] == "0"
    assert empty["cards"]["apple"]["figure"] == "No uploads yet"
    assert empty["cards"]["workouts"]["facts"]["Newest start"] == "Not recorded"
    assert empty["cards"]["ask"]["figure"] == "Chat not available"
    assert "The research chat is not available on this PC yet." in empty["cards"]["ask"]["notes"]
    assert empty["yearsShown"] is False
    assert empty["activityStates"] == ["none"] * 12
    assert empty["zones"] == NO_ZONES and empty["zonesLink"] == "/profile"
    assert empty["usage"] == [
        "No model requests in the last 30 days.",
        "No model requests recorded yet.",
    ]
    assert empty["sends"] == "No lab report pages have been sent from this PC."

    errors = result["errors"]
    assert errors["notice"].startswith("The database is starting.")
    assert errors["inventoryErrorShown"] is False and errors["inventoryRetry"] is True
    # Only the storage outage steps aside for the notice; other sections keep their own message.
    assert errors["otherErrorsShown"] == ["trends", "activity", "zones", "usage", "sends"]
    assert errors["trends"] == "Some of your results could not be read on this PC."
    assert (
        errors["activity"]
        == "Could not load your activity: the dashboard did not accept the request."
    )
    assert errors["zones"] == "Could not load the zone time. Try again."
    assert (
        errors["usage"]
        == 'The research database needs an update before this can be shown. The steps are in the user guide, docs/USER_GUIDE.md, under "Updating the database".'
    )
    # A request that never answers (aborted here) gets the general message.
    assert errors["sends"] == "Could not load the send record. Try again."
    assert errors["research"]["figure"] == "Not set up"
    assert errors["ask"]["figure"] == "Chat not available"
    assert "Research is not set up on this PC." in errors["ask"]["notes"]
    recovered = result["recovered"]
    assert recovered["cards"] == 6 and recovered["notice"] == "" and recovered["error"] == ""
    assert recovered["focused"] == "inventory-title" and recovered["retry"] is False

    assert result["notSetUp"] == {
        "text": "Research AI is not set up on this PC, so there is no AI spend to show.",
        "error": "",
        "retry": False,
    }
    assert result["capped"]["error"].startswith(
        "Research AI has reached today's questions limit. It resets at "
    )
    assert result["capped"]["retry"] is True
    # The research routes' real 503 body: the reason is in `storage` (research:
    # "store-unavailable"). The three set-up reasons are calm, with no error and no retry.
    calm_usage = result["calmUsage"]
    assert calm_usage["config_invalid"] == {
        "text": "The research settings on this PC could not be read, so there is no AI spend "
        "to show.",
        "error": "",
        "retry": False,
    }
    assert calm_usage["disabled"] == {
        "text": "Research is turned off on this PC, so there is no AI spend to show.",
        "error": "",
        "retry": False,
    }
    reasons = result["researchReasons"]
    assert reasons["starting"] == "The research database is starting. Try again in a moment."
    assert reasons["schema_behind"].startswith("The research database needs an update")
    assert (
        reasons["wrong_database"]
        == "The dashboard is connected to a database that is not set up as the research store."
    )
    assert reasons["unavailable"] == (
        "The research database or search index is unavailable right now. Try again in a few "
        "minutes."
    )
    assert reasons["unknown"] == "Could not load the AI spend. Try again."
    calm_cards = result["calmCards"]
    assert calm_cards["config_invalid"]["research"]["figure"] == "Not set up"
    assert (
        "The research settings on this PC could not be read, so research is not available."
        in calm_cards["config_invalid"]["ask"]["notes"]
    )
    for reason in ("disabled", "off"):
        assert calm_cards[reason]["research"]["figure"] == "Turned off", reason
        assert calm_cards[reason]["ask"]["figure"] == "Chat not available", reason
        assert (
            "Research is turned off in this PC's research settings."
            in calm_cards[reason]["ask"]["notes"]
        ), reason
    for reason in ("config_invalid", "disabled", "off"):
        assert calm_cards[reason]["research"]["retry"] is False, reason

    paused = result["paused"]
    assert paused["figure"] == "$0.02 left"
    assert any(
        note.startswith("Questions are paused until ") and note.endswith("UTC).")
        for note in paused["notes"]
    )
    shared = result["sharedMonth"]
    assert "The monthly limit is shared with the daily paper summaries." in shared["notes"]
    assert shared["figure"] == "$2.50 left"
    turned_off = result["chatOff"]
    assert turned_off["figure"] == "Chat not available"
    assert "The research chat is turned off in this PC's research settings." in turned_off["notes"]

    zones = result["zonesLimited"]
    assert "Only the newest 150 workouts with a heart-rate series are counted." in zones
    for name in ("empty", "errors", "recovered"):
        assert result[name]["overflow"] <= 0, name
    assert_quiet(result, allow=("Failed to load resource",))


ASKME_HEADS = ["Time", "Kinds of data", "Items", "Served by", "Attempts", "Cost", "Outcome"]


@needs_browser
@pytest.mark.parametrize(("width", "status"), [(320, 404), (1280, 503), (320, 500)])
def test_the_ask_me_card_stays_hidden_when_its_endpoint_is_unavailable(harness, width, status):
    result = harness.run("askmeUnavailable", width=width, status=status)
    assert result["requests"] == ["?days=30"]  # asked once, not retried
    if status == 500:
        # HS-BATCH-4 m4: only 404 and askme_requires_postgresql hide the card.
        assert result["shown"] is True
        assert result["line"] == "The Ask me send log cannot be read right now."
        assert result["rows"] == [] and result["older"] is None
    else:
        assert result["shown"] is False and result["body"] == 0
    assert len(result["sends"]) == 3  # the rest of the section is unchanged
    assert result["overflow"] <= 0, result["overflow"]
    # Exactly one console line: the browser's own note of that one failed request.
    assert [entry["url"] for entry in result["console"]] == [
        result["console"][0]["url"]
    ] and result["console"][0]["url"].endswith("/v1/askme/shares?days=30"), result["console"]
    assert f"status of {status}" in result["console"][0]["text"]
    assert_quiet(result, allow=("Failed to load resource",))


@needs_browser
def test_no_request_while_hidden_and_no_polling(harness):
    result = harness.run("hidden")
    assert result["whileHidden"] == 0
    assert result["afterShown"] >= 4
    assert result["askmeWhileTop"] == 0  # the Ask me card waits for section 4 too
    assert result["afterWait"] == result["afterScroll"]
    assert_quiet(result)


# --------------------------------------------------------------------------- EXT-25 and EXT-26

PLAN_BASIS = "Compared with the plan saved on 2 Nov 2026; your plan may have been different then."


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_inventory_extension_cards_and_planned_and_recorded_line(harness, width, scheme):
    result = harness.run("extensions", width=width, scheme=scheme)
    # EXT-25: HEALTH-04 sends no medicines or journal block yet, so neither card is shown.
    assert "medicines" not in result["withoutBlocks"] and "journal" not in result["withoutBlocks"]
    # After the six inventory cards, before the research cards.
    assert result["extendedKeys"][6:] == ["medicines", "journal", "research", "ask"]
    medicines = result["extended"]["medicines"]
    assert medicines["figure"] == "3 listed"
    assert medicines["facts"] == {
        "Current (by the dates you entered)": "2",
        "Doses you logged (may be incomplete)": "0",
    }
    journal = result["extended"]["journal"]
    assert journal["figure"] == "14 notes"
    assert journal["facts"] == {"Newest note date": "9 Dec 2026"}
    assert result["links"] == ["/medicines", "/timeline"]
    # Not recorded is never shown as zero; a recorded zero is.
    unknown = result["unknown"]
    assert unknown["medicines"]["figure"] == "Not recorded"
    assert unknown["medicines"]["missing"] == ["Not recorded", "Not recorded"]
    assert unknown["journal"]["figure"] == "0 notes"
    assert unknown["journal"]["missing"] == ["Not recorded"]

    # EXT-26: plain counts and minutes side by side, newest week first, nothing else drawn.
    plan = result["plan"]
    assert result["planQuery"] == "?timezone=Australia%2FSydney&weeks=12"
    assert plan["shown"] is True and plan["marks"] == 0 and len(plan["weeks"]) == 12
    current, empty_week, no_data, strength = plan["weeks"][:4]
    assert current["when"] == "Week of 7 Dec 2026 (so far)"
    assert current["sides"] == ["Planned 4 sessions · 195 min", "Recorded 3 workouts · 125 min"]
    assert empty_week["sides"][1] == "Recorded 0 workouts · 0 min" and empty_week["missing"] == []
    assert no_data["sides"][1] == "Recorded No data synced for this week"
    assert no_data["missing"] == ["No data synced for this week"]
    assert strength["sides"][1] == "Recorded 1 workout · 45 min"
    assert [week["basis"] for week in plan["weeks"][:6]] == [None] * 6
    assert [week["basis"] for week in plan["weeks"][6:]] == [PLAN_BASIS] * 6
    assert plan["weeks"][6]["sides"][1] == "Recorded 1 workout · 25 min"
    assert plan["weeks"][4]["sides"][1] == "Recorded 1 workout · time not recorded"
    assert plan["weeks"][5]["sides"][1] == (
        "Recorded 2 workouts · 20 min (1 with no time recorded)"
    )
    assert result["planNone"]["weeks"][0]["sides"][0] == "Planned No weekly training plan saved"
    assert result["planNone"]["weeks"][0]["basis"] is None

    # A dashboard without the route: the section stays out of view and is not asked again.
    missing = result["planMissing"]
    assert missing["shown"] is False and missing["weeks"] == [] and missing["error"] == ""
    assert result["planMissingRequests"] == 1 and result["planMissingAfter"] == 0
    unreadable = result["planUnreadable"]
    assert unreadable["shown"] is True and unreadable["retry"] is True
    assert unreadable["error"] == (
        "Some of your planned and recorded training could not be read on this PC."
    )
    recovered = result["planRecovered"]
    assert len(recovered["weeks"]) == 12 and recovered["error"] == ""
    assert recovered["focused"] == "plan-title" and recovered["retry"] is False
    storage = result["planStorage"]
    assert storage["notice"].startswith("The database is starting.")
    assert storage["errorShown"] is False and storage["retry"] is True

    for name in ("overflow", "overflowCards", "overflowError"):
        assert result[name] <= 0, (name, result[name])
    assert_no_banned(result["texts"])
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
const HOSTILE_TEST = '<img src=x onerror="window.__xss=1">Probe test'
const HOSTILE_GROUP = '<b onmouseover="window.__xss=2">Other</b>'
const HOSTILE_SECTION = '<svg onload="window.__xss=3">'
const HOSTILE_REPORT = '<img src=x onerror="window.__xss=4">Synthetic report'
const HOSTILE_MODEL = "<script>window.__xss=5</script>"

// ----- synthetic payloads (design section 3 contracts) ---------------------------------------
function nextUtcMidnight() {
  const now = new Date()
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1)).toISOString()
}
function nextUtcMonth() {
  const now = new Date()
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1)).toISOString()
}
function spend(overrides = {}) {
  return {
    questions_today_usd: "0.42", questions_daily_cap_usd: "3.00",
    questions_month_usd: "4.10", questions_monthly_cap_usd: "15.00",
    month_usd: "6.10", monthly_cap_usd: "20.00",
    day_resets_at: nextUtcMidnight(), month_resets_at: nextUtcMonth(),
    ...overrides,
  }
}
function row(id, date, value, numeric, extra = {}) {
  return {
    id: hex(id), date, value, unit: "ug/L", numeric, reference: "30 - 400", reference_low: 30, reference_high: 400,
    flag: null, verification: "owner", document_id: hex("d1"), source_page: 2, number_style: null, printed_flag: null, ...extra,
  }
}
function panels() {
  const ferritin = [
    row("a1", "2026-11-01", "250", 250, { flag: "within" }),
    row("a2", "2026-08-01", "450", 450, { flag: "above", printed_flag: "H" }),
    row("a3", "2026-05-01", "20", 20, { flag: "below", reference: "30 - 300", reference_high: 300 }),
    row("a4", "2026-03-01", "<5", null, { flag: null }),
    row("a5", "2026-02-01", "0", 0, { flag: "below", verification: "machine-checked" }),
    row("a7", "2026-01-01", "260", 260, { flag: "within", printed_flag: "H" }),
    row("a6", null, "300", 300, { flag: "within" }),
  ]
  const vitamin = [
    row("b1", "2026-10-01", "80", 80, { unit: "nmol/L", reference: "50 - 150", reference_low: 50, reference_high: 150, flag: "within" }),
    row("b2", "2026-07-01", "45", 45, { unit: "", reference: null, reference_low: null, reference_high: null }),
    row("b3", "2026-06-01", "30", 30, { unit: "ng/mL", reference: null, reference_low: null, reference_high: null }),
    row("b4", "2026-04-01", "60", 60, { unit: "nmol/L", reference: "Desirable > 75; borderline 50-75", reference_low: null, reference_high: null }),
  ]
  const sodium = [row("c1", "2026-11-01", "140", 140, { unit: "mmol/L", reference: "135 - 145", reference_low: 135, reference_high: 145, flag: "within", verification: null })]
  const potassium = [
    row("c2", "2026-11-01", "5.9", 5.9, { unit: "mmol/L", reference: "3.5 - 5.2", reference_low: 3.5, reference_high: 5.2, flag: "above", printed_flag: "*" }),
    row("c3", "2026-09-01", "4.0", 4.0, { unit: "mmol/L", reference: "3.5 - 5.2", reference_low: 3.5, reference_high: 5.2, flag: "within", document_id: null, source_page: null }),
    row("c4", "2026-08-01", "4.1", 4.1, { unit: "mmol/L", reference: "3.5 - 5.2", reference_low: 3.5, reference_high: 5.2, flag: "within", printed_flag: "a" }),
    row("c5", "2026-07-01", "4.2", 4.2, { unit: "mmol/L", reference: "3.5 - 5.2", reference_low: 3.5, reference_high: 5.2, flag: "within", printed_flag: "B" }),
  ]
  const probe = [
    row("e1", "2026-10-01", "Negativo", null, { unit: "IU", reference: null, reference_low: null, reference_high: null }),
    row("e2", null, "1", 1, { unit: "IU", reference: null, reference_low: null, reference_high: null }),
  ]
  return {
    groups: [
      { key: "iron_studies", label: "Iron studies", tests: [{ exam_key: "ferritin", name: "Synthetic ferritin", unit: "ug/L", results: ferritin }] },
      { key: "vitamins", label: "Vitamins", tests: [{ exam_key: "vitamin_d", name: "Synthetic vitamin D", unit: "nmol/L", results: vitamin }] },
      { key: "renal_panel", label: "Kidney", tests: [
        { exam_key: "sodium", name: "Synthetic sodium", unit: "mmol/L", results: sodium },
        { exam_key: "potassium", name: "Synthetic potassium", unit: "mmol/L", results: potassium },
      ] },
      { key: "other", label: HOSTILE_GROUP, tests: [{ exam_key: null, name: HOSTILE_TEST, printed_section: HOSTILE_SECTION, unit: "IU", results: probe }] },
    ],
    counts: { groups: 4, tests: 5, results: 16, owner: 15, machine_checked: 1 },
  }
}
function usage() {
  return {
    spend: spend(),
    by_day: [
      { day: "2026-12-10", group: "questions", requests: 6, cost_usd: "0.120000" },
      { day: "2026-12-10", group: "summaries", requests: 40, cost_usd: "0.300000" },
      { day: "2026-12-09", group: "embeddings", requests: 2, cost_usd: "0.010000" },
    ],
    recent: [
      { at: "2026-12-10T22:00:00Z", feature: "answer", model: "example/model-a", provider: "Example Provider", prompt_tokens: 9000, completion_tokens: 800, cost_usd: "0.026000", item_count: 8, question_chars: 64, owner_item_count: null, outcome: "ok" },
      { at: "2026-12-10T21:00:00Z", feature: "summary", model: HOSTILE_MODEL, provider: null, prompt_tokens: null, completion_tokens: null, cost_usd: "0.001200", item_count: 1, question_chars: null, owner_item_count: null, outcome: "ok" },
    ],
  }
}
function egress() {
  return { sends: [{ id: hex("f1"), at: "2026-11-02T01:00:00Z", document_id: hex("d1"), title: HOSTILE_REPORT, model: "example/vision-model", pages: [1, 2], page_count: 2, provider: { zdr: true }, status: "completed", requests: 1 },
    { id: hex("f2"), at: "2026-11-01T01:00:00Z", document_id: hex("d1"), title: "Synthetic report two", model: "example/vision-model", pages: [1], page_count: 1, provider: { zdr: true }, status: "save-failed", requests: 1 },
    { id: hex("f3"), at: "2026-10-01T01:00:00Z", document_id: null, title: null, model: null, pages: [], page_count: 0, provider: { zdr: true }, status: "example-unknown", requests: 0 },
  ] }
}
// CONT-18-FIX-L: GET /v1/askme/shares as askme_store.shares returns it (categories and counts
// only, never question text). The provider is hostile text, shown as text only.
function askmeShares() {
  return {
    days: [{ date: "2026-12-10", questions: 2, categories: { lab_result: 1, medicine: 1 } }],
    recent: [
      { at: "2026-12-10T01:00:00Z", categories: ["lab_result", "medicine"], item_count: 3, status: "sent", attempts: 1, providers: ["Example Provider"], cost_usd: "0.0012" },
      { at: "2026-12-09T01:00:00Z", categories: ["journal_text"], item_count: 1, status: "failed", attempts: 0, providers: [], cost_usd: null },
      { at: "2026-12-08T01:00:00Z", categories: ["apple_sleep"], item_count: null, status: null, attempts: null, providers: [HOSTILE_MODEL], cost_usd: null },
    ],
    own_data_on_notice: null,
    next_before: "synthetic-older",
  }
}
// HS-BATCH-4 m5: the next page, and the last (next_before null).
function askmeOlder() {
  return {
    days: [],
    recent: [
      { at: "2026-12-07T01:00:00Z", categories: [], item_count: 0, status: "sent", attempts: 1, providers: ["Example Provider"], cost_usd: "0.0002" },
      { at: "2026-12-06T01:00:00Z", categories: ["profile"], item_count: 1, status: "outcome_unknown", attempts: 0, providers: [], cost_usd: null },
    ],
    own_data_on_notice: null,
    next_before: null,
  }
}
async function askmeFacts(page) {
  return page.evaluate(() => {
    const card = document.getElementById("askme-sends")
    return {
      shown: card.getClientRects().length > 0,
      title: document.getElementById("askme-sends-title").textContent,
      heads: [...card.querySelectorAll("th")].map((node) => node.textContent),
      rows: [...card.querySelectorAll("tbody tr")].map((tr) => [...tr.children].map((cell) => cell.textContent.trim())),
      labels: [...card.querySelectorAll("tbody td")].map((cell) => cell.dataset.label),
      missing: card.querySelectorAll("tbody .hs-missing").length,
      older: (() => {
        const button = document.getElementById("askme-older")
        return button ? { shown: button.getClientRects().length > 0, text: button.textContent } : null
      })(),
      status: document.getElementById("askme-sends-status").textContent,
      line: card.querySelector("#askme-sends-body > .hs-caption")?.textContent ?? null,
      focus: document.activeElement?.closest("#askme-sends tbody tr") ? [...document.querySelectorAll("#askme-sends tbody tr")].indexOf(document.activeElement.closest("tr")) : null,
    }
  })
}
function researchStatus(extra = {}) {
  return {
    enabled: true,
    last_run: { started_at: "2026-12-11T01:00:00Z", finished_at: "2026-12-11T02:00:00Z", outcome: "done", new_items: 12 },
    counts: { items: 9812, new_30d: 140 },
    chat: { enabled: true, owner_data_enabled: false, max_turns: 8, turn_worst_case_usd: "0.05" },
    spend: spend(),
    ...extra,
  }
}

// Built from api.health_stats by the Python side: status, headers and body bytes as sent.
const P = config.payloads
const built = (name) => ({ ...P[name] })
function fullData() {
  return {
    "/v1/health/inventory": () => built("inventory"),
    "/v1/clinical/panels": () => ok(panels()),
    "/v1/health/activity": (url) => built(url.searchParams.get("period") === "month" ? "activityMonth" : "activityWeek"),
    "/v1/health/activity/zones": () => built("zones"),
    "/v1/research/status": () => ok(researchStatus()),
    "/v1/research/usage": () => ok(usage()),
    "/v1/clinical/egress": () => ok(egress()),
    "/v1/training/plan-comparison": () => built("plan"),
    "/v1/askme/shares": (url) => ok(url.searchParams.get("before") === "synthetic-older" ? askmeOlder() : askmeShares()),
  }
}
const ok = (body) => ({ status: 200, body })
const fail = (status, body, headers = {}) => ({ status, body, headers })

// ----- sessions ------------------------------------------------------------------------------
async function session({ width = 1280, height = 900, scheme = "light", init = null } = {}) {
  const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme, locale: "en-AU", timezoneId: ZONE, serviceWorkers: "block" })
  const backend = { data: fullData(), override: {}, log: [], hold: null, cookies: [] }
  const log = { console: [], pageErrors: [], external: [] }
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin === base.origin && url.pathname.startsWith("/v1/")) {
      const headers = await request.allHeaders()
      if (headers.cookie) backend.cookies.push(headers.cookie)
      backend.log.push({ path: url.pathname, query: url.search, method: request.method() })
      if (backend.hold) await backend.hold
      const special = backend.override[url.pathname]
      let answer = special ? special(url) : backend.data[url.pathname] ? backend.data[url.pathname](url) : fail(404, { detail: "Not Found" })
      if (answer.abort) return route.abort("timedout").catch(() => {})
      if (typeof answer.raw === "string") {
        return route.fulfill({ status: answer.status, headers: answer.headers, body: answer.raw }).catch(() => {})
      }
      if (!("status" in answer && "body" in answer)) answer = ok(answer)
      return route.fulfill({ status: answer.status, contentType: "application/json", headers: { "cache-control": "no-store", ...(answer.headers ?? {}) }, body: JSON.stringify(answer.body) }).catch(() => {})
    }
    if (url.origin === base.origin) return route.continue()
    log.external.push(request.url())
    return route.abort()
  })
  if (init) await context.addInitScript(init)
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
const textOf = (page, selector) => page.evaluate((s) => document.querySelector(s)?.textContent.trim() ?? null, selector)
const shownOf = (page, selector) => page.evaluate((s) => {
  const node = document.querySelector(s)
  return Boolean(node) && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden"
}, selector)

async function pageTexts(page) {
  return page.evaluate(() => {
    const parts = []
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
    while (walker.nextNode()) {
      const node = walker.currentNode
      if (node.parentElement?.closest("script, style")) continue
      if (node.textContent.trim()) parts.push(node.textContent.trim())
    }
    for (const node of document.querySelectorAll("[aria-label]")) parts.push(node.getAttribute("aria-label"))
    return parts.filter((part) => !/synthetic|probe|example/i.test(part))
  })
}

async function finish(s, extra = {}) {
  const images = await s.page.evaluate(() => document.querySelectorAll("main img, main script, main iframe").length)
  const xss = await s.page.evaluate(() => window.__xss ?? null)
  const result = { console: s.log.console, pageErrors: s.log.pageErrors, external: s.log.external, cookies: s.backend.cookies, images, xss, ...extra }
  await s.context.close()
  return result
}

async function shot(page, name) {
  if (!config.shots) return
  await page.screenshot({ path: join(config.shots, name + ".png"), fullPage: true, style: ".health-skip-link{display:none!important}" })
}

async function cardFacts(page) {
  return page.evaluate(() => [...document.querySelectorAll(".hs-card")].map((card) => {
    const facts = {}
    for (const row of card.querySelectorAll(".hs-facts > div")) {
      const dd = row.querySelector("dd").cloneNode(true)
      dd.querySelectorAll(".hs-meter").forEach((node) => node.remove())
      facts[row.querySelector("dt").textContent] = dd.textContent.trim()
    }
    return {
      key: card.dataset.card,
      open: card.open,
      figure: card.querySelector(".hs-card-figure").textContent.trim(),
      facts,
      missing: [...card.querySelectorAll(".hs-facts .hs-missing")].map((node) => node.textContent),
      notes: [...card.querySelectorAll(".hs-card-note")].map((node) => node.textContent),
    }
  }))
}
const cardsByKey = async (page) => Object.fromEntries((await cardFacts(page)).map((card) => [card.key, card]))

async function trendFacts(page) {
  return page.evaluate(() => [...document.querySelectorAll(".hs-test")].map((card) => ({
    name: card.querySelector("h3").textContent.trim(),
    group: card.querySelector(".hs-group").textContent,
    note: card.querySelector(".hs-note")?.textContent ?? null,
    units: [...card.querySelectorAll(".hs-unit")].map((unit) => {
      const chart = unit.querySelector("svg.hs-chart")
      const count = (selector) => (chart ? chart.querySelectorAll(selector).length : 0)
      return {
        heading: unit.querySelector("h4").textContent,
        chart: Boolean(chart),
        dots: count('[data-shape="dot"]'),
        diamonds: count('[data-shape="diamond"]'),
        ticks: count('[data-shape="tick"]'),
        machine: count('[data-machine="true"]'),
        bars: count('[data-range="bar"]'),
        axis: chart ? [chart.dataset.axisFirst, chart.dataset.axisLast] : null,
        yLabels: chart ? [...chart.querySelectorAll('text[text-anchor="end"]')].map((node) => node.textContent) : [],
        caption: unit.querySelector(".hs-caption")?.textContent ?? "",
        values: [...unit.querySelectorAll(".hs-value")].map((item) => [...item.children].map((child) => child.textContent.trim()).join(" | ")),
        sourceLinks: [...unit.querySelectorAll(".hs-source a")].map((node) => node.getAttribute("href")),
      }
    }),
  })))
}

async function activityFacts(page) {
  return page.evaluate(() => Object.fromEntries([...document.querySelectorAll(".hs-metric")].map((card) => [card.dataset.metric, {
    states: [...card.querySelectorAll("svg [data-state]")].map((node) => node.dataset.state),
    soFar: card.querySelectorAll("svg .hs-so-far").length,
    values: [...card.querySelectorAll(".hs-bucket-values li")].map((node) => node.textContent.trim()),
  }])))
}
const shownMetrics = (page) => page.evaluate(() => [...document.querySelectorAll(".hs-metric")].filter((node) => node.getClientRects().length).map((node) => node.dataset.metric))

async function tableRows(page, selector) {
  return page.evaluate((s) => [...document.querySelectorAll(s + " tbody tr")].map((tr) => [...tr.children].map((cell) => cell.textContent.trim())), selector)
}

async function open(s, path = "/health") {
  await s.page.goto("about:blank")
  await s.page.goto(new URL(path, base).href)
}
async function loaded(page) {
  await waitFor(async () => (await page.evaluate(() => ["inventory", "trends", "activity"].every((name) => !document.getElementById(name + "-status").textContent))))
  await waitFor(async () => (await page.evaluate(() => document.querySelectorAll('[data-card="ask"]').length === 1)))
}
async function scrollToEnd(page, { askme = false } = {}) {
  await page.evaluate(() => document.getElementById("zones").scrollIntoView())
  await sleep(150)
  await page.evaluate(() => document.getElementById("not-logged").scrollIntoView())
  await waitFor(async () => (await page.evaluate(() => ["zones", "usage", "sends"].every((name) => {
    const status = document.getElementById(name + "-status").textContent
    return !status.startsWith("Loading") && (document.getElementById(name + "-body").childElementCount > 0 || document.getElementById(name + "-error").textContent)
  }))))
  await waitFor(async () => (await page.evaluate(() => !document.getElementById("plan-status").textContent)))
  if (askme) await waitFor(async () => (await page.evaluate(() => !document.getElementById("askme-sends").hidden)))
}
// EXT-26: each week's line as shown, and whether the section is in view.
async function planFacts(page) {
  return page.evaluate(() => ({
    shown: document.getElementById("plan").getClientRects().length > 0,
    weeks: [...document.querySelectorAll("#plan-weeks > li")].map((item) => ({
      when: item.querySelector(".hs-plan-when").textContent,
      sides: [...item.querySelectorAll(".hs-plan-side")].map((node) => node.textContent),
      missing: [...item.querySelectorAll(".hs-plan-side .hs-missing")].map((node) => node.textContent),
      basis: item.querySelector(".hs-plan-basis")?.textContent ?? null,
    })),
    marks: document.querySelectorAll("#plan svg, #plan img, #plan progress, #plan meter, #plan .hs-meter").length,
    error: document.getElementById("plan-error").textContent,
    errorShown: document.getElementById("plan-error").getClientRects().length > 0,
    retry: document.getElementById("plan-retry").getClientRects().length > 0,
  }))
}

const scenarios = {
  async view({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    await open(s)
    await loaded(page)
    await sleep(300)
    const result = {}
    result.lazyBefore = [...new Set(backend.log.map((entry) => entry.path))].sort()
    result.theme = await page.evaluate(() => document.documentElement.dataset.theme)
    result.notice = await textOf(page, "#page-notice")
    result.navCurrent = await textOf(page, '.health-category-links a[aria-current="page"]')
    result.overflow = await overflow(page)
    result.cards = await cardFacts(page)
    result.years = await tableRows(page, "#years-table")
    if (width === 320) {
      const before = await page.evaluate(() => document.querySelector('[data-card="documents"]').open)
      await page.click('[data-card="documents"] > summary')
      const after = await page.evaluate(() => document.querySelector('[data-card="documents"]').open)
      result.narrowCard = { before, after }
      result.overflowOpen = await overflow(page)
    }
    await shot(page, `view-${width}-${scheme}-top`)
    result.tests = await trendFacts(page)
    result.groupOptions = await page.evaluate(() => [...document.querySelectorAll("#trend-group option")].map((node) => node.textContent))
    const filterState = async () => [await textOf(page, "#trend-count"), await page.evaluate(() => document.querySelectorAll(".hs-test").length)]
    result.filters = {}
    await page.selectOption("#trend-group", "vitamins")
    result.filters.group = await filterState()
    await page.selectOption("#trend-group", "")
    await page.fill("#trend-search", "sod")
    result.filters.search = await filterState()
    await page.fill("#trend-search", "zzz")
    result.filters.none = await filterState()
    await page.fill("#trend-search", "")
    result.filters.cleared = await filterState()
    result.activity = await activityFacts(page)
    result.activity.shown = await shownMetrics(page)
    if (width === 320) {
      await page.selectOption("#activity-metric", "sleep")
      result.activity.shownAfterPick = await shownMetrics(page)
      await page.selectOption("#activity-metric", "workouts")
    }
    result.askmeBefore = await askmeFacts(page)
    await scrollToEnd(page, { askme: true })
    result.askme = await askmeFacts(page)
    result.askme.overflow = await overflow(page)
    await page.evaluate(() => document.getElementById("askme-sends").scrollIntoView())
    await shot(page, `view-${width}-${scheme}-askme`)
    // m5: "Show older" adds the next page under the rows; after the last page it goes and focus
    // moves to the first added row.
    await page.focus("#askme-older")
    await page.keyboard.press("Enter")
    await waitFor(async () => (await page.evaluate(() => document.querySelectorAll("#askme-sends tbody tr").length === 5)))
    result.askmeOlder = await askmeFacts(page)
    result.askmeOlder.overflow = await overflow(page)
    result.askmeOlder.query = backend.log.filter((entry) => entry.path === "/v1/askme/shares").map((entry) => entry.query)
    result.zones = await page.evaluate(() => ({
      captions: [...document.querySelectorAll("#zones-body .hs-caption")].map((node) => node.textContent).join(" "),
      key: [...document.querySelectorAll(".hs-zone-key li")].map((node) => node.textContent),
      zeroWeeks: document.querySelectorAll('#zones-body svg [data-state="zero"]').length,
      noneWeeks: document.querySelectorAll('#zones-body svg [data-state="none"]').length,
      weekValues: [...document.querySelectorAll("#zones-body .hs-bucket-values li")].map((node) => node.textContent),
      segments: document.querySelectorAll("#zones-body .hs-zone").length,
    }))
    result.usage = await page.evaluate(() => ({
      lines: [...document.querySelectorAll("#usage-body .hs-spend-line")].map((node) => node.textContent.trim()),
      resets: [...document.querySelectorAll("#usage-body > .hs-caption")].map((node) => node.textContent).find((text) => text.startsWith("Daily")) ?? "",
    }))
    const usageTables = await page.evaluate(() => [...document.querySelectorAll("#usage-body table")].map((table) => [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.children].map((cell) => cell.textContent.trim()))))
    result.usage.groups = usageTables[0]
    result.usage.recent = usageTables[1]
    result.sends = { rows: await tableRows(page, "#sends-body"), link: await page.evaluate(() => document.querySelector("#sends-body a")?.getAttribute("href")) }
    result.notLogged = await textOf(page, "#not-logged")
    result.plan = await planFacts(page)
    result.queries = Object.fromEntries(backend.log.map((entry) => [entry.path, entry.query]))
    result.requestCount = backend.log.length
    result.texts = await pageTexts(page)
    await shot(page, `view-${width}-${scheme}-all`)
    await page.click('[data-period="month"]')
    await waitFor(async () => !(await textOf(page, "#activity-status")) && (await page.evaluate(() => document.querySelector(".hs-bucket-values li")?.textContent.startsWith("January"))))
    result.months = {
      pressed: await page.evaluate(() => Object.fromEntries([...document.querySelectorAll("[data-period]")].map((node) => [node.dataset.period, node.getAttribute("aria-pressed")]))),
      query: backend.log.at(-1).query,
      first: await textOf(page, ".hs-bucket-values li"),
    }
    result.overflowAfter = await overflow(page)
    return finish(s, result)
  },

  async states({ width }) {
    const s = await session({ width })
    const { page, backend } = s
    const result = {}

    // Loading: every request waits until released.
    let release
    backend.hold = new Promise((resolve) => { release = resolve })
    await open(s)
    await waitFor(async () => backend.log.length >= 4)
    result.loading = {
      inventory: await textOf(page, "#inventory-status"),
      trends: await textOf(page, "#trends-status"),
      activity: await textOf(page, "#activity-status"),
      cards: await page.evaluate(() => document.querySelectorAll(".hs-card").length),
    }
    backend.hold = null
    release()
    await loaded(page)

    // Empty: nothing saved yet, nulls and zeros, no zones, no AI requests, chat fields absent.
    backend.data = {
      ...fullData(),
      "/v1/health/inventory": () => built("inventoryEmpty"),
      "/v1/clinical/panels": () => ok({ groups: [], counts: { groups: 0, tests: 0, results: 0, owner: 0, machine_checked: 0 } }),
      "/v1/health/activity": () => built("activityEmpty"),
      "/v1/health/activity/zones": () => built("zonesNone"),
      "/v1/research/usage": () => ok({ spend: spend({ questions_today_usd: "0", month_usd: "0", questions_month_usd: "0" }), by_day: [], recent: [] }),
      "/v1/clinical/egress": () => ok({ sends: [] }),
      "/v1/research/status": () => { const data = researchStatus(); delete data.chat; return ok(data) },
    }
    await open(s)
    await loaded(page)
    await scrollToEnd(page)
    result.empty = {
      trendsEmpty: (await shownOf(page, "#trends-empty")) ? await textOf(page, "#trends-empty") : "",
      filtersShown: await shownOf(page, "#trend-filters"),
      cards: await cardsByKey(page),
      yearsShown: await shownOf(page, "#years"),
      activityStates: (await activityFacts(page)).workouts.states,
      zones: await textOf(page, "#zones-body"),
      zonesLink: await page.evaluate(() => document.querySelector("#zones-body a")?.getAttribute("href")),
      usage: await page.evaluate(() => [...document.querySelectorAll("#usage-body > .hs-caption")].map((node) => node.textContent).filter((text) => text.startsWith("No "))),
      sends: await textOf(page, "#sends-body"),
      overflow: await overflow(page),
    }
    await shot(page, `states-${width}-empty`)

    // Errors: each section fails on its own with its own allowlisted message.
    backend.data = fullData()
    backend.override = {
      "/v1/health/inventory": () => built("storageStarting"),
      "/v1/clinical/panels": () => built("unreadable"),
      "/v1/health/activity": () => built("badPeriod"),
      "/v1/health/activity/zones": () => built("storageFailure"),
      "/v1/research/usage": () => built("research-schema_behind"),
      "/v1/clinical/egress": () => ({ abort: true }),
      "/v1/research/status": () => built("research-not_configured"),
    }
    await open(s)
    await waitFor(async () => Boolean(await textOf(page, "#inventory-error")) && Boolean(await textOf(page, "#trends-error")))
    await waitFor(async () => (await page.evaluate(() => document.querySelectorAll('[data-card="ask"]').length === 1)))
    await scrollToEnd(page)
    const cards = await cardsByKey(page)
    result.errors = {
      notice: await textOf(page, ".storage-notice"),
      inventoryErrorShown: await shownOf(page, "#inventory-error"),
      inventoryRetry: await shownOf(page, "#inventory-retry"),
      otherErrorsShown: await page.evaluate(() => ["trends", "activity", "zones", "usage", "sends"].filter((name) => document.getElementById(name + "-error").getClientRects().length > 0)),
      trends: await textOf(page, "#trends-error"),
      activity: await textOf(page, "#activity-error"),
      zones: await textOf(page, "#zones-error"),
      usage: await textOf(page, "#usage-error"),
      sends: await textOf(page, "#sends-error"),
      research: cards.research,
      ask: cards.ask,
      overflow: await overflow(page),
    }
    await shot(page, `states-${width}-errors`)
    backend.override = {}
    await page.click("#inventory-retry")
    await waitFor(async () => (await page.evaluate(() => document.querySelectorAll("#inventory-cards .hs-card").length === 6)))
    result.recovered = {
      cards: await page.evaluate(() => document.querySelectorAll("#inventory-cards .hs-card").length),
      notice: (await textOf(page, ".storage-notice")) ?? "",
      error: await textOf(page, "#inventory-error"),
      focused: await page.evaluate(() => document.activeElement?.id ?? null),
      retry: await shownOf(page, "#inventory-retry"),
      overflow: await overflow(page),
    }

    // Research usage: not set up is calm; a spending limit and each 503 reason have their own text.
    const usageOnce = async (answer) => {
      backend.override = { "/v1/research/usage": answer }
      await open(s)
      await loaded(page)
      await scrollToEnd(page)
      return {
        text: (await textOf(page, "#usage-body")) ?? "",
        error: (await textOf(page, "#usage-error")) ?? "",
        retry: await shownOf(page, "#usage-retry"),
      }
    }
    result.notSetUp = await usageOnce(() => built("research-not_configured"))
    result.calmUsage = {}
    for (const reason of ["config_invalid", "disabled"]) {
      result.calmUsage[reason] = await usageOnce(() => built("research-" + reason))
    }
    result.capped = await usageOnce(() => fail(429, { detail: "Spending limit reached", research: "ai_cap_reached", cap: "questions-daily-cap", resets_at: nextUtcMidnight() }))
    result.researchReasons = {}
    for (const reason of ["starting", "schema_behind", "wrong_database", "unavailable", "unknown"]) {
      result.researchReasons[reason] = (await usageOnce(() => built("research-" + reason))).error
    }
    backend.override = {}

    // The research cards for each calm reason, and research switched off (200 {"enabled": false}).
    result.calmCards = {}
    for (const reason of ["config_invalid", "disabled", "off"]) {
      backend.override = { "/v1/research/status": () => (reason === "off" ? ok({ enabled: false }) : built("research-" + reason)) }
      await open(s)
      await loaded(page)
      const cards = await cardsByKey(page)
      cards.research.retry = await page.evaluate(() => Boolean(document.querySelector('[data-card="research"] .hs-card-retry')))
      result.calmCards[reason] = { research: cards.research, ask: cards.ask }
    }
    backend.override = {}

    // The question budget: paused below the worst case, the shared monthly line, chat turned off.
    const askOnce = async (status) => {
      backend.data = { ...fullData(), "/v1/research/status": () => ok(status) }
      await open(s)
      await loaded(page)
      return (await cardsByKey(page)).ask
    }
    result.paused = await askOnce(researchStatus({ spend: spend({ questions_today_usd: "2.98" }) }))
    result.sharedMonth = await askOnce(researchStatus({ spend: spend({ month_usd: "17.50" }) }))
    result.chatOff = await askOnce(researchStatus({ chat: { enabled: false, owner_data_enabled: false, max_turns: 8, turn_worst_case_usd: "0.05" } }))
    await shot(page, `states-${width}-chat-off`)

    backend.data = { ...fullData(), "/v1/health/activity/zones": () => built("zonesLimited") }
    await open(s)
    await loaded(page)
    await scrollToEnd(page)
    result.zonesLimited = await textOf(page, "#zones-body")
    return finish(s, result)
  },

  // EXT-25 inventory cards and the EXT-26 planned and recorded line, in every state.
  async extensions({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    const result = {}
    const visit = async () => {
      await open(s)
      await loaded(page)
      await scrollToEnd(page)
    }

    // Today's inventory has no medicines or journal block: no card for either.
    await visit()
    result.withoutBlocks = (await cardFacts(page)).map((card) => card.key)
    result.plan = await planFacts(page)
    result.planQuery = backend.log.find((entry) => entry.path === "/v1/training/plan-comparison")?.query ?? null
    result.overflow = await overflow(page)
    result.texts = await pageTexts(page)
    await page.evaluate(() => document.getElementById("plan").scrollIntoView())
    await shot(page, `plan-${width}-${scheme}`)

    // The section 10 blocks, then the same blocks with values not recorded.
    backend.override = { "/v1/health/inventory": () => built("inventoryExtended") }
    await visit()
    result.extended = await cardsByKey(page)
    result.extendedKeys = (await cardFacts(page)).map((card) => card.key)
    result.links = await page.evaluate(() => ["medicines", "journal"].map((key) => document.querySelector(`[data-card="${key}"] a`)?.getAttribute("href")))
    result.overflowCards = await overflow(page)
    result.texts.push(...(await pageTexts(page)))
    await page.evaluate(() => document.getElementById("inventory").scrollIntoView())
    await shot(page, `inventory-extended-${width}-${scheme}`)
    backend.override = { "/v1/health/inventory": () => built("inventoryUnknown") }
    await visit()
    result.unknown = await cardsByKey(page)

    // No plan saved, then each failure: 404 hides the section; others show their own line.
    backend.override = { "/v1/training/plan-comparison": () => built("planNone") }
    await visit()
    result.planNone = await planFacts(page)
    backend.override = { "/v1/training/plan-comparison": () => built("planNotFound") }
    backend.log.length = 0
    await visit()
    result.planMissing = await planFacts(page)
    result.planMissingRequests = backend.log.filter((entry) => entry.path === "/v1/training/plan-comparison").length
    backend.log.length = 0
    await sleep(1500)
    result.planMissingAfter = backend.log.length
    backend.override = { "/v1/training/plan-comparison": () => built("planUnreadable") }
    await visit()
    result.planUnreadable = await planFacts(page)
    result.overflowError = await overflow(page)
    backend.override = {}
    await page.click("#plan-retry")
    await waitFor(async () => (await page.evaluate(() => document.querySelectorAll("#plan-weeks > li").length === 12)))
    result.planRecovered = { ...(await planFacts(page)), focused: await page.evaluate(() => document.activeElement?.id ?? null) }
    // Zones fail the same way, so no 200 from a health route clears the notice meanwhile.
    // Every local-storage route loaded after it fails the same way, so no 200 clears the notice.
    backend.override = Object.fromEntries(["/v1/training/plan-comparison", "/v1/health/activity/zones", "/v1/clinical/egress"].map((path) => [path, () => built("planStorage")]))
    await open(s)
    await loaded(page)
    await page.evaluate(() => document.getElementById("zones").scrollIntoView())
    await waitFor(async () => Boolean(await textOf(page, "#plan-error")) && Boolean(await textOf(page, "#zones-error")))
    result.planStorage = { ...(await planFacts(page)), notice: await textOf(page, ".storage-notice") }
    backend.override = {}
    return finish(s, result)
  },

  // The endpoint missing (an older build, or SQLite where every Ask me route answers 503): the
  // card stays hidden and the rest of the section loads as before.
  async askmeUnavailable({ width, status }) {
    const s = await session({ width })
    const { page, backend } = s
    backend.override["/v1/askme/shares"] = () => (status === 404
      ? fail(404, { detail: "Not Found" })
      : status === 503 ? fail(503, { askme: "askme_requires_postgresql" }) : fail(status, { askme: "settings_unreadable" }))
    await open(s)
    await loaded(page)
    await scrollToEnd(page)
    await waitFor(async () => backend.log.some((entry) => entry.path === "/v1/askme/shares"))
    await sleep(400)
    const result = await askmeFacts(page)
    result.requests = backend.log.filter((entry) => entry.path === "/v1/askme/shares").map((entry) => entry.query)
    result.body = await page.evaluate(() => document.getElementById("askme-sends-body").childElementCount)
    result.sends = await tableRows(page, "#sends-body")
    result.overflow = await overflow(page)
    return finish(s, result)
  },

  async hidden() {
    const init = () => {
      window.__hidden = true
      Object.defineProperty(Document.prototype, "hidden", { configurable: true, get: () => window.__hidden })
      Object.defineProperty(Document.prototype, "visibilityState", { configurable: true, get: () => (window.__hidden ? "hidden" : "visible") })
    }
    const s = await session({ init })
    const { page, backend } = s
    await open(s)
    await sleep(1200)
    const result = { whileHidden: backend.log.length }
    await page.evaluate(() => {
      window.__hidden = false
      document.dispatchEvent(new Event("visibilitychange"))
    })
    await loaded(page)
    result.afterShown = backend.log.length
    result.askmeWhileTop = backend.log.filter((entry) => entry.path === "/v1/askme/shares").length
    await scrollToEnd(page, { askme: true })
    result.afterScroll = backend.log.length
    await sleep(2500)
    result.afterWait = backend.log.length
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
