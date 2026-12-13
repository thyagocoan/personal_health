"""Medicines, print view and Timeline pages (EXT-19, EXT-20; HEALTH_RECORD_EXTENSIONS.md 3, 5, 6).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_extensions_browser.py``. They need Node and the Playwright package under
``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel).

The harness:

- The routes of design 3.3, 5.2 and 6 are not mounted in the owner app yet (EXT-23), so a
  stdlib HTTP server on an ephemeral loopback port serves only the page files, with the owner
  app's DEFAULT_CSP. It never answers ``/v1/`` itself and records any request that reaches it.
- Playwright intercepts every ``/v1/`` request and answers from an in-memory fake. The medicines
  part follows ``src/api/medicines.py`` (EXT-10): the payload fields, ``include`` filtering,
  unknown fields refused with 422, revisions, and the dose cursor ``taken_on|time|id``. The
  journal and timeline parts follow design 5.2 and 6 (the timeline with the event shape EXT-20
  assumed). SYNTHETIC values only, dated relative to the browser's day.
- Any request to another host is aborted and recorded. Nothing contacts ports 3110, 8743 or
  8745, and no profile, ``.env`` or service is touched.
"""

from __future__ import annotations

import html.parser
import json
import os
import re
import shutil
import subprocess
import threading
import time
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
    "/medicines": ("medicines_ui.html", "text/html; charset=utf-8"),
    "/medicines/print": ("medicines_print.html", "text/html; charset=utf-8"),
    "/medicines.js": ("medicines_ui.js", "text/javascript; charset=utf-8"),
    "/medicines.css": ("medicines_ui.css", "text/css; charset=utf-8"),
    "/timeline": ("timeline_ui.html", "text/html; charset=utf-8"),
    "/timeline.js": ("timeline_ui.js", "text/javascript; charset=utf-8"),
    "/timeline.css": ("timeline_ui.css", "text/css; charset=utf-8"),
    "/theme.js": ("theme_ui.js", "text/javascript; charset=utf-8"),
    "/health-ui.css": ("health_ui.css", "text/css; charset=utf-8"),
}
OWN_FILES = (
    "medicines_ui.html",
    "medicines_print.html",
    "medicines_ui.js",
    "medicines_ui.css",
    "timeline_ui.html",
    "timeline_ui.js",
    "timeline_ui.css",
)
SCRIPTS = ("medicines_ui.js", "timeline_ui.js")
HTML_FILES = ("medicines_ui.html", "medicines_print.html", "timeline_ui.html")

# Design section 12: banned in these features' UI strings, as whole words or phrases.
BANNED = (
    "normal", "abnormal", "healthy", "unhealthy", "elevated", "hypertension", "hypotension",
    "stage 1", "stage 2", "optimal", "good", "bad", "poor", "excellent", "improve", "improving",
    "worsening", "risk", "safe", "unsafe", "dangerous", "recommended", "should", "missed",
    "overdue", "due", "next dose", "adherence", "compliance", "on track", "behind", "ahead",
    "achieved", "failed", "goal met", "well done", "interaction", "too high", "too low",
    "days since", "last injection was", "interval",
)  # fmt: skip
BANNED_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(word).replace(r"\ ", r"\s+") for word in BANNED) + r")\b",
    re.IGNORECASE,
)

# Fixed texts of design section 12 (M-1, M-3).
NOTICE = (
    "Entered by you. This app does not check, suggest or change amounts or schedules, and does "
    "not check interactions. Discuss any change with your clinician."
)
CURRENT_HEADING = "Current (by the dates you entered)"
DOSES_LABEL = "Doses you logged (may be incomplete)"
FIELD_LABELS = (
    "Amount (as entered)",
    "Schedule (as entered)",
    DOSES_LABEL,
    "No stop date entered",
    "Start date not set",
)
PRINT_HEADER = (
    "Medicines and supplements as entered on this PC on {date}. Copied as typed; not checked by "
    "this app; may differ from current prescriptions. Doses logged are only those the owner "
    "entered and may be incomplete. Not a prescription or medication reconciliation."
)
JOURNAL_NOTE = "Your notes stay on this PC."
# HS-FIX-1 S7: what the timeline leaves out.
TIMELINE_LEDE = (
    "Lab reports, documents, workouts, the medicines you entered and your own notes, by day, "
    "newest first. Anything without a date is not shown here; it stays in Medical records or "
    "Medicines."
)
STORAGE_START = "// ----- Local storage state (LOCAL_STORAGE.md 1.4, STORAGE-11)"
STORAGE_END = "// ----- End of local storage state"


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


def _page(name: str) -> _PageText:
    parser = _PageText()
    parser.feed((UI / name).read_text(encoding="utf-8"))
    return parser


def _string_literals(source: str) -> list[str]:
    """Double-quoted and template string literals of a script (comments are not page text)."""
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    quoted = re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)
    template = re.findall(r"`((?:[^`\\]|\\.)*)`", without_comments)
    return quoted + template


def test_pages_build_the_dom_without_html_strings_or_inline_code():
    for name in SCRIPTS:
        source = (UI / name).read_text(encoding="utf-8")
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            assert banned not in source, (name, banned)
        assert "new Function" not in source and "localStorage" not in source, name
    for name in HTML_FILES:
        page = _page(name)
        assert page.inline_scripts == 0, name
        assert page.handlers == [], (name, page.handlers)


def test_page_texts_avoid_the_banned_words():
    texts = {name: " ".join(_page(name).parts) for name in HTML_FILES}
    for name in SCRIPTS:
        texts[name] = " ".join(_string_literals((UI / name).read_text(encoding="utf-8")))
    for name, value in texts.items():
        found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(value)})
        assert found == [], (name, found)
    # The scan itself catches a banned word and a banned phrase.
    assert BANNED_PATTERN.search("Your next  dose") and BANNED_PATTERN.search("looks GOOD")
    assert not BANNED_PATTERN.search("goods and duet")


def test_fixed_texts_from_design_section_12():
    medicines = " ".join(" ".join(_page("medicines_ui.html").parts).split())
    script = (UI / "medicines_ui.js").read_text(encoding="utf-8")
    assert NOTICE in medicines
    for label in FIELD_LABELS:
        assert label in medicines or f'"{label}' in script, label
    assert f'"{CURRENT_HEADING}"' in script
    before, after = PRINT_HEADER.split("{date}")
    assert f'"{before}"' in script and f'"{after}"' in script
    # The print page carries no header text of its own: only the script writes it, dated.
    assert "Not checked by this app" not in (UI / "medicines_print.html").read_text(encoding="utf-8")
    assert JOURNAL_NOTE in " ".join(_page("timeline_ui.html").parts)
    assert TIMELINE_LEDE in " ".join(" ".join(_page("timeline_ui.html").parts).split())
    # The second journal sentence waits for OD8 (Phase B), which is not built.
    for name in OWN_FILES:
        assert "unless you choose to share" not in (UI / name).read_text(encoding="utf-8")


def test_print_view_loads_only_its_own_files():
    page = _page("medicines_print.html")
    assert sorted(page.resources) == [
        "/health-ui.css",
        "/medicines.css",
        "/medicines.js",
        "/theme.js",
    ]
    for name in ("medicines_print.html", "medicines_ui.css", "medicines_ui.js"):
        source = (UI / name).read_text(encoding="utf-8")
        assert not re.search(r"https?://|//[a-z0-9.-]+\.[a-z]{2,}/|@import|url\(", source), name


def test_storage_notice_block_matches_the_shared_copy():
    def block(name: str) -> str:
        source = (UI / name).read_text(encoding="utf-8")
        assert source.count(STORAGE_START) == 1 and source.count(STORAGE_END) == 1, name
        return source[source.index(STORAGE_START) : source.index(STORAGE_END)]

    shared = block("panels_ui.js")
    for name in SCRIPTS:
        assert block(name) == shared, name


def test_no_amount_is_parsed_and_no_dose_date_is_worked_out():
    """Design 3.1 and EX3: the scripts never read numbers out of the owner's text."""
    source = (UI / "medicines_ui.js").read_text(encoding="utf-8")
    for pattern in (r"parseFloat\(", r"parseInt\(", r"amount_text[^\n]*(match|split|replace)\("):
        assert not re.search(pattern, source), pattern
    for key in ("next_dose", "due_date", "adherence", "refill"):
        assert not re.search(rf"\b{key}\b", source), key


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

    do_PUT = do_DELETE = do_POST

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
    def __init__(self, base: str, work: Path) -> None:
        self.base = base
        self.work = work

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "scenario": scenario,
            "work": str(self.work),
            "shots": os.environ.get(LOG_DIR, ""),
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
    work = tmp_path_factory.mktemp("extensions-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    assert port not in {3110, 8743, 8745}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.reached = []
    try:
        yield Harness(f"http://127.0.0.1:{port}", work)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    # Every data request was answered by the in-browser fake, none by the page server.
    assert _Handler.reached == [], _Handler.reached


def assert_quiet(result: dict, *, allow: tuple = ()) -> None:
    errors = [
        entry
        for entry in result["console"]
        if not any(text in entry["text"] or text in entry["url"] for text in allow)
    ]
    assert errors == [], errors
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]
    assert result["xss"] is None, result["xss"]


def assert_no_banned(texts: list[str]) -> None:
    joined = " ".join(texts)
    found = sorted({match.group(0).lower() for match in BANNED_PATTERN.finditer(joined)})
    assert found == [], found


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]
IDS = [f"{width}-{scheme}" for width, scheme in VIEWS]


