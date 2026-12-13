"""Apple vitals on the Overview page (EXT-09; HEALTH_RECORD_EXTENSIONS.md 4.4, 4.6, 4.7, V-1, V-2).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_vitals_browser.py``. They need Node and the Playwright package under
``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel).
``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and step results.

The harness:

- The vitals routes are built (EXT-08) but mounted later (EXT-23), so a stdlib HTTP server on an
  ephemeral loopback port serves only the Overview page files, with the owner app's DEFAULT_CSP.
  It never answers ``/v1/`` itself and records any request that reaches it.
- Playwright answers every ``/v1/`` request. The vitals answers are byte for byte what the real
  ``health_metrics_routes`` router sends over a temporary SQLite ``SyncStore`` holding SYNTHETIC
  readings (its ``metric_history`` and ``metric_units`` run the real ``apple_metric_history``
  projection), or over a small failing fake for the 503 bodies. The sync status comes from the
  same store's ``status``. The clock is fixed: Thursday 10 December 2026, 13:00 in Sydney.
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
from datetime import UTC, date, datetime, timedelta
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
SCRIPT = "vitals_ui.js"
CSS_START = "/* Apple Health vitals on Overview (EXT-09"

# Fixed texts (design section 12 and section 2, V-1, V-2).
ZERO = "Recorded as 0"
REVERSED = "Systolic not above diastolic as received. Shown as received, not drawn."
UNKNOWN_UNIT = "Unit not recognised: shown as received, not drawn."
OUTSIDE_TAIL = "Shown as received. This is a chart limit, not a judgement."
SEGMENTS = "From your watch's sleep segments"
SUMMARY = "From the daily sleep summary"
NO_STAGES = "Stages not recorded for this night"
UNITS_NOTE = "Readings with an unrecognised unit are kept and shown as received, but not drawn."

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


def _script() -> str:
    return (UI / SCRIPT).read_text(encoding="utf-8")


def _string_literals(source: str) -> list[str]:
    """Double-quoted and template string literals of a script (comments are not page text)."""
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    quoted = re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)
    template = re.findall(r"`((?:[^`\\]|\\.)*)`", without_comments)
    return quoted + template


class _Markup(html.parser.HTMLParser):
    """Elements with a data-vitals attribute, and the text inside them."""

    def __init__(self) -> None:
        super().__init__()
        self.vitals: list[dict] = []
        self.favorites: list[str] = []
        self.scripts: list[str] = []
        self.depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.scripts.append(values["src"])
        if "data-favorite-widget" in values:
            self.favorites.append(values["data-favorite-widget"])
        if "data-vitals" in values:
            self.vitals.append(values)
            self.depth += 1 if tag not in {"br", "img", "input"} else 0
        elif self.depth and tag not in {"br", "img", "input"}:
            self.depth += 1

    def handle_endtag(self, tag):
        if self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if self.depth and data.strip():
            self.parts.append(data.strip())


def _markup() -> _Markup:
    parser = _Markup()
    parser.feed((UI / "sync_ui.html").read_text(encoding="utf-8"))
    return parser


def _css_block() -> str:
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    assert css.count(CSS_START) == 1
    return css[css.index(CSS_START) :]


def test_script_builds_the_dom_without_html_strings_inline_code_or_storage():
    source = _script()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in source, banned
    assert "new Function" not in source
    # UI preferences only live in localStorage; this module keeps no state in the browser.
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches."):
        assert api not in source, api
    # The only absolute URL is the SVG namespace, which is never fetched.
    assert re.findall(r"https?://[^\s\"']+", source) == ["http://www.w3.org/2000/svg"]


def test_fetches_follow_the_dashboard_rules_and_use_the_page_storage_notice():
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
    assert re.findall(r'Route = "([^"]+)"', source) == [
        "/v1/health/metrics/history",
        "/v1/health/metrics/units",
    ]
    # It reports through the Overview page's own notice rather than a second copy of the block.
    assert "Local storage state" not in source
    assert "hooks.storage.report(response)" in source and "hooks.storage.recovered()" in source


def test_fixed_texts_of_design_sections_2_and_12():
    literals = set(_string_literals(_script()))
    for fixed in (ZERO, REVERSED, UNKNOWN_UNIT, SEGMENTS, SUMMARY, NO_STAGES):
        assert fixed in literals, fixed
    assert '"Outside the plotted range ("' in _script()
    assert '"). Shown as received. This is a chart limit, not a judgement."' in _script()
    assert UNITS_NOTE in " ".join(_markup().parts)


def test_vitals_never_use_the_lab_hollow_diamond():
    """V-1: the hollow diamond keeps its one meaning, a lab result outside its printed range."""
    code = re.sub(r"(?m)^\s*//.*$", "", _script())
    style = re.sub(r"/\*.*?\*/", "", _css_block(), flags=re.DOTALL)
    for name, text in (("script", code), ("css", style)):
        for mark in ("diamond", "◇", "◊", "⬦", "rotate(45"):
            assert mark not in text.lower(), (name, mark)
    assert "vitals-edge" in code and '"data-edge"' in code


def test_page_texts_avoid_judgement_and_timing_words():
    texts = {
        SCRIPT: " ".join(_string_literals(_script())),
        "sync_ui.html (vitals)": " ".join(_markup().parts),
    }
    for name, value in texts.items():
        found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(value)})
        assert found == [], (name, found)


def test_markup_hooks_favourites_and_on_demand_loading():
    markup = _markup()
    for widget in ("blood-pressure", "body-fat", "sleep-stages"):
        assert widget in markup.favorites, widget
    histories = sorted(
        item["data-vitals-family"] for item in markup.vitals if item["data-vitals"] == "history"
    )
    assert histories == sorted([
        "resting_heart_rate", "hrv_sdnn", "vo2_max", "respiratory_rate", "blood_pressure",
        "body_mass", "body_fat", "sleep_stage",
    ])  # fmt: skip
    kinds = sorted(item["data-vitals"] for item in markup.vitals)
    assert kinds.count("card") == 2 and kinds.count("sleep") == 1 and kinds.count("units") == 1
    # Every vitals element starts hidden; vitals_ui.js shows them once it runs.
    assert all("hidden" in item for item in markup.vitals)
    # The module is fetched on demand by sync_ui.js, never by a static tag.
    assert "/vitals.js" not in markup.scripts
    overview = (UI / "sync_ui.js").read_text(encoding="utf-8")
    assert 'vitalsScript.src = "/vitals.js"' in overview
    assert 'querySelector("[data-vitals], #region-panel")' in overview


def test_catalog_leaves_out_the_derived_vitals_rows():
    """Lead decision (EXT-09): the raw systolic, diastolic and sleep-stage rows carry no display
    state (V-2), so All readings leaves them out; the vitals cards show them."""
    from api.apple_metric_rules import BLOOD_PRESSURE_PARTS, FAMILIES, SLEEP_STAGES

    overview = (UI / "sync_ui.js").read_text(encoding="utf-8")
    block = overview[overview.index("const vitalsCatalogKeys = new Set([") :]
    block = block[: block.index("])")]
    keys = set(re.findall(r'"([a-z_]+)"', block))
    expected = {f"blood_pressure_{part}" for part in BLOOD_PRESSURE_PARTS}
    expected |= {f"sleep_stage_{stage}" for stage in SLEEP_STAGES}
    assert keys == expected
    assert expected == set(FAMILIES["blood_pressure"].received_names) | set(
        FAMILIES["sleep_stage"].received_names
    )
    catalog = overview[overview.index("function renderCatalog()") :]
    catalog = catalog[: catalog.index("\n}\n")]
    assert "!vitalsCatalogKeys.has(key)" in catalog


def test_css_is_one_appended_block_on_shared_tokens():
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    block = _css_block()
    assert css.rstrip().endswith(block.rstrip())
    assert "@import" not in block and "url(" not in block
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", block), "colours come from tokens"


# --------------------------------------------------------------------------- payloads

ZONE_NAME = "Australia/Sydney"
NOW = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
TODAY = date(2026, 12, 10)
WATCH = "Synthetic Watch"
HOSTILE_SOURCE = '<img src=x onerror="window.__xss=1">Synthetic cuff'
HOSTILE_UNIT = '<b onmouseover="window.__xss=2">mm</b>'


def _at(day: date, clock: str = "08:00") -> str:
    return f"{day.isoformat()}T{clock}:00+11:00"


def _metric(name, day, value, unit, clock="08:00", source=WATCH):
    stamp = _at(day, clock)
    return {
        "kind": "metric", "name": name, "start": stamp, "end": stamp, "value": value,
        "unit": unit, "source": source,
    }  # fmt: skip


def _segment(stage, start, end):
    return {
        "kind": "sleep", "name": "sleep_analysis", "stage": stage, "start": start, "end": end,
        "source": WATCH,
    }  # fmt: skip


def _pair(day, upper, lower, unit="mmHg", clock="08:00", source=WATCH):
    rows = []
    if upper is not None:
        rows.append(_metric("blood_pressure_systolic", day, upper, unit, clock, source))
    if lower is not None:
        rows.append(_metric("blood_pressure_diastolic", day, lower, unit, clock, source))
    return rows


def _records() -> list[dict]:
    back = lambda days: TODAY - timedelta(days=days)
    rows = []
    # Resting heart rate: ordinary days, a gap, a recorded 0, one outside the plotted range, an
    # unrecognised unit, and one reading only inside the 90-day window.
    for days in range(1, 26):
        if days in {3, 5, 7, 10, 11}:
            continue
        rows.append(_metric("resting_heart_rate", back(days), 55 + days % 7, "count/min"))
    rows += [
        _metric("resting_heart_rate", back(3), 0, "count/min"),
        _metric("resting_heart_rate", back(5), 300, "count/min"),
        _metric("resting_heart_rate", back(7), 61, "beats/fortnight"),
        _metric("resting_heart_rate", back(60), 58, "count/min"),
        _metric("resting_heart_rate", TODAY, 54, "count/min", "06:00"),
    ]
    # HRV in ms, one reading converted from seconds.
    rows += [_metric("hrv_sdnn", back(days), 40 + days, "ms") for days in range(1, 9)]
    rows.append(_metric("hrv_sdnn", back(9), 0.045, "s"))
    rows += [_metric("vo2_max", back(days), 41.5 + days / 10, "ml/(kg·min)") for days in (2, 9, 20)]
    # Respiratory rate: a daily mean of three readings with a recorded 0 left out of it.
    rows += [_metric("respiratory_rate", back(1), value, "count/min", f"0{hour}:00")
             for hour, value in ((1, 14), (2, 15), (3, 16), (4, 0))]  # fmt: skip
    rows.append(_metric("respiratory_rate", back(2), 15.5, "count/min"))
    # Weight every 10 days for most of a year, one in pounds.
    rows += [
        _metric("body_mass", back(days), 70 + (days % 30) / 10, "kg") for days in range(2, 340, 10)
    ]
    rows.append(_metric("body_mass", back(5), 154.3, "lb"))
    # Body fat: the 0-1 fraction case stays visibly outside the plotted range (OD6).
    rows += [
        _metric("body_fat_percentage", back(200), 22.5, "%"),
        _metric("body_fat_percentage", back(100), 0.25, "%"),
        _metric("body_fat_percentage", back(4), 21.8, "%"),
    ]
    # Blood pressure: every state, one part on its own, a conversion and a hostile source.
    rows += _pair(back(1), 128, 82, clock="07:58")
    rows += _pair(back(2), 80, 120)
    rows += _pair(back(3), 320, 90)
    rows += _pair(back(4), 16, 10.7, unit="kPa")
    rows += _pair(back(5), 120, 80, unit=HOSTILE_UNIT)
    rows += _pair(back(6), 118, None)
    rows += _pair(back(8), 121, 0)
    rows += _pair(TODAY, 124, 79, clock="07:30", source=HOSTILE_SOURCE)
    # Sleep. Night ending 9 December from watch segments.
    rows += [
        _segment("in_bed", "2026-12-08T22:00:00+11:00", "2026-12-09T06:45:00+11:00"),
        _segment("core", "2026-12-08T22:30:00+11:00", "2026-12-09T01:00:00+11:00"),
        _segment("deep", "2026-12-09T01:00:00+11:00", "2026-12-09T02:00:00+11:00"),
        _segment("awake", "2026-12-09T02:00:00+11:00", "2026-12-09T02:15:00+11:00"),
        _segment("rem", "2026-12-09T02:15:00+11:00", "2026-12-09T03:45:00+11:00"),
        _segment("core", "2026-12-09T03:45:00+11:00", "2026-12-09T06:30:00+11:00"),
    ]

    # 8 December from the daily summary, with a recorded 0; 7 December total only; 6 December
    # with an unrecognised unit for one stage.
    def summary(name, day, value, unit="hr"):
        return _metric(name, date.fromisoformat(day), value, unit, clock="00:00")

    rows += [
        summary("sleep_total", "2026-12-08", 7),
        summary("sleep_stage_core", "2026-12-08", 3.5),
        summary("sleep_stage_rem", "2026-12-08", 1.5),
        summary("sleep_stage_deep", "2026-12-08", 0),
        summary("sleep_stage_awake", "2026-12-08", 0.5),
        summary("sleep_stage_in_bed", "2026-12-08", 8),
        summary("sleep_total", "2026-12-07", 6),
        summary("sleep_total", "2026-12-06", 6.5),
        summary("sleep_stage_core", "2026-12-06", 4),
        summary("sleep_stage_awake", "2026-12-06", 1, "fortnights"),
    ]
    rows += [_metric("step_count", back(days), 6000 + days, "count") for days in range(1, 4)]
    return rows


class _Failing:
    """A store whose reads raise, for the routes' own 503 bodies."""

    def __init__(self, error):
        self.error = error

    def metric_history(self, family, timezone, first, last):
        raise self.error

    def metric_units(self):
        raise self.error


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


