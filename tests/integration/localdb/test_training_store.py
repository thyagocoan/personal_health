"""Workout details and the training preference over PostgreSQL (STORAGE-10, migration 0007).

Acceptance: the PostgreSQL SyncStore derives, seals and serves workout details with the SQLite
store's payloads (apart from ``ref``, which uses another key); a damaged sealed summary marks
only its own list item ``unavailable`` and leaves the status working, while that one detail
raises; the version is bound into the associated data (L7); the backfill counts and resumes as
the SQLite one does; the preference row fails closed and survives a cleared profile (H1, M2).

Every workout is SYNTHETIC: the TRAINING-03 fixtures tests/fixtures/hae-workout-*.json with
invented coordinates. Tests marked ``postgres`` need ``pytest --postgres``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api.apple_full_export import parse_full_export
from api.localdb.contracts import LocalStorageUnavailable
from api.localdb.profile_store import ProfileStore
from api.localdb.training_store import TrainingPreferenceStore
from api.sync_store import UnreadableWorkoutDetail
from api.training_preferences import InvalidPreference, UnreadableTrainingPreference

from . import test_sync_store as sync_tests
from .test_sync_store import STORE_KEY, Pair

# The PostgreSQL database and the SQLite/PostgreSQL store pair of the STORAGE-06 tests.
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
pair = sync_tests.pair

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
ZONE = ZoneInfo("Australia/Sydney")
CANARY_LATITUDE = 10.4567891
postgres = pytest.mark.postgres


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))


def upload(*originals: dict) -> list[dict]:
    raw = json.dumps({"data": {"workouts": list(originals)}}).encode()
    return parse_full_export(raw)


def moved(original: dict, day: int, identifier: str | None = None) -> dict:
    """A copy on another March day (every fixture starts on 1 March at 07:00)."""
    copied = copy.deepcopy(original)
    if identifier is not None:
        copied["id"] = identifier
    for name in ("start", "end"):
        copied[name] = copied[name].replace("2026-03-01", f"2026-03-{day:02d}")
    return copied


def without_route(original: dict) -> dict:
    copied = copy.deepcopy(original)
    copied.pop("route", None)
    return copied


def run_with_canary() -> dict:
    run = load("run-route")
    run["route"][0]["latitude"] = CANARY_LATITUDE
    return run


def originals() -> list[dict]:
    """Six workouts on six days, so both stores order them the same way."""
    return [
        moved(run_with_canary(), 1),
        moved(load("pool-swim"), 2),
        moved(load("strength"), 3),
        moved(load("indoor-walk"), 4),
        moved(load("v1"), 5),
        moved(load("imperial"), 6),
    ]


def no_ref(value):
    """The payload without `ref` and the cursor (both depend on the store's own key)."""
    if isinstance(value, dict):
        return {k: no_ref(v) for k, v in value.items() if k not in {"ref", "next_cursor"}}
    if isinstance(value, list):
        return [no_ref(item) for item in value]
    return value


def listed(pair: Pair, limit: int = 100) -> tuple[dict, dict]:
    left = pair.sqlite.list_workouts(None, limit, ZONE)
    right = pair.postgres.list_workouts(None, limit, ZONE)
    return left, right


def damage(pg, ref: str, column: str = "summary_enc") -> None:
    with pg.admin() as conn:
        conn.execute(
            f"UPDATE health.workout_detail SET {column} = overlay({column} PLACING"
            " '\\x00'::bytea FROM 20 FOR 1) WHERE ref = %s",
            (bytes.fromhex(ref),),
        )


# --------------------------------------------------------------------------- parity


@postgres
def test_list_and_detail_match_the_sqlite_store_apart_from_the_ref(pair):
    pair.save("apple", upload(*originals()))
    left, right = listed(pair)
    assert right["total"] == left["total"] >= 5
    assert json.dumps(no_ref(right)) == json.dumps(no_ref(left))
    states = {item["detail"] for item in right["workouts"]}
    assert "ready" in states and "pending" not in states
    for mine, theirs in zip(right["workouts"], left["workouts"], strict=True):
        assert len(mine["ref"]) == 32 and mine["ref"] != theirs["ref"]
        detail = pair.postgres.workout_detail(mine["ref"], ZONE)
        expected = pair.sqlite.workout_detail(theirs["ref"], ZONE)
        assert json.dumps(no_ref(detail)) == json.dumps(no_ref(expected))
        assert detail["ref"] == mine["ref"]
    pair.status(include_metric_trend=True)


@postgres
def test_a_workout_without_a_detail_is_summary_only_never_pending(pair, pg):
    pair.save("apple", upload(moved(load("indoor-walk"), 2), moved(load("strength"), 3)))
    left, right = listed(pair)
    assert no_ref(right) == no_ref(left)
    with pg.admin() as conn:
        conn.execute("DELETE FROM health.workout_detail")
    items = pair.postgres.list_workouts()["workouts"]
    assert [item["detail"] for item in items] == ["summary_only", "summary_only"]
    for item in items:
        assert pair.postgres.workout_exists(item["ref"]) is True
        assert pair.postgres.workout_detail(item["ref"])["detail"] == "summary_only"


@postgres
def test_pages_follow_the_cursor_and_refuse_bad_input(pair):
    pair.save("apple", upload(*(moved(load("strength"), d, f"synthetic-{d}") for d in (2, 3, 4))))
    store = pair.postgres
    first = store.list_workouts(None, 2, ZONE)
    assert first["total"] == 3 and len(first["workouts"]) == 2 and first["next_cursor"]
    second = store.list_workouts(first["next_cursor"], 2, ZONE)
    assert len(second["workouts"]) == 1 and second["next_cursor"] is None
    seen = [item["ref"] for item in first["workouts"] + second["workouts"]]
    assert len(set(seen)) == 3
    assert no_ref(first) == no_ref(pair.sqlite.list_workouts(None, 2, ZONE))
    for bad in ("x" * 200, "not-base64!", ""):
        with pytest.raises(ValueError):
            store.list_workouts(bad, 2, ZONE)
    for limit in (0, 101, True, 2.0):
        with pytest.raises(ValueError):
            store.list_workouts(None, limit, ZONE)
    for ref in ("0" * 32, "A" * 32, None, "0" * 31, 7):
        assert store.workout_detail(ref) is None
        assert store.workout_exists(ref) is False
    assert all(store.workout_exists(ref) for ref in seen)


@postgres
def test_most_complete_original_wins_and_a_conflict_is_flagged(pair, pg):
    run = load("run-route")
    pair.save("apple", upload(without_route(run)))
    pair.save("apple", upload(run))
    left, right = listed(pair)
    (item,) = right["workouts"]
    assert item["has_route"] is True
    assert no_ref(right) == no_ref(left)
    changed = copy.deepcopy(run)
    changed["name"] = "Synthetic changed name"
    pair.save("apple", upload(changed))
    detail = pair.postgres.workout_detail(item["ref"])
    expected = pair.sqlite.workout_detail(left["workouts"][0]["ref"])
    assert no_ref(detail) == no_ref(expected)
    assert detail["provenance"]["conflict"] is True
    assert pg.one("SELECT count(*) FROM health.workout_detail")[0] == 1


@postgres
def test_no_coordinate_or_name_is_stored_in_clear(pair, pg):
    pair.save("apple", upload(run_with_canary()))
    rows = pg.all("SELECT * FROM health.workout_detail")
    assert len(rows) == 1
    flat = b"".join(
        bytes(value) if isinstance(value, bytes | memoryview) else str(value).encode()
        for row in rows
        for value in row
    )
    assert str(CANARY_LATITUDE).encode() not in flat
    assert b"Outdoor Run" not in flat


# --------------------------------------------------------------------------- damage (L7)


@postgres
def test_a_damaged_summary_marks_one_item_and_keeps_the_list_and_status(pair, pg):
    pair.save("apple", upload(moved(load("run-route"), 2), moved(load("strength"), 3)))
    store = pair.postgres
    before = store.list_workouts()["workouts"]
    assert [item["detail"] for item in before] == ["ready", "ready"]
    intact, damaged = before
    damage(pg, damaged["ref"])
    after = {item["ref"]: item for item in store.list_workouts()["workouts"]}
    assert after[intact["ref"]] == intact
    broken = after[damaged["ref"]]
    assert broken["detail"] == "unavailable"
    assert broken["has_route"] is None and broken["has_heart_rate_series"] is None
    assert broken["name"] == damaged["name"] and broken["start"] == damaged["start"]
    store.status(ZONE)
    with pytest.raises(UnreadableWorkoutDetail):
        store.workout_detail(damaged["ref"])
    assert store.workout_detail(intact["ref"])["detail"] == "ready"


@postgres
def test_a_damaged_detail_fails_only_that_detail(pair, pg):
    pair.save("apple", upload(load("run-route")))
    (item,) = pair.postgres.list_workouts()["workouts"]
    damage(pg, item["ref"], "detail_enc")
    assert pair.postgres.list_workouts()["workouts"] == [item]
    with pytest.raises(UnreadableWorkoutDetail):
        pair.postgres.workout_detail(item["ref"])


@postgres
def test_a_row_relabelled_with_another_version_does_not_open(pair, pg):
    pair.save("apple", upload(load("run-route")))
    (item,) = pair.postgres.list_workouts()["workouts"]
    with pg.admin() as conn:
        conn.execute("UPDATE health.workout_detail SET derivation_version = derivation_version + 1")
    assert pair.postgres.list_workouts()["workouts"][0]["detail"] == "unavailable"
    with pytest.raises(UnreadableWorkoutDetail):
        pair.postgres.workout_detail(item["ref"])


@postgres
def test_an_older_derivation_always_loses_to_a_current_one(pair, pg, monkeypatch):
    """Lead rule (TRAINING-15a re-review): an older-version row has no rank, so even a less
    complete current derivation replaces it; both stores agree."""
    import dataclasses

    from api import sync_store as sqlite_module
    from api.localdb import training_store as pg_module
    from api.workout_detail import DERIVATION_VERSION, derive

    def older(original):
        return dataclasses.replace(derive(original), version=DERIVATION_VERSION - 1)

    run = load("run-route")
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_module, "derive", older)
        patch.setattr(pg_module, "derive", older)
        pair.save("apple", upload(run))
    assert pg.one("SELECT derivation_version FROM health.workout_detail")[0] == (
        DERIVATION_VERSION - 1
    )
    left, right = listed(pair)
    assert right["workouts"][0]["has_route"] is True
    pair.save("apple", upload(without_route(run)))
    left, right = listed(pair)
    assert no_ref(right) == no_ref(left)
    assert right["workouts"][0]["has_route"] is False
    detail = pair.postgres.workout_detail(right["workouts"][0]["ref"])
    assert detail["derivation_version"] == DERIVATION_VERSION


