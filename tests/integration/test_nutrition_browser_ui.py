"""Nutrition page (NUT-09; NUTRITION_AND_CALENDAR.md 2.2, 4.1, 4.2, 5 and 6; phase N0).

The static checks at the top run whenever this file is named on the command line. The browser
checks are opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_nutrition_browser_ui.py``. They need Node and the Playwright package under
``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel).
``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and step results.

The harness:

- The page is mounted later by CAL-02, so a throwaway FastAPI app on an ephemeral loopback port
  serves ``/nutrition``, ``/nutrition.js``, ``/nutrition.css``, ``/theme.js`` and
  ``/health-ui.css`` from the working tree with the owner app's DEFAULT_CSP, and mounts the real
  ``create_nutrition_router`` over a temporary SQLite ``PlanningStore`` and a tiny food library
  written by the real ``scripts.food_library.write_library`` from invented foods. History,
  medicines and profile are small fakes. Everything is SYNTHETIC.
- A switch makes the planning store answer the storage 503 (``starting``) and the food library
  read as not built; ``/__harness/up`` ends the outage from the browser.
- Any request to another host is aborted and recorded. Nothing contacts ports 3110, 8743 or
  8745, and no profile, ``.env``, model or service is touched.
"""

from __future__ import annotations

import html.parser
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
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
UI = CHECKOUT / "src" / "api"
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"
HTML = "nutrition_ui.html"
SCRIPT = "nutrition_ui.js"
STYLE = "nutrition_ui.css"
STORAGE_START = "// ----- Local storage state (LOCAL_STORAGE.md 1.4, STORAGE-11)"
STORAGE_END = "// ----- End of local storage state"

needs_browser = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

# Design 6.5 (L9), verbatim.
L9_WARNING = (
    "A subscribed calendar copies these events into the calendar app, its backups and any account "
    "it syncs to. Even 'Meal' and 'Training session' reveal your routine. Some desktop calendar "
    "apps, including some versions of Outlook, may fetch subscribed calendars through their own "
    "online service rather than from this PC. Such an app either cannot reach this address or keeps "
    "a copy in that service. Importing the downloaded file copies the events in the same way into "
    "the calendar you import it into and any account it syncs to. Use the download instead of a "
    "subscription if you are unsure whether your app fetches from this PC."
)
FEED = "/v1/calendar/feed.ics"
# B1: the feed carries the page's IANA zone; the harness browser runs in Australia/Sydney.
FEED_ZONED = FEED + "?timezone=Australia%2FSydney"
LIBRARY_COMMAND = "uv run --locked python -m scripts.food_library build --home <research home>"
# Health-safety review fixed texts (S3, S4, N1, N2, N3, N5, N8).
NO_ENERGY_RANGE = (
    "Range for your targets: none yet. Not enough recorded days, so no energy target can be saved."
)
REQUIREMENT = (
    "At least 14 of the last 28 days need resting energy (and active energy for the app limit) "
    "from Apple Health."
)
AMDR_LABEL = "NHMRC population range for adults (AMDR)"
AMDR_UNUSED = (
    "Not used: its figures could not be confirmed from the NHMRC source, so this share of energy "
    "has no bound unless you enter one from your clinician."
)
NO_GRAM_REFERENCE = "No NHMRC reference figure is shown: it could not be confirmed from the source."
CONFIRM_HINT = "Needed because of the note above about medicines or a condition."
ACCEPTABLE = (
    "This draft passes the app's checks (bounds, energy floor and your food entries). These are "
    "product rules, not a clinical review."
)
STANDARD_PRIVACY = (
    'Meal names such as "Breakfast", session types and lengths, and reminder types ("Test '
    'checklist reminder", "Appointment reminder"), which can appear on a lock screen.'
)
SEX_HINT = "Not used by anything on this page yet."
# The shared sidebar with Nutrition added; the lead adds the same link to the other pages.
NAVIGATION = (
    ("/#overview", "Overview"),
    ("/health", "Health stats"),
    ("/#cardiovascular", "Cardiovascular"),
    ("/panels", "Blood panels"),
    ("/#training", "Training"),
    ("/#sleep", "Sleep"),
    ("/#body-composition", "Body composition"),
    ("/nutrition", "Nutrition"),
    ("/records", "Medical records"),
    ("/timeline", "Timeline"),
    ("/medicines", "Medicines"),
    ("/research", "Research"),
    ("/askme", "Ask me"),
    ("/#data-sources", "Data sources"),
    ("/profile", "Profile"),
    ("/system", "System"),
)
# 4.3 word ban (N-6, N-9) for every nutrition UI string, the N-3 wording ban, and the N-7 display
# rules (no streaks, countdowns, "remaining" or "earned" energy).
BANNED = re.compile(
    r"\b(cheat\w*|clean eating|junk|guilt\w*|burn off|earn\w*|deserve\w*|detox\w*|fat-burning|"
    r"toxin\w*|superfood\w*|good food|bad food|avoid\w*|bad|unhealthy|allergen-free|safe for you|"
    r"suitable|streak\w*|countdown\w*|remaining|underweight)\b",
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


def _read(name: str) -> str:
    return (UI / name).read_text(encoding="utf-8")


def _page() -> _PageText:
    parser = _PageText()
    parser.feed(_read(HTML))
    return parser


def _page_text() -> str:
    return " ".join(" ".join(_page().parts).split())


def _string_literals(source: str) -> list[str]:
    """Double-quoted and template string literals of a script (comments are not page text)."""
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    quoted = re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)
    template = re.findall(r"`((?:[^`\\]|\\.)*)`", without_comments)
    return quoted + template