def vitals_payloads() -> dict:
    """Status, headers and body bytes exactly as the routes answer them."""
    from zoneinfo import ZoneInfo

    from fastapi import FastAPI
    from starlette.responses import JSONResponse

    from api.apple_metric_rules import FAMILIES
    from api.health_metrics_routes import (
        DAYS,
        HISTORY_ROUTE,
        UNITS_ROUTE,
        create_health_metrics_router,
    )
    from api.localdb.contracts import STARTING, LocalStorageUnavailable
    from api.sync_store import SyncStore

    def app_for(sync):
        app = FastAPI()
        app.include_router(create_health_metrics_router(sync, clock=lambda: NOW))
        return app

    def answer(app, path, query=None) -> dict:
        status, headers, body = asyncio.run(_asgi(app, path, query or {}))
        return {"status": status, "headers": headers, "raw": body.decode("utf-8")}

    def history(app) -> dict:
        found = {}
        for family in FAMILIES:
            for days in DAYS:
                query = {"family": family, "timezone": ZONE_NAME, "days": str(days)}
                found[f"{family}|{days}"] = answer(app, HISTORY_ROUTE, query)
                assert found[f"{family}|{days}"]["status"] == 200
        return found

    def ok(payload) -> dict:
        response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        headers = {key.decode(): value.decode() for key, value in response.raw_headers}
        headers.pop("content-length", None)
        return {"status": 200, "headers": headers, "raw": response.body.decode("utf-8")}

    zone = ZoneInfo(ZONE_NAME)
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / "full").mkdir()
        (Path(folder) / "empty").mkdir()
        full_store = SyncStore(Path(folder) / "full", root_key=bytes(32))
        full_store.initialize()
        full_store.save("apple", _records())
        empty_store = SyncStore(Path(folder) / "empty", root_key=bytes(32))
        empty_store.initialize()
        full, empty = app_for(full_store), app_for(empty_store)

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

        payloads = {
            "full": history(full),
            "empty": history(empty),
            "units": answer(full, UNITS_ROUTE),
            "unitsEmpty": answer(empty, UNITS_ROUTE),
            "status": status(full_store),
            "statusEmpty": status(empty_store),
            "badQuery": answer(full, HISTORY_ROUTE, {"family": "not_a_family"}),
            "storageStarting": answer(
                app_for(_Failing(LocalStorageUnavailable(STARTING))), UNITS_ROUTE
            ),
            "unreadable": answer(app_for(_Failing(sqlite3.Error())), UNITS_ROUTE),
        }
    assert payloads["badQuery"]["status"] == 422
    assert payloads["storageStarting"]["status"] == 503
    assert json.loads(payloads["storageStarting"]["raw"]).get("storage") == "starting"
    assert payloads["unreadable"]["status"] == 503
    assert "storage" not in json.loads(payloads["unreadable"]["raw"])
    payloads["clinical"] = ok({"documents": [], "results": [], "followup": [], "reminder": None})
    payloads["workouts"] = ok(
        {"total": 0, "next_cursor": None, "unmapped_names": 0, "workouts": []}
    )
    return payloads