@postgres
def test_a_damaged_row_is_replaced_by_the_backfill(pair, pg):
    pair.save("apple", upload(load("run-route")))
    (item,) = pair.postgres.list_workouts()["workouts"]
    damage(pg, item["ref"])
    report = pair.postgres.backfill_workout_details(apply=True)
    assert report["derived"] == 1 and report["failed"] == 0
    assert pair.postgres.list_workouts()["workouts"] == [item]
    assert pair.postgres.workout_detail(item["ref"])["detail"] == "ready"


# --------------------------------------------------------------------------- backfill


@postgres
def test_backfill_counts_resumes_and_writes_nothing_on_a_dry_run(pair, pg):
    pair.save("apple", upload(*originals()))
    expected = no_ref(pair.postgres.list_workouts(None, 100, ZONE))
    assert pair.postgres.backfill_workout_details() == pair.sqlite.backfill_workout_details()
    with pg.admin() as conn:
        conn.execute("DELETE FROM health.workout_detail")
    assert {item["detail"] for item in pair.postgres.list_workouts()["workouts"]} == {
        "summary_only"
    }
    dry = pair.postgres.backfill_workout_details()
    assert pg.one("SELECT count(*) FROM health.workout_detail")[0] == 0
    assert dry["applied"] is False and dry["scanned"] >= 5
    assert dry["scanned"] == (
        dry["derived"] + dry["skipped_current"] + dry["summary_only"] + dry["failed"]
    )
    assert dry["derived"] >= 1
    applied = pair.postgres.backfill_workout_details(apply=True)
    assert {**applied, "applied": False} == dry
    assert no_ref(pair.postgres.list_workouts(None, 100, ZONE)) == expected
    again = pair.postgres.backfill_workout_details(apply=True)
    assert again["derived"] == 0 and again["failed"] == 0


