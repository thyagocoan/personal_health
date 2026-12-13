"""Training routes, the workout page and the forced CSP (TRAINING-06, ADR-017 section 3).

Every workout is SYNTHETIC: the TRAINING-03 fixtures tests/fixtures/hae-workout-*.json, with
invented coordinates near 10 N 20 E. Profiles live in temporary directories and every request
goes straight to the ASGI app: no socket, no owner service and no tile host is contacted.
"""

import asyncio
import base64
import copy
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.responses import Response

from api import local_sync, openrouter_client, panel_crosscheck, training_routes, workout_detail
from api.apple_full_export import parse_full_export
from api.local_sync import DEFAULT_CSP, TILE_CSP, create_app, create_profile
from api.sync_store import SyncStore, UnreadableWorkoutDetail, encode_workout_cursor
from api.training_routes import reading_step, series_grouping, zone_seconds

CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURES = CHECKOUT / "tests" / "fixtures"
UI = CHECKOUT / "src" / "api"
ORIGIN = "http://127.0.0.1:3110"
LIST = "/v1/training/workouts"
PREFERENCES = "/v1/training/preferences"
UNKNOWN_REF = "0" * 32
# The exact strings of design section 3.4, written out so a drift in either constant fails.
EXPECTED_DEFAULT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
EXPECTED_TILE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "img-src https://tile.openstreetmap.org; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'"
)
TRAINING_PATHS = (
    LIST,
    f"{LIST}/{UNKNOWN_REF}",
    f"/training/workouts/{UNKNOWN_REF}",
    PREFERENCES,
    "/workout-icons.js",
    "/workout.js",
    "/workout-map.js",
    "/workout.css",
)
# Keys that would carry location data; none may appear anywhere in the list payload.
ROUTE_KEYS = {
    "route", "points", "bbox", "bounds", "bounding_box", "lat", "lon", "latitude", "longitude",
    "start_point", "end_point", "coordinates",
}


# --- Helpers ----------------------------------------------------------------------------


async def _call(app, method, path, *, query, data, origin, peer, headers):
    request_headers = {"host": "127.0.0.1:3110", "content-type": "application/json"}
    if origin is not None:
        request_headers["origin"] = origin
    request_headers.update(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    events = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        events.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": (query if isinstance(query, str) else urlencode(query or {})).encode(),
            "headers": [(key.encode(), value.encode()) for key, value in request_headers.items()],
            "client": (peer, 25137),
            "server": ("127.0.0.1", 3110),
        },
        receive,
        send,
    )
    start = events[0]
    body = b"".join(message.get("body", b"") for message in events[1:])
    raw = [(key.decode().lower(), value.decode()) for key, value in start["headers"]]
    return start["status"], raw, body


def call(app, method, path, *, query=None, data=b"", origin=None, peer="127.0.0.1", headers=None):
    """Return (status, raw header list, body). Reads send no Origin, as a browser GET would."""
    return asyncio.run(
        _call(
            app, method, path, query=query, data=data, origin=origin, peer=peer, headers=headers
        )
    )


def header(raw, name):
    values = [value for key, value in raw if key == name]
    assert len(values) == 1, (name, values)  # exactly one, never a combined value
    return values[0]


def csp(raw):
    return header(raw, "content-security-policy")


def get_json(app, path, **options):
    status, raw, body = call(app, "GET", path, **options)
    return status, json.loads(body), raw


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))


def upload(*originals: dict) -> list[dict]:
    raw = json.dumps({"data": {"workouts": list(originals)}}).encode()
    return parse_full_export(raw)


def shifted(original: dict, identifier: str, day: int) -> dict:
    copied = copy.deepcopy(original)
    copied["id"] = identifier
    for field in ("start", "end"):
        copied[field] = copied[field].replace("2026-03-01", f"2026-03-{day:02d}")
    return copied


def keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | set().union(*(keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(item) for item in value))
    return set()


def put_preference(app, **fields):
    body = {"map_mode": "auto", "map_max_zoom": 15, "hr_zone_upper": None, "hr_zone_note": None}
    body.update(fields)
    status, _, response = call(app, "PUT", PREFERENCES, data=body, origin=ORIGIN)
    assert status == 200, response
    return json.loads(response)


