"""Training preference store and routes (ADR-017 H1, M2, L4) against synthetic profiles."""

import json
import secrets
import sqlite3
from contextlib import closing
from hmac import digest

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from test_personal_clinical import request

from api import training_preferences
from api.personal_profile import ProfileStore, create_profile_router
from api.training_preferences import (
    DEFAULT_MAP_MODE,
    ROUTE,
    InvalidPreference,
    TrainingPreferenceStore,
    UnreadableTrainingPreference,
    create_preferences_router,
    validate,
)

OFF = {"map_mode": "off", "map_max_zoom": 15, "hr_zone_upper": None, "hr_zone_note": None}
ZONES = {
    "map_mode": "ask",
    "map_max_zoom": 13,
    "hr_zone_upper": [110, 130, 150, 170],
    "hr_zone_note": "  Synthetic okapi clinic test  ",
}
PROFILE = {
    "name": "Synthetic Tapir",
    "dob": "1980-02-29",
    "location": "Synthetic Town",
    "weight_kg": 70.5,
    "height_cm": 170,
}
EMPTY_PROFILE = dict.fromkeys(PROFILE)
DEFAULT = {
    "map_mode": "auto",
    "map_max_zoom": 15,
    "hr_zone_upper": None,
    "hr_zone_note": None,
    "updated_at": None,
    "saved": False,
}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return tmp_path


@pytest.fixture
def app(home):
    app = FastAPI()
    app.include_router(create_profile_router(home))
    app.include_router(create_preferences_router(TrainingPreferenceStore(home)))
    return app


def body(response):
    return json.loads(response[2])


def put(app, data, **options):
    return request(app, "PUT", ROUTE, data=data, **options)


def get(app):
    return request(app, "GET", ROUTE, origin=None)


def raw_row(home):
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection:
        return connection.execute("SELECT data FROM training_preference").fetchall()


def write_row(home, data):
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection, connection:
        connection.execute(
            "INSERT INTO training_preference VALUES (1, ?) "
            "ON CONFLICT(slot) DO UPDATE SET data = excluded.data",
            (data,),
        )


def seal(home, record, aad=b"workout preference v1", purpose=b"workout preference"):
    cipher = AESGCM(digest((home / "store-key").read_bytes(), purpose, "sha256"))
    nonce = secrets.token_bytes(12)
    plaintext = record if isinstance(record, bytes) else json.dumps(record).encode()
    return nonce + cipher.encrypt(nonce, plaintext, aad)


def test_default_is_auto_in_one_constant():
    assert DEFAULT_MAP_MODE == "auto"
    assert training_preferences.default_preference()["map_mode"] is DEFAULT_MAP_MODE


def test_never_set_reads_as_default_and_writes_nothing(home, app):
    assert get(app)[0] == 200
    assert body(get(app)) == DEFAULT
    assert TrainingPreferenceStore(home).get() == DEFAULT
    assert raw_row(home) == []


def test_table_has_no_schema_default_for_the_mode(home):
    TrainingPreferenceStore(home)
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection:
        (sql,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'training_preference'"
        ).fetchone()
    assert "default" not in sql.lower() and "map_mode" not in sql


def test_put_round_trips_encrypted_with_its_own_key(home, app):
    status, _, raw = put(app, ZONES)
    assert status == 200
    saved = json.loads(raw)
    assert saved.pop("updated_at")
    assert saved == {
        **ZONES,
        "hr_zone_note": "Synthetic okapi clinic test",
        "saved": True,
    }
    read = body(get(app))
    assert read.pop("updated_at")
    assert read == saved

    file_bytes = (home / "profile.sqlite3").read_bytes()
    assert b"okapi" not in file_bytes
    ((data,),) = raw_row(home)
    key = (home / "store-key").read_bytes()
    for purpose, aad in (
        (b"workout preference", b"workout preference v2"),
        (b"personal health profile encryption v1", b"workout preference v1"),
    ):
        with pytest.raises(InvalidTag):
            AESGCM(digest(key, purpose, "sha256")).decrypt(data[:12], data[12:], aad)
    plain = AESGCM(digest(key, b"workout preference", "sha256")).decrypt(
        data[:12], data[12:], b"workout preference v1"
    )
    assert json.loads(plain)["map_mode"] == "ask"