# --------------------------------------------------------------------------- preference


@postgres
def test_preference_defaults_saves_and_survives_a_cleared_profile(pg):
    preferences = TrainingPreferenceStore(pg.pool, root_key=STORE_KEY)
    assert preferences.get() == {
        "map_mode": "auto",
        "map_max_zoom": 15,
        "hr_zone_upper": None,
        "hr_zone_note": None,
        "updated_at": None,
        "saved": False,
    }
    saved = preferences.save(
        {
            "map_mode": "off",
            "map_max_zoom": 13,
            "hr_zone_upper": [120, 140, 160],
            "hr_zone_note": "Synthetic zone note",
        }
    )
    assert saved["saved"] is True and saved["map_mode"] == "off"
    assert saved["hr_zone_upper"] == [120, 140, 160]
    assert saved["hr_zone_note"] == "Synthetic zone note"
    assert saved["updated_at"].endswith("+00:00")
    note = pg.one("SELECT hr_zone_note_enc FROM health.workout_preference")[0]
    assert b"Synthetic zone note" not in bytes(note)

    profile = ProfileStore(pg.pool)
    profile.save(
        {
            "name": "Synthetic person",
            "dob": None,
            "location": None,
            "weight_kg": None,
            "height_cm": None,
        }
    )
    profile.save(
        {"name": None, "dob": None, "location": None, "weight_kg": None, "height_cm": None}
    )
    assert preferences.map_mode() == "off"

    for invalid in (
        {"map_mode": "OFF", "map_max_zoom": 13, "hr_zone_upper": None, "hr_zone_note": None},
        {"map_mode": "ask", "map_max_zoom": True, "hr_zone_upper": None, "hr_zone_note": None},
        {"map_mode": "ask", "map_max_zoom": 13, "hr_zone_upper": [150, 140], "hr_zone_note": None},
        {"map_mode": "ask", "map_max_zoom": 13, "hr_zone_upper": None, "hr_zone_note": "x"},
        {"map_mode": "ask"},
    ):
        with pytest.raises(InvalidPreference):
            preferences.save(invalid)
    assert preferences.map_mode() == "off"