def test_page_builds_the_dom_without_html_strings_inline_code_or_storage():
    source = _read(SCRIPT)
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in source, banned
    assert "new Function" not in source
    # Nothing is kept in the browser; only theme.js keeps the theme choice.
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches."):
        assert api not in source, api
    page = _page()
    assert page.inline_scripts == 0
    assert page.handlers == []


def test_page_loads_only_its_own_same_origin_files():
    assert sorted(_page().resources) == [
        "/health-ui.css",
        "/nutrition.css",
        "/nutrition.js",
        "/theme.js",
    ]
    for name in (HTML, STYLE):
        assert not re.search(r"https?://|@import|url\(", _read(name)), name
    assert re.findall(r"https?://", _read(SCRIPT)) == []


def test_fetches_follow_the_dashboard_rules():
    source = _read(SCRIPT)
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
    assert 'const apiBase = "/v1/nutrition"' in source
    # Every route gets the browser's reporting zone.
    assert "timezone: timeZone" in source
    assert "Intl.DateTimeFormat().resolvedOptions().timeZone" in source
    paths = re.findall(r'api\("([^"]*)"', source) + re.findall(r"api\(`([^`]*)`", source)
    assert paths and all(path.startswith("/") for path in paths), paths


def test_navigation_marks_nutrition_and_keeps_the_shared_shell():
    page = _read(HTML)
    start = page.index('class="health-category-links"')
    block = page[start : page.index("</nav>", start)]
    links = re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', block)
    assert tuple((href, label) for href, _, label in links) == NAVIGATION
    assert [href for href, current, _ in links if current] == ["/nutrition"]
    assert page.count('aria-current="page"') == 1
    head = page[: page.index("</head>")]
    assert head.index('<script src="/theme.js"></script>') < head.index(
        '<link rel="stylesheet" href="/health-ui.css">'
    )
    assert '<body class="health-page nut-page">' in page
    assert (
        'class="health-menu-toggle" aria-expanded="false" aria-controls="health-nav-panel" hidden'
        in page
    )
    choices = re.findall(r'data-theme-choice="(\w+)" aria-pressed="false">(\w+)<', page)
    assert choices == [("auto", "Auto"), ("light", "Light"), ("dark", "Dark")]


def test_storage_notice_block_matches_the_shared_copy():
    def block(name: str) -> str:
        source = _read(name)
        assert source.count(STORAGE_START) == 1 and source.count(STORAGE_END) == 1, name
        return source[source.index(STORAGE_START) : source.index(STORAGE_END)]

    assert block(SCRIPT) == block("panels_ui.js")
    source = _read(SCRIPT)
    assert source.count("storageNotice(") == 2
    assert "storage.report(response)" in source and "storage?.recovered()" in source


def test_banned_words_of_the_design_are_absent():
    texts = [_page_text(), *_string_literals(_read(SCRIPT))]
    for value in texts:
        assert not BANNED.search(value), (BANNED.search(value).group(0), value[:120])