def test_h1_clearing_the_profile_keeps_off(home, app):
    assert put(app, OFF)[0] == 200
    profile = "/v1/profile"
    assert request(app, "PUT", profile, data=PROFILE)[0] == 200
    assert body(get(app))["map_mode"] == "off"
    # All profile fields null: ProfileStore deletes its own row.
    status, _, raw = request(app, "PUT", profile, data=EMPTY_PROFILE)
    assert status == 200 and json.loads(raw) == {"profile": None}
    assert body(get(app))["map_mode"] == "off"
    assert body(get(app))["saved"] is True

    store = ProfileStore(home)
    store.save(dict(PROFILE))
    store.update(lambda _profile: {"routine": None, "training_plan": None, "day_goals": {}})
    store.save(dict(EMPTY_PROFILE))
    assert store.get() is None
    assert TrainingPreferenceStore(home).get()["map_mode"] == "off"
    assert len(raw_row(home)) == 1


def test_h1_profile_update_that_empties_the_profile_keeps_off(home):
    preferences = TrainingPreferenceStore(home)
    preferences.save(OFF)
    store = ProfileStore(home)
    store.update(lambda _profile: {"routine": {"synthetic": 1}})
    assert store.get() is not None
    assert store.update(lambda _profile: {"routine": None}) is None
    assert preferences.get()["map_mode"] == "off"


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda home: b"\x00" * 40,  # failed tag
        lambda home: b"short",  # wrong length
        lambda home: b"",  # empty
        lambda home: "text, not a blob",  # wrong storage class
        lambda home: b"\x00" * 5000,  # far too long
        lambda home: seal(home, b"{not json"),  # invalid JSON
        lambda home: seal(home, b"\xff\xfe"),  # not UTF-8
        lambda home: seal(home, ["off"]),  # not an object
        lambda home: seal(home, {**OFF}),  # updated_at missing
        lambda home: seal(home, {**OFF, "map_mode": "OFF", "updated_at": "2026-01-01"}),
        lambda home: seal(home, {**OFF, "map_max_zoom": 99, "updated_at": "2026-01-01"}),
        lambda home: seal(home, {**OFF, "updated_at": "not a time"}),
        lambda home: seal(home, {**OFF, "hr_zone_note": " pad ", "updated_at": "2026-01-01"}),
        lambda home: seal(home, {**OFF, "extra": 1, "updated_at": "2026-01-01"}),
        lambda home: seal(home, {**OFF, "updated_at": "2026-01-01"}, aad=b"other"),
        lambda home: seal(home, {**OFF, "updated_at": "2026-01-01"}, purpose=b"other"),
    ],
)
def test_unreadable_row_fails_closed_and_never_reads_as_auto(home, app, corrupt):
    store = TrainingPreferenceStore(home)
    write_row(home, corrupt(home))
    with pytest.raises(UnreadableTrainingPreference):
        store.get()
    with pytest.raises(UnreadableTrainingPreference):
        store.map_mode()
    status, _, raw = get(app)
    assert status == 503 and json.loads(raw) == {"detail": "Local storage unavailable"}
    assert b"auto" not in raw


def test_unreadable_is_an_invalid_tag_for_the_app_handler():
    assert issubclass(UnreadableTrainingPreference, InvalidTag)


def test_a_valid_row_written_out_of_band_reads_back(home):
    store = TrainingPreferenceStore(home)
    write_row(home, seal(home, {**OFF, "updated_at": "2026-01-01T00:00:00+00:00"}))
    assert store.get()["map_mode"] == "off"


def test_storage_error_on_read_is_unreadable(home):
    store = TrainingPreferenceStore(home)
    with closing(sqlite3.connect(home / "profile.sqlite3")) as connection, connection:
        connection.execute("DROP TABLE training_preference")
    with pytest.raises(UnreadableTrainingPreference):
        store.get()
    # A valid PUT recreates the table and recovers.
    assert store.save(OFF)["map_mode"] == "off"


def test_recovery_put_replaces_an_unreadable_row(home, app):
    TrainingPreferenceStore(home)
    write_row(home, b"\x00" * 64)
    assert get(app)[0] == 503
    # A bad PUT does not recover it.
    assert put(app, {**OFF, "map_mode": "Off"})[0] == 422
    assert get(app)[0] == 503
    status, _, raw = put(app, OFF)
    assert status == 200 and json.loads(raw)["map_mode"] == "off"
    assert body(get(app))["map_mode"] == "off"
    assert len(raw_row(home)) == 1


def test_put_is_a_full_replacement(app):
    assert put(app, ZONES)[0] == 200
    assert put(app, OFF)[0] == 200
    saved = body(get(app))
    assert saved["hr_zone_upper"] is None and saved["hr_zone_note"] is None
    assert saved["map_max_zoom"] == 15