@postgres
def test_an_unreadable_preference_fails_closed_until_a_valid_save(pg):
    preferences = TrainingPreferenceStore(pg.pool, root_key=STORE_KEY)
    preferences.save(
        {
            "map_mode": "ask",
            "map_max_zoom": 15,
            "hr_zone_upper": [130, 150],
            "hr_zone_note": "Synthetic",
        }
    )
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.workout_preference SET hr_zone_note_enc ="
            " overlay(hr_zone_note_enc PLACING '\\x00'::bytea FROM 15 FOR 1)"
        )
    with pytest.raises(UnreadableTrainingPreference):
        preferences.get()
    other = TrainingPreferenceStore(pg.pool, root_key=bytes(32))
    preferences.save(
        {"map_mode": "ask", "map_max_zoom": 15, "hr_zone_upper": None, "hr_zone_note": None}
    )
    assert preferences.map_mode() == "ask"
    other.save(
        {
            "map_mode": "off",
            "map_max_zoom": 15,
            "hr_zone_upper": [130, 150],
            "hr_zone_note": "Synthetic",
        }
    )
    with pytest.raises(UnreadableTrainingPreference):
        preferences.get()


def test_a_preference_read_without_a_database_fails_closed():
    class Unavailable:
        def transaction(self, **_options):
            raise LocalStorageUnavailable("starting")

    with pytest.raises(UnreadableTrainingPreference):
        TrainingPreferenceStore(Unavailable(), root_key=STORE_KEY).get()


# --------------------------------------------------------------------------- key purposes


def test_the_workout_key_purposes_are_registered_and_derive_the_same_keys():
    """STORAGE-10b: registering the purposes in KEY_PURPOSES changes no derived key."""
    from hmac import digest

    from api.localdb.config import KEY_PURPOSES, derive_key
    from api.localdb.training_store import DETAIL_PURPOSE, PREFERENCE_PURPOSE

    assert {DETAIL_PURPOSE, PREFERENCE_PURPOSE} <= KEY_PURPOSES
    assert len({derive_key(STORE_KEY, purpose) for purpose in KEY_PURPOSES}) == len(KEY_PURPOSES)
    root = bytes(range(32))
    known = {
        "pg workout detail v1": (
            "d54ccf17f7c28bfe6ef434839fdcbc55f6bff4c62564202bba4978d31c830f77"
        ),
        "pg workout preference v1": (
            "d93ddb6fd27498eb9755168da673a6a53501755385d39d6b5b989639cc8c1bda"
        ),
    }
    for purpose, value in known.items():
        assert derive_key(root, purpose).hex() == value
        assert derive_key(STORE_KEY, purpose) == digest(STORE_KEY, purpose.encode(), "sha256")