def break_preference(home: Path) -> None:
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection, connection:
        connection.execute(
            "INSERT INTO training_preference VALUES (1, ?) ON CONFLICT(slot) DO UPDATE "
            "SET data = excluded.data",
            (b"\x00" * 64,),
        )


@pytest.fixture
def page_file(tmp_path, monkeypatch):
    """A synthetic detail page, so the page tests do not depend on TRAINING-09's file."""
    page = tmp_path / "workout_ui.html"
    page.write_text("<!doctype html><title>Synthetic workout page</title>", encoding="utf-8")
    monkeypatch.setattr(training_routes, "PAGE_FILE", page)
    return page


@pytest.fixture
def profile(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    return home, config


@pytest.fixture
def owner(profile, page_file):
    home, config = profile
    return create_app(home, config, owner=True)


@pytest.fixture
def stored(profile, owner):
    """An owner app holding a run with a route, an indoor walk and a strength session."""
    home, _ = profile
    SyncStore(home).save(
        "apple",
        upload(load("run-route"), shifted(load("indoor-walk"), "walk", 2), load("strength")),
    )
    workouts = get_json(owner, LIST)[1]["workouts"]
    refs = {item["activity"]: item["ref"] for item in workouts}
    return owner, refs


# --- Constants --------------------------------------------------------------------------


def test_the_two_policies_are_the_exact_design_strings():
    assert DEFAULT_CSP == EXPECTED_DEFAULT_CSP
    assert TILE_CSP == EXPECTED_TILE_CSP
    assert f"img-src https://{training_routes.TILE_HOST};" in TILE_CSP
    assert local_sync.WORKOUT_PAGE.pattern == r"/training/workouts/[0-9a-f]{32}"


def test_the_map_script_names_the_same_tile_host():
    script = UI / "workout_map.js"
    if not script.is_file():
        pytest.skip("workout_map.js is not built yet (TRAINING-09)")
    templates = re.findall(r"TILE_TEMPLATE\s*=\s*[\"'`]([^\"'`]+)[\"'`]", script.read_text("utf-8"))
    assert templates == [f"https://{training_routes.TILE_HOST}/{{z}}/{{x}}/{{y}}.png"]


# --- List -------------------------------------------------------------------------------


def test_an_empty_store_lists_nothing(owner):
    status, body, raw = get_json(owner, LIST)
    assert status == 200
    assert body == {
        "schema_version": 1,
        "total": 0,
        "next_cursor": None,
        "unmapped_names": 0,
        "workouts": [],
    }
    assert header(raw, "cache-control") == "no-store"
    assert csp(raw) == DEFAULT_CSP


def test_list_pages_newest_first_with_a_round_trip_cursor(stored):
    owner, _ = stored
    status, first, _ = get_json(owner, LIST, query={"limit": "2", "timezone": "Australia/Sydney"})
    assert status == 200 and first["schema_version"] == 1 and first["total"] == 3
    assert len(first["workouts"]) == 2 and len(first["next_cursor"]) <= 128
    status, second, _ = get_json(owner, LIST, query={"limit": "2", "cursor": first["next_cursor"]})
    assert status == 200 and second["next_cursor"] is None
    listed = first["workouts"] + second["workouts"]
    starts = [item["start"] for item in listed]
    assert starts == sorted(starts, reverse=True)
    assert len({item["ref"] for item in listed}) == 3
    # An empty cursor is the first page, as in `?cursor=&limit=30`.
    assert get_json(owner, LIST, query={"cursor": ""})[1]["total"] == 3


def test_the_list_carries_no_route_data(stored):
    owner, refs = stored
    _, listed, _ = get_json(owner, LIST)
    assert not keys(listed) & ROUTE_KEYS
    _, detail, _ = get_json(owner, f"{LIST}/{refs['running']}")
    latitude, longitude = detail["route"]["points"][0][:2]
    text = json.dumps(listed)
    assert str(latitude) not in text and str(longitude) not in text
    assert any(item["has_route"] for item in listed["workouts"])


@pytest.mark.parametrize(
    "query",
    [
        {"cursor": "SYNTHETICCANARY" + "A" * 114},  # 129 characters
        {"cursor": "SYNTHETIC!CANARY"},
        {"cursor": base64.urlsafe_b64encode(b'{"SYNTHETICCANARY":1}').decode().rstrip("=")},
        {"cursor": base64.urlsafe_b64encode(
            json.dumps(["2026-03-01T07:00:00+00:00", "SYNTHETICCANARY" + "A" * 17]).encode()
        ).decode().rstrip("=")},
        {"cursor": base64.urlsafe_b64encode(
            json.dumps(["SYNTHETICCANARY", "a" * 32]).encode()
        ).decode().rstrip("=")},
        {"limit": "0"},
        {"limit": "101"},
        {"limit": "1.5"},
        {"limit": "30.0"},
        {"limit": "true"},
        {"limit": "05"},
        {"limit": "+5"},
        {"limit": ""},
        {"limit": "SYNTHETICCANARY"},
        {"timezone": "Synthetic/Canary"},
        "limit=5&limit=6",
        "cursor=a&cursor=b",
    ],
)
def test_bad_list_requests_are_422_without_echoing_input(stored, query):
    owner, _ = stored
    status, raw, body = call(owner, "GET", LIST, query=query)
    assert status == 422
    assert b"SYNTHETICCANARY" not in body and b"Synthetic/Canary" not in body
    assert set(json.loads(body)) == {"detail"} and isinstance(json.loads(body)["detail"], str)
    assert csp(raw) == DEFAULT_CSP


def test_a_cursor_with_an_uppercase_ref_or_naive_time_is_422(stored):
    owner, refs = stored
    upper = encode_workout_cursor(datetime.fromisoformat("2026-03-01T07:00:00+00:00"), "A" * 32)
    naive = base64.urlsafe_b64encode(
        json.dumps(["2026-03-01T07:00:00", refs["running"]]).encode()
    ).decode().rstrip("=")
    for cursor in (upper, naive):
        assert call(owner, "GET", LIST, query={"cursor": cursor})[0] == 422


# --- Detail -----------------------------------------------------------------------------


def test_detail_adds_schema_version_map_zones_and_grouping(stored):
    owner, refs = stored
    status, detail, raw = get_json(owner, f"{LIST}/{refs['running']}")
    assert status == 200 and header(raw, "cache-control") == "no-store"
    assert csp(raw) == DEFAULT_CSP
    assert detail["schema_version"] == 1 and detail["detail"] == "ready"
    assert detail["derivation_version"] == workout_detail.DERIVATION_VERSION
    assert detail["series"]["grouping"] == "minute"
    assert detail["series"]["heart_rate_step_seconds"] == 60
    assert detail["zones"] is None  # no zones saved
    assert detail["map"] == {
        "mode": "auto",
        "max_zoom": 15,
        "setting": "default",
        "attribution": {
            "text": "© OpenStreetMap contributors",
            "href": "https://www.openstreetmap.org/copyright",
        },
    }
    # No tile template and no download link anywhere (L3, M4).
    text = json.dumps(detail)
    assert not keys(detail) & {"tiles", "tile", "template", "tile_template", "original_download"}
    assert "{z}" not in text and "openstreetmap.org/{" not in text


def test_zones_come_only_from_the_owner_and_need_a_heart_rate_series(stored):
    owner, refs = stored
    saved = put_preference(owner, hr_zone_upper=[120, 123], hr_zone_note="Synthetic note")
    _, run, _ = get_json(owner, f"{LIST}/{refs['running']}")
    # The synthetic run repeats 120..126 bpm once a minute for 30 minutes.
    assert run["zones"] == {
        "source": "profile",
        "updated_at": saved["updated_at"],
        "upper_bpm": [120, 123],
        "seconds": [300, 780, 720],
    }
    assert "Synthetic note" not in json.dumps(run)
    _, strength, _ = get_json(owner, f"{LIST}/{refs['strength']}")
    if not (strength["series"] or {}).get("heart_rate"):
        assert strength["zones"] is None


def test_detail_reports_the_saved_mode(stored):
    owner, refs = stored
    put_preference(owner, map_mode="off", map_max_zoom=13)
    _, detail, _ = get_json(owner, f"{LIST}/{refs['running']}")
    assert detail["map"]["mode"] == "off" and detail["map"]["max_zoom"] == 13
    assert detail["map"]["setting"] == "saved"


def test_an_unreadable_preference_fails_closed_in_the_detail(stored, profile):
    owner, refs = stored
    put_preference(owner, hr_zone_upper=[120, 140])
    break_preference(profile[0])
    assert call(owner, "GET", PREFERENCES)[0] == 503
    status, detail, _ = get_json(owner, f"{LIST}/{refs['running']}")
    assert status == 200
    assert detail["map"]["mode"] == "off" and detail["map"]["setting"] == "unreadable"
    assert detail["map"]["max_zoom"] is None and detail["zones"] is None


@pytest.mark.parametrize(
    "ref", [UNKNOWN_REF, "A" * 32, "0" * 31, "0" * 33, "g" * 32, "SYNTHETICCANARY"]
)
def test_a_bad_or_unknown_ref_is_404_without_echo(stored, ref):
    owner, _ = stored
    status, raw, body = call(owner, "GET", f"{LIST}/{ref}")
    assert status == 404 and b"SYNTHETICCANARY" not in body
    assert csp(raw) == DEFAULT_CSP


def test_an_uppercase_copy_of_a_real_ref_is_404(stored):
    owner, refs = stored
    assert call(owner, "GET", f"{LIST}/{refs['running'].upper()}")[0] == 404


def test_detail_timezone_is_validated(stored):
    owner, refs = stored
    status, _, body = call(
        owner, "GET", f"{LIST}/{refs['running']}", query={"timezone": "Synthetic/Canary"}
    )
    assert status == 422 and b"Synthetic/Canary" not in body


def test_an_unreadable_workout_detail_is_503(stored, profile):
    owner, refs = stored
    with closing(sqlite3.connect(profile[0] / "records.sqlite3")) as connection, connection:
        (detail,) = connection.execute(
            "SELECT detail FROM workout_detail WHERE ref = ?", (bytes.fromhex(refs["running"]),)
        ).fetchone()
        broken = detail[:-1] + bytes([detail[-1] ^ 1])
        connection.execute(
            "UPDATE workout_detail SET detail = ? WHERE ref = ?",
            (broken, bytes.fromhex(refs["running"])),
        )
    status, raw, body = call(owner, "GET", f"{LIST}/{refs['running']}")
    # TRAINING-15a: one unreadable row has its own message (was "Local storage unavailable").
    assert status == 503 and json.loads(body) == {"detail": "Workout details could not be read"}
    assert csp(raw) == DEFAULT_CSP
    # The page never opens the detail (TRAINING-15a): it loads, and the owner's map mode
    # (the default, auto) chooses the policy. Its data request reports the 503 above.
    status, raw, _ = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 200 and csp(raw) == TILE_CSP


def corrupt_summary(home: Path, ref: str) -> None:
    """Flip one byte of one workout's sealed summary."""
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        (summary,) = connection.execute(
            "SELECT summary FROM workout_detail WHERE ref = ?", (bytes.fromhex(ref),)
        ).fetchone()
        connection.execute(
            "UPDATE workout_detail SET summary = ? WHERE ref = ?",
            (summary[:-1] + bytes([summary[-1] ^ 1]), bytes.fromhex(ref)),
        )


def test_an_unreadable_summary_breaks_neither_the_status_nor_the_list(stored, profile):
    owner, refs = stored
    corrupt_summary(profile[0], refs["running"])

    status, body, _ = get_json(owner, "/v1/sync/status")
    assert status == 200 and body["unmapped_workout_names"] == 0
    status, listed, _ = get_json(owner, LIST)
    assert status == 200 and listed["total"] == 3
    items = {item["ref"]: item for item in listed["workouts"]}
    damaged = items[refs["running"]]
    # The plain workout row still names it; nothing from the sealed summary is shown.
    assert damaged["detail"] == "unavailable"
    assert damaged["name"] == "Outdoor Run" and damaged["activity"] == "running"
    assert damaged["has_route"] is None and damaged["has_heart_rate_series"] is None
    assert damaged["distance"] is None and damaged["location"] is None
    assert {items[refs[name]]["detail"] for name in ("walking", "strength")} == {"ready"}
    # Only that workout's detail is unavailable.
    status, _, body = call(owner, "GET", f"{LIST}/{refs['running']}")
    assert status == 503 and json.loads(body) == {"detail": "Workout details could not be read"}
    assert get_json(owner, f"{LIST}/{refs['strength']}")[0] == 200


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (UnreadableWorkoutDetail, "Workout details could not be read"),
        (InvalidTag, "Local storage unavailable"),
        (sqlite3.OperationalError, "Local storage unavailable"),
        (sqlite3.DatabaseError, "Local storage unavailable"),
    ],
)
def test_the_detail_503_tells_one_unreadable_row_from_a_storage_failure(
    stored, monkeypatch, error, message
):
    """TRAINING-15a contract: both are 503; only the fixed message differs."""
    owner, refs = stored

    def broken(self, ref, zone=None):
        raise error()

    monkeypatch.setattr(SyncStore, "workout_detail", broken)
    status, raw, body = call(owner, "GET", f"{LIST}/{refs['running']}")
    assert status == 503 and json.loads(body) == {"detail": message}
    assert csp(raw) == DEFAULT_CSP
    assert training_routes.DETAIL_UNREADABLE == "Workout details could not be read"
    assert training_routes.UNAVAILABLE == "Local storage unavailable"