def test_the_synthetic_store_reaches_every_display_state():
    """The intercepts come from the real projection; check they hold the cases the page shows."""
    payloads = vitals_payloads()
    load = lambda key: json.loads(payloads["full"][key]["raw"])
    pressure = load("blood_pressure|30")
    states = {
        (reading["systolic"] or {}).get("state", "missing")
        + "/"
        + (reading["diastolic"] or {}).get("state", "missing")
        for reading in pressure["readings"]
    }
    assert {
        "ok/ok", "pair_reversed/pair_reversed", "outside_plotted_range/ok",
        "unit_not_recognised/unit_not_recognised", "ok/missing", "ok/zero",
    } <= states  # fmt: skip
    assert pressure["latest"]["source"] == HOSTILE_SOURCE
    assert any(reading["converted_by"] == "kpa_to_mmhg" for reading in pressure["readings"])
    resting = {
        entry["point"]["state"] for entry in load("resting_heart_rate|30")["days"] if entry["point"]
    }
    assert resting == {"ok", "zero", "outside_plotted_range", "unit_not_recognised"}
    rate = next(e["point"] for e in load("respiratory_rate|30")["days"] if e["day"] == "2026-12-09")
    assert rate["aggregate"] == "mean" and rate["readings"] == 3 and rate["excluded"]["zero"] == 1
    sleep = {entry["day"]: entry["point"] for entry in load("sleep_stage|30")["days"]}
    assert sleep["2026-12-09"]["basis"] == "segments"
    assert sleep["2026-12-08"]["basis"] == "summary" and sleep["2026-12-08"]["hours"]["deep"] == 0
    assert all(value is None for value in sleep["2026-12-07"]["hours"].values())
    fat = load("body_fat|365")
    assert {e["point"]["state"] for e in fat["days"] if e["point"]} == {
        "ok",
        "outside_plotted_range",
    }
    status = json.loads(payloads["status"]["raw"])
    assert {"blood_pressure_systolic", "sleep_stage_core", "step_count"} <= set(status["counts"])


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
    work = tmp_path_factory.mktemp("vitals-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    assert port not in {3110, 8743, 8745}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.reached = []
    try:
        yield Harness(f"http://127.0.0.1:{port}", work, vitals_payloads())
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


# --------------------------------------------------------------------------- browser checks


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_every_view_and_state_at_each_width_and_theme(harness, width, scheme):
    result = harness.run("view", width=width, scheme=scheme)
    steps = result["steps"]
    assert steps["theme"] == scheme
    for name, overflow in steps["overflow"].items():
        assert overflow <= 0, (name, overflow)

    # Overview favourites: the three new widgets move onto Overview with their readings.
    overview = steps["overview"]
    assert overview["favorites"] == ["summary-blood-pressure", "summary-body-fat", "sleep-stages"]
    assert overview["pressure"]["value"] == "124/79" and overview["pressure"]["unit"] == "mmHg"
    assert "Synthetic cuff" in overview["pressure"]["meta"]
    assert overview["pressure"]["count"] == "8 readings in 30 days"
    assert overview["fat"]["value"] == "21.8" and overview["fat"]["unit"] == "%"
    assert overview["sleepNight"] == "Night ending 9 Dec 2026"

    cardio = steps["cardiovascular"]
    pressure = cardio["histories"]["blood_pressure"]
    # V-2: the reversed pair and the unrecognised unit are listed, never drawn; V-1: the systolic
    # outside the plotted range is an edge chevron; a recorded 0 is a baseline tick.
    assert pressure["status"] == "Showing the last 30 days."
    assert pressure["shapes"]["edgeTop"] == 1 and pressure["shapes"]["edgeBottom"] == 0
    assert pressure["shapes"]["zero"] == 1
    # Drawn systolic dots: 128, 120 (converted), 118 (alone), 121, 124; diastolic squares: 82,
    # 80.3 (converted), 90, 79. Reversed and unrecognised pairs add nothing.
    assert pressure["shapes"]["dots"] == 5 and pressure["shapes"]["squares"] == 4
    assert pressure["shapes"]["joins"] == 4  # 121/0 joins down to its baseline tick
    assert pressure["shapes"]["diamonds"] == 0
    items = pressure["items"]
    assert any(REVERSED in item and "80/120 mmHg" in item for item in items), items
    assert any(UNKNOWN_UNIT in item and HOSTILE_UNIT in item for item in items), items
    assert any("Systolic: Outside the plotted range (40–300 mmHg). " + OUTSIDE_TAIL in item
               for item in items), items  # fmt: skip
    assert any("Diastolic: " + ZERO in item for item in items), items
    assert any("Diastolic not recorded" in item for item in items), items
    assert any(
        "16/10.7 kPa" in item and "Drawn as 120.01/80.26 mmHg, converted from kPa" in item
        for item in items
    )
    assert any(HOSTILE_SOURCE in item for item in items), "a hostile source stays text"
    assert pressure["legend"] == [
        "Systolic", "Diastolic", "Line joins the two parts of one reading", ZERO,
        "At the chart edge: outside the plotted range (Systolic 40–300, Diastolic 20–200 mmHg)",
    ]  # fmt: skip

    resting = cardio["histories"]["resting_heart_rate"]
    assert resting["shapes"]["edgeTop"] == 1 and resting["shapes"]["zero"] == 1
    assert resting["shapes"]["diamonds"] == 0
    assert resting["shapes"]["dots"] == 21  # 21 days with an ok reading in 30 days
    assert any(ZERO in item for item in resting["items"])
    assert any(
        "Outside the plotted range (20–250 bpm). " + OUTSIDE_TAIL in item
        for item in resting["items"]
    )
    assert any(UNKNOWN_UNIT in item for item in resting["items"])
    assert resting["more"] == "Show 14 more days"
    assert resting["afterMore"]["focus"] == "LI" and resting["afterMore"]["count"] == 24
    assert resting["periods"]["90"]["pressed"] == ["false", "true", "false"]
    assert resting["periods"]["90"]["focus"] == "90 days"
    assert resting["periods"]["90"]["status"] == "Showing the last 90 days."
    assert resting["periods"]["90"]["dots"] == 22
    assert resting["svg"]["height"] == (200 if width >= 1280 else 160)
    assert resting["svg"]["width"] <= 640
    rate = cardio["histories"]["respiratory_rate"]
    assert any(
        "Daily mean of 3 readings" in item and "1 reading recorded as 0" in item
        for item in rate["items"]
    )
    hrv = cardio["histories"]["hrv_sdnn"]
    assert any("45 ms" in item and "Converted from seconds" in item for item in hrv["items"])
    assert cardio["pressureCardNotes"] == ""

    sleep = steps["sleep"]
    assert sleep["night"] == "Night ending 9 Dec 2026"
    assert sleep["basis"] == SEGMENTS
    assert sleep["legend"] == [
        "Awake: 0.25 hr", "REM: 1.5 hr", "Core: 5.25 hr", "Deep: 1 hr",
        "Asleep, stage not recorded: not recorded",
    ]  # fmt: skip
    assert sleep["segments"] == 4
    history = sleep["history"]
    assert history["shapes"]["stages"] > 0 and history["shapes"]["zero"] == 0
    assert any(NO_STAGES in item for item in history["items"]), history["items"]
    assert any(SUMMARY in item and "Deep 0 hr (recorded as 0)" in item for item in history["items"])
    assert "Unit labels not recognised: fortnights." in history["note"]

    body = steps["body"]
    fat = body["histories"]["body_fat"]
    assert fat["periods"]["365"]["edgeBottom"] == 1
    assert any(
        "Outside the plotted range (1–75 %). " + OUTSIDE_TAIL in item
        for item in fat["periods"]["365"]["items"]
    )
    weight = body["histories"]["body_mass"]
    assert weight["periods"]["365"]["status"] == "Showing the last 365 days."
    assert any("Converted from lb" in item for item in weight["periods"]["365"]["items"])
    assert body["chest"]["title"] == "Blood pressure"
    assert body["chest"]["value"] == "124/79 mmHg" and "Synthetic cuff" in body["chest"]["detail"]

    sources = steps["sources"]
    assert sources["note"] == UNITS_NOTE
    assert "blood_pressure_systolic: 8" in sources["text"] and HOSTILE_UNIT in sources["text"]
    assert "kPa: 2, converted from kPa" in sources["text"]
    # Lead decision: the catalog lists no raw vitals rows and says where they are.
    assert not any(
        re.search(r"Blood pressure (systolic|diastolic)|Sleep stage", row)
        for row in sources["catalog"]
    )
    assert any(row.startswith("Steps") for row in sources["catalog"]), sources["catalog"]
    assert sources["catalogNote"] == (
        "Blood pressure is listed under Cardiovascular. Sleep stages are listed under Sleep."
    )

    assert_no_banned(steps["texts"])
    assert sum(steps["markup"]) == 0, "hostile text became markup"
    assert_quiet(result)


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_loading_empty_error_storage_and_unmounted_states(harness, width):
    result = harness.run("states", width=width)
    steps = result["steps"]
    for name, overflow in steps["overflow"].items():
        assert overflow <= 0, (name, overflow)

    loading = steps["loading"]
    assert loading["pressureMeta"] == "Loading…" and loading["pressureHidden"] is False
    assert loading["history"] == "Loading 30 days…"
    assert loading["chest"] == "Checking readings"
    released = steps["released"]
    assert (
        released["pressureValue"] == "124/79" and released["history"] == "Showing the last 30 days."
    )

    empty = steps["empty"]
    assert (
        empty["pressureValue"] == "—" and empty["pressureMeta"] == "No readings in the last 30 days"
    )
    assert empty["fatMeta"] == "No readings in the last 365 days"
    assert empty["history"] == "No readings in the last 30 days." and empty["items"] == 0
    assert empty["chart"] == 0
    assert empty["sleep"] == NO_STAGES
    assert empty["units"].count("Nothing received") == 8

    failed = steps["failed"]
    assert failed["pressureMeta"] == "Could not load. Use Refresh to try again."
    assert failed["pressureMetaVisible"] and failed["notice"] == []
    assert failed["history"] == "Could not load. Use Refresh to try again."

    storage = steps["storage"]
    assert storage["notice"][0] == "The database is starting. Docker Desktop may still be loading."
    assert storage["visibleFailures"] == [], storage["visibleFailures"]
    assert storage["pressureMeta"] == "Could not load. Use Refresh to try again."
    recovered = steps["recovered"]
    assert recovered["notice"] == [] and recovered["pressureValue"] == "124/79"

    missing = steps["missing"]
    assert missing["shownVitals"] == [], missing["shownVitals"]
    assert "Blood pressure" not in missing["chestRows"]
    assert missing["catalogNote"].startswith("Blood pressure is listed")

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

function metricsAnswer(state, url) {
  const mode = state.metrics
  if (mode === "missing") return { status: 404, headers: { "content-type": "application/json" }, raw: '{"detail":"Not Found"}' }
  if (mode === "storage") return P.storageStarting
  if (mode === "unreadable") return P.unreadable
  if (mode === "server") return { status: 500, headers: { "content-type": "text/plain" }, raw: "Internal Server Error" }
  if (url.pathname.endsWith("/units")) return mode === "empty" ? P.unitsEmpty : P.units
  log.timezones.add(url.searchParams.get("timezone"))
  const key = url.searchParams.get("family") + "|" + url.searchParams.get("days")
  return (mode === "empty" ? P.empty : P.full)[key]
}

function answerFor(state, url) {
  if (url.pathname.startsWith("/v1/health/metrics/")) return metricsAnswer(state, url)
  if (state.everything === "storage") return P.storageStarting
  if (url.pathname === "/v1/sync/status") {
    log.timezones.add(url.searchParams.get("timezone"))
    return state.metrics === "empty" ? P.statusEmpty : P.status
  }
  if (url.pathname === "/v1/clinical/status") return P.clinical
  if (url.pathname === "/v1/training/workouts") return P.workouts
  return null
}

async function session({ width = 1280, scheme = "light", favorites = null, metrics = "full", everything = "", hold = false } = {}) {
  const context = await browser.newContext({
    viewport: { width, height: 900 }, colorScheme: scheme, locale: "en-AU", timezoneId: "Australia/Sydney",
    serviceWorkers: "block",
  })
  const state = { metrics, everything, hold, held: [] }
  await context.addInitScript((ids) => {
    window.__xss = null
    if (ids) {
      try { localStorage.setItem("personal-health:overview-favorites:v1", JSON.stringify(ids)) } catch {}
    }
  }, favorites)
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
    if (state.hold && url.pathname.startsWith("/v1/health/metrics/")) {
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
  await page.screenshot({ path: join(config.shots, name + ".png"), fullPage: true, style: ".health-skip-link{display:none!important}" })
}

const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)

async function showView(page, hash) {
  await page.evaluate((value) => { location.hash = value }, hash)
  await waitFor(() => page.evaluate((value) => !document.querySelector(`[data-health-view="${value}"]`)?.hidden, hash.slice(1)))
}

const settled = (page) => page.evaluate(() => {
  const view = document.querySelector("[data-health-view]:not([hidden])")
  const lines = [...view.querySelectorAll(".vitals-meta, .vitals-status")].filter((node) => !node.closest("[hidden]") && !node.closest("details:not([open])"))
  return lines.every((node) => !node.textContent.startsWith("Loading"))
})

async function openHistories(page) {
  const summaries = page.locator('[data-health-view]:not([hidden]) .vitals-history:not([open]) > summary')
  const count = await summaries.count()
  for (let index = 0; index < count; index += 1) await summaries.first().click()
  // The toggle event that loads and draws each History runs in a later task.
  await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)))
  await waitFor(() => settled(page))
}