# --------------------------------------------------------------------------- medicines


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_medicines_list_states_at_each_width_and_theme(harness, width, scheme):
    result = harness.run("medicines_view", width=width, scheme=scheme)
    assert result["loading"] == "Loading your list…"
    assert result["theme"] == scheme
    assert result["notice"] == NOTICE
    assert result["overflow"] <= 0, result["overflow"]
    assert result["groups"] == [
        f"{CURRENT_HEADING} 2",
        "Starts later 1",
        "Stopped 2",
        "No dates entered 1",
    ]
    assert result["listQuery"] == ""  # the list page reads everything (include defaults to all)
    assert result["collapsedOpen"] == [False, False, False]
    first = result["cards"]["m1"]
    assert first["sub"] == "Injection · Medicine"
    assert first["dates"].startswith("Started ") and first["dates"].endswith(
        " · No stop date entered"
    )
    assert first["fields"] == [
        ["Amount (as entered)", "500 mg", False],
        ["Schedule (as entered)", "every 4 weeks", False],
    ]
    assert first["doses"].startswith(f"{DOSES_LABEL}: 4 · Last logged ")
    # Missing and zero read differently.
    blank = result["cards"]["m2"]
    assert blank["dates"] == "Start date not set · No stop date entered"
    assert blank["fields"] == [
        ["Amount (as entered)", "Not entered", True],
        ["Schedule (as entered)", "Not entered", True],
    ]
    assert blank["doses"] == f"{DOSES_LABEL}: 0"
    stopped = result["cards"]["m3"]
    assert stopped["dates"].startswith("Started ") and " · Stopped " in stopped["dates"]
    assert stopped["doses"].startswith(f"{DOSES_LABEL}: 2 · Last logged ")
    assert result["cards"]["m6"]["doses"].startswith(f"{DOSES_LABEL}: 1 · Last logged ")
    assert result["cards"]["m4"]["dates"].startswith("Starts ")
    # Script-bearing text is shown as text.
    assert result["cards"]["m5"]["name"] == '<img src=x onerror="window.__xss=1">Probe'
    assert result["imagesInMain"] == 0
    if width == 320:
        assert result["narrow"]["moreShownBefore"] is False
        assert result["narrow"]["moreShownAfter"] is True
        assert result["narrow"]["expanded"] == "true"
        assert result["dialog"]["selectShown"] and not result["dialog"]["segmentsShown"]
        assert result["narrow"]["actionsFullWidth"]
    else:
        assert result["narrow"]["toggleShown"] is False
        assert result["dialog"]["segmentsShown"] and not result["dialog"]["selectShown"]
    dialog = result["dialog"]
    assert dialog["open"] and dialog["focused"] == "editor-title"
    assert dialog["rect"]["left"] >= 0 and dialog["rect"]["right"] <= width
    assert dialog["overflow"] <= 0
    assert dialog["closedByEscape"] and dialog["focusAfter"] == "add-medicine"
    assert_no_banned(result["texts"])
    assert_quiet(result)


@needs_browser
def test_medicines_add_edit_log_and_delete(harness):
    result = harness.run("medicines_crud")
    empty = result["emptySubmit"]
    assert empty["errors"] == {
        "kind": "Choose a kind.",
        "name": "Enter a name.",
        "form": "Choose a form.",
    }
    assert empty["focused"] == "kind" and empty["posts"] == 0
    created = result["created"]
    assert created["body"] == {
        "kind": "medicine",
        "name": "Synthetic tablet A",
        "form": "tablet",
        "amount_text": "5 mg",
        "schedule_text": "each morning",
        "start_date": created["start"],
        "stop_date": None,
        "notes": "Synthetic note",
    }
    assert created["contentType"] == "application/json"
    assert created["dialogOpen"] is False and created["focused"] == "medicine-name"
    assert created["status"] == "Saved Synthetic tablet A."
    assert result["stopBeforeStart"]["error"] == "The stop date is before the start date."
    assert result["stopBeforeStart"]["puts"] == 0
    edited = result["edited"]
    assert edited["body"]["revision"] == 1 and edited["body"]["schedule_text"] == "each evening"
    assert set(edited["body"]) == set(created["body"]) | {"revision"}
    conflict = result["conflict"]
    assert conflict["error"].startswith("This entry was changed in another window")
    assert conflict["reloadShown"] and conflict["afterReload"]["dialogOpen"] is False
    dose = result["dose"]
    assert dose["amountAtOpen"] == "" and dose["copyShown"]
    assert dose["afterCopy"] == "500 mg"
    assert dose["missingDate"] == "Enter the date the dose was taken."
    assert dose["dateAfterToday"] == dose["today"]
    assert dose["body"] == {
        "taken_on": dose["today"],
        "time": None,
        "amount_text": "500 mg",
        "note": "",
    }
    assert dose["contentType"] == "application/json"
    assert dose["countAfter"].startswith(f"{DOSES_LABEL}: 5")
    assert result["noListedAmount"]["copyShown"] is False
    doses = result["doses"]
    assert doses["expanded"] == "true" and doses["count"] == 2
    assert doses["first"].startswith(doses["todayText"])
    # Pages of the real cursor: the page asks for 50 and passes next_before back unchanged.
    assert doses["queries"][0] == {"limit": "50", "before": None}
    assert all(query["limit"] == "50" for query in doses["queries"])
    served = doses["cursorsServed"]
    assert len(served) == 2
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}\|(\d{2}:\d{2})?\|[0-9a-f]{32}", c) for c in served)
    # The failed request for earlier doses is retried with the same cursor.
    assert [query["before"] for query in doses["queries"][1:]] == [served[0], served[0], served[1]]
    failed = doses["earlierFailed"]
    assert failed["count"] == 2 and failed["moreShown"]
    assert failed["status"] == "Doses could not be loaded. Try again."
    assert doses["counts"] == [2, 4, 5] and doses["moreAtEnd"] is False
    assert doses["focusedAfterMore"].startswith("dose-")
    assert doses["order"] == doses["expectedOrder"]
    deleted_dose = result["deletedDose"]
    assert deleted_dose["title"] == "Delete this dose?"
    assert "Synthetica examplol" in deleted_dose["detail"]
    assert deleted_dose["method"] == "DELETE" and deleted_dose["countAfter"].startswith(
        f"{DOSES_LABEL}: 4"
    )
    removed = result["deletedMedicine"]
    assert removed["title"] == "Delete Placebo-statin?"
    assert removed["detail"] == "This also deletes 2 logged doses. This cannot be undone."
    assert removed["focusedAtOpen"] == "confirm-cancel"
    assert removed["query"] == "?revision=3"
    assert removed["cardGone"] and removed["focused"] == "page-title"
    assert removed["status"] == "Deleted Placebo-statin."
    assert result["hash"]["open"] and result["hash"]["focused"].endswith("-name")
    assert_no_banned(result["texts"])
    # Only the deliberate 409 of the conflict step and the aborted dose page reach the console.
    assert_quiet(result, allow=("status of 409", "net::ERR_FAILED"))


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_medicines_empty_unreadable_storage_and_offline_states(harness, width):
    result = harness.run("medicines_states", width=width)
    assert result["empty"]["text"] == (
        "No medicines or supplements entered yet. Choose Add to enter one as written on its "
        "prescription or label."
    )
    assert result["empty"]["cards"] == 0 and result["empty"]["status"] == ""
    assert result["unreadable"]["error"] == "Medicines could not be read on this PC."
    assert result["unreadable"]["retry"] and result["unreadable"]["notice"] == ""
    storage = result["storage"]
    assert storage["notice"].startswith("The database is starting.")
    assert storage["errorShown"] is False and storage["retry"]
    assert result["offline"]["error"].startswith("Your list could not be loaded.")
    recovered = result["recovered"]
    assert recovered["cards"] > 0 and recovered["error"] == "" and recovered["notice"] == ""
    for name in ("empty", "unreadable", "storage", "offline", "recovered"):
        assert result[name]["overflow"] <= 0, name
    assert_quiet(result, allow=("503", "Failed to load resource", "net::ERR_FAILED"))


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_print_view_content_options_and_print_media(harness, width, scheme):
    result = harness.run("print", width=width, scheme=scheme)
    assert result["headerBefore"] == {"hidden": True, "text": ""}
    assert result["header"] == PRINT_HEADER.format(date=result["todayText"])
    assert result["groups"] == [CURRENT_HEADING, "Starts later", "No dates entered"]
    assert result["columns"] == [
        "Kind",
        "Name",
        "Form",
        "Amount (as entered)",
        "Schedule (as entered)",
        "Started",
        "Stop date",
        DOSES_LABEL,
        "Last dose logged",
    ]
    assert "Placebo-statin" not in result["text"] and "Old example" not in result["text"]
    assert "Synthetic note line one" not in result["text"]
    # Notes are a display choice: the list is not read again for them.
    assert result["withNotes"]["columns"][-1] == "Notes"
    assert "Synthetic note line one" in result["withNotes"]["text"]
    assert result["withNotes"]["requests"] == 0
    # The server chooses the entries for each Include value (design 3.6, L6).
    switching = result["switching"]
    assert switching == {"printDisabled": True, "tables": 0, "status": "Loading your list…"}
    stopped = result["stopped"]
    assert stopped["groups"][-1] == "Stopped in the last 12 months"
    assert "Placebo-statin" in stopped["text"] and "Old example" not in stopped["text"]
    assert stopped["url"].endswith("?include=current_and_stopped_12m")
    assert stopped["printDisabled"] is False
    assert result["fromQuery"] == "current_and_stopped_12m"
    assert result["empty"] == {
        "text": "Nothing to list: no current entries, by the dates you entered.",
        "shown": True,
        "tables": 0,
        "printDisabled": False,
    }
    assert result["failed"]["error"].startswith("Your list could not be loaded.")
    assert result["failed"]["retry"] and result["failed"]["printDisabled"]
    assert result["failed"]["tables"] == 0
    assert result["queries"] == [
        "?include=current",
        "?include=current_and_stopped_12m",
        "?include=current_and_stopped_12m",
    ]
    printed = result["printMedia"]
    assert printed["controlsShown"] is False and printed["statusShown"] is False
    assert printed["cellColour"] == "rgb(0, 0, 0)"
    assert printed["cellBackground"] in {"rgb(255, 255, 255)", "rgba(0, 0, 0, 0)"}
    assert printed["pdfBytes"] > 1000
    assert result["overflow"] <= 0
    assert result["resources"] and all(url.startswith(harness.base) for url in result["resources"])
    assert_no_banned(result["texts"])
    assert_quiet(result, allow=("net::ERR_FAILED",))