@pytest.mark.parametrize(
    "fields",
    [
        {"map_mode": "off", "map_max_zoom": 15, "hr_zone_upper": None},  # missing key
        {},
        {**OFF, "saved": True},  # extra key
        {**OFF, "synthetic": 1},
        {**OFF, "map_mode": "Auto"},  # exact case
        {**OFF, "map_mode": "AUTO"},
        {**OFF, "map_mode": " auto"},
        {**OFF, "map_mode": "always"},
        {**OFF, "map_mode": None},
        {**OFF, "map_mode": 1},
        {**OFF, "map_max_zoom": True},  # boolean
        {**OFF, "map_max_zoom": 15.0},  # float
        {**OFF, "map_max_zoom": "15"},
        {**OFF, "map_max_zoom": 11},
        {**OFF, "map_max_zoom": 18},
        {**OFF, "map_max_zoom": None},
        {**OFF, "hr_zone_upper": [120]},  # too few
        {**OFF, "hr_zone_upper": list(range(100, 180, 10))},  # eight
        {**OFF, "hr_zone_upper": [True, 150]},  # booleans in zones
        {**OFF, "hr_zone_upper": [120, True]},
        {**OFF, "hr_zone_upper": [120.0, 150]},
        {**OFF, "hr_zone_upper": [150, 120]},  # not ascending
        {**OFF, "hr_zone_upper": [120, 120]},  # not strictly ascending
        {**OFF, "hr_zone_upper": [0, 120]},
        {**OFF, "hr_zone_upper": [120, 401]},
        {**OFF, "hr_zone_upper": "120,150"},
        {**OFF, "hr_zone_upper": {"a": 120}},
        {**OFF, "hr_zone_note": "Synthetic note"},  # note without zones
        {**ZONES, "hr_zone_note": "x" * 201},  # over-length note
        {**ZONES, "hr_zone_note": "line\nbreak"},
        {**ZONES, "hr_zone_note": 5},
    ],
)
def test_l4_rejections(app, fields):
    status, _, raw = put(app, fields)
    assert status == 422
    assert isinstance(json.loads(raw)["detail"], str)
    assert body(get(app))["saved"] is False


def test_l4_error_messages_never_echo_input(app):
    canary = "zz-synthetic-canary-zz"
    for fields in (
        {**OFF, "map_mode": canary},
        {**ZONES, "hr_zone_note": canary * 20},
        {**OFF, "hr_zone_note": canary},
        {**OFF, canary: 1},
    ):
        status, _, raw = put(app, fields)
        assert status == 422 and canary.encode() not in raw


def test_l4_accepts_the_edges(app):
    for fields in (
        {**OFF, "map_max_zoom": 12},
        {**OFF, "map_max_zoom": 17},
        {**OFF, "map_mode": "auto", "hr_zone_upper": [1, 400]},
        {**OFF, "hr_zone_upper": list(range(100, 170, 10))},  # seven
        {**ZONES, "hr_zone_note": "é" * 200},
    ):
        status, _, raw = put(app, fields)
        assert status == 200, fields
        assert json.loads(raw)["map_max_zoom"] == fields["map_max_zoom"]


def test_blank_note_is_stored_as_null_even_without_zones(app):
    status, _, raw = put(app, {**OFF, "hr_zone_note": "   "})
    assert status == 200 and json.loads(raw)["hr_zone_note"] is None


def test_l4_media_type_size_and_json(app):
    assert put(app, OFF, headers={"content-type": "text/plain"})[0] == 415
    big = json.dumps({**ZONES, "hr_zone_note": "x" * 4100}).encode()
    assert put(app, big)[0] == 413
    assert put(app, b"{not json")[0] == 422
    assert put(app, b"[]")[0] == 422
    assert body(get(app))["saved"] is False


def test_routes_are_owner_only(app):
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"headers": {"sec-fetch-site": "cross-site"}},
    ):
        assert request(app, "GET", ROUTE, **{"origin": None, **bad})[0] == 403
        assert put(app, OFF, **bad)[0] == 403
    # A write needs the same-origin Origin header.
    assert put(app, OFF, origin=None)[0] == 403
    assert body(get(app))["saved"] is False


def test_validate_is_pure_and_raises_its_own_error():
    with pytest.raises(InvalidPreference):
        validate([])
    assert validate(dict(OFF)) == OFF