function historyFacts(page, family) {
  return page.evaluate((name) => {
    const mount = [...document.querySelectorAll(`[data-vitals="history"][data-vitals-family="${name}"]`)].find((node) => !node.closest("[hidden]"))
    const chart = mount.querySelector(".vitals-chart > svg")
    const count = (selector) => chart ? chart.querySelectorAll(selector).length : 0
    return {
      status: mount.querySelector(".vitals-status").textContent,
      note: mount.querySelector(".vitals-period-note").textContent,
      shapes: {
        dots: count("circle.vitals-dot"), squares: count("rect.vitals-square"), joins: count("line.vitals-join"),
        zero: count("line.vitals-zero"), edgeTop: count('polygon[data-edge="top"]'), edgeBottom: count('polygon[data-edge="bottom"]'),
        stages: count("rect.vitals-stage"),
        diamonds: count("polygon:not(.vitals-edge), [class*=diamond], path[transform*=rotate]"),
      },
      svg: chart ? { width: Number(chart.getAttribute("width")), height: Number(chart.getAttribute("height")) } : null,
      legend: [...mount.querySelectorAll(".vitals-chart .vitals-legend li")].map((node) => node.textContent),
      items: [...mount.querySelectorAll(".vitals-values > li")].map((node) => node.textContent),
      more: mount.querySelector(".vitals-more").hidden ? "" : mount.querySelector(".vitals-more").textContent,
    }
  }, family)
}