# --------------------------------------------------------------------------- timeline


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=IDS)
def test_timeline_list_titles_details_and_layout(harness, width, scheme):
    result = harness.run("timeline_view", width=width, scheme=scheme)
    first = result["firstRequest"]
    assert first["timezone"] == "Australia/Sydney"
    assert first["first"] == result["rel"]["-89"] and first["last"] == result["rel"]["0"]
    assert first["kinds"] is None
    assert result["theme"] == scheme and result["overflow"] <= 0
    days = result["days"]
    assert days == sorted(days, reverse=True) and len(days) == len(set(days))
    assert not re.search(r"\b0 (events|items|entries)\b", result["mainText"])
    titles = result["titles"]
    assert "Synthetic lipid report" in titles
    assert "Lab report" in titles  # a report saved without a title
    assert "Synthetic referral letter · Exam request" in titles
    assert "Results entered by hand" in titles  # results with no source document
    assert "Outdoor Run · 45 min" in titles
    assert "Indoor Walk · 0 min" in titles
    assert "Strength Session · Duration not recorded" in titles
    assert "Synthetica examplol · Injection · Dose logged" in titles
    assert '<img src=x onerror="window.__xss=1">Probe · Other form · Start date' in titles
    long_note = next(title for title in titles if title.startswith("Synthetic long note"))
    assert long_note.endswith("…") and len(long_note) <= 81
    assert result["noteTags"] == ["sleep", "Left knee"]
    assert result["missingTitle"]["classes"].count("tl-missing") >= 1
    dose = result["doseDetail"]
    assert dose["lines"] == ["Medicine · Injection", "Amount (as entered): 500 mg"]
    assert dose["links"] == [
        ["Open in Medicines and supplements", f"/medicines#medicine-{'a1'.zfill(32)}"]
    ]
    lab = result["labDetail"]
    assert lab["lines"] == ["12 tests"]
    assert lab["links"] == [
        ["Open Blood panels", "/panels"],
        ["Open the report in Medical records", f"/records#clinical-document-{'d1'.zfill(32)}"],
    ]
    assert result["untitledLab"]["lines"] == ["Test count not recorded"]
    assert result["workoutDetail"]["links"] == [
        ["Open workout", f"/training/workouts/{'b1'.zfill(32)}"]
    ]
    assert result["zeroDetail"]["lines"] == ["Duration 0 min"]
    assert result["missingDetail"]["lines"] == ["Duration not recorded"]
    assert result["imagesInMain"] == 0
    if width == 320:
        assert result["composerOpen"] is False
        assert result["chips"]["scrolls"] and result["chips"]["insideViewport"]
    else:
        assert result["composerOpen"] is True
    assert result["journalNote"] == JOURNAL_NOTE
    assert_no_banned(result["texts"])
    assert_quiet(result)


@needs_browser
def test_timeline_filters_periods_composer_hiding_editing_and_paging(harness):
    result = harness.run("timeline_actions")
    rel = result["rel"]
    assert result["results"]["kinds"] == "lab_report"
    assert result["results"]["pressed"] == ["Results"]
    assert set(result["results"]["kindsShown"]) == {"lab_report"}
    assert result["results"]["status"].startswith("Showing lab reports from ")
    assert result["medicines"]["kinds"] == "medicine_start,medicine_stop,medicine_dose"
    assert result["journal"]["kinds"] == "journal"
    assert result["emptyDocuments"]["text"] == "No documents in this period."
    assert result["emptyDocuments"]["days"] == 0
    assert result["thirty"] == {"first": rel["-29"], "last": rel["0"]}
    assert result["year"] == {"first": rel["-364"], "last": rel["0"]}
    custom = result["custom"]
    assert custom["tooLong"] == "Choose a period of up to 366 days."
    assert custom["reversed"] == "The start of the period is after its end."
    assert custom["refusedRequests"] == 0
    assert custom["applied"] == {"first": rel["-200"], "last": rel["-100"]}
    composer = result["composer"]
    assert composer["emptyError"] == "Write the note first."
    assert composer["duplicate"] == "This tag is already on the note."
    assert composer["badTag"] == "Use 1 to 32 letters, numbers, spaces or hyphens."
    assert composer["suggestions"] == ["Left knee", "sleep"]
    assert composer["body"] == {
        "entry_date": rel["0"],
        "time": "07:45",
        "text": "Synthetic composer note",
        "tags": ["walk", "Left knee", "evening"],
    }
    assert composer["status"].startswith("Note saved for ")
    assert composer["cleared"] and "Synthetic composer note" in composer["titlesAfter"]
    hidden = result["hidden"]
    assert hidden["pressed"] == "true" and hidden["label"] == "Hide note text"
    assert hidden["noteTextShown"] is False and "Note text hidden" in hidden["titles"]
    assert hidden["afterUnhide"] is True
    edited = result["edited"]
    assert edited["body"]["revision"] == 1 and edited["body"]["text"] == "Synthetic edited note"
    assert edited["focusedKey"].startswith("journal:")
    assert result["conflict"]["error"].startswith("This note was changed in another window")
    deleted = result["deleted"]
    assert deleted["query"].startswith("?revision=")
    assert deleted["gone"] and deleted["status"] == "Note deleted."
    assert deleted["focused"] in {"day", "empty", "title"}
    paging = result["paging"]
    assert paging["moreShown"] and paging["before"] == "after:5"
    assert paging["countAfter"] > paging["countBefore"] and paging["focusedEvent"]
    assert_no_banned(result["texts"])
    assert_quiet(result, allow=("status of 409",))


@needs_browser
@pytest.mark.parametrize("width", [320, 1280])
def test_timeline_empty_unreadable_storage_offline_and_period_states(harness, width):
    result = harness.run("timeline_states", width=width)
    assert result["empty"]["text"] == "Nothing recorded in this period."
    assert result["empty"]["days"] == 0 and "0 " not in result["empty"]["status"]
    assert result["unreadable"]["error"] == "The timeline could not be read on this PC."
    assert result["storage"]["notice"].startswith("The database is starting.")
    assert result["storage"]["errorShown"] is False
    assert result["offline"]["error"].startswith("Your timeline could not be loaded.")
    assert result["period"]["error"] == "This period could not be shown. Choose another period."
    assert result["tagsDown"]["composerWorks"] and result["tagsDown"]["visibleError"] == ""
    assert result["recovered"]["days"] > 0 and result["recovered"]["error"] == ""
    for name in ("empty", "unreadable", "storage", "offline", "period", "recovered"):
        assert result[name]["overflow"] <= 0, name
    assert_quiet(result, allow=("503", "422", "Failed to load resource", "net::ERR_FAILED"))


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

// ----- dates relative to the browser's own day ------------------------------------------------
function todayIn(zone) {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date())
  const get = (type) => parts.find((part) => part.type === type).value
  return `${get("year")}-${get("month")}-${get("day")}`
}
function addDays(value, days) {
  const [y, m, d] = value.split("-").map(Number)
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10)
}
const TODAY = todayIn(ZONE)
const rel = (n) => addDays(TODAY, n)
const hex = (short) => short.padStart(32, "0")
const shortDate = (value) => {
  const [y, m, d] = value.split("-").map(Number)
  return new Intl.DateTimeFormat("en-AU", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(Date.UTC(y, m - 1, d)))
}