def test_fixed_texts_and_pointers():
    page = _page_text()
    assert L9_WARNING in page
    assert LIBRARY_COMMAND in page
    # The command is the build script's own (design 2.2 as amended by NUT-02b), written as the
    # user guide (docs/USER_GUIDE.md) writes it.
    script = (CHECKOUT / "scripts" / "food_library.py").read_text(encoding="utf-8")
    assert "python -m scripts.food_library build" in script and "[--home DIR]" in script
    readme = (CHECKOUT / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")
    assert LIBRARY_COMMAND.replace("<research home>", "'<research home>'") in readme
    assert f'href="{FEED}" download' in _read(HTML)
    for words in (SEX_HINT, CONFIRM_HINT):
        assert words in page
    literals = set(_string_literals(_read(SCRIPT)))
    from api import food_library

    assert food_library.BLR_LABEL in literals
    assert "Moved for training" in literals
    assert FEED in literals
    for words in (NO_ENERGY_RANGE, REQUIREMENT, AMDR_LABEL, AMDR_UNUSED, NO_GRAM_REFERENCE,
                  ACCEPTABLE):  # fmt: skip
        assert words in literals, words
    # B1: the download link and the shown address both carry the page's zone.
    source = _read(SCRIPT)
    assert 'feedPath + "?" + new URLSearchParams({ timezone: timeZone }).toString()' in source
    assert 'byId("feed-download").href = feedUrl' in source
    assert 'setText(byId("feed-address"), location.origin + feedUrl)' in source


def test_allergen_words_come_only_from_the_server():
    """Labels and notices are the server's (food_library); the page never writes its own."""
    from api import food_library

    source = _read(SCRIPT)
    for words in (
        *food_library.allergen_notices().values(),
        *food_library.allergen_labels().values(),
    ):
        assert words not in source, words
    assert food_library.UNCLASSIFIED_LABEL not in source
    for key in ("notices.scope", "notices.cross_contact", "notices.generic_name",
                "notices.intolerance", "notices.pattern", "notices.plan_filter",
                "labels?.uncertain", "labels?.status_uncertain"):  # fmt: skip
        assert key in source, key
    # A food the map classified, or found nothing for, is never given a label of its own: the
    # only allergen state the script tests for is "uncertain", whose label is the server's. The
    # state names appear once, as the order of the grouped lines in the food details, and each
    # line's label is looked up from the server's labels.
    literals = _string_literals(source)
    assert "classified" not in literals
    assert literals.count("none_known") == 1 and literals.count("contains") == 1
    assert 'const allergenStateOrder = ["contains", "uncertain", "none_known"]' in source
    assert "`${labels[stateWord]}: ${names.join(\"; \")}`" in source
    assert source.count('=== "uncertain"') == 2


def test_n4_banner_and_confirmation_texts_come_from_the_server():
    from api import nutrition_routes

    source = _read(SCRIPT)
    for words in nutrition_routes.BANNER_TEXTS.values():
        assert words not in source
    assert "banner?.text" in source and "confirmation_required" in source


# --------------------------------------------------------------------------- harness

MEAT_GROUP = "Meat, poultry and game products and dishes"
MILK_GROUP = "Milk products and dishes"
FRUIT_GROUP = "Fruit products and dishes"
HOSTILE = '<img src=x onerror="window.__nutXss=1">Baked & <b>bold</b> "quoted"'
HOSTILE_LABEL = '<img src=y onerror="window.__nutXss=2">'


def _register(usable: bool) -> dict:
    data = json.loads((UI / "nutrition_sources.json").read_text(encoding="utf-8"))
    for item in data["reference_items"]:
        if item["id"] == "nrv_amdr_adults":
            item["usable_as_bound"] = usable
    return data


def _record(tool, key, name, groups, *, kcal, protein, fat, carb, fibre, sodium, blr=()):
    values = {
        "energy_kj": None if kcal is None else kcal * 4.184,
        "protein_g": protein,
        "fat_g": fat,
        "saturated_fat_g": None if fat is None else fat / 3,
        "carb_g": carb,
        "sugars_g": None if carb is None else carb / 5,
        "fibre_g": fibre,
        "sodium_mg": sodium,
    }
    nutrients = {}
    for nutrient, value in values.items():
        if nutrient in blr:
            nutrients[nutrient] = ("blr", 0.0, None)
        elif value is None:
            nutrients[nutrient] = ("missing", None, None)
        else:
            nutrients[nutrient] = ("value", float(value), None)
    return tool.FoodRecord(
        food_ref=f"afcd:2025-12:{key}",
        source="afcd",
        version="2025-12",
        source_id=key,
        name=name,
        group_path=tuple(groups),
        nutrients=nutrients,
    )


def build_library(work: Path):
    """A tiny food library written by the real build writer from invented foods."""
    if str(CHECKOUT) not in sys.path:
        sys.path.insert(0, str(CHECKOUT))
    tool = importlib.import_module("scripts.food_library")
    from api.food_library import FoodLibrary

    foods = [
        _record(tool, "N001", "Apple, baked", [FRUIT_GROUP], kcal=200, protein=10, fat=6, carb=25,
                fibre=3, sodium=10, blr=("sodium_mg",)),
        _record(tool, "N002", "Cheese, cheddar", [MILK_GROUP], kcal=400, protein=25, fat=33,
                carb=1, fibre=None, sodium=600),
        _record(tool, "N003", "Chicken, breast", [MEAT_GROUP, "Poultry"], kcal=165, protein=31,
                fat=3.6, carb=0, fibre=None, sodium=70, blr=("carb_g",)),
        _record(tool, "N004", HOSTILE, [FRUIT_GROUP], kcal=100, protein=1, fat=1, carb=20,
                fibre=2, sodium=5),
    ]  # fmt: skip
    amap = tool.load_allergen_map(UI / "food_allergens.json")
    allergens = tool.resolve_allergens({food.food_ref: food for food in foods}, amap)
    out = work / "foods" / "foods-test.sqlite3"
    tool.write_library(
        out, _register(False), "0" * 64, amap, foods, allergens, "test",
        "2026-12-11T00:00:00+00:00", tool.Caps(),
    )  # fmt: skip
    return FoodLibrary.open(out)


class FakeHistory:
    """28 recorded days of active and resting energy before any `today` (SYNTHETIC), or none
    while `state["no_history"]` is set."""

    def __init__(self, state: dict) -> None:
        self._state = state

    def daily_history(self, zone, first, last):
        if self._state.get("no_history"):
            return []
        days = (last - first).days + 1
        return [
            {
                "day": (first + timedelta(days=offset)).isoformat(),
                "active_energy_kcal": 500,
                "basal_energy_kcal": 1600,
            }
            for offset in range(days)
        ]


class FakeMedicines:
    def listed_summary(self, today):
        return {"current": 0, "any_current": False}


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class FakeProfile:
    """A weekly routine with a timed run on Wednesday and an untimed one on Thursday."""

    def get(self):
        routine = {
            key: {
                "day_type": "free" if key in {"sat", "sun"} else "work",
                "wake": None,
                "bed": None,
            }
            for key in WEEKDAYS
        }
        plan = {key: {"type": "rest", "minutes": None, "intensity": None} for key in WEEKDAYS}
        plan["wed"] = {"type": "run", "minutes": 60, "intensity": "moderate", "start_time": "12:00"}
        plan["thu"] = {"type": "run", "minutes": 45, "intensity": "moderate"}
        return {"routine": routine, "training_plan": plan}


class Switchable:
    """The planning store, or a storage 503 for every call while `state["down"]` is set."""

    def __init__(self, store, state):
        self._store = store
        self._state = state

    def __getattr__(self, name):
        target = getattr(self._store, name)

        def call(*args, **kwargs):
            if self._state["down"]:
                from api.localdb.contracts import STARTING, LocalStorageUnavailable

                raise LocalStorageUnavailable(STARTING)
            return target(*args, **kwargs)

        return call


@dataclass
class Harness:
    base: str
    work: Path
    state: dict = field(default_factory=dict)

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "scenario": scenario,
            "shots": os.environ.get(LOG_DIR) or None,
            "hostile": HOSTILE,
            "hostileLabel": HOSTILE_LABEL,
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
    from fastapi import FastAPI
    from fastapi.responses import FileResponse

    from api.local_sync import DEFAULT_CSP
    from api.nutrition_routes import create_nutrition_router
    from api.planning_store import PlanningStore

    work = tmp_path_factory.mktemp("nutrition-browser")
    (work / "driver.mjs").write_text(DRIVER, encoding="utf-8")
    home = work / "profile"
    home.mkdir()
    (home / "store-key").write_bytes(bytes(range(32)))
    library = build_library(work)
    state = {"down": False, "library": library, "no_history": False, "amdr": True}
    router = create_nutrition_router(
        Switchable(PlanningStore(home), state),
        lambda: state["library"],
        FakeHistory(state),
        FakeMedicines(),
        FakeProfile(),
        sources=lambda: _register(state["amdr"]),
    )
    app = FastAPI()
    app.include_router(router)
    files = {
        "/nutrition": (HTML, "text/html; charset=utf-8"),
        "/nutrition.js": (SCRIPT, "text/javascript; charset=utf-8"),
        "/nutrition.css": (STYLE, "text/css; charset=utf-8"),
        "/theme.js": ("theme_ui.js", "text/javascript; charset=utf-8"),
        "/health-ui.css": ("health_ui.css", "text/css; charset=utf-8"),
    }
    for route, (name, media) in files.items():

        def serve(name=name, media=media):
            return FileResponse(UI / name, media_type=media, headers={"Cache-Control": "no-store"})

        app.add_api_route(route, serve, methods=["GET"])

    def up():
        state["down"] = False
        return {"down": False}

    app.add_api_route("/__harness/up", up, methods=["GET"])

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = DEFAULT_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}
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
        yield Harness(base=f"http://127.0.0.1:{port}", work=work, state=state)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        library.close()