async function pickPeriod(page, family, days) {
  const button = page.locator(`[data-health-view]:not([hidden]) [data-vitals-family="${family}"] .vitals-periods button`, { hasText: new RegExp("^" + days + " days$") })
  await button.click()
  await waitFor(() => settled(page))
  const facts = await historyFacts(page, family)
  return {
    ...facts,
    dots: facts.shapes.dots, edgeBottom: facts.shapes.edgeBottom,
    pressed: await page.evaluate((name) => [...document.querySelectorAll(`[data-health-view]:not([hidden]) [data-vitals-family="${name}"] .vitals-periods button`)].map((node) => node.getAttribute("aria-pressed")), family),
    focus: await page.evaluate(() => document.activeElement?.textContent ?? ""),
  }
}

const pageTexts = (page) => page.evaluate(() => {
  const parts = []
  for (const node of document.querySelectorAll("[data-vitals]:not([hidden]), #reading-vitals-note")) {
    if (node.textContent.trim()) parts.push(node.textContent.trim())
    for (const labelled of node.querySelectorAll("[aria-label]")) parts.push(labelled.getAttribute("aria-label"))
  }
  return parts
})

const vitalsMarkup = (page) => page.evaluate(() => [...document.querySelectorAll("[data-vitals], #region-readings")]
  .map((node) => node.querySelectorAll("img, b, script, [onerror], [onmouseover]").length))