// ----- synthetic seed ----------------------------------------------------------------------
function seed() {
  const medicines = [
    { id: hex("a1"), revision: 2, kind: "medicine", name: "Synthetica examplol", form: "injection", amount_text: "500 mg", schedule_text: "every 4 weeks", start_date: rel(-283), stop_date: null, notes: "Synthetic note line one\nline two" },
    { id: hex("a2"), revision: 1, kind: "supplement", name: "Vitamin Example D3", form: "capsule", amount_text: "", schedule_text: "", start_date: null, stop_date: null, notes: "" },
    { id: hex("a3"), revision: 3, kind: "medicine", name: "Placebo-statin", form: "tablet", amount_text: "10 mg", schedule_text: "at night", start_date: rel(-700), stop_date: rel(-160), notes: "" },
    { id: hex("a4"), revision: 1, kind: "supplement", name: "Example magnesium", form: "powder", amount_text: "1 scoop", schedule_text: "with lunch", start_date: rel(25), stop_date: null, notes: "" },
    { id: hex("a5"), revision: 1, kind: "medicine", name: '<img src=x onerror="window.__xss=1">Probe', form: "other", amount_text: "<b>2</b>", schedule_text: "", start_date: rel(-10), stop_date: null, notes: '<script>window.__xss=2</script>' },
    { id: hex("a6"), revision: 1, kind: "medicine", name: "Old example", form: "drops", amount_text: "", schedule_text: "", start_date: rel(-1000), stop_date: rel(-400), notes: "" },
  ]
  const doses = {
    [hex("a1")]: [
      { id: hex("c1"), taken_on: rel(-9), time: "08:30", amount_text: "500 mg", note: "" },
      { id: hex("c2"), taken_on: rel(-30), time: null, amount_text: "", note: "Synthetic dose note" },
      { id: hex("c3"), taken_on: rel(-60), time: null, amount_text: "500 mg", note: "" },
      { id: hex("c4"), taken_on: rel(-90), time: null, amount_text: "500 mg", note: "" },
    ],
    [hex("a3")]: [
      { id: hex("c5"), taken_on: rel(-200), time: null, amount_text: "", note: "" },
      { id: hex("c6"), taken_on: rel(-300), time: null, amount_text: "", note: "" },
    ],
    [hex("a6")]: [
      { id: hex("c7"), taken_on: rel(-500), time: null, amount_text: "", note: "" },
    ],
  }
  const journal = [
    { id: hex("e1"), revision: 1, entry_date: rel(0), time: "21:15", text: "Synthetic long note about a walk along the river, written to be longer than eighty characters in total.", tags: ["sleep", "Left knee"] },
    { id: hex("e2"), revision: 1, entry_date: rel(-3), time: null, text: '<img src=x onerror="window.__xss=3">synthetic', tags: [] },
    { id: hex("e3"), revision: 1, entry_date: rel(-45), time: null, text: "Synthetic short note", tags: ["sleep"] },
  ]
  const fixed = [
    { kind: "lab_report", date: rel(-2), time: null, document_id: hex("d1"), title: "Synthetic lipid report", test_count: 12 },
    { kind: "lab_report", date: rel(-40), time: null, document_id: hex("d2"), title: "", test_count: null },
    { kind: "lab_report", date: rel(-40), time: null, document_id: null, title: "", test_count: 2 },
    { kind: "document", date: rel(-50), time: null, document_id: hex("d3"), title: "Synthetic referral letter", category: "referral" },
    { kind: "workout", date: rel(-1), time: "07:10", ref: hex("b1"), name: "Outdoor Run", duration_seconds: 2700 },
    { kind: "workout", date: rel(-3), time: "06:00", ref: hex("b2"), name: "Indoor Walk", duration_seconds: 0 },
    { kind: "workout", date: rel(-3), time: "18:00", ref: hex("b3"), name: "Strength Session", duration_seconds: null },
  ]
  return { medicines, doses, journal, fixed, next: 1 }
}

function dated(item) {
  if (item.start_date && item.start_date > TODAY) return "starts_later"
  if (item.stop_date && item.stop_date < TODAY) return "stopped"
  if (!item.start_date && !item.stop_date) return "no_dates"
  return "current"
}
const order = { current: 0, starts_later: 1, stopped: 2, no_dates: 3 }
// The shapes of src/api/medicines.py (EXT-10).
const ENTRY_FIELDS = ["kind", "name", "form", "amount_text", "schedule_text", "start_date", "stop_date", "notes"]
const DOSE_FIELDS = ["taken_on", "time", "amount_text", "note"]
// medicines.year_before: the same calendar day one year earlier; 29 February becomes 28.
function yearBefore(value) {
  const [y, m, d] = value.split("-").map(Number)
  const date = new Date(Date.UTC(y - 1, m - 1, d))
  if (date.getUTCMonth() !== m - 1) date.setUTCDate(0)
  return date.toISOString().slice(0, 10)
}
// medicines._dose_key, newest first: date, then time (untimed last), then id.
const doseKey = (dose) => [dose.taken_on, dose.time ?? "", dose.id]
const compareKeys = (a, b) => { for (let i = 0; i < 3; i++) { if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1 } return 0 }
const newestFirst = (list) => [...list].sort((a, b) => compareKeys(doseKey(b), doseKey(a)))
const cursorOf = (dose) => `${dose.taken_on}|${dose.time ?? ""}|${dose.id}`
const onlyFields = (body, allowed) => body && typeof body === "object" && !Array.isArray(body) && Object.keys(body).every((key) => allowed.includes(key))

function makeBackend() {
  const state = seed()
  const backend = { state, log: [], override: null, hold: null, pageSize: 200, dosePage: null, served: [], conflictNext: false }
  const newId = () => (state.next++).toString(16).padStart(32, "f")
  const view = (item) => {
    const list = state.doses[item.id] ?? []
    const last = list.map((dose) => dose.taken_on).sort().at(-1) ?? null
    return {
      id: item.id, revision: item.revision,
      ...Object.fromEntries(ENTRY_FIELDS.map((field) => [field, item[field] ?? (field.endsWith("_date") ? null : "")])),
      dated: dated(item), dose_count: list.length, last_dose_on: last, updated_at: "2026-01-01T00:00:00+00:00",
    }
  }
  const doseView = (dose) => ({ id: dose.id, ...Object.fromEntries(DOSE_FIELDS.map((field) => [field, dose[field] ?? (field === "time" ? null : "")])) })
  const entryOk = (body) => onlyFields(body, ENTRY_FIELDS) && ["medicine", "supplement"].includes(body.kind) && typeof body.name === "string" && body.name.trim() && typeof body.form === "string"
  const doseOk = (body) => onlyFields(body, DOSE_FIELDS) && typeof body.taken_on === "string" && body.taken_on <= addDays(TODAY, 1)
  const timelineEvents = () => {
    const events = [...state.fixed]
    for (const item of state.medicines) {
      const common = { medicine_id: item.id, name: item.name, form: item.form, medicine_kind: item.kind }
      if (item.start_date) events.push({ kind: "medicine_start", date: item.start_date, time: null, ...common, amount_text: item.amount_text })
      if (item.stop_date) events.push({ kind: "medicine_stop", date: item.stop_date, time: null, ...common, amount_text: item.amount_text })
      for (const dose of state.doses[item.id] ?? []) events.push({ kind: "medicine_dose", date: dose.taken_on, time: dose.time, dose_id: dose.id, ...common, amount_text: dose.amount_text })
    }
    for (const entry of state.journal) events.push({ kind: "journal", date: entry.entry_date, time: entry.time, entry_id: entry.id, revision: entry.revision, text: entry.text, tags: entry.tags })
    return events.sort((a, b) => (b.date + (b.time ?? "")).localeCompare(a.date + (a.time ?? "")))
  }
  const json = (status, body) => ({ status, body })
  function dispatch(method, url, body) {
    const parts = url.pathname.split("/").filter(Boolean)
    if (parts[1] === "medicines") {
      const [, , id, sub, doseId] = parts
      if (!id && method === "GET") {
        const include = url.searchParams.get("include") ?? "all"
        if (!["all", "current", "current_and_stopped_12m"].includes(include)) return json(422, { detail: "Use include=all, current or current_and_stopped_12m" })
        const earliest = yearBefore(TODAY)
        const list = state.medicines.map(view)
          .sort((a, b) => order[a.dated] - order[b.dated] || a.name.localeCompare(b.name))
          .filter((entry) => include === "all" || entry.dated !== "stopped" || (include === "current_and_stopped_12m" && entry.stop_date >= earliest))
        return json(200, { schema_version: 1, today: TODAY, medicines: list })
      }
      if (!id && method === "POST") {
        if (!entryOk(body)) return json(422, { detail: "Send only the fields of a medicine entry" })
        const item = { id: newId(), revision: 1, ...body }
        state.medicines.push(item)
        return json(201, view(item))
      }
      const item = state.medicines.find((entry) => entry.id === id)
      if (!item) return json(404, { detail: "Not found" })
      if (!sub && method === "PUT") {
        if (!body || typeof body !== "object" || !("revision" in body)) return json(422, { detail: "Send the entry's fields and the revision you last read" })
        const { revision, ...fields } = body
        if (!entryOk(fields)) return json(422, { detail: "Send only the fields of a medicine entry" })
        if (backend.conflictNext || revision !== item.revision) {
          backend.conflictNext = false
          return json(409, { detail: "Changed elsewhere", code: "revision_conflict" })
        }
        Object.assign(item, fields, { revision: item.revision + 1 })
        return json(200, view(item))
      }
      if (!sub && method === "DELETE") {
        if (!/^[1-9][0-9]{0,9}$/.test(url.searchParams.get("revision") ?? "")) return json(422, { detail: "Send the revision you last read" })
        if (Number(url.searchParams.get("revision")) !== item.revision) return json(409, { detail: "Changed elsewhere", code: "revision_conflict" })
        state.medicines = state.medicines.filter((entry) => entry !== item)
        delete state.doses[id]
        return { status: 204 }
      }
      if (sub === "doses") {
        const list = (state.doses[id] ??= [])
        if (!doseId && method === "GET") {
          const rawLimit = url.searchParams.get("limit") ?? "50"
          const limit = Number(rawLimit)
          if (!/^[0-9]{1,3}$/.test(rawLimit) || limit < 1 || limit > 200) return json(422, { detail: "Use a page size from 1 to 200" })
          const before = url.searchParams.get("before") || null
          if (before !== null && !/^\d{4}-\d{2}-\d{2}\|(\d{2}:\d{2})?\|[0-9a-f]{32}$/.test(before)) return json(422, { detail: "Use the next_before value of the previous page" })
          // backend.dosePage stands in for a long history: pages smaller than the asked limit.
          const size = Math.min(limit, backend.dosePage ?? limit)
          let sorted = newestFirst(list)
          if (before !== null) {
            const [day, time, doseId] = before.split("|")
            sorted = sorted.filter((dose) => compareKeys(doseKey(dose), [day, time, doseId]) < 0)
          }
          const page = sorted.slice(0, size)
          const next = sorted.length > size ? cursorOf(page.at(-1)) : null
          if (next) backend.served.push(next)
          return json(200, { doses: page.map(doseView), next_before: next })
        }
        if (!doseId && method === "POST") {
          if (!doseOk(body)) return json(422, { detail: "Send only the fields of a dose" })
          const dose = { id: newId(), ...body }
          list.push(dose)
          return json(201, doseView(dose))
        }
        const dose = list.find((entry) => entry.id === doseId)
        if (!dose) return json(404, { detail: "Not found" })
        if (method === "PUT") {
          if (!doseOk(body)) return json(422, { detail: "Send only the fields of a dose" })
          Object.assign(dose, body)
          return json(200, doseView(dose))
        }
        if (method === "DELETE") { state.doses[id] = list.filter((entry) => entry !== dose); return { status: 204 } }
      }
    }
    if (parts[1] === "timeline" && method === "GET") {
      const first = url.searchParams.get("first")
      const last = url.searchParams.get("last")
      const kinds = url.searchParams.get("kinds")?.split(",") ?? null
      const all = timelineEvents().filter((event) => event.date >= first && event.date <= last && (!kinds || kinds.includes(event.kind)))
      const start = Number((url.searchParams.get("before") ?? "after:0").split(":")[1])
      const page = all.slice(start, start + backend.pageSize)
      const next = start + backend.pageSize < all.length ? `after:${start + backend.pageSize}` : null
      return json(200, { schema_version: 1, zone: url.searchParams.get("timezone"), first, last, events: page, next_before: next })
    }
    if (parts[1] === "journal") {
      const [, , id] = parts
      if (id === "tags" && method === "GET") {
        const counts = new Map()
        for (const entry of state.journal) for (const tag of entry.tags) counts.set(tag, (counts.get(tag) ?? 0) + 1)
        return json(200, { tags: [...counts].map(([tag, count]) => ({ tag, count })) })
      }
      if (!id && method === "POST") {
        const entry = { id: newId(), revision: 1, ...body }
        state.journal.push(entry)
        return json(201, { ...entry, updated_at: "2026-01-01T00:00:00Z" })
      }
      const entry = state.journal.find((item) => item.id === id)
      if (!entry) return json(404, { detail: "Not found" })
      if (method === "PUT") {
        if (backend.conflictNext || body.revision !== entry.revision) {
          backend.conflictNext = false
          return json(409, { detail: "Changed elsewhere", code: "revision_conflict" })
        }
        const { revision, ...fields } = body
        Object.assign(entry, fields, { revision: entry.revision + 1 })
        return json(200, entry)
      }
      if (method === "DELETE") {
        state.journal = state.journal.filter((item) => item !== entry)
        return { status: 204 }
      }
    }
    return json(404, { detail: "Not found" })
  }
  backend.handle = async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    const raw = request.postData()
    let body = null
    if (raw) { try { body = JSON.parse(raw) } catch { body = "not json" } }
    const headers = await request.allHeaders()
    backend.log.push({ method, path: url.pathname, query: url.search, body, contentType: headers["content-type"] ?? null, cookie: headers.cookie ?? null })
    if (backend.hold && backend.hold.match(url, method)) await backend.hold.promise
    let answer = backend.override?.(url, method) ?? null
    if (!answer) answer = dispatch(method, url, body)
    try {
      if (answer.abort) return await route.abort("failed")
      if (answer.status === 204) return await route.fulfill({ status: 204, body: "" })
      return await route.fulfill({ status: answer.status, contentType: "application/json", headers: { "cache-control": "no-store" }, body: JSON.stringify(answer.body) })
    } catch { return undefined }
  }
  return backend
}