@pytest.fixture(scope="module")
def flow(h):
    """The owner's first visit, end to end, at 1280 px in the light theme."""
    return h.run("flow", width=1280, scheme="light")


ALLOWED_CONSOLE = ("status of 409", "status of 422", "status of 503")


def assert_quiet(result: dict) -> None:
    """No page errors and no other host; the only console errors are deliberate refusals."""
    errors = [
        entry
        for entry in result["console"]
        if not any(allowed in entry["text"] for allowed in ALLOWED_CONSOLE)
    ]
    assert errors == [], errors
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]


def assert_layout(facts: dict, scheme: str) -> None:
    assert facts["theme"] == scheme, facts["theme"]
    assert facts["overflow"] <= 0, facts["overflow"]
    assert facts["hostile"] == {"img": 0, "markup": 0, "script": 0, "xss": None}, facts["hostile"]


# --------------------------------------------------------------------------- browser tests


@needs_browser
def test_first_visit_profile_targets_plan_accept_and_needs_review(flow):
    from api import food_library, nutrition_plan, nutrition_routes

    facts = flow["facts"]
    start = facts["start"]
    # Bounds with their sources (N-8, N-1) and the Apple estimate note.
    assert nutrition_plan.BOUND_LABELS["reference"] in start["bounds"]
    assert nutrition_plan.BOUND_LABELS["app_limit"] in start["bounds"]
    assert nutrition_plan.BOUND_LABELS["floor"] in start["bounds"]
    assert nutrition_routes.ESTIMATE_NOTE in start["bounds"]
    # The N-3 closed-set and cross-contact notes, and the pattern and intolerance limits.
    assert start["allergenScope"] == food_library.ALLERGEN_SCOPE_NOTICE
    assert start["crossContact"] == food_library.CROSS_CONTACT_NOTICE
    assert start["patternNotice"] == food_library.PATTERN_NOTICE
    assert start["intoleranceNotice"] == food_library.INTOLERANCE_NOTICE
    assert start["libraryHidden"] is True
    assert start["banner"] == nutrition_routes.BANNER_TEXTS["not_adjusted"]
    assert " ".join(start["calendarWarning"].split()) == L9_WARNING
    assert start["feedHref"].endswith(FEED_ZONED) and start["feedDownload"] is True
    assert start["feedAddress"] == start["origin"] + FEED_ZONED
    assert start["noTargets"] == "No targets saved yet."
    # S4: AMDR is usable in this run, so only the gram rows say no NHMRC figure is shown.
    assert start["bounds"].count(NO_GRAM_REFERENCE) == 2
    assert AMDR_UNUSED not in start["bounds"] and REQUIREMENT not in start["bounds"]
    assert NO_ENERGY_RANGE not in start["bounds"]
    assert start["sexHint"] == SEX_HINT and start["standard"].endswith(STANDARD_PRIVACY)

    profile = facts["profile"]
    assert profile["status"] == "Saved."
    assert profile["excluded"] == ["Chicken, breast"]
    assert profile["groups"] == ["Poultry"]
    # Placement (5.1): Wednesday's lunch moved for the 12:00 run; Thursday's run has no time.
    assert profile["moved"] >= 1
    assert nutrition_plan.TEXTS["no_start_time"] in profile["notes"]

    refused = facts["refused"]
    assert refused["error"] == nutrition_routes.TARGETS_REFUSED
    assert refused["messages"] == [nutrition_routes.TARGET_TEXTS["below_floor"]]
    assert refused["fieldError"] == nutrition_routes.TARGET_TEXTS["below_floor"]
    assert refused["invalid"] == "true"
    targets = facts["targets"]
    assert targets["status"] == "Targets saved as version 1."
    assert targets["bars"] >= 1
    assert "Range for your targets: 1,890 to 2,310 kcal" in targets["text"]

    plan = facts["plan"]
    assert plan["saved"] == "Plan saved."
    assert plan["solved"] == "Solved. Amounts were set against your targets."
    assert plan["residuals"] and all("Energy" in line for line in plan["residuals"])
    assert plan["acceptable"] == ACCEPTABLE
    assert plan["accepted"] == "Plan accepted."
    assert plan["state"] == "Accepted"
    assert plan["origin"] == nutrition_plan.TEXTS["planned_by_owner"]
    assert food_library.PLAN_FILTER_NOTICE in plan["attribution"]
    assert "Food Standards Australia New Zealand" in plan["attribution"]
    # Partial totals and below-reporting-limit values are labelled, never shown as complete.
    assert "Partial total" in plan["weekTotals"]
    assert "foods have no fibre value in the source database" in plan["weekTotals"]
    assert "below the limit of reporting; they are counted as 0." in plan["weekTotals"]
    assert plan["hostileItem"] is True

    review = facts["review"]
    assert review["status"] == (
        "Saved. 1 plan now has foods that no longer pass your entries and is marked Needs review."
    )
    assert review["state"] == "Needs review"
    assert review["text"].startswith(
        "This plan has foods that no longer pass your allergy or food entries: "
    )
    assert review["text"].endswith(". Edit the plan before using it.")
    assert "Cheese, cheddar" in review["text"] and HOSTILE in review["text"]
    assert review["failing"] == 2
    # Accept on a needs_review plan: the server's refusal codes and messages are shown.
    assert review["acceptError"] == nutrition_routes.ACCEPT_TEXTS["needs_review"]
    assert any(line.startswith("This plan has foods") for line in review["acceptMessages"])
    assert review["searchStatus"].startswith("1 food found.")
    assert "left out because" in review["searchStatus"]

    assert facts["privacy"]["status"] == "Calendar detail saved: Standard."
    assert_layout(facts["end"], "light")
    assert_quiet(flow)