def test_the_page_never_opens_the_workout_detail(stored, monkeypatch):
    owner, refs = stored

    def refuse(*args, **kwargs):
        raise AssertionError("the page route opened the workout detail")

    monkeypatch.setattr(SyncStore, "workout_detail", refuse)
    status, raw, _ = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 200 and csp(raw) == TILE_CSP
    assert call(owner, "GET", f"/training/workouts/{UNKNOWN_REF}")[0] == 404


@pytest.mark.parametrize("error", [InvalidTag, sqlite3.OperationalError])
def test_a_store_error_on_the_page_serves_it_without_tiles(stored, monkeypatch, error):
    owner, refs = stored

    def broken(self, ref):
        raise error()

    monkeypatch.setattr(SyncStore, "workout_exists", broken)
    status, raw, _ = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 200 and csp(raw) == DEFAULT_CSP


def test_a_workout_without_a_prepared_detail_has_no_series_or_zones(profile, page_file):
    home, config = profile
    owner = create_app(home, config, owner=True)
    store = SyncStore(home)
    store.save("apple", upload(load("run-route")))
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM workout_detail")
        connection.execute("DELETE FROM metadata WHERE name = 'workout_detail_backfill'")
    put_preference(owner, hr_zone_upper=[120, 140])
    (item,) = get_json(owner, LIST)[1]["workouts"]
    assert item["detail"] == "pending"
    _, detail, _ = get_json(owner, f"{LIST}/{item['ref']}")
    assert detail["detail"] == "pending" and detail["series"] is None
    assert detail["derivation_version"] is None
    assert detail["zones"] is None and detail["map"]["setting"] == "saved"