// ----- sessions ------------------------------------------------------------------------------
async function session({ width = 1280, height = 900, scheme = "light" } = {}) {
  const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme, locale: "en-AU", timezoneId: ZONE, serviceWorkers: "block" })
  const backend = makeBackend()
  const log = { console: [], pageErrors: [], external: [], resources: [] }
  await context.route("**/*", async (route) => {
    const url = new URL(route.request().url())
    if (url.origin === base.origin && url.pathname.startsWith("/v1/")) return backend.handle(route)
    if (url.origin === base.origin) {
      log.resources.push(route.request().url())
      return route.continue()
    }
    log.external.push(route.request().url())
    return route.abort()
  })
  const page = await context.newPage()
  page.on("console", (message) => {
    if (message.type() === "error") log.console.push({ text: message.text(), url: message.location()?.url ?? "" })
  })
  page.on("pageerror", (error) => log.pageErrors.push(String(error)))
  return { context, page, backend, log }
}

async function waitFor(predicate, timeout = 8000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (await predicate()) return true
    await sleep(50)
  }
  return false
}

const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
const focusedId = (page) => page.evaluate(() => {
  const node = document.activeElement
  if (!node) return null
  if (node.id?.startsWith("medicine-") && node.id.endsWith("-name")) return "medicine-name"
  if (node.matches?.('input[type="radio"][name="kind"]')) return "kind"
  return node.id || node.className || node.tagName
})
const textOf = (page, selector) => page.evaluate((s) => document.querySelector(s)?.textContent.trim() ?? null, selector)
const shownOf = (page, selector) => page.evaluate((s) => {
  const node = document.querySelector(s)
  return Boolean(node) && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden"
}, selector)

// Every text node and screen-reader label on the page, for the banned-word scan.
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
    return parts.filter((part) => !part.includes("Synthetic") && !part.includes("synthetic"))
  })
}

function finish(s, extra = {}) {
  return { console: s.log.console, pageErrors: s.log.pageErrors, external: s.log.external, ...extra }
}

async function xss(page) {
  return page.evaluate(() => window.__xss ?? null)
}

async function shot(page, name) {
  if (!config.shots) return
  await page.screenshot({ path: join(config.shots, name + ".png"), fullPage: true, style: ".health-skip-link{display:none!important}" })
}

async function cardFacts(page) {
  return page.evaluate(() => {
    const out = {}
    for (const card of document.querySelectorAll(".med-card")) {
      const short = card.id.replace("medicine-", "").replace(/^0+/, "").replace(/^a/, "m")
      out[short] = {
        name: card.querySelector(".med-card-name").textContent,
        sub: card.querySelector(".med-card-sub").textContent,
        dates: card.querySelector(".med-dates").textContent,
        fields: [...card.querySelectorAll(".med-field")].map((row) => [row.querySelector("dt").textContent, row.querySelector("dd").textContent, row.querySelector("dd").classList.contains("med-missing")]),
        doses: card.querySelector(".med-dose-count").textContent,
      }
    }
    return out
  })
}

const medicineUrl = () => `${base.origin}/medicines`
async function openMedicines(s, hash = "") {
  await s.page.goto(medicineUrl() + hash)
  await s.page.waitForSelector(".med-card, #med-empty:not([hidden]), #page-retry:not([hidden])", { timeout: 15000 })
}