@needs_browser
@pytest.mark.parametrize(
    ("width", "scheme"), [(320, "light"), (320, "dark"), (1280, "dark"), (1280, "light")]
)
def test_views_fit_and_keep_hostile_names_as_text(h, flow, width, scheme):
    result = h.run("views", width=width, scheme=scheme)
    facts = result["facts"]
    for step in ("top", "details", "dialog"):
        assert_layout(facts[step], scheme)
    assert facts["top"]["reviewShown"] is True
    # The hostile name stays plain text in the grid and in the N-2 line; search now leaves it
    # out (its allergens are not ruled out and milk is entered).
    assert HOSTILE in facts["top"]["items"]
    assert HOSTILE in facts["top"]["review"]
    assert facts["details"]["foodSource"].startswith("Source")
    _assert_grouped_allergens(facts["details"]["allergenLines"])
    assert "Apple, baked" in facts["dialog"]["results"]
    assert HOSTILE not in facts["dialog"]["results"]
    assert_quiet(result)


def _assert_grouped_allergens(lines: list[str]) -> None:
    """(a): one line per state, in the order contains, uncertain, none_known, server labels."""
    from api import food_library

    labels = food_library.allergen_labels()
    order = [labels["contains"], labels["uncertain"], labels["none_known"]]
    assert lines, lines
    shown = [line.split(": ", 1)[0] for line in lines]
    assert shown == [label for label in order if label in shown], shown
    names = [name for line in lines for name in line.split(": ", 1)[1].split("; ")]
    assert len(names) == 13 and len(set(names)) == 13, names


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), [(320, "dark"), (1280, "light")])
def test_no_baseline_and_no_amdr_say_why(h, flow, width, scheme):
    """S3, S4 and N3: no recorded days and no usable AMDR figure, each with its reason."""
    from api import nutrition_plan

    h.state.update(no_history=True, amdr=False)
    try:
        result = h.run("baseline", width=width, scheme=scheme)
    finally:
        h.state.update(no_history=False, amdr=True)
    facts = result["facts"]
    bounds = facts["page"]["bounds"]
    # S3: the energy row says no energy target can be saved, in the bounds and the target bar.
    assert facts["page"]["energyRange"] == NO_ENERGY_RANGE
    assert NO_ENERGY_RANGE in facts["page"]["targets"]
    assert facts["page"]["targetBars"] == 0
    # N3: the requirement follows "Not enough recorded days." wherever the page shows it.
    assert nutrition_plan.TEXTS["not_enough_recorded_days"] in bounds
    assert bounds.count(REQUIREMENT) == 1
    assert REQUIREMENT in facts["page"]["targets"]
    refused = facts["refused"]
    assert refused["messages"] == [nutrition_plan.TEXTS["not_enough_recorded_days"], REQUIREMENT]
    # S4: each share-of-energy row names the AMDR as not in use; gram rows say no NHMRC figure.
    assert facts["page"]["amdrRows"] == 3 and bounds.count(AMDR_UNUSED) == 3
    assert bounds.count(NO_GRAM_REFERENCE) == 2
    assert bounds.count(AMDR_LABEL) == 3
    assert_layout(facts["page"], scheme)
    assert_quiet(result)


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), [(320, "dark"), (1280, "light")])
def test_food_library_not_built_is_a_calm_state(h, flow, width, scheme):
    from api import nutrition_routes

    library = h.state["library"]
    h.state["library"] = None
    try:
        result = h.run("notbuilt", width=width, scheme=scheme)
    finally:
        h.state["library"] = library
    facts = result["facts"]["page"]
    assert facts["libraryHidden"] is False
    assert facts["detail"] == nutrition_routes.FOOD_LIBRARY_TEXTS["not_built"]
    assert facts["command"] == LIBRARY_COMMAND
    assert facts["addDisabled"] is True and facts["searchDisabled"] is True
    assert facts["error"] == ""
    assert_layout(facts, scheme)
    assert_quiet(result)