# --- Owner-only -------------------------------------------------------------------------


@pytest.mark.parametrize("path", [LIST, f"{LIST}/{UNKNOWN_REF}", f"/training/workouts/{UNKNOWN_REF}"])
@pytest.mark.parametrize(
    "options",
    [
        {"peer": "192.0.2.10"},
        {"origin": "https://synthetic.example.invalid"},
        {"headers": {"sec-fetch-site": "cross-site"}},
    ],
)
def test_training_routes_refuse_other_computers_and_origins(owner, path, options):
    status, raw, _ = call(owner, "GET", path, **options)
    assert status == 403
    assert csp(raw) == DEFAULT_CSP and header(raw, "referrer-policy") == "no-referrer"


def test_preference_writes_need_the_dashboard_origin(owner):
    body = {"map_mode": "off", "map_max_zoom": 15, "hr_zone_upper": None, "hr_zone_note": None}
    assert call(owner, "PUT", PREFERENCES, data=body)[0] == 403
    assert call(owner, "PUT", PREFERENCES, data=body, origin="https://x.invalid")[0] == 403
    assert call(owner, "PUT", PREFERENCES, data=body, origin=ORIGIN)[0] == 200


def test_the_receiver_serves_none_of_the_training_routes(profile):
    home, config = profile
    receiver = create_app(home, config)
    for path in TRAINING_PATHS:
        status, raw, _ = call(receiver, "GET", path)
        assert status == 404, path
        assert csp(raw) == DEFAULT_CSP