const scenarios = {
  async medicines_view({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    let release
    backend.hold = { match: (url, method) => url.pathname === "/v1/medicines" && method === "GET", promise: new Promise((resolve) => { release = resolve }) }
    page.goto(medicineUrl()).catch(() => {})
    await page.waitForSelector("#page-status", { timeout: 15000 })
    await sleep(300)
    const loading = await textOf(page, "#page-status")
    backend.hold = null
    release()
    await page.waitForSelector(".med-card", { timeout: 15000 })
    const result = {
      loading,
      theme: await page.evaluate(() => document.documentElement.dataset.theme),
      notice: await textOf(page, "#med-notice"),
      overflow: await overflow(page),
      groups: await page.evaluate(() => [...document.querySelectorAll(".med-group-title, .med-group-summary")].map((node) => node.textContent.replace(/\s+/g, " ").trim())),
      collapsedOpen: await page.evaluate(() => [...document.querySelectorAll("details.med-group")].map((node) => node.open)),
      cards: await cardFacts(page),
      imagesInMain: await page.evaluate(() => document.querySelectorAll("main img, main script, main b").length),
      listQuery: backend.log.find((entry) => entry.path === "/v1/medicines" && entry.method === "GET")?.query ?? null,
    }
    await shot(page, `medicines-${width}-${scheme}`)
    const m1 = "#medicine-" + hex("a1")
    result.narrow = {
      toggleShown: await shownOf(page, m1 + " .med-card-toggle"),
      moreShownBefore: await shownOf(page, m1 + " .med-card-more"),
    }
    if (width === 320) {
      await page.click(m1 + " .med-card-toggle")
      result.narrow.moreShownAfter = await shownOf(page, m1 + " .med-card-more")
      result.narrow.expanded = await page.getAttribute(m1 + " .med-card-toggle", "aria-expanded")
      result.narrow.actionsFullWidth = await page.evaluate((sel) => {
        const card = document.querySelector(sel).getBoundingClientRect()
        return [...document.querySelectorAll(sel + " .med-actions button")].every((button) => button.getBoundingClientRect().width > card.width * 0.7)
      }, m1)
      result.overflow = Math.max(result.overflow, await overflow(page))
    }
    await page.click("#add-medicine")
    await sleep(200)
    result.dialog = await page.evaluate(() => {
      const dialog = document.getElementById("editor")
      const rect = dialog.getBoundingClientRect()
      const shown = (node) => node.getClientRects().length > 0
      return {
        open: dialog.open,
        focused: document.activeElement?.id,
        rect: { left: rect.left, right: rect.right },
        selectShown: shown(document.getElementById("kind-select")),
        segmentsShown: shown(document.getElementById("kind-group")),
        overflow: dialog.scrollWidth - dialog.clientWidth,
      }
    })
    await shot(page, `medicines-editor-${width}-${scheme}`)
    result.texts = await pageTexts(page)
    await page.keyboard.press("Escape")
    await sleep(150)
    result.dialog.closedByEscape = !(await page.evaluate(() => document.getElementById("editor").open))
    result.dialog.focusAfter = await focusedId(page)
    return finish(s, { ...result, xss: await xss(page) })
  },

  async medicines_crud() {
    const s = await session()
    const { page, backend } = s
    await openMedicines(s)
    const result = {}
    const posts = () => backend.log.filter((entry) => entry.method === "POST").length
    const puts = () => backend.log.filter((entry) => entry.method === "PUT").length
    // Add with nothing filled in.
    await page.click("#add-medicine")
    await page.click("#editor-save")
    result.emptySubmit = {
      errors: { kind: await textOf(page, "#kind-field-error"), name: await textOf(page, "#name-field-error"), form: await textOf(page, "#form-field-error") },
      focused: await focusedId(page),
      posts: posts(),
    }
    // A complete entry.
    await page.check('input[name="kind"][value="medicine"]')
    await page.fill("#med-name", "Synthetic tablet A")
    await page.check('input[name="form"][value="tablet"]')
    await page.fill("#med-amount", "5 mg")
    await page.fill("#med-schedule", "each morning")
    await page.fill("#med-start", rel(-40))
    await page.fill("#med-notes", "Synthetic note")
    await page.click("#editor-save")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("editor").open)))
    await sleep(200)
    const post = backend.log.filter((entry) => entry.method === "POST").at(-1)
    result.created = {
      body: post.body, contentType: post.contentType, start: rel(-40),
      dialogOpen: await page.evaluate(() => document.getElementById("editor").open),
      focused: await focusedId(page),
      status: await textOf(page, "#page-status"),
    }
    const createdId = backend.state.medicines.at(-1).id
    const created = "#medicine-" + createdId
    // Stop date before the start date: refused before sending.
    await page.click(`${created} .med-actions button:has-text("Edit")`)
    await page.fill("#med-stop", rel(-50))
    await page.click("#editor-save")
    result.stopBeforeStart = { error: await textOf(page, "#stop-field-error"), puts: puts() }
    await page.fill("#med-stop", "")
    await page.fill("#med-schedule", "each evening")
    await page.click("#editor-save")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("editor").open)))
    result.edited = { body: backend.log.filter((entry) => entry.method === "PUT").at(-1).body }
    // A save that meets a newer revision.
    backend.conflictNext = true
    await page.click(`${created} .med-actions button:has-text("Edit")`)
    await page.fill("#med-notes", "Synthetic note changed")
    await page.click("#editor-save")
    await page.waitForSelector("#editor-reload:not([hidden])")
    result.conflict = { error: await textOf(page, "#editor-error"), reloadShown: await shownOf(page, "#editor-reload") }
    await page.click("#editor-reload")
    await sleep(300)
    result.conflict.afterReload = { dialogOpen: await page.evaluate(() => document.getElementById("editor").open) }
    // Log a dose: the amount starts empty; Copy listed amount copies the entry's own text.
    const m1 = "#medicine-" + hex("a1")
    await page.click(`${m1} .med-actions button:has-text("Log a dose")`)
    result.dose = {
      amountAtOpen: await page.inputValue("#dose-amount"),
      copyShown: await shownOf(page, "#dose-copy"),
      today: TODAY,
    }
    await page.click("#dose-copy")
    result.dose.afterCopy = await page.inputValue("#dose-amount")
    await page.click("#dose-save")
    result.dose.missingDate = await textOf(page, "#dose-date-field-error")
    await page.click("#dose-today")
    result.dose.dateAfterToday = await page.inputValue("#dose-date")
    await page.click("#dose-save")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("dose-editor").open)))
    await sleep(200)
    const dosePost = backend.log.filter((entry) => entry.method === "POST").at(-1)
    result.dose.body = dosePost.body
    result.dose.contentType = dosePost.contentType
    result.dose.countAfter = await textOf(page, `${m1} .med-dose-count`)
    // An entry without a listed amount offers nothing to copy.
    await page.click("#group-no_dates > summary")
    await page.click(`#medicine-${hex("a2")} .med-actions button:has-text("Log a dose")`)
    result.noListedAmount = { copyShown: await shownOf(page, "#dose-copy") }
    await page.click("#dose-cancel")
    // The dose list, two doses a page (the real cursor format).
    backend.dosePage = 2
    const doseCount = () => page.locator(`${m1} .med-dose`).count()
    await page.click(`${m1} .med-actions button:has-text("Doses")`)
    await page.waitForSelector(`${m1} .med-dose`)
    result.doses = {
      expanded: await page.getAttribute(`${m1} .med-actions button:has-text("Doses")`, "aria-expanded"),
      count: await doseCount(),
      first: await textOf(page, `${m1} .med-dose .med-dose-when`),
      todayText: shortDate(TODAY),
      counts: [await doseCount()],
    }
    // Earlier doses that cannot be loaded leave the shown doses and the button in place.
    backend.override = (url, method) => (url.pathname.endsWith("/doses") && method === "GET" ? { abort: true } : null)
    await page.click(`${m1} .med-doses-more`)
    await waitFor(async () => (await textOf(page, `${m1} .med-doses-status`))?.startsWith("Doses could not"))
    result.doses.earlierFailed = {
      count: await doseCount(),
      moreShown: await shownOf(page, `${m1} .med-doses-more`),
      status: await textOf(page, `${m1} .med-doses-status`),
    }
    backend.override = null
    await page.click(`${m1} .med-doses-more`)
    await waitFor(async () => (await doseCount()) === 4)
    result.doses.counts.push(await doseCount())
    result.doses.focusedAfterMore = await page.evaluate(() => document.activeElement?.id ?? "")
    await page.click(`${m1} .med-doses-more`)
    await waitFor(async () => (await doseCount()) === 5)
    result.doses.counts.push(await doseCount())
    result.doses.moreAtEnd = await shownOf(page, `${m1} .med-doses-more`)
    result.doses.order = await page.evaluate((sel) => [...document.querySelectorAll(sel + " .med-dose-when")].map((node) => node.id.replace("dose-", "")), m1)
    result.doses.expectedOrder = newestFirst(backend.state.doses[hex("a1")]).map((dose) => dose.id)
    result.doses.queries = backend.log
      .filter((entry) => entry.method === "GET" && entry.path.endsWith("/doses"))
      .map((entry) => { const query = new URLSearchParams(entry.query); return { limit: query.get("limit"), before: query.get("before") } })
    result.doses.cursorsServed = [...backend.served]
    backend.dosePage = null
    await page.click(`${m1} .med-dose button:has-text("Delete")`)
    result.deletedDose = { title: await textOf(page, "#confirm-title"), detail: await textOf(page, "#confirm-detail") }
    await page.click("#confirm-delete")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("confirm").open)))
    await sleep(300)
    result.deletedDose.method = backend.log.filter((entry) => entry.path.includes("/doses/")).at(-1)?.method
    result.deletedDose.countAfter = await textOf(page, `${m1} .med-dose-count`)
    // Delete an entry with its doses (in the collapsed Stopped group).
    const m3 = "#medicine-" + hex("a3")
    await page.click("#group-stopped > summary")
    await page.click(`${m3} .med-actions button:has-text("Delete")`)
    result.deletedMedicine = {
      title: await textOf(page, "#confirm-title"),
      detail: await textOf(page, "#confirm-detail"),
      focusedAtOpen: await focusedId(page),
    }
    await page.click("#confirm-delete")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("confirm").open)))
    await sleep(300)
    const removal = backend.log.filter((entry) => entry.method === "DELETE").at(-1)
    result.deletedMedicine.query = removal.query
    result.deletedMedicine.cardGone = (await page.locator(m3).count()) === 0
    result.deletedMedicine.focused = await focusedId(page)
    result.deletedMedicine.status = await textOf(page, "#page-status")
    // A link from the Timeline opens a collapsed group and focuses the entry.
    await page.goto("about:blank")
    await openMedicines(s, "#medicine-" + hex("a4"))
    await sleep(300)
    result.hash = {
      open: await page.evaluate(() => document.getElementById("group-starts_later")?.open ?? false),
      focused: await page.evaluate(() => document.activeElement?.id ?? ""),
    }
    result.texts = await pageTexts(page)
    return finish(s, { ...result, xss: await xss(page) })
  },

  async medicines_states({ width }) {
    const s = await session({ width })
    const { page, backend } = s
    const result = {}
    const facts = async () => ({
      text: await textOf(page, "#med-empty"),
      cards: await page.locator(".med-card").count(),
      status: await textOf(page, "#page-status"),
      error: await textOf(page, "#page-error"),
      errorShown: await shownOf(page, "#page-error"),
      retry: await shownOf(page, "#page-retry"),
      notice: (await textOf(page, ".storage-notice")) ?? "",
      overflow: await overflow(page),
    })
    const listOnly = (answer) => (url, method) => (url.pathname === "/v1/medicines" && method === "GET" ? answer : null)
    backend.override = listOnly({ status: 200, body: { schema_version: 1, today: TODAY, medicines: [] } })
    await openMedicines(s)
    result.empty = await facts()
    await shot(page, `medicines-empty-${width}`)
    backend.override = listOnly({ status: 503, body: { detail: "Local storage unavailable" } })
    await openMedicines(s)
    result.unreadable = await facts()
    backend.override = listOnly({ status: 503, body: { detail: "Local storage unavailable", storage: "starting" } })
    await openMedicines(s)
    await sleep(200)
    result.storage = await facts()
    await shot(page, `medicines-storage-${width}`)
    backend.override = listOnly({ abort: true })
    await openMedicines(s)
    result.offline = await facts()
    backend.override = listOnly({ status: 503, body: { detail: "Local storage unavailable", storage: "starting" } })
    await openMedicines(s)
    backend.override = null
    await page.click("#page-retry")
    await page.waitForSelector(".med-card")
    await sleep(200)
    result.recovered = await facts()
    return finish(s, { ...result, xss: await xss(page) })
  },

  async print({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    const listRequests = () => backend.log.filter((entry) => entry.path === "/v1/medicines" && entry.method === "GET")
    const facts = async () => page.evaluate(() => ({
      groups: [...document.querySelectorAll(".med-print-group h2")].map((node) => node.textContent),
      columns: [...(document.querySelector(".med-print-table thead tr")?.children ?? [])].map((node) => node.textContent),
      text: document.getElementById("print-tables").textContent,
      printDisabled: document.getElementById("print-button").disabled,
    }))
    // The header before the list arrives: hidden and empty, never an undated variant.
    let release
    backend.hold = { match: (url, method) => url.pathname === "/v1/medicines" && method === "GET", promise: new Promise((resolve) => { release = resolve }) }
    page.goto(`${base.origin}/medicines/print`).catch(() => {})
    await page.waitForSelector("#print-header", { state: "attached", timeout: 15000 })
    await sleep(300)
    const headerBefore = await page.evaluate(() => ({ hidden: document.getElementById("print-header").hidden, text: document.getElementById("print-header").textContent }))
    backend.hold = null
    release()
    await page.waitForSelector(".med-print-table")
    const result = {
      headerBefore,
      header: await textOf(page, "#print-header"),
      todayText: shortDate(TODAY),
      ...(await facts()),
      overflow: await overflow(page),
    }
    await shot(page, `print-${width}-${scheme}`)
    const beforeNotes = listRequests().length
    await page.check("#include-notes")
    result.withNotes = { ...(await facts()), requests: listRequests().length - beforeNotes }
    // Switching Include reads the list again; until it arrives nothing can be printed.
    let releaseSwitch
    backend.hold = { match: (url) => url.pathname === "/v1/medicines" && url.searchParams.get("include") === "current_and_stopped_12m", promise: new Promise((resolve) => { releaseSwitch = resolve }) }
    await page.check('input[name="include"][value="current_and_stopped_12m"]')
    await sleep(300)
    result.switching = {
      printDisabled: await page.evaluate(() => document.getElementById("print-button").disabled),
      tables: await page.locator(".med-print-table").count(),
      status: await textOf(page, "#page-status"),
    }
    backend.hold = null
    releaseSwitch()
    await waitFor(async () => (await facts()).groups.includes("Stopped in the last 12 months"))
    result.stopped = { ...(await facts()), url: page.url() }
    await shot(page, `print-stopped-${width}-${scheme}`)
    result.overflow = Math.max(result.overflow, await overflow(page))
    await page.goto(`${base.origin}/medicines/print?include=current_and_stopped_12m`)
    await page.waitForSelector(".med-print-table")
    result.fromQuery = await page.evaluate(() => document.querySelector('input[name="include"]:checked').value)
    result.queries = listRequests().map((entry) => entry.query)
    await page.emulateMedia({ media: "print" })
    result.printMedia = await page.evaluate(() => {
      const cell = document.querySelector(".med-print-table td")
      return {
        controlsShown: document.getElementById("print-controls").getClientRects().length > 0,
        statusShown: document.getElementById("page-status").getClientRects().length > 0,
        cellColour: getComputedStyle(cell).color,
        cellBackground: getComputedStyle(cell).backgroundColor,
      }
    })
    const pdf = await page.pdf({ format: "A4" })
    result.printMedia.pdfBytes = pdf.length
    await page.emulateMedia({ media: "screen" })
    result.resources = s.log.resources
    result.texts = await pageTexts(page)
    // Nothing to list, then a list that cannot be read.
    const listOnly = (answer) => (url, method) => (url.pathname === "/v1/medicines" && method === "GET" ? answer : null)
    backend.override = listOnly({ status: 200, body: { schema_version: 1, today: TODAY, medicines: [] } })
    await page.goto(`${base.origin}/medicines/print`)
    await page.waitForSelector("#print-empty:not([hidden])")
    result.empty = {
      text: await textOf(page, "#print-empty"),
      shown: await shownOf(page, "#print-empty"),
      tables: await page.locator(".med-print-table").count(),
      printDisabled: await page.evaluate(() => document.getElementById("print-button").disabled),
    }
    result.texts.push(...(await pageTexts(page)))
    backend.override = listOnly({ abort: true })
    await page.goto(`${base.origin}/medicines/print`)
    await page.waitForSelector("#page-retry:not([hidden])")
    result.failed = {
      error: await textOf(page, "#page-error"),
      retry: await shownOf(page, "#page-retry"),
      printDisabled: await page.evaluate(() => document.getElementById("print-button").disabled),
      tables: await page.locator(".med-print-table").count(),
    }
    result.overflow = Math.max(result.overflow, await overflow(page))
    backend.override = null
    return finish(s, { ...result, xss: await xss(page) })
  },

  async timeline_view({ width, scheme }) {
    const s = await session({ width, scheme })
    const { page, backend } = s
    await page.goto(`${base.origin}/timeline`)
    await page.waitForSelector(".tl-event")
    await sleep(200)
    const request = backend.log.find((entry) => entry.path === "/v1/timeline")
    const params = new URLSearchParams(request.query)
    const result = {
      rel: { "0": rel(0), "-89": rel(-89) },
      firstRequest: { timezone: params.get("timezone"), first: params.get("first"), last: params.get("last"), kinds: params.get("kinds") },
      theme: await page.evaluate(() => document.documentElement.dataset.theme),
      overflow: await overflow(page),
      days: await page.evaluate(() => [...document.querySelectorAll(".tl-day-title")].map((node) => node.id.replace("day-", ""))),
      mainText: await page.evaluate(() => document.querySelector("main").innerText),
      titles: await page.evaluate(() => [...document.querySelectorAll(".tl-event-title")].map((node) => node.textContent)),
      noteTags: await page.evaluate(() => [...document.querySelectorAll('.tl-event[data-kind="journal"]')][0] ? [...[...document.querySelectorAll('.tl-event[data-kind="journal"]')][0].querySelectorAll(".tl-tag")].map((node) => node.textContent) : []),
      composerOpen: await page.evaluate(() => document.getElementById("composer").open),
      journalNote: await textOf(page, ".tl-privacy"),
      chips: await page.evaluate(() => {
        const scroller = document.querySelector(".tl-chip-scroll")
        const rect = scroller.getBoundingClientRect()
        return { scrolls: scroller.scrollWidth > scroller.clientWidth, insideViewport: rect.right <= innerWidth + 0.5 }
      }),
    }
    await shot(page, `timeline-${width}-${scheme}`)
    const detail = async (selector) => {
      await page.click(`${selector} .tl-event-toggle`)
      return page.evaluate((sel) => {
        const node = document.querySelector(sel + " .tl-event-detail")
        return {
          lines: [...node.querySelectorAll(".tl-detail-line")].map((line) => line.textContent),
          links: [...node.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("href")]),
        }
      }, selector)
    }
    const nth = async (kind, predicate) => page.evaluate(([k, p]) => {
      const items = [...document.querySelectorAll(`.tl-event[data-kind="${k}"]`)]
      const index = items.findIndex((item) => item.querySelector(".tl-event-title").textContent.includes(p))
      items.forEach((item, i) => item.dataset.probe = i === index ? "1" : "")
      return index
    }, [kind, predicate])
    await nth("medicine_dose", "Synthetica")
    result.doseDetail = await detail('.tl-event[data-kind="medicine_dose"][data-probe="1"]')
    await nth("lab_report", "Synthetic lipid")
    result.labDetail = await detail('.tl-event[data-kind="lab_report"][data-probe="1"]')
    await nth("lab_report", "Lab report")
    result.untitledLab = await detail('.tl-event[data-kind="lab_report"][data-probe="1"]')
    await nth("workout", "Outdoor")
    result.workoutDetail = await detail('.tl-event[data-kind="workout"][data-probe="1"]')
    await nth("workout", "Indoor")
    result.zeroDetail = await detail('.tl-event[data-kind="workout"][data-probe="1"]')
    await nth("workout", "Strength")
    result.missingDetail = await detail('.tl-event[data-kind="workout"][data-probe="1"]')
    await page.click("#hide-notes")
    result.missingTitle = { classes: await page.evaluate(() => [...document.querySelectorAll('.tl-event[data-kind="journal"] .tl-event-title')].map((node) => node.className).join(" ")) }
    await page.click("#hide-notes")
    result.imagesInMain = await page.evaluate(() => document.querySelectorAll("main img, main script").length)
    result.overflow = Math.max(result.overflow, await overflow(page))
    await shot(page, `timeline-open-${width}-${scheme}`)
    result.texts = await pageTexts(page)
    return finish(s, { ...result, xss: await xss(page) })
  },

  async timeline_actions() {
    const s = await session()
    const { page, backend } = s
    await page.goto(`${base.origin}/timeline`)
    await page.waitForSelector(".tl-event")
    const lastTimeline = () => new URLSearchParams(backend.log.filter((entry) => entry.path === "/v1/timeline").at(-1).query)
    const settle = async () => { await sleep(250) }
    const result = { rel: { "0": rel(0), "-29": rel(-29), "-364": rel(-364), "-200": rel(-200), "-100": rel(-100) } }
    const chip = (label) => page.click(`#kind-chips .tl-chip:has-text("${label}")`)
    await chip("Results"); await settle()
    result.results = {
      kinds: lastTimeline().get("kinds"),
      pressed: await page.evaluate(() => [...document.querySelectorAll('#kind-chips [aria-pressed="true"]')].map((node) => node.textContent)),
      kindsShown: await page.evaluate(() => [...new Set([...document.querySelectorAll(".tl-event")].map((node) => node.dataset.kind))]),
      status: await textOf(page, "#timeline-status"),
    }
    await chip("Medicines"); await settle()
    result.medicines = { kinds: lastTimeline().get("kinds") }
    await chip("Journal"); await settle()
    result.journal = { kinds: lastTimeline().get("kinds") }
    await page.click('#range-chips .tl-chip:has-text("30 days")'); await settle()
    result.thirty = { first: lastTimeline().get("first"), last: lastTimeline().get("last") }
    await chip("Documents"); await settle()
    result.emptyDocuments = { text: await textOf(page, "#timeline-empty"), days: await page.locator(".tl-day").count() }
    await chip("All"); await settle()
    await page.click('#range-chips .tl-chip:has-text("1 year")'); await settle()
    result.year = { first: lastTimeline().get("first"), last: lastTimeline().get("last") }
    // Custom periods.
    const before = backend.log.filter((entry) => entry.path === "/v1/timeline").length
    await page.click('#range-chips .tl-chip:has-text("Custom")')
    await page.fill("#range-first", rel(-400))
    await page.fill("#range-last", rel(0))
    await page.click("#range-apply")
    const tooLong = await textOf(page, "#range-field-error")
    await page.fill("#range-first", rel(-10))
    await page.fill("#range-last", rel(-20))
    await page.click("#range-apply")
    const reversed = await textOf(page, "#range-field-error")
    const refusedRequests = backend.log.filter((entry) => entry.path === "/v1/timeline").length - before
    await page.fill("#range-first", rel(-200))
    await page.fill("#range-last", rel(-100))
    await page.click("#range-apply"); await settle()
    result.custom = { tooLong, reversed, refusedRequests, applied: { first: lastTimeline().get("first"), last: lastTimeline().get("last") } }
    await page.click('#range-chips .tl-chip:has-text("90 days")'); await settle()
    // Composer.
    await page.click("#composer-save")
    const emptyError = await textOf(page, "#note-text-field-error")
    await page.fill("#note-time", "07:45")
    await page.fill("#note-text", "Synthetic composer note")
    await page.fill("#note-tag", "walk"); await page.press("#note-tag", "Enter")
    await page.fill("#note-tag", "Left knee"); await page.click("#note-tag-add")
    await page.fill("#note-tag", "WALK"); await page.press("#note-tag", "Enter")
    const duplicate = await textOf(page, "#note-tag-field-error")
    await page.fill("#note-tag", "semi;colon"); await page.press("#note-tag", "Enter")
    const badTag = await textOf(page, "#note-tag-field-error")
    await page.fill("#note-tag", "evening")
    const suggestions = await page.evaluate(() => [...document.querySelectorAll("#tag-suggestions option")].map((node) => node.value).sort())
    await page.click("#composer-save")
    await waitFor(async () => (await textOf(page, "#composer-status"))?.startsWith("Note saved"))
    await settle()
    result.composer = {
      emptyError, duplicate, badTag, suggestions,
      body: backend.log.filter((entry) => entry.method === "POST" && entry.path === "/v1/journal").at(-1)?.body,
      status: await textOf(page, "#composer-status"),
      cleared: (await page.inputValue("#note-text")) === "" && (await page.locator("#note-tags li").count()) === 0,
      titlesAfter: await page.evaluate(() => [...document.querySelectorAll(".tl-event-title")].map((node) => node.textContent)),
    }
    // Hide note text.
    await page.click("#hide-notes")
    result.hidden = {
      pressed: await page.getAttribute("#hide-notes", "aria-pressed"),
      label: await textOf(page, "#hide-notes"),
      noteTextShown: (await page.evaluate(() => document.querySelector("main").innerText)).includes("Synthetic composer note"),
      titles: await page.evaluate(() => [...document.querySelectorAll(".tl-event-title")].map((node) => node.textContent)),
    }
    await page.click("#hide-notes")
    result.hidden.afterUnhide = (await page.evaluate(() => document.querySelector("main").innerText)).includes("Synthetic composer note")
    // Edit the short note (e3 is 45 days ago, inside 90 days).
    const noteItem = (value) => page.locator('.tl-event[data-kind="journal"]').filter({ has: page.locator(".tl-event-title", { hasText: new RegExp("^" + value + "$") }) })
    await noteItem("Synthetic short note").locator(".tl-event-toggle").click()
    await noteItem("Synthetic short note").locator('button:has-text("Edit note")').click()
    await page.fill("#edit-text", "Synthetic edited note")
    await page.click("#note-editor-save")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("note-editor").open)))
    await settle()
    result.edited = {
      body: backend.log.filter((entry) => entry.method === "PUT").at(-1).body,
      focusedKey: await page.evaluate(() => document.activeElement?.dataset?.key ?? ""),
    }
    // A conflicting edit.
    const edited = () => noteItem("Synthetic edited note")
    backend.conflictNext = true
    await edited().locator('button:has-text("Edit note")').click()
    await page.fill("#edit-text", "Synthetic edited again")
    await page.click("#note-editor-save")
    await page.waitForSelector("#note-editor-reload:not([hidden])")
    result.conflict = { error: await textOf(page, "#note-editor-error") }
    await page.click("#note-editor-cancel")
    // Delete it.
    await edited().locator('button:has-text("Delete note")').click()
    await page.click("#note-confirm-delete")
    await waitFor(async () => !(await page.evaluate(() => document.getElementById("note-confirm").open)))
    await settle()
    result.deleted = {
      query: backend.log.filter((entry) => entry.method === "DELETE").at(-1).query,
      gone: (await edited().count()) === 0,
      status: await textOf(page, "#timeline-status"),
      focused: await page.evaluate(() => {
        const node = document.activeElement
        if (node?.classList.contains("tl-day-title")) return "day"
        if (node?.id === "timeline-empty") return "empty"
        if (node?.id === "page-title") return "title"
        return node?.id || node?.tagName
      }),
    }
    // Paging.
    backend.pageSize = 5
    await chip("Workouts"); await settle()
    await chip("All"); await settle()
    const countBefore = await page.locator(".tl-event").count()
    const moreShown = await shownOf(page, "#timeline-more")
    await page.click("#timeline-more"); await settle()
    result.paging = {
      moreShown, countBefore,
      before: lastTimeline().get("before"),
      countAfter: await page.locator(".tl-event").count(),
      focusedEvent: await page.evaluate(() => document.activeElement?.classList.contains("tl-event-toggle") ?? false),
    }
    result.texts = await pageTexts(page)
    return finish(s, { ...result, xss: await xss(page) })
  },

  async timeline_states({ width }) {
    const s = await session({ width })
    const { page, backend } = s
    const result = {}
    const facts = async () => ({
      text: await textOf(page, "#timeline-empty"),
      days: await page.locator(".tl-day").count(),
      status: (await textOf(page, "#timeline-status")) ?? "",
      error: await textOf(page, "#timeline-error"),
      errorShown: await shownOf(page, "#timeline-error"),
      notice: (await textOf(page, ".storage-notice")) ?? "",
      overflow: await overflow(page),
    })
    const open = async () => {
      await page.goto(`${base.origin}/timeline`)
      await page.waitForSelector(".tl-event, #timeline-empty:not([hidden]), #timeline-retry:not([hidden])", { timeout: 15000 })
      await sleep(200)
    }
    const timelineOnly = (answer) => (url) => (url.pathname === "/v1/timeline" ? answer : null)
    backend.override = timelineOnly({ status: 200, body: { schema_version: 1, events: [], next_before: null } })
    await open()
    result.empty = await facts()
    await shot(page, `timeline-empty-${width}`)
    backend.override = timelineOnly({ status: 503, body: { detail: "Local storage unavailable" } })
    await open()
    result.unreadable = await facts()
    // A storage outage answers every data route alike; a 200 from the tag list would clear the
    // notice, as storage would then be back.
    backend.override = () => ({ status: 503, body: { detail: "Local storage unavailable", storage: "starting" } })
    await open()
    result.storage = await facts()
    backend.override = timelineOnly({ abort: true })
    await open()
    result.offline = await facts()
    backend.override = timelineOnly({ status: 422, body: { detail: "Invalid window" } })
    await open()
    result.period = await facts()
    // Tag suggestions unavailable: the composer still saves.
    backend.override = (url) => (url.pathname === "/v1/journal/tags" ? { status: 503, body: { detail: "Local storage unavailable" } } : null)
    await open()
    if (width === 320) await page.click("#composer-summary")
    await page.fill("#note-text", "Synthetic note while tags are down")
    await page.click("#composer-save")
    await waitFor(async () => (await textOf(page, "#composer-status"))?.startsWith("Note saved"))
    result.tagsDown = {
      composerWorks: (await textOf(page, "#composer-status")).startsWith("Note saved"),
      visibleError: (await textOf(page, "#timeline-error")) ?? "",
    }
    backend.override = timelineOnly({ status: 503, body: { detail: "Local storage unavailable" } })
    await open()
    backend.override = null
    await page.click("#timeline-retry")
    await page.waitForSelector(".tl-event")
    result.recovered = await facts()
    return finish(s, { ...result, xss: await xss(page) })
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