@needs_browser
@pytest.mark.parametrize(("width", "scheme"), [(320, "light"), (1280, "dark")])
def test_storage_outage_shows_the_shared_notice_and_recovers(h, flow, width, scheme):
    h.state["down"] = True
    try:
        result = h.run("storage", width=width, scheme=scheme)
    finally:
        h.state["down"] = False
    down = result["facts"]["down"]
    assert down["notice"][0] == "The database is starting. Docker Desktop may still be loading."
    assert down["notice"][-1] == (
        "This page tries again by itself and updates when the database is ready."
    )
    assert down["errorVisible"] is False and down["sectionsHidden"] is True
    assert_layout(down, scheme)
    back = result["facts"]["back"]
    assert back["notice"] == [] and back["sectionsHidden"] is False
    assert_quiet(result)


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const result = { console: [], pageErrors: [], external: [], facts: {} }
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)

const byText = (page, selector) => page.locator(selector).first().evaluate((node) => node.textContent)
const until = (page, id, expected) => page.waitForFunction(
  ([target, value]) => document.getElementById(target)?.textContent === value, [id, expected])
const untilMatch = (page, id, pattern) => page.waitForFunction(
  ([target, source]) => new RegExp(source).test(document.getElementById(target)?.textContent ?? ""), [id, pattern])

async function shot(page, name) {
  if (!config.shots) return
  await page.screenshot({
    path: join(config.shots, `nutrition-${name}-${config.width}-${config.scheme}.png`),
    fullPage: true,
    style: ".health-skip-link{display:none!important}",
  })
}

async function layout(page) {
  return page.evaluate(() => ({
    theme: document.documentElement.dataset.theme,
    overflow: document.documentElement.scrollWidth - window.innerWidth,
    hostile: {
      img: document.querySelectorAll("img").length,
      markup: document.querySelectorAll("main b, main i, dialog b, dialog i").length,
      script: document.querySelectorAll("body script").length,
      xss: window.__nutXss ?? null,
    },
  }))
}

async function open(page) {
  await page.goto(config.base + "/nutrition")
  await page.waitForFunction(() =>
    !document.getElementById("nut-sections").hidden
    && document.getElementById("page-status").textContent === ""
    && document.getElementById("plan-status").textContent === "")
}

async function days(page) {
  return page.evaluate(() => [...document.querySelectorAll(".nut-day-title")].map((node) => node.id.slice(4)))
}

async function addFood(page, day, slot, query, name, grams) {
  await page.click(`.nut-add[data-day="${day}"][data-slot="${slot}"]`)
  await page.fill("#food-query", query)
  await page.fill("#food-grams", String(grams))
  await page.click("#food-search")
  await untilMatch(page, "food-status", "found\\.")
  const clicked = await page.evaluate((wanted) => {
    const row = [...document.querySelectorAll("#food-results .nut-result")]
      .find((node) => node.querySelector(".nut-result-name")?.textContent === wanted)
    row?.querySelector("button")?.click()
    return Boolean(row)
  }, name)
  if (!clicked) throw new Error("food not found: " + name)
  await page.waitForFunction(() => !document.getElementById("food-dialog").open)
}