# --- Page and scripts -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, TILE_CSP), ("auto", TILE_CSP), ("ask", TILE_CSP), ("off", DEFAULT_CSP)],
)
def test_the_page_asks_for_tiles_only_in_ask_or_auto(stored, page_file, mode, expected):
    owner, refs = stored
    if mode is not None:
        put_preference(owner, map_mode=mode)
    status, raw, body = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 200 and body == page_file.read_bytes()
    assert header(raw, "content-type").startswith("text/html")
    assert csp(raw) == expected
    assert header(raw, "referrer-policy") == "no-referrer"
    assert header(raw, "cache-control") == "no-store"


def test_an_unreadable_preference_serves_the_page_with_the_default_policy(stored, profile):
    owner, refs = stored
    break_preference(profile[0])
    status, raw, _ = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 200 and csp(raw) == DEFAULT_CSP


@pytest.mark.parametrize("ref", [UNKNOWN_REF, "A" * 32, "0" * 31])
def test_an_unknown_or_bad_page_ref_is_404_with_the_default_policy(stored, ref):
    owner, _ = stored
    status, raw, _ = call(owner, "GET", f"/training/workouts/{ref}")
    assert status == 404 and csp(raw) == DEFAULT_CSP


def test_a_missing_page_file_is_404(stored, monkeypatch, tmp_path):
    owner, refs = stored
    monkeypatch.setattr(training_routes, "PAGE_FILE", tmp_path / "absent.html")
    status, raw, _ = call(owner, "GET", f"/training/workouts/{refs['running']}")
    assert status == 404 and csp(raw) == DEFAULT_CSP


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("/workout-icons.js", "workout_icons.js"),
        ("/workout.js", "workout_ui.js"),
        ("/workout-map.js", "workout_map.js"),
    ],
)
def test_workout_scripts_are_served_once_they_exist(owner, path, name):
    status, raw, body = call(owner, "GET", path, query={"name": "../profile.json"})
    assert csp(raw) == DEFAULT_CSP and header(raw, "x-content-type-options") == "nosniff"
    if (UI / name).is_file():
        assert status == 200 and body == (UI / name).read_bytes()
        assert header(raw, "content-type").startswith("text/javascript")
    else:
        assert status == 404