const card = (page, id) => page.evaluate((name) => {
  const node = document.getElementById(name)
  return {
    value: node.querySelector(".summary-reading strong").textContent,
    unit: node.querySelector(".summary-reading span").textContent,
    meta: node.querySelector(".vitals-meta").textContent,
    count: node.querySelector(".vitals-count").textContent,
    note: node.querySelector(".vitals-note").textContent,
    hidden: node.hidden,
  }
}, id)

const scenarios = {
  async view({ width, scheme }) {
    const steps = { overflow: {}, texts: [], markup: [] }
    const s = await session({ width, scheme, favorites: ["blood-pressure", "body-fat", "sleep-stages"] })
    const { page } = s
    await page.goto(base.origin + "/")
    await waitFor(() => page.evaluate(() => document.querySelector("#summary-blood-pressure .vitals-meta")?.textContent.includes("Synthetic cuff")))
    await waitFor(() => page.evaluate(() => document.querySelector("#sleep-stages .vitals-basis") !== null))
    steps.theme = await page.evaluate(() => document.documentElement.dataset.theme)
    const pressure = await card(page, "summary-blood-pressure")
    const fat = await card(page, "summary-body-fat")
    steps.overview = {
      favorites: await page.evaluate(() => [...document.querySelectorAll('#favorite-widgets [data-vitals]:not([data-vitals="history"])')].map((node) => node.id)),
      pressure, fat,
      sleepNight: await page.evaluate(() => document.querySelector("#sleep-stages .vitals-night").textContent),
    }
    steps.overflow.overview = await overflow(page)
    await shot(page, `vitals-overview-${width}-${scheme}`)

    await showView(page, "#cardiovascular")
    await waitFor(() => settled(page))
    await openHistories(page)
    steps.overflow.cardiovascularOpen = await overflow(page)
    const histories = {}
    for (const family of ["blood_pressure", "resting_heart_rate", "hrv_sdnn", "vo2_max", "respiratory_rate"]) {
      histories[family] = await historyFacts(page, family)
    }
    await shot(page, `vitals-cardiovascular-${width}-${scheme}`)
    // Show more: focus moves to the first value it revealed.
    await page.locator('[data-vitals-family="resting_heart_rate"] .vitals-more').click()
    histories.resting_heart_rate.afterMore = await page.evaluate(() => ({
      focus: document.activeElement?.tagName,
      count: document.querySelectorAll('[data-vitals-family="resting_heart_rate"] .vitals-values > li').length,
    }))
    histories.resting_heart_rate.periods = { "90": await pickPeriod(page, "resting_heart_rate", 90) }
    await pickPeriod(page, "resting_heart_rate", 365)
    steps.overflow.cardiovascular365 = await overflow(page)
    steps.cardiovascular = {
      histories,
      pressureCardNotes: (await card(page, "summary-blood-pressure")).note,
    }
    steps.texts.push(...await pageTexts(page))
    steps.markup.push(...await vitalsMarkup(page))

    await showView(page, "#sleep")
    await waitFor(() => settled(page))
    await openHistories(page)
    steps.sleep = await page.evaluate(() => ({
      night: document.querySelector("#sleep-stages .vitals-night").textContent,
      basis: document.querySelector("#sleep-stages .vitals-basis")?.textContent,
      legend: [...document.querySelectorAll("#sleep-stages .vitals-stage-legend li")].map((node) => node.textContent),
      segments: document.querySelectorAll("#sleep-stages .vitals-stage-bar > span").length,
    }))
    steps.sleep.history = await historyFacts(page, "sleep_stage")
    steps.overflow.sleep = await overflow(page)
    steps.texts.push(...await pageTexts(page))
    await shot(page, `vitals-sleep-${width}-${scheme}`)

    await showView(page, "#body-composition")
    await waitFor(() => settled(page))
    await openHistories(page)
    const body = { histories: { body_fat: {}, body_mass: {} } }
    body.histories.body_fat.periods = { "365": await pickPeriod(page, "body_fat", 365) }
    body.histories.body_mass.periods = { "365": await pickPeriod(page, "body_mass", 365) }
    await page.locator('.body-marker[data-region="chest"]').click()
    await waitFor(() => page.evaluate(() => [...document.querySelectorAll("#region-readings .reading-title")].some((node) => node.textContent === "Blood pressure")))
    body.chest = await page.evaluate(() => {
      const row = [...document.querySelectorAll("#region-readings .region-reading")].find((node) => node.querySelector(".reading-title").textContent === "Blood pressure")
      return {
        title: row.querySelector(".reading-title").textContent,
        value: row.querySelector(".reading-value")?.textContent ?? row.lastElementChild.textContent,
        detail: row.querySelector(".reading-detail")?.textContent ?? "",
      }
    })
    steps.body = body
    steps.overflow.body = await overflow(page)
    steps.texts.push(...await pageTexts(page))
    await shot(page, `vitals-body-${width}-${scheme}`)

    await showView(page, "#data-sources")
    await waitFor(() => page.evaluate(() => document.querySelector(".vitals-units-list")?.childElementCount > 0))
    steps.sources = await page.evaluate(() => ({
      note: document.querySelector("#vitals-units > .note").textContent,
      text: document.querySelector(".vitals-units-list").textContent,
      catalog: [...document.querySelectorAll("#reading-rows tr")].map((row) => row.textContent),
      catalogNote: document.getElementById("reading-vitals-note").textContent,
    }))
    steps.overflow.sources = await overflow(page)
    steps.texts.push(...await pageTexts(page))
    steps.markup.push(...await vitalsMarkup(page))
    await shot(page, `vitals-sources-${width}-${scheme}`)
    steps.xss = await page.evaluate(() => window.__xss)
    await s.context.close()
    return steps
  },

  async states({ width }) {
    const steps = { overflow: {} }
    const status = (page) => page.evaluate(() => ({
      pressureValue: document.querySelector("#summary-blood-pressure .summary-reading strong").textContent,
      pressureMeta: document.querySelector("#summary-blood-pressure .vitals-meta").textContent,
      pressureMetaVisible: document.querySelector("#summary-blood-pressure .vitals-meta").getClientRects().length > 0,
      pressureHidden: document.getElementById("summary-blood-pressure").hidden,
      history: document.querySelector('[data-vitals-family="blood_pressure"] .vitals-status')?.textContent ?? null,
      notice: [...document.querySelectorAll(".storage-notice p")].map((node) => node.textContent),
      visibleFailures: [...document.querySelectorAll("[data-storage-line]")].filter((node) => node.getClientRects().length > 0 && node.textContent).map((node) => node.textContent),
    }))

    // Loading: the vitals answers are held.
    let s = await session({ width, hold: true })
    await s.page.goto(base.origin + "/#body-composition")
    await waitFor(() => s.page.evaluate(() => [...document.querySelectorAll("#region-readings .reading-title")].length > 0))
    await s.page.locator('.body-marker[data-region="chest"]').click()
    await showView(s.page, "#cardiovascular")
    await waitFor(() => s.page.evaluate(() => !document.getElementById("summary-blood-pressure").hidden))
    await s.page.locator('[data-vitals-family="blood_pressure"] .vitals-history > summary').click()
    await waitFor(() => s.page.evaluate(() => document.querySelector('[data-vitals-family="blood_pressure"] .vitals-status').textContent !== ""))
    steps.loading = await status(s.page)
    await showView(s.page, "#body-composition")
    steps.loading.chest = await s.page.evaluate(() => {
      const row = [...document.querySelectorAll("#region-readings .region-reading")].find((node) => node.querySelector(".reading-title").textContent === "Blood pressure")
      return row?.lastElementChild.textContent ?? null
    })
    await showView(s.page, "#cardiovascular")
    steps.overflow.loading = await overflow(s.page)
    s.state.hold = false
    for (const resolve of s.state.held.splice(0)) resolve()
    await waitFor(() => settled(s.page))
    steps.released = await status(s.page)
    await s.context.close()

    // Empty store.
    s = await session({ width, metrics: "empty" })
    await s.page.goto(base.origin + "/#cardiovascular")
    await waitFor(() => settled(s.page))
    await s.page.locator('[data-vitals-family="blood_pressure"] .vitals-history > summary').click()
    await waitFor(() => settled(s.page))
    steps.empty = await status(s.page)
    steps.empty.items = await s.page.evaluate(() => document.querySelectorAll('[data-vitals-family="blood_pressure"] .vitals-values > li').length)
    steps.empty.chart = await s.page.evaluate(() => document.querySelectorAll('[data-vitals-family="blood_pressure"] .vitals-chart > svg').length)
    await showView(s.page, "#body-composition")
    await waitFor(() => settled(s.page))
    steps.empty.fatMeta = await s.page.evaluate(() => document.querySelector("#summary-body-fat .vitals-meta").textContent)
    await showView(s.page, "#sleep")
    await waitFor(() => s.page.evaluate(() => document.querySelector("#sleep-stages .vitals-empty") !== null))
    steps.empty.sleep = await s.page.evaluate(() => document.querySelector("#sleep-stages .vitals-empty").textContent)
    await showView(s.page, "#data-sources")
    await waitFor(() => s.page.evaluate(() => document.querySelector(".vitals-units-list")?.childElementCount > 0))
    steps.empty.units = await s.page.evaluate(() => [...document.querySelectorAll(".vitals-units-list p")].map((node) => node.textContent))
    steps.overflow.empty = await overflow(s.page)
    await s.context.close()

    // A server error that is not a storage outage: the lines show.
    s = await session({ width, metrics: "server" })
    await s.page.goto(base.origin + "/#cardiovascular")
    await waitFor(() => s.page.evaluate(() => document.querySelector("#summary-blood-pressure .vitals-meta").textContent.startsWith("Could not")))
    await s.page.locator('[data-vitals-family="blood_pressure"] .vitals-history > summary').click()
    await waitFor(() => settled(s.page))
    steps.failed = await status(s.page)
    await s.context.close()

    // A storage outage on every route: the page notice explains it and the lines step aside.
    s = await session({ width, metrics: "storage", everything: "storage" })
    await s.page.goto(base.origin + "/#cardiovascular")
    await waitFor(() => s.page.evaluate(() => document.querySelector("#summary-blood-pressure .vitals-meta").textContent.startsWith("Could not")))
    await waitFor(() => s.page.evaluate(() => document.querySelectorAll(".storage-notice p").length > 0))
    steps.storage = await status(s.page)
    steps.overflow.storage = await overflow(s.page)
    s.state.metrics = "full"
    s.state.everything = ""
    await s.page.locator("#refresh").click()
    await waitFor(() => s.page.evaluate(() => document.querySelector("#summary-blood-pressure .summary-reading strong").textContent === "124/79"))
    steps.recovered = await status(s.page)
    await s.context.close()

    // The routes are not mounted (404): every vitals element stays hidden.
    s = await session({ width, metrics: "missing" })
    await s.page.goto(base.origin + "/#body-composition")
    await waitFor(() => s.page.evaluate(() => document.getElementById("summary-body-fat").hidden && document.querySelector("#region-readings")?.childElementCount > 0))
    await s.page.locator('.body-marker[data-region="chest"]').click()
    await sleep(300)
    steps.missing = await s.page.evaluate(() => ({
      shownVitals: [...document.querySelectorAll("[data-vitals]")].filter((node) => !node.hidden).map((node) => node.id || node.dataset.vitalsFamily),
      chestRows: [...document.querySelectorAll("#region-readings .reading-title")].map((node) => node.textContent),
    }))
    await showView(s.page, "#data-sources")
    await waitFor(() => s.page.evaluate(() => document.getElementById("reading-vitals-note").textContent !== ""))
    steps.missing.catalogNote = await s.page.evaluate(() => document.getElementById("reading-vitals-note").textContent)
    steps.missing.shownVitals.push(...await s.page.evaluate(() => [...document.querySelectorAll("[data-vitals]")].filter((node) => !node.hidden).map((node) => node.id || node.dataset.vitalsFamily)))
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