const scenarios = {
  async flow(page) {
    const facts = result.facts
    await open(page)
    facts.start = await page.evaluate(() => ({
      bounds: document.getElementById("bounds-body").textContent,
      allergenScope: document.getElementById("allergen-scope").textContent,
      crossContact: document.getElementById("allergen-cross-contact").textContent,
      patternNotice: document.getElementById("pattern-notice").textContent,
      intoleranceNotice: document.getElementById("intolerance-notice").textContent,
      libraryHidden: document.getElementById("library-section").hidden,
      banner: document.getElementById("targets-banner").textContent,
      calendarWarning: document.getElementById("calendar-warning").textContent,
      feedHref: document.getElementById("feed-download").href,
      feedDownload: document.getElementById("feed-download").hasAttribute("download"),
      feedAddress: document.getElementById("feed-address").textContent,
      origin: location.origin,
      noTargets: document.getElementById("targets-current").textContent,
      sexHint: document.querySelector("#sex-options").previousElementSibling?.textContent ?? "",
      standard: document.querySelector('input[name="calendar_privacy"][value="standard"]')?.closest("label")?.textContent ?? "",
    }))
    await shot(page, "start")

    // Profile: meal times, spacing, an excluded food and group, and a hostile meal name.
    for (const [id, value] of [
      ["time-work-breakfast", "07:00"], ["time-work-lunch", "12:30"], ["time-work-dinner", "18:30"],
      ["time-free-breakfast", "08:30"], ["time-free-lunch", "13:00"],
    ]) await page.fill("#" + id, value)
    await page.fill("#gap-before", "60")
    await page.fill("#gap-after", "30")
    await page.fill("#label-snack_3", config.hostileLabel)
    await page.fill("#exclude-query", "chicken")
    await page.click("#exclude-search")
    await untilMatch(page, "exclude-status", "found\\.")
    await page.click("#exclude-results button")
    await page.selectOption("#group-select", "Poultry")
    await page.click("#group-add")
    await page.click("#profile-save")
    await until(page, "profile-status", "Saved.")
    facts.profile = await page.evaluate(() => ({
      status: document.getElementById("profile-status").textContent,
      excluded: [...document.querySelectorAll("#exclude-list .nut-chip-name")].map((node) => node.textContent),
      groups: [...document.querySelectorAll("#group-list .nut-chip-name")].map((node) => node.textContent),
      moved: [...document.querySelectorAll(".nut-meal .tag")].filter((node) => node.textContent === "Moved for training").length,
      notes: [...document.querySelectorAll(".nut-day .nut-note")].map((node) => node.textContent),
    }))

    // Targets: below the energy floor is refused with the server's words, then 2,000 kcal is saved.
    await page.fill("#target-energy_kcal", "1500")
    await page.click("#targets-save")
    await until(page, "targets-error", "These targets were not saved.")
    facts.refused = await page.evaluate(() => ({
      error: document.getElementById("targets-error").textContent,
      messages: [...document.querySelectorAll("#targets-messages li")].map((node) => node.textContent),
      fieldError: document.getElementById("target-energy_kcal-error").textContent,
      invalid: document.getElementById("target-energy_kcal").getAttribute("aria-invalid"),
    }))
    await page.fill("#target-energy_kcal", "2000")
    await page.click("#targets-save")
    await until(page, "targets-status", "Targets saved as version 1.")
    facts.targets = await page.evaluate(() => ({
      status: document.getElementById("targets-status").textContent,
      bars: document.querySelectorAll("#targets-current .nut-bar").length,
      text: document.getElementById("targets-current").textContent,
    }))

    // Plan: Monday lunch and dinner, saved, solved and accepted.
    const week = await days(page)
    await addFood(page, week[0], "lunch", "apple", "Apple, baked", 500)
    await addFood(page, week[0], "lunch", "baked", config.hostile, 50)
    await addFood(page, week[0], "dinner", "cheddar", "Cheese, cheddar", 200)
    await page.click("#plan-save")
    await until(page, "plan-status", "Plan saved.")
    const saved = await byText(page, "#plan-status")
    await page.click("#plan-solve")
    await untilMatch(page, "plan-status", "^Solved\\.")
    const solved = await byText(page, "#plan-status")
    const residuals = await page.evaluate(() => [...document.querySelectorAll(".nut-residuals li")].map((node) => node.textContent))
    const acceptable = await byText(page, "#plan-acceptance")
    await page.click("#plan-accept")
    await until(page, "plan-status", "Plan accepted.")
    facts.plan = await page.evaluate(([hostile]) => ({
      saved: "",
      state: document.querySelector("#plan-head .tag")?.textContent,
      origin: document.querySelector(".nut-origin")?.textContent,
      attribution: document.getElementById("plan-attribution").textContent,
      weekTotals: document.getElementById("plan-totals").textContent,
      hostileItem: [...document.querySelectorAll(".nut-item-name span")].some((node) => node.textContent === hostile),
    }), [config.hostile])
    Object.assign(facts.plan, { saved, solved, residuals, acceptable, accepted: await byText(page, "#plan-status") })
    await shot(page, "accepted")

    // N-2: a milk allergy moves the accepted plan to needs_review on the same save.
    await page.check('input[name="allergen"][value="milk"]')
    await page.click("#profile-save")
    await untilMatch(page, "profile-status", "^Saved\\.")
    const reviewStatus = await byText(page, "#profile-status")
    await page.click("#plan-accept")
    await untilMatch(page, "plan-error", ".+")
    facts.review = await page.evaluate(() => ({
      state: document.querySelector("#plan-head .tag")?.textContent,
      text: document.querySelector(".nut-review p")?.textContent ?? "",
      failing: [...document.querySelectorAll(".nut-item .tag")].filter((node) => node.textContent === "Does not pass your entries").length,
      acceptError: document.getElementById("plan-error").textContent,
      acceptMessages: [...document.querySelectorAll("#plan-messages li")].map((node) => node.textContent),
    }))
    facts.review.status = reviewStatus
    // Search now leaves out the foods that fail the new entry and says so.
    await page.click(`.nut-add[data-day="${week[1]}"][data-slot="lunch"]`)
    await page.fill("#food-query", "e")
    await page.click("#food-search")
    await untilMatch(page, "food-status", "found\\.")
    facts.review.searchStatus = await byText(page, "#food-status")
    await page.click("#food-close")
    await shot(page, "review")

    // Calendar detail level, saved through the profile.
    await page.check('input[name="calendar_privacy"][value="standard"]')
    await page.click("#privacy-save")
    await untilMatch(page, "privacy-status", "^Calendar detail saved")
    facts.privacy = { status: await byText(page, "#privacy-status") }
    facts.end = await layout(page)
  },

  async views(page) {
    const facts = result.facts
    await open(page)
    facts.top = {
      ...(await layout(page)),
      reviewShown: await page.locator(".nut-review").count() === 1,
      review: await page.evaluate(() => document.querySelector(".nut-review")?.textContent ?? ""),
      items: await page.evaluate(() => [...document.querySelectorAll(".nut-item-name span")].map((node) => node.textContent)),
    }
    await shot(page, "page")
    await page.evaluate(() => {
      for (const id of ["clinician-details", "history-details", "versions-details"]) document.getElementById(id).open = true
    })
    await page.click(".nut-food-details summary")
    await page.waitForFunction(() => /Source/.test(document.querySelector(".nut-food-body")?.textContent ?? ""))
    await untilMatch(page, "versions-status", "^$")
    facts.details = {
      ...(await layout(page)),
      foodSource: await byText(page, ".nut-food-body dt"),
      allergenLines: await page.evaluate(() => {
        const title = [...document.querySelectorAll(".nut-food-body .nut-facts-title")].find((node) => node.textContent === "Curated allergen map")
        return [...(title?.nextElementSibling?.querySelectorAll("li") ?? [])].map((node) => node.textContent)
      }),
    }
    await shot(page, "details")
    const week = await days(page)
    await page.click(`.nut-add[data-day="${week[2]}"][data-slot="breakfast"]`)
    await page.fill("#food-query", "baked")
    await page.click("#food-search")
    await untilMatch(page, "food-status", "found\\.")
    facts.dialog = { ...(await layout(page)), results: await byText(page, "#food-results") }
    await shot(page, "dialog")
    await page.keyboard.press("Escape")
  },

  async baseline(page) {
    await open(page)
    result.facts.page = {
      ...(await layout(page)),
      ...(await page.evaluate(() => {
        const energy = [...document.querySelectorAll("#bounds-body .nut-bound")].find((row) => row.querySelector("h3")?.textContent === "Energy")
        return {
          bounds: document.getElementById("bounds-body").textContent,
          energyRange: energy?.querySelector(".nut-bound-range")?.textContent ?? "",
          amdrRows: [...document.querySelectorAll("#bounds-body .nut-source-label")].filter((node) => node.textContent === "NHMRC population range for adults (AMDR)").length,
          targets: document.getElementById("targets-current").textContent,
          targetBars: document.querySelectorAll("#targets-current .nut-bar").length,
        }
      })),
    }
    await shot(page, "baseline")
    await page.fill("#target-energy_kcal", "2000")
    await page.click("#targets-save")
    await until(page, "targets-error", "These targets were not saved.")
    result.facts.refused = {
      messages: await page.evaluate(() => [...document.querySelectorAll("#targets-messages li")].map((node) => node.textContent)),
    }
    await shot(page, "baseline-refused")
  },

  async notbuilt(page) {
    await open(page)
    result.facts.page = {
      ...(await layout(page)),
      ...(await page.evaluate(() => ({
        libraryHidden: document.getElementById("library-section").hidden,
        detail: document.getElementById("library-detail").textContent,
        command: document.getElementById("library-command").textContent,
        addDisabled: [...document.querySelectorAll(".nut-add")].every((node) => node.disabled),
        searchDisabled: document.getElementById("exclude-search").disabled,
        error: document.getElementById("page-error").textContent,
      }))),
    }
    await shot(page, "notbuilt")
  },

  async storage(page) {
    await page.goto(config.base + "/nutrition")
    await page.waitForFunction(() => document.querySelector(".storage-notice")?.textContent)
    const read = () => page.evaluate(() => ({
      notice: [...document.querySelectorAll(".storage-notice p")].map((node) => node.textContent),
      errorVisible: document.getElementById("page-error").offsetParent !== null && document.getElementById("page-error").textContent !== "",
      sectionsHidden: document.getElementById("nut-sections").hidden,
    }))
    result.facts.down = { ...(await layout(page)), ...(await read()) }
    await shot(page, "storage")
    const response = await page.request.get(config.base + "/__harness/up")
    if (!response.ok()) throw new Error("harness switch failed")
    await page.waitForFunction(() => !document.getElementById("nut-sections").hidden, null, { timeout: 30000 })
    await page.waitForFunction(() => document.getElementById("plan-status").textContent === "")
    result.facts.back = await read()
  },
}

try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, colorScheme: config.scheme, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url())
    if (url.origin === base.origin) return route.continue()
    result.external.push(route.request().url())
    return route.abort()
  })
  const page = await context.newPage()
  page.setDefaultTimeout(15000)
  page.on("console", (message) => {
    if (message.type() === "error") result.console.push({ text: message.text() })
  })
  page.on("pageerror", (error) => result.pageErrors.push(String(error)))
  await scenarios[config.scenario](page)
} catch (error) {
  result.error = String(error?.stack ?? error)
} finally {
  await browser.close()
}
console.log(JSON.stringify(result))
"""