def test_workout_styles_are_served_with_the_default_policy(owner):
    status, raw, body = call(owner, "GET", "/workout.css")
    assert status == 200 and body == (UI / "workout_ui.css").read_bytes()
    assert header(raw, "content-type").startswith("text/css") and csp(raw) == DEFAULT_CSP


# --- Forced CSP over every route (M1) ----------------------------------------------------


def _routes(app):
    """Every (path, method) the app serves, including routers FastAPI includes lazily."""
    found = []
    for route in app.routes:
        effective = getattr(route, "effective_route_contexts", None)
        contexts = list(effective()) if effective is not None else [route]
        for context in contexts:
            original = getattr(context, "original_route", context)
            for method in sorted(getattr(original, "methods", None) or ()):
                if method != "HEAD":
                    found.append((context.path, method))
    return found


def _filled(path: str, value: str) -> str:
    return re.sub(r"\{[^}]+\}", value, path)


@pytest.fixture
def offline(monkeypatch):
    """The cross-check routes must neither read the checkout's settings nor call a model."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("no model call in the header test")

    monkeypatch.setattr(openrouter_client, "config_status", lambda *_a, **_k: (None, "off"))
    monkeypatch.setattr(panel_crosscheck, "run", refuse)


def _expected(owner_app: bool, path: str, method: str, status: int, valid_ref: str, tiles: bool):
    if (
        owner_app
        and tiles
        and method == "GET"
        and path == f"/training/workouts/{valid_ref}"
        and status == 200
    ):
        return TILE_CSP
    return DEFAULT_CSP


@pytest.mark.parametrize("mode", [None, "ask", "off", "unreadable"])
def test_every_owner_route_sends_exactly_the_decided_policy(stored, profile, offline, mode):
    owner, refs = stored
    if mode == "unreadable":
        break_preference(profile[0])
    elif mode is not None:
        put_preference(owner, map_mode=mode)
    tiles = mode in {None, "ask"}
    valid_ref = refs["running"]
    routes = _routes(owner)
    paths = {path for path, _ in routes}
    assert {LIST, f"{LIST}/{{ref}}", "/training/workouts/{ref}", PREFERENCES} <= paths
    assert {"/v1/clinical/status", "/v1/profile", "/theme.js", "/"} <= paths
    page_seen = False
    for path, method in routes:
        for value in (valid_ref, "INVALID"):
            target = _filled(path, value)
            for origin in (None, ORIGIN):
                status, raw, _ = call(owner, method, target, data=b"{}", origin=origin)
                assert csp(raw) == _expected(True, target, method, status, valid_ref, tiles), (
                    method, path, value, status,
                )
                assert header(raw, "referrer-policy") == "no-referrer"
                assert header(raw, "cache-control") == "no-store"
                if target == f"/training/workouts/{valid_ref}" and method == "GET":
                    assert status == 200
                    page_seen = True
    assert page_seen


@pytest.mark.parametrize(
    ("path", "options"),
    [
        (f"/training/workouts/{UNKNOWN_REF}", {"peer": "192.0.2.10"}),
        ("/v1/sync/status", {"origin": "https://synthetic.example.invalid"}),
        ("/v1/sync/status", {"headers": {"sec-fetch-site": "cross-site"}}),
        ("/", {"headers": {"host": "synthetic.example.invalid"}}),
        ("/not-a-route", {}),
        ("/training/workouts/", {}),
        (f"/training/workouts/{UNKNOWN_REF}/", {}),
    ],
)
def test_middleware_refusals_and_unknown_paths_send_the_default_policy(owner, path, options):
    status, raw, _ = call(owner, "GET", path, **options)
    assert status in {400, 403, 404}
    assert csp(raw) == DEFAULT_CSP


def test_every_receiver_route_sends_the_default_policy(profile, offline):
    home, config = profile
    receiver = create_app(home, config)
    routes = _routes(receiver)
    assert routes
    for path, method in [*routes, ("/", "GET"), *((p, "GET") for p in TRAINING_PATHS)]:
        status, raw, _ = call(receiver, method, path, data=b"{}")
        assert csp(raw) == DEFAULT_CSP, (method, path, status)
        assert header(raw, "referrer-policy") == "no-referrer"


def test_a_handler_cannot_choose_its_own_policy(stored):
    owner, refs = stored

    async def weaker():
        return Response("synthetic", headers={"Content-Security-Policy": "default-src *"})

    async def tiles():
        return Response("synthetic", headers={"Content-Security-Policy": TILE_CSP})

    async def tiles_not_found():
        return Response("synthetic", status_code=404, headers={"Content-Security-Policy": TILE_CSP})

    owner.add_api_route("/v1/synthetic-weaker", weaker)
    owner.add_api_route("/synthetic-tiles", tiles)
    owner.add_api_route(f"/training/workouts/{refs['running']}/extra", tiles)
    owner.add_api_route("/training/workouts/{ref}/missing", tiles_not_found)
    for path in (
        "/v1/synthetic-weaker",
        "/synthetic-tiles",
        f"/training/workouts/{refs['running']}/extra",
        f"/training/workouts/{refs['running']}/missing",
    ):
        _, raw, _ = call(owner, "GET", path)
        assert csp(raw) == DEFAULT_CSP, path


def test_the_receiver_never_keeps_the_tile_policy(profile):
    home, config = profile
    receiver = create_app(home, config)

    async def tiles():
        return Response("synthetic", headers={"Content-Security-Policy": TILE_CSP})

    receiver.add_api_route(f"/training/workouts/{UNKNOWN_REF}", tiles)
    status, raw, _ = call(receiver, "GET", f"/training/workouts/{UNKNOWN_REF}")
    assert status == 200 and csp(raw) == DEFAULT_CSP


# --- Pure helpers -----------------------------------------------------------------------


def test_grouping_follows_the_spacing_of_the_health_auto_export_series():
    minute = {"heart_rate": {"points": [[0, 1], [60, 1], [120, 1], [900, 1]]}}
    second = {"active_energy": {"points": [[0, 1], [1, 1], [2, 1], [3, 1]]}}
    route_only = {"speed": {"points": [[0, 1], [1, 1]]}, "elevation": {"points": [[0, 1]]}}
    assert series_grouping(minute) == "minute"
    assert series_grouping(second) == "second"
    assert series_grouping(route_only) is None
    assert series_grouping({"heart_rate": {"points": [[0, 1]]}}) is None
    assert series_grouping(None) is None


def test_zone_seconds_count_each_sample_for_its_interval_only():
    points = [[0, 100, None, None], [60, 130, 120, 140], [600, 150, None, None], [660, None]]
    # The 130 bpm sample is followed by a gap: it counts 60 s, not 540 s. The last sample is
    # cut at the end of the workout, and a sample without an average counts nowhere.
    assert zone_seconds(points, [120, 140], 60, 640) == [60, 60, 40]
    assert zone_seconds([[0, 120]], [120, 140], 60, None) == [60, 0, 0]
    assert zone_seconds([], [120, 140], 60, None) == [0, 0, 0]


def test_a_reading_before_the_start_counts_only_from_offset_zero():
    # The reading at -30 s covers -30..30: only 0..30 is inside the workout.
    assert zone_seconds([[-30, 130], [30, 130]], [120, 140], 60, 600) == [0, 90, 0]
    assert zone_seconds([[-30, 130]], [120, 140], 60, None) == [0, 30, 0]
    # A reading that ends before the start counts nowhere.
    assert zone_seconds([[-90, 150], [0, 130]], [120, 140], 60, 600) == [0, 60, 0]


def _steady(spacing: int, total: int, value: int = 130) -> list:
    """Synthetic heart-rate readings every `spacing` seconds for `total` seconds."""
    return [[offset, value, value - 2, value + 2] for offset in range(0, total, spacing)]


@pytest.mark.parametrize(
    ("spacing", "grouping"), [(1, "second"), (5, "second"), (60, "minute")]
)
def test_zone_totals_follow_the_spacing_of_the_readings(spacing, grouping):
    """M1: readings a few seconds apart under Seconds grouping no longer collapse to 1 s each."""
    points = _steady(spacing, 600)
    series = {"heart_rate": {"unit": "bpm", "points": points}}
    assert series_grouping(series) == grouping
    step = reading_step(points, grouping)
    assert step == spacing
    # A steady 130 bpm for the whole 600 s lands in Zone 2 and covers the whole workout.
    assert zone_seconds(points, [120, 140], step, 600) == [0, 600, 0]


def test_reading_step_is_capped_at_one_minute_and_falls_back_to_the_grouping():
    # Readings every two minutes count one minute each; the minute between counts nowhere.
    sparse = _steady(120, 600)
    assert reading_step(sparse, "minute") == 60
    assert zone_seconds(sparse, [120, 140], reading_step(sparse, "minute"), 600) == [0, 300, 0]
    # A median gap under a second is raised to one second.
    assert reading_step([[0, 120], [0.5, 120], [1, 120]], "second") == 1
    # One reading, or none: the grouping label, else one minute.
    assert reading_step([[0, 120]], "second") == 1
    assert reading_step([[0, 120]], None) == 60
    assert reading_step([], "minute") == 60
    # Readings without an average do not set the spacing.
    assert reading_step([[0, 120], [5, None], [10, 120], [20, 120]], "second") == 10


def test_detail_carries_the_reading_step_and_zones_use_it(stored, monkeypatch):
    """A Seconds-grouped workout with readings 5 s apart: zones add up to the elapsed time."""
    owner, refs = stored
    put_preference(owner, hr_zone_upper=[120, 140])
    original = SyncStore.workout_detail

    def five_seconds(self, ref, zone=None):
        found = original(self, ref, zone)
        if found and found.get("series"):
            found["series"] = {
                **found["series"],
                "grouping": "minute",  # a stored key never replaces the computed one
                "heart_rate": {"unit": "bpm", "points": _steady(5, 600)},
            }
            found["elapsed_seconds"] = 600
        return found

    monkeypatch.setattr(SyncStore, "workout_detail", five_seconds)
    _, run, _ = get_json(owner, f"{LIST}/{refs['running']}")
    assert run["series"]["heart_rate_step_seconds"] == 5
    assert run["series"]["grouping"] == "second"
    assert run["zones"]["seconds"] == [0, 600, 0]
