"""Opt-in browser acceptance tests for the workout list, detail page and map (TRAINING-12).

Run with ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_workout_browser.py``.
Without that variable every test is skipped, and ``tests/integration`` is outside the default
``testpaths`` anyway. Needs Node and the Playwright package under ``src/web/node_modules`` with
its Chromium installed (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel instead).

The harness (design TRAINING_WORKOUTS.md section 7, ADR-017):

- A throwaway profile from ``create_profile`` in a temporary directory and the real owner app
  from ``create_app(home, config, owner=True)``, served by uvicorn on an ephemeral loopback port.
  ``api.local_sync.LOCAL_PORT`` is set to that port so same-origin writes are accepted.
- OpenRouter is isolated: ``OPENROUTER_*`` variables are removed and
  ``openrouter_client.DEFAULT_ENV_FILE`` points at an empty temporary file.
- SYNTHETIC workouts only: the TRAINING-03 fixtures ``tests/fixtures/hae-workout-*.json``
  (invented coordinates near 10 N 20 E), re-dated and uploaded through the real receiver app
  (``create_app(home, config)``) in-process, so ``receive_apple_export`` and ``derive`` run.
- Playwright (Node) intercepts every request. Loopback requests go to the harness; the tile host
  is answered with a generated PNG (or aborted or held, per test) and recorded with its Referer;
  any other host is aborted and recorded. No test contacts a tile server or any other host,
  and nothing contacts ports 3110, 8743 or 8745.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.request
import zlib
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURES = CHECKOUT / "tests" / "fixtures"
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

TILE_URL = re.compile(r"^https://tile\.openstreetmap\.org/(\d+)/(\d+)/(\d+)\.png$")
DEFAULT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
TILE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "img-src https://tile.openstreetmap.org; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'"
)
_NOTICE_DETAIL = (
    ", which sees each request. It receives your IP address, browser details, the time and the "
    "map area shown, but not the route line or any health data. At the default zoom limit that "
    "area is a block a few kilometres across. Repeated views of routes near home can show "
    "roughly where home is, within about 0.5–1 km."
)
PROFILE_NOTICE = (
    "Map images load from OpenStreetMap, which sees each request. It receives your IP address, "
    "browser details, the time and the map area around each route you view, but not the route "
    "line or any health data. At the default zoom limit that area is a block a few kilometres "
    "across. Repeated views of routes near home can show roughly where home is, within about "
    "0.5–1 km."
)
# The document title never carries the workout name (security L2).
PAGE_TITLE = "Workout | Personal Health"
GROUPING_NOTE = " (worked out from the spacing of the readings)"
UNAVAILABLE_ROW_TEXT = "Details could not be read on this PC."
UNAVAILABLE_PAGE_TEXT = "The details of this workout could not be read on this PC."
STORAGE_TEXT = "Local storage is unavailable right now. Try again in a moment."
MAP_NOT_SHOWN_TEXT = "The map could not be shown."
NOTICE = "Map images for this area load from OpenStreetMap" + _NOTICE_DETAIL
NOTICE_ASK = (
    "When you choose Show map, map images for this area load from OpenStreetMap" + _NOTICE_DETAIL
)
FAILED_TEXT = "Map images could not be loaded. Showing the route only."
CAP_TEXT = "The limit of map images for this page view was reached. Showing the route only."
SUMMARY_ONLY_TEXT = (
    "Only the summary of this workout was uploaded. Details need Health Auto Export workouts in "
    "Version 2."
)
UNREADABLE_TEXT = "The map setting could not be read, so map images are not loaded."
HIDDEN_TEXT = (
    "Map images hidden for this view. The route is still drawn. To change the default, go to "
    "Profile → Training."
)
NO_ROUTE_TEXT = (
    "No route was included with this workout. Routes are sent when Include Route Data is on in "
    "Health Auto Export."
)
PREFETCH = re.compile(
    r"rel\s*=\s*[\"']?[^\"'>]*\b(prefetch|preload|prerender|preconnect|dns-prefetch)\b"
    r"|speculationrules",
    re.IGNORECASE,
)
MAX_PER_VIEW = 20
MAX_PER_PAGE = 80
BLOCK = 8
MAX_ZOOM = 15

# Synthetic uploads: (fixture, new id or None, day in March 2026, change). Newest first in
# the list, so the run with a route is the first row and the Latest workout.
UPLOADS = (
    ("run-route", "synthetic-outdoor-run", 9, None),
    ("run-route", "synthetic-run-no-route", 8, "no_route_no_distance"),
    ("run-route", "synthetic-run-zero", 7, "no_route_zero_distance"),
    ("strength", None, 6, None),
    ("indoor-walk", None, 5, None),
    ("pool-swim", None, 4, None),
    ("imperial", None, 3, None),
    # The V1 fixture has no id, so the receiver keeps it as an original only and it is never
    # listed. Giving it an id made it a usable record whose detail derives as "ready", which
    # is why the summary-only state is seeded separately (SUMMARY_ONLY below).
    ("v1", None, 1, None),
)
# A listed workout with no usable original, the `summary_only` case of design 3.1: only its
# dashboard record is stored, with no archived original to derive a detail from.
SUMMARY_ONLY = ("v1", "synthetic-summary-only", 2, None)


# --------------------------------------------------------------------------- harness


def _fixture(name: str, identifier: str | None, day: int, change: str | None) -> dict:
    text = (FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8")
    original = json.loads(text.replace("2026-03-01", f"2026-03-{day:02d}"))
    if identifier:
        original["id"] = identifier
    if change in {"no_route_no_distance", "no_route_zero_distance"}:
        original.pop("route", None)
        original.pop("walkingAndRunningDistance", None)
        if change == "no_route_no_distance":
            original.pop("distance", None)
        else:
            original["distance"] = {"qty": 0, "units": "km"}
    return original


def _png() -> bytes:
    """A 256 x 256 synthetic grey PNG with a grid, standing in for a map tile."""
    rows = bytearray()
    for y in range(256):
        rows.append(0)
        for x in range(256):
            shade = 150 if x % 64 == 0 or y % 64 == 0 else 214
            rows.extend((shade, shade, shade + 10))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 256, 256, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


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
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
            "client": ("127.0.0.1", 40123),
            "server": ("127.0.0.1", 8743),
        },
        receive,
        send,
    )
    return events[0]["status"], b"".join(event.get("body", b"") for event in events[1:])


@dataclass
class Harness:
    base: str
    home: Path
    work: Path
    refs: dict = field(default_factory=dict)
    listed: list = field(default_factory=list)
    results: dict = field(default_factory=dict)

    # Preferences are written straight to the store the app reads on every request.
    def clear_preference(self) -> None:
        with closing(sqlite3.connect(self.home / "profile.sqlite3")) as connection, connection:
            connection.execute("DELETE FROM training_preference")

    def set_preference(self, mode: str, zoom: int = MAX_ZOOM) -> None:
        from api.training_preferences import TrainingPreferenceStore

        TrainingPreferenceStore(self.home).save(
            {"map_mode": mode, "map_max_zoom": zoom, "hr_zone_upper": None, "hr_zone_note": None}
        )

    def break_preference(self) -> None:
        with closing(sqlite3.connect(self.home / "profile.sqlite3")) as connection, connection:
            connection.execute(
                "INSERT INTO training_preference VALUES (1, ?) ON CONFLICT(slot) DO UPDATE "
                "SET data = excluded.data",
                (b"\x00" * 64,),
            )

    def get(self, path: str) -> tuple[int, dict, bytes]:
        request = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:  # loopback only
                return response.status, _headers(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, _headers(error.headers), error.read()

    def run(self, scenario: str, **options) -> dict:
        config = {
            "base": self.base,
            "packageJson": str(WEB_PACKAGE),
            "png": str(self.work / "tile.png"),
            "scenario": scenario,
            "refs": self.refs,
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
            timeout=420,
            check=False,
        )
        lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
        assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
        result = json.loads(lines[-1])
        if os.environ.get(LOG_DIR):
            # Optional evidence: the raw observations of each run, for the QA report.
            (Path(os.environ[LOG_DIR]) / path.name.replace("config-", "result-")).write_text(
                json.dumps(result, indent=1), encoding="utf-8"
            )
        assert "error" not in result, result["error"]
        return result["steps"]


def _headers(message) -> dict:
    collected: dict[str, list[str]] = {}
    for key, value in message.items():
        collected.setdefault(key.lower(), []).append(value)
    return collected


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    import uvicorn

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    work = tmp_path_factory.mktemp("workout-browser")
    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    (work / "tile.png").write_bytes(_png())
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

        # Upload the synthetic workouts through the real receiver path.
        receiver = create_app(home, config)
        token = (home / "upload-token").read_text(encoding="utf-8").strip()
        originals = [_fixture(*upload) for upload in UPLOADS]
        body = json.dumps({"data": {"workouts": originals}}).encode()
        status, answer = asyncio.run(
            _asgi_post(
                receiver,
                local_sync.ROUTE,
                body,
                {
                    "host": "127.0.0.1",
                    "content-type": "application/json",
                    "authorization": f"Bearer {token}",
                    "content-length": str(len(body)),
                },
            )
        )
        assert status == 200, answer
        from api.apple_full_export import parse_full_export
        from api.sync_store import SyncStore

        summary_only = json.dumps({"data": {"workouts": [_fixture(*SUMMARY_ONLY)]}}).encode()
        records = [item for item in parse_full_export(summary_only) if item["kind"] == "workout"]
        assert len(records) == 1
        SyncStore(home).save("apple", records)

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

        harness = Harness(base=f"http://127.0.0.1:{port}", home=home, work=work)
        status, _, raw = harness.get("/v1/training/workouts?limit=100&timezone=UTC")
        assert status == 200
        harness.listed = json.loads(raw)["workouts"]
        days = {item["local_date"][-2:]: item for item in harness.listed}
        harness.refs = {
            "route": days["09"]["ref"],
            "no_route": days["08"]["ref"],
            "zero": days["07"]["ref"],
            "strength": days["06"]["ref"],
            "indoor": days["05"]["ref"],
            "pool": days["04"]["ref"],
            "v1": days["02"]["ref"],
        }
        try:
            yield harness
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


@pytest.fixture
def h(harness):
    harness.clear_preference()
    yield harness
    harness.clear_preference()


# --------------------------------------------------------------------------- assertions


def tile_parts(url: str) -> tuple[int, int, int]:
    match = TILE_URL.fullmatch(url)
    assert match, url
    z, x, y = (int(part) for part in match.groups())
    assert 3 <= z <= MAX_ZOOM, url
    assert 0 <= x < 2**z and 0 <= y < 2**z, url
    return z, x, y


def assert_clean_tiles(tiles: list, origin: str, *, cap: int = MAX_ZOOM) -> None:
    """Every tile request: the fixed pattern, in range, origin-only Referer, no cookie."""
    for tile in tiles:
        z, _, _ = tile_parts(tile["url"])
        assert z <= cap, tile
        assert tile["referer"] == origin + "/", tile
        assert tile["cookie"] is None, tile
    urls = [tile["url"] for tile in tiles]
    assert len(urls) == len(set(urls)), "a tile URL was requested twice"


def one_block(tiles: list) -> set:
    urls = {tile["url"] for tile in tiles}
    assert len(tiles) == BLOCK and len(urls) == BLOCK, tiles
    parts = sorted(tile_parts(url) for url in urls)
    assert len({z for z, _, _ in parts}) == 1
    xs = sorted({x for _, x, _ in parts})
    ys = sorted({y for _, _, y in parts})
    assert len(xs) == 4 and len(ys) == 2, parts  # the fixed 4 x 2 block
    return urls


def assert_quiet(result: dict, *, allow: tuple = ()) -> None:
    """No console errors, no page errors, no CSP violations, no request to another host."""
    errors = [
        entry
        for entry in result["console"]
        if entry["type"] == "error"
        and not any(text in entry["text"] or text in entry["url"] for text in allow)
    ]
    assert errors == [], errors
    assert result["pageErrors"] == [], result["pageErrors"]
    assert result["external"] == [], result["external"]


# --------------------------------------------------------------------------- headers


def test_served_pages_send_the_decided_policy_and_no_prefetch(h):
    """CSP equality over the pages the browser loads, in every mode, through the socket."""
    route, unknown = h.refs["route"], "0" * 32
    shared = [
        "/",
        "/profile",
        "/records",
        "/panels",
        "/sync.js",
        "/theme.js",
        "/health-ui.css",
        "/workout.css",
        "/workout.js",
        "/workout-map.js",
        "/workout-icons.js",
        "/profile.js",
        "/v1/training/workouts",
        f"/v1/training/workouts/{route}",
        "/v1/training/preferences",
        f"/training/workouts/{unknown}",
        f"/training/workouts/{route.upper()}",
        f"/training/workouts/{route}/",
        "/no-such-page",
    ]
    for mode in (None, "auto", "ask", "off", "unreadable"):
        h.clear_preference()
        if mode == "unreadable":
            h.break_preference()
        elif mode:
            h.set_preference(mode)
        status, headers, page = h.get(f"/training/workouts/{route}")
        assert status == 200
        expected = TILE_CSP if mode in {None, "auto", "ask"} else DEFAULT_CSP
        assert headers["content-security-policy"] == [expected], mode
        assert headers["referrer-policy"] == ["no-referrer"]
        assert "link" not in headers and "speculation-rules" not in headers
        assert PREFETCH.search(page.decode()) is None
        for path in shared:
            status, headers, body = h.get(path)
            assert headers["content-security-policy"] == [DEFAULT_CSP], (mode, path, status)
            assert "link" not in headers and "speculation-rules" not in headers, path
            if path in {"/", "/profile"}:
                assert PREFETCH.search(body.decode()) is None, path
    # The script's hard-coded host is the CSP's only image host.
    script = (CHECKOUT / "src" / "api" / "workout_map.js").read_text(encoding="utf-8")
    assert 'TILE_TEMPLATE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"' in script
    # DNS prefetch is off on the detail page (security I-1); its title is fixed (L2).
    page_source = (CHECKOUT / "src" / "api" / "workout_ui.html").read_text(encoding="utf-8")
    assert '<meta http-equiv="x-dns-prefetch-control" content="off">' in page_source
    assert f"<title>{PAGE_TITLE}</title>" in page_source


# --------------------------------------------------------------------------- default auto


VIEWS = [(320, "light"), (320, "dark"), (1280, "light"), (1280, "dark")]


@pytest.mark.parametrize(("width", "scheme"), VIEWS, ids=[f"{w}-{s}" for w, s in VIEWS])
def test_overview_list_and_detail_with_the_never_set_default(h, width, scheme):
    result = h.run("auto_default", width=width, scheme=scheme)
    h.results[(width, scheme)] = result
    route = h.refs["route"]

    # Overview with Latest workout and Workouts starred: a link, no map, no tile request.
    overview = result["overview"]
    assert overview["latestHref"] == f"/training/workouts/{route}"
    assert overview["tiles"] == 0 and overview["foreignImages"] == 0
    assert overview["overflow"] <= 0
    # An image aimed at the tile host is refused by the page CSP, not by a convention.
    assert overview["injectedTileRequests"] == 0
    assert any("tile.openstreetmap.org" in item["blocked"] for item in overview["csp"])

    # The Training list: every row links to its detail page; missing differs from zero.
    rows = result["list"]["rows"]
    assert result["list"]["tiles"] == 0 and result["list"]["overflow"] <= 0
    linked = [row["href"] for row in rows if row["href"]]
    assert all(re.fullmatch(r"/training/workouts/[0-9a-f]{32}", href) for href in linked)
    assert {f"/training/workouts/{ref}" for ref in h.refs.values()} <= set(linked)
    by_ref = {row["href"].rsplit("/", 1)[-1]: row for row in rows if row["href"]}
    assert by_ref[route]["icon"] and by_ref[route]["name"] == "Outdoor Run"
    assert "Distance not recorded" in by_ref[h.refs["no_route"]]["missing"]
    zero = by_ref[h.refs["zero"]]
    assert "Distance not recorded" not in zero["missing"] and "0 m" in zero["text"]
    assert result["list"]["clickedTo"] == f"/training/workouts/{route}"

    # The detail: one fixed 4 x 2 block once the map is in view, with the notice above it.
    detail = result["detail"]
    assert detail["tilesBeforeScroll"] in (0, BLOCK)  # 0 when the map starts below the fold
    one_block(result["tiles"])
    assert_clean_tiles(result["tiles"], h.base)
    facts = detail["facts"]
    assert facts["consent"] and facts["hide"] and not facts["show"]
    assert facts["notice"]["text"] == NOTICE and not facts["notice"]["clipped"]
    assert facts["notice"]["rect"]["bottom"] <= facts["frame"]["top"]
    assert facts["notice"]["rect"]["left"] >= 0
    assert facts["notice"]["rect"]["right"] <= facts["innerWidth"]
    assert facts["attribution"]["visible"]
    assert facts["attribution"]["href"] == "https://www.openstreetmap.org/copyright"
    assert facts["attribution"]["text"] == "© OpenStreetMap contributors"
    assert facts["title"] == PAGE_TITLE and detail["titleAtLoad"] == PAGE_TITLE
    assert detail["heartCaption"].startswith("Beats per minute. ")
    assert GROUPING_NOTE in detail["heartCaption"]
    assert facts["layerVisible"] and len(facts["tileImgs"]) == BLOCK
    assert all(img["loaded"] for img in facts["tileImgs"])
    assert all(img["referrerPolicy"] == "strict-origin" for img in facts["tileImgs"])
    assert facts["stageRole"] == "img" and facts["stageLabel"].startswith("Route map")
    assert facts["routePaths"] > 0 and facts["prefetch"] == 0
    assert facts["overflow"] <= 0
    assert facts["frame"]["right"] <= facts["innerWidth"]
    assert facts["theme"] == scheme
    if scheme == "dark":
        assert "invert(1)" in facts["layerFilter"]
    else:
        assert facts["layerFilter"] in ("none", "")
    if width == 320:
        assert facts["stageTransform"].startswith("scale(")
    # Missing versus zero in the summary tiles.
    tiles = {tile["key"]: tile for tile in detail["summary"]}
    assert not tiles["elevation_gain"]["missing"]
    assert tiles["elevation_gain"]["text"].startswith("Elevation gain 0 m")
    # The detail page document carries the tile policy; every other document the default.
    documents = result["documents"]
    for document in documents:
        expected = (
            TILE_CSP if document["url"].endswith(f"/training/workouts/{route}") else (DEFAULT_CSP)
        )
        assert document["csp"] == [expected], document
    # Keyboard: Hide map and the Profile link come before the zoom buttons and attribution.
    order = detail["tabOrder"]
    for earlier, later in (("map-hide", "Zoom out"), ("map-profile-link", "Zoom in")):
        if later in order:
            assert earlier in order and order.index(earlier) < order.index(later), order
    assert_quiet(result)


def test_the_same_eight_tiles_at_every_width(h):
    blocks = {}
    for width, scheme in VIEWS:
        result = h.results.get((width, scheme)) or h.run("auto_default", width=width, scheme=scheme)
        blocks[(width, scheme)] = {tile["url"] for tile in result["tiles"]}
    assert len({frozenset(urls) for urls in blocks.values()}) == 1, blocks
    assert all(len(urls) == BLOCK for urls in blocks.values())


# --------------------------------------------------------------------------- gates


def test_no_tiles_before_the_payload_while_hidden_prerendering_or_out_of_view(h):
    result = h.run("gates")
    assert result["payload"]["whileHeld"] == 0 and not result["payload"]["mapBeforeLoad"]
    assert result["payload"]["after"] == BLOCK
    assert result["hidden"]["whileHidden"] == 0 and result["hidden"]["after"] == BLOCK
    assert result["prerender"]["whilePrerendering"] == 0
    assert result["prerender"]["after"] == BLOCK
    below = result["below"]
    assert below["startsBelowFold"], below
    assert below["atLoad"] == 0 and below["at15"] == 0 and below["after"] == BLOCK
    assert 0.05 < below["ratio15"] < 0.25, below
    # No route: a missing-data state, no map and no request.
    assert result["noRoute"]["tiles"] == 0
    assert result["noRoute"]["facts"]["missing"] == NO_ROUTE_TEXT
    assert not result["noRoute"]["facts"]["consent"] and result["noRoute"]["facts"]["frame"] is None
    # Strength: the map section is left out; not-recorded tiles say so.
    strength = result["strength"]
    assert strength["tiles"] == 0 and not strength["facts"]["section"]
    assert any(tile["missing"] and "Not recorded" in tile["text"] for tile in strength["summary"])
    # A Version 1 workout: the summary-only state, no map and no request.
    assert result["summaryOnly"]["state"] == SUMMARY_ONLY_TEXT
    assert result["summaryOnly"]["tiles"] == 0 and not result["summaryOnly"]["mapShown"]
    # Twenty resizes inside 300 ms after the block loaded: no new request, same block.
    assert result["resize"]["before"] == BLOCK and result["resize"]["after"] == BLOCK
    for name in ("payload", "hidden", "prerender", "below", "resize"):
        assert_clean_tiles(result[name]["log"], h.base)
        assert_quiet(result[name]["quiet"])


# --------------------------------------------------------------------------- caps


def test_zoom_clicks_respect_the_per_view_and_per_page_caps_without_duplicates(h):
    result = h.run("caps")
    tiles = result["tiles"]
    assert_clean_tiles(tiles, h.base)  # includes: no URL twice
    assert len(tiles) <= MAX_PER_PAGE
    assert all(0 <= step["new"] <= MAX_PER_VIEW for step in result["steps"])
    assert all(step["new"] in (0, BLOCK) for step in result["steps"])
    zooms = [step["zoomIn"] for step in result["steps"]]
    assert zooms, result
    # Returning to a zoom already shown requests nothing new.
    assert result["returnToFit"]["new"] == 0
    levels = {tile_parts(tile["url"])[0] for tile in tiles}
    assert max(levels) == MAX_ZOOM and len(levels) == len(tiles) // BLOCK
    assert min(levels) >= result["fitZoom"] - 2
    assert_quiet(result)


def test_failed_tiles_fall_back_and_try_map_again_stays_within_the_cap(h):
    result = h.run("retry_all_fail")
    assert result["first"]["status"] == FAILED_TEXT and result["first"]["retry"]
    assert not result["first"]["layerVisible"]
    # No automatic retry.
    assert result["first"]["laterRequests"] == 0
    clicks = result["clicks"]
    tiles = result["tiles"]
    assert 1 <= clicks <= MAX_PER_PAGE // BLOCK - 1
    # Each URL repeats only because the owner clicked Try map again (by design, not a duplicate).
    counts: dict[str, int] = {}
    for tile in tiles:
        counts[tile["url"]] = counts.get(tile["url"], 0) + 1
    assert max(counts.values()) <= clicks + 1
    assert len(counts) == BLOCK
    assert len(tiles) <= MAX_PER_PAGE
    assert result["end"]["retryVisible"] is False
    # At the cap a zoom change requests nothing and says the limit was reached.
    assert result["afterZoom"]["new"] == 0
    assert result["afterZoom"]["status"] == CAP_TEXT
    for tile in tiles:
        tile_parts(tile["url"])
        assert tile["referer"] == h.base + "/"


def test_try_map_again_requests_only_tiles_that_did_not_load(h):
    result = h.run("retry_partial")
    assert result["first"]["status"] == FAILED_TEXT and result["first"]["retry"]
    assert result["after"]["layerVisible"] and result["after"]["loaded"] == BLOCK
    assert result["after"]["status"] == "" or result["after"]["status"].startswith("Trying")
    repeated = result["repeated"]
    assert len(result["loadedBefore"]) == BLOCK - 1, result["loadedBefore"]
    assert len(repeated) == 1, repeated
    # Only tiles that had not loaded are asked for again; loaded ones are reused.
    assert set(repeated) <= set(result["blockAfter"]) - set(result["loadedBefore"])
    assert len(result["tiles"]) <= MAX_PER_PAGE


def test_timed_out_tiles_fall_back_without_retrying(h):
    result = h.run("timeout")
    assert result["at7s"]["status"] == ""
    assert result["at10s"]["status"] == FAILED_TEXT and result["at10s"]["retry"]
    assert result["requests"] == BLOCK and result["laterRequests"] == 0


def test_an_offline_browser_requests_no_tiles(h):
    result = h.run("offline")
    assert result["tiles"] == 0 and result["status"] == FAILED_TEXT


# --------------------------------------------------------------------------- modes


def test_ask_mode_waits_for_show_map_and_hide_map_stops_everything(h):
    h.set_preference("ask")
    result = h.run("ask")
    assert result["document"]["csp"] == [TILE_CSP]
    before = result["before"]
    assert before["consent"] and before["show"] and not before["hide"]
    assert before["notice"]["text"] == NOTICE_ASK and result["beforeTiles"] == 0
    # No link to the tile host until Show map (security I-1).
    assert before["attribution"] is None and before["title"] == PAGE_TITLE
    assert result["afterShow"] == BLOCK and result["hideFocused"]
    hidden = result["hidden"]
    assert hidden["tileImgs"] == [] and hidden["anyTileSrc"] == 0
    assert hidden["line"] == HIDDEN_TEXT and hidden["lineLink"] == "/profile#training"
    assert not hidden["consent"] and not hidden["retryExists"]
    assert hidden["attribution"] is None
    assert result["afterHideZoom"] == 0
    # Not saved: the next page view asks again.
    reload = result["reload"]
    assert reload["show"] and not reload["hide"] and result["reloadTiles"] == 0
    assert_clean_tiles(result["tiles"], h.base)
    assert_quiet(result)


def test_auto_mode_hide_map_blocks_zoom_and_is_not_saved(h):
    h.set_preference("auto")
    result = h.run("auto_hide")
    assert result["document"]["csp"] == [TILE_CSP]
    assert result["first"] == BLOCK
    hidden = result["hidden"]
    assert hidden["tileImgs"] == [] and hidden["anyTileSrc"] == 0 and not hidden["layerVisible"]
    assert hidden["line"] == HIDDEN_TEXT and hidden["lineLink"] == "/profile#training"
    assert not hidden["retryExists"] and hidden["attribution"] is None
    assert result["afterHideZoom"] == 0
    assert result["reload"]["hide"] and result["reload"]["layerVisible"]
    assert result["reload"]["loaded"] == BLOCK
    assert_quiet(result)


def test_off_mode_draws_the_route_without_tiles_and_the_csp_refuses_them(h):
    h.set_preference("off")
    result = h.run("off")
    assert result["document"]["csp"] == [DEFAULT_CSP]
    facts = result["facts"]
    assert facts["section"] and facts["routePaths"] > 0
    assert not facts["consent"] and not facts["show"] and not facts["hide"]
    assert facts["line"] is None and result["tiles"] == 0
    assert facts["attribution"] is None and facts["title"] == PAGE_TITLE
    assert result["injectedTileRequests"] == 0
    assert any("tile.openstreetmap.org" in item["blocked"] for item in result["csp"])
    assert_quiet(result, allow=("Content Security Policy",))


def test_the_zoom_cap_in_the_preference_bounds_every_tile(h):
    h.set_preference("auto", zoom=12)
    result = h.run("zoom_cap")
    assert result["tiles"], result
    assert_clean_tiles(result["tiles"], h.base, cap=12)
    assert result["zoomInDisabled"]


def test_an_unreadable_setting_fails_closed(h):
    h.break_preference()
    result = h.run("unreadable")
    assert result["document"]["csp"] == [DEFAULT_CSP]
    facts = result["facts"]
    assert facts["line"] == UNREADABLE_TEXT
    assert not facts["consent"] and not facts["show"] and not facts["hide"]
    assert facts["attribution"] is None
    assert result["tiles"] == 0 and facts["routePaths"] > 0
    profile = result["profile"]
    assert profile["unreadableShown"] and profile["checked"] == []
    # Only the deliberate 503 of the unreadable setting; the routine probe now answers 200.
    assert_quiet(result, allow=("/v1/training/preferences",))


@pytest.mark.parametrize("width", [320, 1280])
def test_profile_training_save_changes_the_next_page_view(h, width):
    result = h.run("profile_save", width=width)
    assert result["initial"]["checked"] == ["auto"]
    assert result["initial"]["saved"].startswith("Not saved yet")
    assert result["initial"]["overflow"] <= 0
    assert result["initial"]["notice"] == PROFILE_NOTICE
    off = result["off"]
    assert off["saveStatus"] == "Training settings saved."
    assert off["csp"] == [DEFAULT_CSP] and not off["facts"]["consent"] and off["tiles"] == 0
    ask = result["ask"]
    assert ask["csp"] == [TILE_CSP] and ask["facts"]["show"] and ask["tiles"] == 0
    auto = result["auto"]
    assert auto["csp"] == [TILE_CSP] and auto["facts"]["hide"] and auto["tiles"] == BLOCK
    assert_clean_tiles(result["tiles"], h.base)
    # A profile never saved: the routine probe answers 200, so no console error at all.
    assert_quiet(result)


# --------------------------------------------------------------------------- failure states


@pytest.mark.parametrize("width", [320, 1280])
def test_unreadable_details_and_a_missing_map_script_show_calm_states(h, width):
    """`detail: "unavailable"` rows, the two kinds of 503 and a map script that did not load.

    The list and detail answers are rewritten in the browser with synthetic values; the
    backend's own 503 for a damaged detail is covered by its unit tests.
    """
    result = h.run("states", width=width)
    route = h.refs["route"]
    latest = result["latest"]
    assert not latest["link"] and latest["note"] == UNAVAILABLE_ROW_TEXT
    assert "duration" in latest["stats"] and latest["overflow"] <= 0
    rows = result["rows"]
    first = rows[0]
    assert first["href"] is None and first["note"] == UNAVAILABLE_ROW_TEXT
    assert "Outdoor Run" in first["text"]
    others = [row["href"] for row in rows[1:] if row["href"]]
    assert f"/training/workouts/{route}" not in others and others
    assert result["listOverflow"] <= 0
    unreadable = result["unreadable"]
    assert unreadable["status"] == UNAVAILABLE_PAGE_TEXT
    assert unreadable["error"] == "" and unreadable["retryHidden"] and unreadable["bodyHidden"]
    assert unreadable["title"] == PAGE_TITLE and unreadable["overflow"] <= 0
    storage = result["storage"]
    assert storage["error"] == STORAGE_TEXT and not storage["retryHidden"]
    assert storage["status"] == ""
    script = result["noScript"]
    assert script["facts"]["missing"] == MAP_NOT_SHOWN_TEXT
    assert script["facts"]["section"] and script["facts"]["frame"] is None
    assert script["tiles"] == 0 and script["facts"]["title"] == PAGE_TITLE
    # Only the deliberate 503 answers and the refused map script appear as console errors.
    assert_quiet(result, allow=("503", "workout-map.js", "net::ERR_FAILED"))


# --------------------------------------------------------------------------- time zones


def test_dates_follow_the_browser_zone_across_a_dst_change(h):
    """9 Mar 2026 07:00 UTC is 00:00 PDT (DST began 8 Mar); 8 Mar 07:00 UTC is 23:00 PST 7 Mar."""
    la = h.run("zones", zone="America/Los_Angeles")
    sydney = h.run("zones", zone="Australia/Sydney")
    assert "9 Mar 2026" in la["detailWhen"] and "8 Mar" not in la["detailWhen"]
    assert "7 Mar 2026" in la["noRouteRow"]
    assert "9 Mar 2026" in sydney["detailWhen"]
    assert "8 Mar 2026" in sydney["noRouteRow"]


# --------------------------------------------------------------------------- Node driver


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const png = readFileSync(config.png)
const refs = config.refs
const TILE_HOST = "tile.openstreetmap.org"
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const contexts = []

async function session(options = {}) {
  const {
    width = 1280, height = 900, scheme = "light", zone = "Australia/Sydney",
    tileMode = "fulfil", gate = null, favorites = null, holdDetail = false,
  } = options
  const context = await browser.newContext({
    viewport: { width, height }, colorScheme: scheme, locale: "en-AU", timezoneId: zone,
    serviceWorkers: "block",
  })
  contexts.push(context)
  const log = { tiles: [], external: [], console: [], pageErrors: [], documents: [] }
  const state = { tileMode, hold: null }
  let release = () => {}
  if (holdDetail) state.hold = new Promise((resolve) => { release = resolve })
  await context.route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin === base.origin) {
      if (state.hold && /^\/v1\/training\/workouts\/[0-9a-f]{32}$/.test(url.pathname)) await state.hold
      return route.continue()
    }
    if (url.hostname === TILE_HOST) {
      const headers = await request.allHeaders()
      log.tiles.push({ url: request.url(), referer: headers.referer ?? null, cookie: headers.cookie ?? null })
      const mode = typeof state.tileMode === "function" ? state.tileMode(request.url()) : state.tileMode
      try {
        if (mode === "abort") return await route.abort("failed")
        if (mode === "abortLate") {
          await sleep(1500)
          return await route.abort("failed")
        }
        if (mode === "hang") {
          await sleep(12000)
          return await route.abort("timedout")
        }
        return await route.fulfill({ status: 200, contentType: "image/png", body: png })
      } catch {
        return undefined
      }
    }
    log.external.push(request.url())
    return route.abort()
  })
  await context.addInitScript(([gateState, ids]) => {
    window.__csp = []
    document.addEventListener("securitypolicyviolation", (event) => {
      window.__csp.push({ blocked: event.blockedURI, directive: event.effectiveDirective })
    })
    if (ids) {
      try { localStorage.setItem("personal-health:overview-favorites:v1", JSON.stringify(ids)) } catch {}
    }
    if (gateState) {
      window.__gate = gateState
      Object.defineProperty(Document.prototype, "visibilityState", { configurable: true, get() { return window.__gate.visibility } })
      Object.defineProperty(Document.prototype, "hidden", { configurable: true, get() { return window.__gate.visibility !== "visible" } })
      Object.defineProperty(Document.prototype, "prerendering", { configurable: true, get() { return window.__gate.prerendering } })
      if (gateState.offline) Object.defineProperty(Navigator.prototype, "onLine", { configurable: true, get() { return false } })
    }
  }, [gate, favorites])
  const page = await context.newPage()
  page.on("console", (message) => {
    if (message.type() === "error") log.console.push({ type: "error", text: message.text(), url: message.location()?.url ?? "" })
  })
  page.on("pageerror", (error) => log.pageErrors.push(String(error)))
  page.on("response", async (response) => {
    if (response.request().resourceType() !== "document") return
    const headers = await response.headersArray()
    log.documents.push({
      url: response.url(),
      status: response.status(),
      csp: headers.filter((item) => item.name.toLowerCase() === "content-security-policy").map((item) => item.value),
    })
  })
  return { context, page, log, state, release: () => release() }
}

function quiet(s) {
  return { console: s.log.console, pageErrors: s.log.pageErrors, external: s.log.external }
}

async function waitFor(predicate, timeout = 6000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (await predicate()) return true
    await sleep(100)
  }
  return false
}

async function settle(s, count, timeout = 6000) {
  await waitFor(() => s.log.tiles.length >= count, timeout)
  await sleep(1000)
  return s.log.tiles.length
}

async function openDetail(s, ref) {
  await s.page.goto(`${base.origin}/training/workouts/${ref}`)
  await s.page.waitForSelector("#workout-body:not([hidden])", { timeout: 15000 })
}

async function centreMap(page) {
  await page.evaluate(() => document.querySelector(".workout-map-frame")?.scrollIntoView({ block: "center" }))
}

async function facts(page) {
  return page.evaluate(() => {
    const q = (selector) => document.querySelector(selector)
    const box = (node) => {
      if (!node || node.getClientRects().length === 0) return null
      const { top, bottom, left, right, width, height } = node.getBoundingClientRect()
      return { top, bottom, left, right, width, height }
    }
    const shown = (node) => Boolean(node) && !node.closest("[hidden]") && node.getClientRects().length > 0
    const layer = q(".workout-map-tiles")
    const stage = q(".workout-map-stage")
    const notice = q("#map-notice")
    const attribution = q(".workout-map-attribution")
    const images = [...document.querySelectorAll("img")]
    const tileImages = images.filter((img) => (img.getAttribute("src") || "").includes("tile.openstreetmap.org"))
    return {
      section: shown(q("#map-section")),
      consent: shown(q("#map-consent")),
      notice: shown(notice) ? { text: notice.textContent.trim(), rect: box(notice), clipped: notice.scrollWidth > notice.clientWidth } : null,
      show: shown(q("#map-show")),
      hide: shown(q("#map-hide")),
      frame: box(q(".workout-map-frame")),
      stageRole: stage?.getAttribute("role") ?? null,
      stageLabel: stage?.getAttribute("aria-label") ?? "",
      stageTransform: stage?.style.transform ?? "",
      routePaths: document.querySelectorAll(".workout-map-route path").length,
      layerVisible: shown(layer),
      layerFilter: layer ? getComputedStyle(layer).filter : null,
      tileImgs: tileImages.map((img) => ({ src: img.getAttribute("src"), loaded: img.complete && img.naturalWidth > 0, referrerPolicy: img.referrerPolicy, crossOrigin: img.crossOrigin })),
      anyTileSrc: images.filter((img) => (img.currentSrc || img.src || "").includes("tile.openstreetmap.org")).length,
      loaded: tileImages.filter((img) => img.complete && img.naturalWidth > 0 && img.isConnected).length,
      attribution: attribution ? { visible: shown(attribution), href: attribution.href, text: attribution.textContent } : null,
      status: q(".workout-map-status")?.textContent ?? "",
      retry: shown(q(".workout-map-retry")),
      retryExists: Boolean(q(".workout-map-retry")),
      line: shown(q("#map-line")) ? q("#map-line").textContent.trim() : null,
      lineLink: q("#map-line a")?.getAttribute("href") ?? null,
      missing: shown(q("#map-missing")) ? q("#map-missing").textContent.trim() : null,
      zoomInDisabled: q('button[aria-label="Zoom in"]')?.disabled ?? null,
      zoomOutDisabled: q('button[aria-label="Zoom out"]')?.disabled ?? null,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      theme: document.documentElement.dataset.theme,
      prefetch: document.querySelectorAll('link[rel~="prefetch"],link[rel~="preload"],link[rel~="prerender"],link[rel~="preconnect"],link[rel~="dns-prefetch"],script[type="speculationrules"]').length,
      innerWidth,
      innerHeight,
      title: document.title,
      csp: window.__csp ?? [],
    }
  })
}

async function summary(page) {
  return page.evaluate(() => [...document.querySelectorAll(".workout-tile")].map((tile) => ({
    key: tile.dataset.tile, missing: tile.classList.contains("is-missing"), text: tile.innerText.replace(/\s+/g, " ").trim(),
  })))
}

async function tabOrder(page, count = 60) {
  // Start from the first element in the document, the skip link.
  await page.evaluate(() => document.querySelector(".health-skip-link").focus())
  const order = ["skip"]
  for (let index = 0; index < count; index += 1) {
    await page.keyboard.press("Tab")
    order.push(await page.evaluate(() => {
      const node = document.activeElement
      return node?.id || node?.getAttribute("aria-label") || (node?.textContent || "").trim().slice(0, 40)
    }))
  }
  return order
}

function documentFor(s, ref) {
  return [...s.log.documents].reverse().find((item) => item.url.endsWith(`/training/workouts/${ref}`))
}

async function injectTile(page) {
  await page.evaluate(() => {
    const img = new Image()
    img.src = "https://tile.openstreetmap.org/3/4/2.png"
    document.body.append(img)
  })
  await sleep(800)
}

const scenarios = {
  async auto_default({ width, scheme }) {
    const s = await session({ width, scheme, favorites: ["latest-workout", "workouts"] })
    const { page } = s
    const result = {}
    await page.goto(`${base.origin}/#overview`)
    await page.waitForSelector("#latest-workout-body:not([hidden]) .latest-workout-link", { timeout: 15000 })
    await sleep(500)
    const before = s.log.tiles.length
    await injectTile(page)
    result.overview = {
      latestHref: await page.locator(".latest-workout-link").first().getAttribute("href"),
      tiles: before,
      injectedTileRequests: s.log.tiles.length - before,
      foreignImages: await page.evaluate(() => [...document.images].filter((img) => !img.src.startsWith(location.origin) && !img.src.includes("tile.openstreetmap.org/3/4/2")).length),
      overflow: await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
      csp: await page.evaluate(() => window.__csp),
    }
    const tilesAfterOverview = s.log.tiles.length
    await page.goto(`${base.origin}/#training`)
    await page.reload()
    await page.waitForSelector("#workouts a.workout-row", { timeout: 15000 })
    await sleep(500)
    const rows = await page.evaluate(() => [...document.querySelectorAll("#workouts > li")].map((item) => ({
      href: item.querySelector("a")?.getAttribute("href") ?? null,
      name: item.querySelector(".workout-name")?.textContent ?? null,
      icon: Boolean(item.querySelector(".workout-chip svg")),
      missing: [...item.querySelectorAll(".workout-missing")].map((node) => node.textContent),
      text: item.innerText.replace(/\s+/g, " "),
    })))
    result.list = {
      rows,
      tiles: s.log.tiles.length - tilesAfterOverview,
      overflow: await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
    }
    const tilesBeforeDetail = s.log.tiles.length
    await page.locator(`#workouts a[href="/training/workouts/${refs.route}"]`).click()
    await page.waitForURL(`**/training/workouts/${refs.route}`)
    result.list.clickedTo = new URL(page.url()).pathname
    await page.waitForSelector("#workout-body:not([hidden])", { timeout: 15000 })
    await sleep(1200)
    const tilesBeforeScroll = s.log.tiles.length - tilesBeforeDetail
    const titleAtLoad = await page.title()
    const heartCaption = (await page.locator("#heart-body figcaption").first().textContent()).trim()
    await centreMap(page)
    await settle(s, tilesBeforeDetail + 8)
    result.detail = {
      tilesBeforeScroll,
      titleAtLoad,
      heartCaption,
      facts: await facts(page),
      summary: await summary(page),
      tabOrder: await tabOrder(page),
    }
    result.tiles = s.log.tiles.slice(tilesBeforeDetail)
    result.overviewTiles = s.log.tiles.slice(0, tilesBeforeDetail).filter((tile) => !tile.url.endsWith("/3/4/2.png"))
    result.documents = s.log.documents
    // The injected Overview image is a deliberate CSP refusal, not an application error.
    result.console = s.log.console.filter((entry) => !(entry.text.includes("Content Security Policy") && entry.text.includes("/3/4/2.png")))
    result.pageErrors = s.log.pageErrors
    result.external = s.log.external
    return result
  },

  async gates() {
    const result = {}
    // 1. Nothing before the payload has loaded.
    {
      const s = await session({ holdDetail: true })
      s.page.goto(`${base.origin}/training/workouts/${refs.route}`).catch(() => {})
      await s.page.waitForSelector("#page-status", { timeout: 15000 })
      await sleep(1500)
      const whileHeld = s.log.tiles.length
      const mapBeforeLoad = await s.page.evaluate(() => Boolean(document.querySelector(".workout-map")))
      s.release()
      await s.page.waitForSelector("#workout-body:not([hidden])", { timeout: 15000 })
      await centreMap(s.page)
      result.payload = { whileHeld, mapBeforeLoad, after: await settle(s, 8), log: s.log.tiles, quiet: quiet(s) }
    }
    // 2. Nothing while the page is hidden; the block loads on visibilitychange.
    {
      const s = await session({ gate: { visibility: "hidden", prerendering: false } })
      await openDetail(s, refs.route)
      await centreMap(s.page)
      await sleep(1500)
      const whileHidden = s.log.tiles.length
      await s.page.evaluate(() => { window.__gate.visibility = "visible"; document.dispatchEvent(new Event("visibilitychange")) })
      result.hidden = { whileHidden, after: await settle(s, 8), log: s.log.tiles, quiet: quiet(s) }
    }
    // 3. Nothing while prerendering; the block loads on prerenderingchange.
    {
      const s = await session({ gate: { visibility: "visible", prerendering: true } })
      await openDetail(s, refs.route)
      await centreMap(s.page)
      await sleep(1500)
      const whilePrerendering = s.log.tiles.length
      await s.page.evaluate(() => { window.__gate.prerendering = false; document.dispatchEvent(new Event("prerenderingchange")) })
      result.prerender = { whilePrerendering, after: await settle(s, 8), log: s.log.tiles, quiet: quiet(s) }
    }
    // 4. Nothing while less than 25 % of the map is in view.
    {
      const s = await session({ height: 300 })
      await openDetail(s, refs.route)
      await s.page.evaluate(() => window.scrollTo(0, 0))
      await sleep(1500)
      const frame = await facts(s.page)
      const startsBelowFold = frame.frame !== null && frame.frame.top >= frame.innerHeight
      const atLoad = s.log.tiles.length
      const ratio15 = await s.page.evaluate(() => {
        const node = document.querySelector(".workout-map-frame")
        const rect = node.getBoundingClientRect()
        window.scrollBy(0, rect.top - innerHeight + rect.height * 0.15)
        const after = node.getBoundingClientRect()
        return (Math.min(after.bottom, innerHeight) - Math.max(after.top, 0)) / after.height
      })
      await sleep(1500)
      const at15 = s.log.tiles.length
      await centreMap(s.page)
      result.below = { startsBelowFold, atLoad, ratio15, at15, after: await settle(s, 8), log: s.log.tiles, quiet: quiet(s) }
    }
    // 5. A workout without a route, and a strength workout.
    {
      const s = await session()
      await openDetail(s, refs.no_route)
      await sleep(1500)
      result.noRoute = { tiles: s.log.tiles.length, facts: await facts(s.page) }
      await openDetail(s, refs.strength)
      await sleep(1500)
      result.strength = { tiles: s.log.tiles.length, facts: await facts(s.page), summary: await summary(s.page) }
      await openDetail(s, refs.v1)
      await sleep(1000)
      result.summaryOnly = {
        tiles: s.log.tiles.length,
        state: (await s.page.locator("#workout-state").textContent()).trim(),
        mapShown: (await facts(s.page)).section,
      }
    }
    // 6. Twenty resize events inside 300 ms request nothing new.
    {
      const s = await session()
      await openDetail(s, refs.route)
      await centreMap(s.page)
      const before = await settle(s, 8)
      const started = Date.now()
      for (let index = 0; index < 20; index += 1) {
        await s.page.setViewportSize({ width: index % 2 ? 1100 : 700, height: 900 })
      }
      const spent = Date.now() - started
      await sleep(1500)
      result.resize = { before, after: s.log.tiles.length, spent, log: s.log.tiles, quiet: quiet(s) }
    }
    return result
  },

  async caps() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await settle(s, 8)
    const fitZoom = Number((s.log.tiles[0]?.url.match(/org\/(\d+)\//) || [])[1])
    const steps = []
    const click = async (label) => {
      const before = s.log.tiles.length
      await page.getByRole("button", { name: label }).click()
      await settle(s, before + 8, 3000)
      steps.push({ zoomIn: label === "Zoom in", new: s.log.tiles.length - before })
    }
    while (!(await page.getByRole("button", { name: "Zoom out" }).isDisabled())) await click("Zoom out")
    while (!(await page.getByRole("button", { name: "Zoom in" }).isDisabled())) await click("Zoom in")
    const before = s.log.tiles.length
    for (let guard = 0; guard < 10; guard += 1) {
      const shown = await page.evaluate(() => document.querySelector(".workout-map-tiles img")?.getAttribute("src") ?? "")
      const zoom = Number((shown.match(/org\/(\d+)\//) || [])[1])
      if (!Number.isFinite(zoom) || zoom <= fitZoom) break
      await page.getByRole("button", { name: "Zoom out" }).click()
      await sleep(400)
    }
    await sleep(1000)
    return {
      fitZoom, steps, returnToFit: { new: s.log.tiles.length - before },
      tiles: s.log.tiles, ...quiet(s),
    }
  },

  async retry_all_fail() {
    const s = await session({ tileMode: "abort" })
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await waitFor(async () => (await facts(page)).status !== "", 10000)
    const first = await facts(page)
    const count = s.log.tiles.length
    await sleep(3000)
    first.laterRequests = s.log.tiles.length - count
    let clicks = 0
    while (clicks < 20) {
      const retry = page.getByRole("button", { name: "Try map again" })
      if (!(await retry.isVisible())) break
      await retry.click()
      clicks += 1
      await waitFor(async () => {
        const state = await facts(page)
        return state.status === "${FAILED}" || state.status.startsWith("The limit")
      }, 6000)
      await sleep(400)
    }
    const end = await facts(page)
    const before = s.log.tiles.length
    await page.getByRole("button", { name: "Zoom out" }).click()
    await sleep(1500)
    const afterZoom = await facts(page)
    return {
      first: { status: first.status, retry: first.retry, layerVisible: first.layerVisible, laterRequests: first.laterRequests },
      clicks,
      end: { retryVisible: end.retry, status: end.status },
      afterZoom: { new: s.log.tiles.length - before, status: afterZoom.status },
      tiles: s.log.tiles,
    }
  },

  async retry_partial() {
    const failedOnce = new Set()
    let first = null
    const s = await session({
      tileMode: (url) => {
        if (first === null) first = url
        if (url === first && !failedOnce.has(url)) {
          failedOnce.add(url)
          // Late, so the other seven tiles have loaded before the block fails.
          return "abortLate"
        }
        return "fulfil"
      },
    })
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await waitFor(async () => (await facts(page)).status !== "", 10000)
    await sleep(1000)
    const firstFacts = await facts(page)
    const loadedBefore = await page.evaluate(() => [...document.querySelectorAll(".workout-map-tiles img")].filter((img) => img.complete && img.naturalWidth > 0).map((img) => img.getAttribute("src")))
    const count = s.log.tiles.length
    await page.getByRole("button", { name: "Try map again" }).click()
    await settle(s, count + 1, 4000)
    const after = await facts(page)
    const blockAfter = await page.evaluate(() => [...document.querySelectorAll(".workout-map-tiles img")].map((img) => img.getAttribute("src")))
    return {
      first: { status: firstFacts.status, retry: firstFacts.retry },
      loadedBefore,
      blockAfter,
      repeated: s.log.tiles.slice(count).map((tile) => tile.url),
      after: { layerVisible: after.layerVisible, loaded: after.loaded, status: after.status },
      tiles: s.log.tiles,
    }
  },

  async timeout() {
    const s = await session({ tileMode: "hang" })
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await waitFor(() => s.log.tiles.length >= 8, 6000)
    const started = Date.now()
    await sleep(6500)
    const at7s = await facts(page)
    await waitFor(async () => (await facts(page)).status !== "", 6000)
    const at10s = await facts(page)
    at10s.elapsed = Date.now() - started
    const requests = s.log.tiles.length
    await sleep(3000)
    return {
      at7s: { status: at7s.status }, at10s: { status: at10s.status, retry: at10s.retry, elapsed: at10s.elapsed },
      requests, laterRequests: s.log.tiles.length - requests,
    }
  },

  async offline() {
    const s = await session({ gate: { visibility: "visible", prerendering: false, offline: true } })
    await openDetail(s, refs.route)
    await centreMap(s.page)
    await sleep(2000)
    return { tiles: s.log.tiles.length, status: (await facts(s.page)).status }
  },

  async ask() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await sleep(1500)
    const before = await facts(page)
    const beforeTiles = s.log.tiles.length
    await page.getByRole("button", { name: "Show map" }).click()
    const afterShow = await settle(s, 8)
    const hideFocused = await page.evaluate(() => document.activeElement?.id === "map-hide")
    await page.getByRole("button", { name: "Hide map" }).click()
    await sleep(500)
    const hidden = await facts(page)
    const count = s.log.tiles.length
    for (const label of ["Zoom in", "Zoom out", "Zoom out"]) {
      const button = page.getByRole("button", { name: label })
      if (!(await button.isDisabled())) await button.click()
      await sleep(400)
    }
    await sleep(1000)
    const afterHideZoom = s.log.tiles.length - count
    const reloadStart = s.log.tiles.length
    await page.reload()
    await page.waitForSelector("#workout-body:not([hidden])")
    await centreMap(page)
    await sleep(1500)
    return {
      document: documentFor(s, refs.route), before, beforeTiles, afterShow, hideFocused, hidden,
      afterHideZoom, reload: await facts(page), reloadTiles: s.log.tiles.length - reloadStart,
      tiles: s.log.tiles.slice(0, reloadStart), ...quiet(s),
    }
  },

  async auto_hide() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    const first = await settle(s, 8)
    await page.getByRole("button", { name: "Hide map" }).click()
    await sleep(500)
    const hidden = await facts(page)
    const count = s.log.tiles.length
    for (const label of ["Zoom in", "Zoom out", "Zoom out"]) {
      const button = page.getByRole("button", { name: label })
      if (!(await button.isDisabled())) await button.click()
      await sleep(400)
    }
    await sleep(1000)
    const afterHideZoom = s.log.tiles.length - count
    await page.reload()
    await page.waitForSelector("#workout-body:not([hidden])")
    await centreMap(page)
    await waitFor(async () => (await facts(page)).loaded >= 8, 6000)
    return {
      document: documentFor(s, refs.route), first, hidden, afterHideZoom, reload: await facts(page), ...quiet(s),
    }
  },

  async off() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await sleep(1500)
    const result = { document: documentFor(s, refs.route), facts: await facts(page), tiles: s.log.tiles.length }
    const before = s.log.tiles.length
    await injectTile(page)
    result.injectedTileRequests = s.log.tiles.length - before
    result.csp = await page.evaluate(() => window.__csp)
    return { ...result, ...quiet(s) }
  },

  async zoom_cap() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await settle(s, 8)
    let guard = 0
    while (!(await page.getByRole("button", { name: "Zoom in" }).isDisabled()) && guard < 10) {
      const before = s.log.tiles.length
      await page.getByRole("button", { name: "Zoom in" }).click()
      await settle(s, before + 8, 3000)
      guard += 1
    }
    return { tiles: s.log.tiles, zoomInDisabled: await page.getByRole("button", { name: "Zoom in" }).isDisabled() }
  },

  async unreadable() {
    const s = await session()
    const { page } = s
    await openDetail(s, refs.route)
    await centreMap(page)
    await sleep(1500)
    const result = { document: documentFor(s, refs.route), facts: await facts(page), tiles: s.log.tiles.length }
    await page.goto(`${base.origin}/profile#training`)
    await page.waitForSelector("#training-form:not([hidden])", { timeout: 15000 })
    result.profile = await page.evaluate(() => ({
      unreadableShown: !document.getElementById("training-unreadable").hidden,
      checked: [...document.querySelectorAll('input[name="map_mode"]:checked')].map((input) => input.value),
      text: document.getElementById("training-unreadable").textContent.trim(),
    }))
    return { ...result, ...quiet(s) }
  },

  async profile_save({ width }) {
    const s = await session({ width })
    const { page } = s
    const result = {}
    const choose = async (mode) => {
      await page.goto(`${base.origin}/profile#training`)
      await page.waitForSelector("#training-form:not([hidden])", { timeout: 15000 })
      await page.locator(`#training-mode-${mode}`).check()
      await page.getByRole("button", { name: "Save training settings" }).click()
      await waitFor(async () => (await page.locator("#training-save-status").textContent()) === "Training settings saved.", 8000)
      return page.locator("#training-save-status").textContent()
    }
    const view = async () => {
      const before = s.log.tiles.length
      await openDetail(s, refs.route)
      await centreMap(page)
      await settle(s, before + 8, 3000)
      return { csp: documentFor(s, refs.route).csp, facts: await facts(page), tiles: s.log.tiles.length - before }
    }
    await page.goto(`${base.origin}/profile#training`)
    await page.waitForSelector("#training-form:not([hidden])", { timeout: 15000 })
    result.initial = await page.evaluate(() => ({
      notice: document.getElementById("training-map-notice").textContent.trim(),
      checked: [...document.querySelectorAll('input[name="map_mode"]:checked')].map((input) => input.value),
      saved: document.getElementById("training-saved").textContent.trim(),
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    }))
    const offStatus = await choose("off")
    result.off = { saveStatus: offStatus, ...(await view()) }
    await choose("ask")
    result.ask = await view()
    await choose("auto")
    result.auto = await view()
    return { ...result, tiles: s.log.tiles, ...quiet(s) }
  },

  async states({ width }) {
    const result = { console: [], pageErrors: [], external: [] }
    const collect = (s) => {
      result.console.push(...s.log.console)
      result.pageErrors.push(...s.log.pageErrors)
      result.external.push(...s.log.external)
    }
    const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    // 1. The newest workout's stored detail could not be read: summary values, a note, no link.
    {
      const s = await session({ width, favorites: ["latest-workout", "workouts"] })
      // Registered after the catch-all, so it runs first; only the list request matches.
      await s.context.route(/\/v1\/training\/workouts\?/, async (route) => {
        const response = await route.fetch()
        const json = await response.json()
        json.workouts = json.workouts.map((item) => (item.ref === refs.route ? { ...item, detail: "unavailable" } : item))
        await route.fulfill({ response, json })
      })
      await s.page.goto(`${base.origin}/#overview`)
      await s.page.waitForSelector("#latest-workout-body:not([hidden]) .workout-unavailable", { timeout: 15000 })
      result.latest = await s.page.evaluate(() => ({
        link: Boolean(document.querySelector(".latest-workout-link")),
        note: document.querySelector("#latest-workout-body .workout-unavailable")?.textContent ?? null,
        stats: [...document.querySelectorAll(".latest-workout-stats > div")].map((node) => node.dataset.stat),
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      }))
      await s.page.goto(`${base.origin}/#training`)
      await s.page.reload()
      await s.page.waitForSelector("#workouts a.workout-row", { timeout: 15000 })
      result.rows = await s.page.evaluate(() => [...document.querySelectorAll("#workouts > li")].map((item) => ({
        href: item.querySelector("a")?.getAttribute("href") ?? null,
        note: item.querySelector(".workout-unavailable")?.textContent ?? null,
        text: item.innerText.replace(/\s+/g, " "),
      })))
      result.listOverflow = await overflow(s.page)
      collect(s)
    }
    // 2 and 3. The two kinds of 503 from the detail route.
    const answer = async (detail) => {
      const s = await session({ width })
      await s.context.route(new RegExp(`/v1/training/workouts/${refs.route}\\?`), (route) => route.fulfill({
        status: 503, contentType: "application/json", body: JSON.stringify({ detail }),
      }))
      await s.page.goto(`${base.origin}/training/workouts/${refs.route}`)
      await waitFor(() => s.page.evaluate(() => document.getElementById("page-status").textContent !== "Loading workout…"), 10000)
      await sleep(300)
      const state = await s.page.evaluate(() => ({
        status: document.getElementById("page-status").textContent,
        error: document.getElementById("page-error").textContent,
        retryHidden: document.getElementById("page-retry").hidden,
        bodyHidden: document.getElementById("workout-body").hidden,
        title: document.title,
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      }))
      collect(s)
      return state
    }
    result.unreadable = await answer("Workout details could not be read")
    result.storage = await answer("Local storage unavailable")
    // 4. A route in the payload, but the map script did not load.
    {
      const s = await session({ width })
      await s.context.route("**/workout-map.js", (route) => route.abort())
      await openDetail(s, refs.route)
      await sleep(800)
      result.noScript = { facts: await facts(s.page), tiles: s.log.tiles.length }
      collect(s)
    }
    return result
  },

  async zones({ zone }) {
    const s = await session({ zone })
    const { page } = s
    await page.goto(`${base.origin}/#training`)
    await page.waitForSelector("#workouts a.workout-row", { timeout: 15000 })
    const noRouteRow = await page.locator(`#workouts a[href="/training/workouts/${refs.no_route}"]`).innerText()
    await openDetail(s, refs.route)
    return { noRouteRow, detailWhen: await page.locator("#workout-when").innerText() }
  },
}

let output
try {
  output = { steps: await scenarios[config.scenario](config) }
} catch (error) {
  output = { error: String(error?.stack || error) }
} finally {
  for (const context of contexts) await context.close().catch(() => {})
  await browser.close()
}
process.stdout.write("\n" + JSON.stringify(output) + "\n")
""".replace("${FAILED}", FAILED_TEXT)
