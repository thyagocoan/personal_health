"""Workout details in the SQLite store and the backfill tool (TRAINING-04, ADR-017).

Every workout is SYNTHETIC: the TRAINING-03 fixtures tests/fixtures/hae-workout-*.json, with
invented coordinates near 10 N 20 E. Profiles live in temporary directories. No test sends a
request to the owner's services; every port the backfill probes is replaced by a free one.

Measured on the development PC (11 Dec 2026), adversarial zigzag routes: `simplify` took
0.56 s for 35,000 points and 0.72 s for 200,000 points (1,999,297 of the 2,000,000
evaluations used, then the stride fallback); `derive` on a 200,000-point route took 0.98 s.
The 1,800-point run-route fixture derives in about 0.03 s and is not flagged.
"""

import asyncio
import copy
import dataclasses
import importlib
import json
import socket
import sqlite3
import time
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from cryptography.exceptions import InvalidTag
from starlette.requests import Request

from api import sync_store, workout_detail
from api.apple_daily_totals import receive_apple_export
from api.apple_full_export import parse_full_export
from api.local_sync import ROUTE, create_profile
from api.sync_store import (
    SyncStore,
    UnreadableWorkoutDetail,
    decode_workout_cursor,
    encode_workout_cursor,
)

CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURES = CHECKOUT / "tests" / "fixtures"
ZONE = ZoneInfo("Australia/Sydney")
# Canary values that must never appear in the raw database bytes.
CANARY_LATITUDE = 10.4567891
CANARY_LONGITUDE = 20.7654321
CANARY_HEART_RATE = 187.654
CANARY_NAME = "Synthetic Quokka Sprint"
STATUS_KEYS = {
    "counts",
    "sections",
    "latest",
    "body",
    "daily",
    "trend",
    "workouts",
    "recent_workouts",
    "last_upload",
    "last_upload_result",
    "workout_conflicts",
}


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))


def upload(*originals: dict) -> list[dict]:
    """Parse originals exactly as an upload would: [workout, original] pairs."""
    raw = json.dumps({"data": {"workouts": list(originals)}}).encode()
    return parse_full_export(raw)


def shifted(original: dict, identifier: str, day: int) -> dict:
    """A copy with its own id and its times moved to another March day."""
    copied = copy.deepcopy(original)
    copied["id"] = identifier
    for field in ("start", "end"):
        copied[field] = copied[field].replace("2026-03-01", f"2026-03-{day:02d}")
    return copied


def without_route(original: dict) -> dict:
    copied = copy.deepcopy(original)
    copied.pop("route", None)
    return copied


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def detail_rows(store) -> list[tuple]:
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute("SELECT id, ref, version FROM workout_detail").fetchall()


def only_ref(store) -> str:
    (item,) = store.list_workouts()["workouts"]
    return item["ref"]


def raw_bytes(home: Path) -> bytes:
    return b"".join(
        path.read_bytes()
        for path in sorted(home.iterdir())
        if path.name.startswith("records.sqlite3")
    )


def forget_details(store) -> None:
    """Make a store look as it did before workout details existed."""
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DROP TABLE workout_detail")
        connection.execute("DELETE FROM metadata WHERE name = 'workout_detail_backfill'")


# --- Schema ----------------------------------------------------------------------------


def test_an_existing_store_gains_the_table_without_changing_any_row(store):
    store.save("apple", upload(load("run-route")))
    forget_details(store)

    def rows():
        with closing(sqlite3.connect(store.path)) as connection:
            return {
                table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("records", "apple_archive", "metadata", "apple_daily_totals")
            }

    before = rows()
    for _ in range(2):
        SyncStore(store.path.parent, root_key=bytes(32)).initialize()

    assert rows() == before
    assert detail_rows(store) == []
    # Workouts stored before details existed wait for the backfill.
    assert store.list_workouts()["workouts"][0]["detail"] == "pending"


# --- Save path --------------------------------------------------------------------------


def test_save_derives_and_seals_the_detail(store):
    result = store.save("apple", upload(load("run-route")))

    assert result["stored"] == 1
    ((_, ref, version),) = detail_rows(store)
    assert version == workout_detail.DERIVATION_VERSION
    listed = store.list_workouts(timezone=ZONE)
    assert listed["total"] == 1 and listed["next_cursor"] is None
    (item,) = listed["workouts"]
    assert item == {
        "ref": ref.hex(),
        "activity": "running",
        "name": "Outdoor Run",
        "location": "outdoor",
        "start": "2026-03-01T07:00:00+00:00",
        "end": "2026-03-01T07:30:00+00:00",
        "local_date": "2026-03-01",
        "duration_seconds": 1800,
        "source": "Synthetic Watch",
        "distance": {"value": 5123, "unit": "m", "basis": "recorded"},
        "active_energy": {"value": 400.5, "unit": "kcal", "basis": "recorded"},
        "avg_heart_rate": {"value": 142.5, "unit": "bpm", "basis": "recorded"},
        "has_route": True,
        "has_heart_rate_series": True,
        "detail": "ready",
    }
    detail = store.workout_detail(ref.hex(), ZONE)
    expected = workout_detail.derive(load("run-route"))
    assert detail["detail"] == "ready"
    for name in ("route", "series", "splits", "segments", "events", "laps"):
        assert detail[name] == expected.detail[name]
    assert detail["elapsed_seconds"] == 1800
    assert detail["summary"]["temperature"] == {"value": 21.5, "unit": "degC", "basis": "recorded"}
    assert "name" not in detail["summary"] and "stroke_style" in detail["summary"]
    assert detail["provenance"] == {
        "format": "Health Auto Export workout, version 2",
        "conflict": False,
    }


def test_ref_is_a_keyed_hash_and_not_a_truncated_record_id(store):
    store.save("apple", upload(load("strength")))
    ((record_id, ref, _),) = detail_rows(store)

    assert isinstance(ref, bytes) and len(ref) == 16
    assert store.workout_ref(record_id) == ref.hex()
    assert ref not in record_id
    assert SyncStore(store.path.parent, root_key=bytes(range(32))).workout_ref(record_id) != ref.hex()


def test_the_ref_column_must_be_16_bytes(store):
    with closing(sqlite3.connect(store.path)) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO workout_detail VALUES (?, ?, 1, ?, ?)", (b"i", b"short", b"s", b"d")
        )


def test_canary_coordinates_heart_rate_and_name_are_absent_from_raw_bytes(store):
    original = load("run-route")
    original["name"] = CANARY_NAME
    original["route"][0].update(latitude=CANARY_LATITUDE, longitude=CANARY_LONGITUDE)
    original["heartRateData"][0].update(Avg=CANARY_HEART_RATE, Min=180, Max=190)
    store.save("apple", upload(original))
    detail = store.workout_detail(only_ref(store))
    assert detail["route"]["points"][0][:2] == [
        round(CANARY_LATITUDE, 5),
        round(CANARY_LONGITUDE, 5),
    ]
    assert detail["series"]["heart_rate"]["points"][0][1] == CANARY_HEART_RATE

    data = raw_bytes(store.path.parent)
    for canary in ("10.45678", "20.76543", "187.654", CANARY_NAME, "Quokka"):
        assert canary.encode() not in data
    for payload in (json.dumps(store.status(ZONE)), json.dumps(store.list_workouts())):
        assert "10.45678" not in payload and "20.76543" not in payload
        assert '"route"' not in payload and "points" not in payload and "pauses" not in payload


def test_free_text_and_unit_labels_stay_out_of_the_sealed_summary(store):
    original = load("imperial")
    original["strokeStyle"] = "synthetic-stroke"
    store.save("apple", upload(original))
    with closing(sqlite3.connect(store.path)) as connection:
        record_id, version, sealed = connection.execute(
            "SELECT id, version, summary FROM workout_detail"
        ).fetchone()
    summary = store._stored_summary(record_id, version, sealed)

    text = json.dumps(summary)
    assert "synthetic-stroke" not in text and "synthetic-unknown-unit" not in text
    assert not {"name", "source", "stroke_style", "salinity"} & set(summary["summary"])
    assert summary["summary"]["total_energy"]["unit"] is None
    assert "route" not in summary and '"points"' not in text and "pauses" not in text
    # The detail route gives both back to the owner from the encrypted detail.
    detail = store.workout_detail(only_ref(store))
    assert detail["summary"]["stroke_style"] == "synthetic-stroke"
    assert detail["summary"]["total_energy"]["unit"] == "synthetic-unknown-unit"


def test_most_complete_original_wins_and_a_tie_keeps_the_earliest(store):
    plain = without_route(load("run-route"))
    store.save("apple", upload(plain))
    assert store.list_workouts()["workouts"][0]["has_route"] is False

    store.save("apple", upload(load("run-route")))
    ref = only_ref(store)
    assert store.list_workouts()["workouts"][0]["has_route"] is True

    store.save("apple", upload(plain))
    assert store.workout_detail(ref)["route"] is not None

    # Same summary and the same completeness: the earlier original stays.
    later = load("run-route")
    later["heartRateData"][0].update(Avg=150, Min=140, Max=160)
    store.save("apple", upload(later))
    assert store.workout_detail(ref)["series"]["heart_rate"]["points"][0][1] != 150
    assert len(detail_rows(store)) == 1


def test_a_conflicting_resend_never_replaces_the_detail(store):
    store.save("apple", upload(without_route(load("run-route"))))
    ref = only_ref(store)
    resend = load("run-route")
    resend["duration"] = 1700

    result = store.save("apple", upload(resend))

    assert result["conflicts"] == 1
    detail = store.workout_detail(ref)
    assert detail["route"] is None
    assert detail["provenance"]["conflict"] is True
    assert store.status(ZONE)["workout_conflicts"] == 1


def test_a_damaged_detail_row_is_replaced_by_the_next_upload(store):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE workout_detail SET summary = ?", (b"\x00" * 40,))

    result = store.save("apple", upload(load("strength")))

    assert result["stored"] == 0
    assert store.workout_detail(ref)["detail"] == "ready"


def test_two_originals_in_one_batch_keep_the_more_complete(store):
    store.save("apple", upload(without_route(load("run-route")), load("run-route")))

    assert store.list_workouts()["workouts"][0]["has_route"] is True


def test_a_derivation_failure_never_fails_the_upload(store, monkeypatch):
    def broken(original):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(sync_store, "derive", broken)

    result = store.save("apple", upload(load("strength")))

    assert result["stored"] == 1 and result["projected"] == 1
    assert detail_rows(store) == []
    assert store.list_workouts()["workouts"][0]["detail"] == "summary_only"


def test_a_workout_without_an_original_is_summary_only_on_a_new_store(store):
    store.save(
        "apple",
        [
            {
                "kind": "workout",
                "id": "synthetic-bare",
                "name": "Outdoor Walk",
                "start": "2026-03-02T07:00:00+00:00",
                "end": "2026-03-02T07:20:00+00:00",
                "duration_seconds": 1200,
            }
        ],
    )
    (item,) = store.list_workouts()["workouts"]

    assert item["detail"] == "summary_only"
    assert item["activity"] == "walking"
    assert item["distance"] is None and item["has_route"] is None
    detail = store.workout_detail(item["ref"])
    assert detail["detail"] == "summary_only" and detail["route"] is None
    assert detail["summary"] is None and detail["splits"] == []


def test_other_providers_get_no_detail(store):
    records = upload(load("run-route"))
    store.save("strava", [record for record in records if record["kind"] == "workout"])

    assert detail_rows(store) == []
    assert store.list_workouts()["total"] == 0


def test_the_upload_derives_off_the_event_loop(store, monkeypatch):
    threads = []
    original_derive = sync_store.derive

    def spy(original):
        try:
            asyncio.get_running_loop()
            threads.append("event loop")
        except RuntimeError:
            threads.append("worker")
        return original_derive(original)

    monkeypatch.setattr(sync_store, "derive", spy)
    body = json.dumps({"data": {"workouts": [load("strength")]}}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": ROUTE,
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"127.0.0.1")],
    }
    result = asyncio.run(receive_apple_export(Request(scope, receive), store))

    assert result["stored"] == 1
    assert threads == ["worker"]


# --- Status ----------------------------------------------------------------------------


def test_status_only_gains_the_unmapped_count(store):
    assert set(store.status(ZONE)) == STATUS_KEYS | {"unmapped_workout_names"}
    unknown = shifted(load("indoor-walk"), "synthetic-unknown", 2)
    unknown["name"] = CANARY_NAME
    other = shifted(load("indoor-walk"), "synthetic-other", 3)
    other["name"] = "Other"

    store.save("apple", upload(load("run-route"), unknown, other))
    status = store.status(ZONE)

    assert set(status) == STATUS_KEYS | {"unmapped_workout_names"}
    assert status["unmapped_workout_names"] == 1
    assert store.list_workouts()["unmapped_names"] == 1


def test_the_unmapped_count_opens_each_sealed_summary_once(store, monkeypatch):
    store.save("apple", upload(load("run-route"), load("strength")))
    opened = []
    open_detail = store._open_detail
    monkeypatch.setattr(
        store, "_open_detail", lambda value, aad: opened.append(aad) or open_detail(value, aad)
    )

    store.status(ZONE)
    store.status(ZONE)

    assert len(opened) == 2


def test_status_works_on_a_store_without_the_detail_table(store):
    forget_details(store)

    assert store.status(ZONE)["unmapped_workout_names"] == 0


# --- Reads -----------------------------------------------------------------------------


def archive_ids(store) -> set[bytes]:
    with closing(sqlite3.connect(store.path)) as connection:
        return {key for (key,) in connection.execute("SELECT id FROM apple_archive")}


def test_reads_never_decrypt_the_archive(store, monkeypatch):
    store.save(
        "apple",
        upload(*(shifted(load("run-route"), f"synthetic-run-{day}", day) for day in range(1, 6))),
    )
    store.status(ZONE)  # the unmapped count is now cached
    archived = archive_ids(store)
    decrypted, opened = [], []
    decrypt, open_detail = store.decrypt, store._open_detail
    monkeypatch.setattr(
        store, "decrypt", lambda value, aad: decrypted.append(aad) or decrypt(value, aad)
    )
    monkeypatch.setattr(
        store, "_open_detail", lambda value, aad: opened.append(aad) or open_detail(value, aad)
    )

    listed = store.list_workouts(limit=2)
    assert len(listed["workouts"]) == 2
    assert len(opened) == 2  # only the page's summaries
    store.workout_detail(listed["workouts"][0]["ref"])

    assert not archived & set(decrypted)
    assert len(opened) == 4  # one summary and one detail


def test_list_is_newest_first_and_the_cursor_round_trips(store):
    store.save(
        "apple",
        upload(*(shifted(load("indoor-walk"), f"synthetic-walk-{day}", day) for day in (2, 5, 3))),
    )
    first = store.list_workouts(limit=2, timezone=ZONE)
    second = store.list_workouts(cursor=first["next_cursor"], limit=2, timezone=ZONE)

    dates = [item["start"][:10] for item in first["workouts"] + second["workouts"]]
    assert dates == ["2026-03-05", "2026-03-03", "2026-03-02"]
    assert first["total"] == second["total"] == 3
    assert second["next_cursor"] is None
    assert first["workouts"][0]["local_date"] == "2026-03-05"


@pytest.mark.parametrize(
    "cursor", ["", "!!!", "e30", "a" * 201, "encode_workout_cursor", "WyJ4IiwieSJd"]
)
def test_a_bad_cursor_is_rejected(store, cursor):
    with pytest.raises(ValueError):
        store.list_workouts(cursor=cursor)


@pytest.mark.parametrize("limit", [0, 101, True, "30"])
def test_a_bad_limit_is_rejected(store, limit):
    with pytest.raises(ValueError):
        store.list_workouts(limit=limit)


def test_cursor_encoding_is_reversible():
    moment = datetime.fromisoformat("2026-03-01T18:00:00+11:00")
    start, ref = decode_workout_cursor(encode_workout_cursor(moment, "a" * 32))

    assert start.isoformat() == "2026-03-01T07:00:00+00:00" and ref == "a" * 32


@pytest.mark.parametrize("ref", [None, "", "A" * 32, "a" * 31, "a" * 33, "g" * 32, "0" * 32])
def test_a_malformed_or_unknown_ref_returns_none(store, ref):
    store.save("apple", upload(load("strength")))

    assert store.workout_detail(ref) is None


def test_the_derivation_version_is_bound_to_the_sealed_rows(store):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE workout_detail SET version = version + 1")

    with pytest.raises(InvalidTag):
        store.workout_detail(ref)


def test_a_detail_that_inflates_past_the_cap_is_unreadable():
    bomb = zlib.compress(b"0" * (sync_store.MAX_DETAIL_JSON_BYTES + 1))

    with pytest.raises(UnreadableWorkoutDetail):
        sync_store._inflate(bomb)
    with pytest.raises(UnreadableWorkoutDetail):
        sync_store._inflate(zlib.compress(b"{}")[:-3])
    assert sync_store._inflate(zlib.compress(b"{}")) == b"{}"
    assert issubclass(UnreadableWorkoutDetail, InvalidTag)  # answered as 503 by the dashboard


def flip_last_byte(path: Path, column: str, ref: str) -> None:
    """Damage one byte of one workout's sealed summary or detail."""
    read, write = {
        "summary": (
            "SELECT summary FROM workout_detail WHERE ref = ?",
            "UPDATE workout_detail SET summary = ? WHERE ref = ?",
        ),
        "detail": (
            "SELECT detail FROM workout_detail WHERE ref = ?",
            "UPDATE workout_detail SET detail = ? WHERE ref = ?",
        ),
    }[column]
    with closing(sqlite3.connect(path)) as connection, connection:
        (sealed,) = connection.execute(read, (bytes.fromhex(ref),)).fetchone()
        connection.execute(write, (sealed[:-1] + bytes([sealed[-1] ^ 1]), bytes.fromhex(ref)))


def test_an_unreadable_summary_is_listed_as_unavailable(store):
    unknown = shifted(load("indoor-walk"), "synthetic-unknown", 2) | {"name": CANARY_NAME}
    store.save("apple", upload(load("run-route"), unknown))
    refs = {item["activity"]: item["ref"] for item in store.list_workouts()["workouts"]}
    flip_last_byte(store.path, "summary", refs["other"])
    # A fresh store, as after a restart: this one has the row's flag cached by its nonce.
    store = SyncStore(store.path.parent, root_key=bytes(32))

    status = store.status(ZONE)
    listed = store.list_workouts(timezone=ZONE)

    # The damaged row is left out of the count; the status and the list still answer.
    assert status["unmapped_workout_names"] == 0 and listed["unmapped_names"] == 0
    items = {item["ref"]: item for item in listed["workouts"]}
    damaged = items[refs["other"]]
    assert damaged["detail"] == "unavailable"
    assert damaged["name"] == CANARY_NAME and damaged["start"].startswith("2026-03-02")
    assert damaged["has_route"] is None and damaged["has_heart_rate_series"] is None
    assert damaged["distance"] is None and damaged["avg_heart_rate"] is None
    assert items[refs["running"]]["detail"] == "ready"
    with pytest.raises(UnreadableWorkoutDetail):
        store.workout_detail(refs["other"])
    assert store.workout_detail(refs["running"])["detail"] == "ready"


def test_an_unreadable_detail_keeps_the_list_and_fails_only_its_own_detail(store):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    flip_last_byte(store.path, "detail", ref)

    assert store.list_workouts()["workouts"][0]["detail"] == "ready"
    with pytest.raises(UnreadableWorkoutDetail):
        store.workout_detail(ref)


def test_workout_exists_reads_no_workout_detail(store, monkeypatch):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    flip_last_byte(store.path, "detail", ref)

    def refuse(value, aad):
        raise AssertionError("a workout detail was opened")

    monkeypatch.setattr(store, "_open_detail", refuse)

    assert store.workout_exists(ref) is True
    for other in (None, "", "A" * 32, "a" * 31, "0" * 32):
        assert store.workout_exists(other) is False


def test_workout_exists_without_a_derived_row_and_only_for_apple_workouts(store):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    forget_details(store)
    assert store.workout_exists(ref) is True
    # A ref computed from a record that is not an Apple workout is not a workout.
    records = upload(load("indoor-walk"))
    store.save("strava", [record for record in records if record["kind"] == "workout"])
    with closing(sqlite3.connect(store.path)) as connection:
        ids = [key for (key,) in connection.execute("SELECT id FROM records")]
    assert sorted(store.workout_exists(store.workout_ref(key)) for key in ids) == [False, True]


def test_a_detail_off_contract_is_unreadable(store):
    store.save("apple", upload(load("strength")))
    ref = only_ref(store)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        record_id, version = connection.execute("SELECT id, version FROM workout_detail").fetchone()
        sealed = store._seal_detail(
            zlib.compress(b'{"series": null}'),
            store._detail_aad(record_id, b"detail", version),
        )
        connection.execute("UPDATE workout_detail SET detail = ?", (sealed,))

    with pytest.raises(UnreadableWorkoutDetail):
        store.workout_detail(ref)


# --- Cost bounds (security review M5, 2.5) ----------------------------------------------


def zigzag(count: int) -> list[list]:
    """Points whose amplitude grows along the route, so each RDP split peels off one point.

    The sign changes every 4 points so that thinning by a small stride keeps the zigzag.
    """
    return [
        [10.0 + (-1) ** (index // 4) * index * 1e-7, 20.0 + index * 1e-6, None, index]
        for index in range(count)
    ]


def test_an_adversarial_zigzag_route_is_bounded_in_time_and_size():
    truncated = []

    began = time.perf_counter()
    shown = workout_detail.simplify(zigzag(35_000), [[100, 200]], truncated=truncated)
    elapsed = time.perf_counter() - began

    assert elapsed < 2.0
    assert len(shown) <= workout_detail.MAX_SHOWN_ROUTE_POINTS
    assert shown[0][3] == 0 and shown[-1][3] == 34_999
    assert {100, 200} <= {point[3] for point in shown}
    assert truncated == [workout_detail.STRIDE_FLAG]


def test_200000_points_honour_the_budget():
    budget = [workout_detail.SIMPLIFY_BUDGET, 0]
    truncated = []

    began = time.perf_counter()
    shown = workout_detail.simplify(zigzag(200_000), [], truncated=truncated, budget=budget)
    elapsed = time.perf_counter() - began

    assert budget[1] <= workout_detail.SIMPLIFY_BUDGET
    assert budget[0] == workout_detail.SIMPLIFY_BUDGET - budget[1] >= 0
    assert len(shown) <= workout_detail.MAX_SHOWN_ROUTE_POINTS
    assert elapsed < 5.0, f"simplifying 200,000 points took {elapsed:.2f} s"


def test_an_adversarial_route_through_derive_is_thinned_flagged_and_bounded():
    original = load("run-route")
    original["route"] = [
        {"latitude": lat, "longitude": lon, "timestamp": "2026-03-01 07:00:00 +0000"}
        for lat, lon, _, _ in zigzag(35_000)
    ]

    began = time.perf_counter()
    result = workout_detail.derive(original)

    assert time.perf_counter() - began < 4.0
    route = result.detail["route"]
    assert route["point_count"] == 35_000
    assert route["shown"] <= workout_detail.MAX_SHOWN_ROUTE_POINTS
    assert workout_detail.STRIDE_FLAG in result.detail["truncated"]


def test_series_from_the_route_come_from_the_thinned_points():
    original = load("run-route")
    points = original["route"]
    original["route"] = [dict(points[i % len(points)]) for i in range(25_000)]

    result = workout_detail.derive(original)

    assert result.detail["route"]["point_count"] == 25_000
    assert len(result.detail["series"]["speed"]["points"]) <= workout_detail.MAX_THINNED_ROUTE_POINTS + 2


def test_an_ordinary_route_is_not_flagged():
    assert workout_detail.STRIDE_FLAG not in workout_detail.derive(load("run-route")).truncated


# --- Backfill tool ---------------------------------------------------------------------


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def tool(monkeypatch, tmp_path):
    # The tools import the application as `src.api`, from the checkout root.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    module = importlib.import_module("scripts.backfill_workout_details")
    # None of the owner's ports, nor the owner's profile, is ever probed by a test.
    for name in ("LOCAL_PORT", "RECEIVER_PORT", "MOBILE_PORT"):
        monkeypatch.setattr(module, name, free_port())
    monkeypatch.setattr(module, "DEFAULT_PROFILE", tmp_path / "no-default-profile")
    return module


@pytest.fixture
def home(tmp_path):
    """A synthetic profile whose workouts were stored before details existed."""
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    store = SyncStore(home)
    store.save(
        "apple",
        upload(
            without_route(load("run-route")),
            load("run-route"),
            load("strength"),
            shifted(load("indoor-walk"), "synthetic-unknown", 4) | {"name": CANARY_NAME},
        ),
    )
    forget_details(store)
    return home


def run(tool, capsys, *arguments):
    code = tool.main(list(arguments))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def states(home) -> list[str]:
    return sorted(item["detail"] for item in SyncStore(home).list_workouts()["workouts"])


def has_detail_table(home) -> bool:
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
        return SyncStore._has_workout_detail_table(connection)


def test_a_store_from_before_details_shows_pending(home):
    assert states(home) == ["pending", "pending", "pending"]


def test_the_dry_run_changes_nothing(tool, home, capsys):
    database = home / "records.sqlite3"
    before = database.read_bytes()

    code, out, _ = run(tool, capsys, "--home", str(home))

    assert code == 0
    assert database.read_bytes() == before
    # A read-only SQLite reader may leave its empty write-ahead log beside the database.
    wal = home / "records.sqlite3-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    assert not has_detail_table(home)
    assert "Dry run: nothing was changed." in out
    for line in ("scanned: 4", "derived: 4", "skipped_current: 0", "summary_only: 0", "failed: 0"):
        assert line in out.splitlines()


def test_apply_prepares_details_and_is_idempotent(tool, home, capsys):
    code, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    assert code == 0
    assert "derived: 4" in out.splitlines()
    store = SyncStore(home)
    listed = store.list_workouts()
    assert {item["detail"] for item in listed["workouts"]} == {"ready"}
    assert listed["unmapped_names"] == 1
    run_item = next(item for item in listed["workouts"] if item["activity"] == "running")
    # The more complete of the two originals was chosen.
    assert run_item["has_route"] is True
    def sealed_rows():
        with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
            return connection.execute("SELECT * FROM workout_detail ORDER BY id").fetchall()

    before = sealed_rows()
    assert len(before) == 3

    code, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    assert code == 0
    assert "derived: 0" in out.splitlines() and "skipped_current: 4" in out.splitlines()
    # Not one sealed byte was rewritten: each row keeps its nonce.
    assert sealed_rows() == before


class Interrupted(BaseException):
    """Stands in for Ctrl+C or a power cut between two workouts."""


def lines(out: str) -> list[str]:
    return out.splitlines()


def test_an_interrupted_backfill_resumes_and_keeps_the_better_original(
    tool, home, capsys, monkeypatch
):
    """TRAINING-15a: stopped after the run without a route, the rerun still stores the route."""
    calls = []
    handle_one = sync_store.SyncStore._backfill_one

    def stop_after_first(self, *args):
        if calls:
            raise Interrupted
        calls.append(1)
        return handle_one(self, *args)

    monkeypatch.setattr(sync_store.SyncStore, "_backfill_one", stop_after_first)
    with pytest.raises(Interrupted):
        SyncStore(home).backfill_workout_details(apply=True)
    # Only the run without a route was written. The tool below imports the store as
    # `src.api.sync_store`, a separate module the patch does not reach.
    assert len(detail_rows(SyncStore(home))) == 1
    listed = SyncStore(home).list_workouts()["workouts"]
    assert next(item for item in listed if item["activity"] == "running")["has_route"] is False

    code, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    assert code == 0
    assert "derived: 3" in lines(out) and "skipped_current: 1" in lines(out)
    listed = SyncStore(home).list_workouts()["workouts"]
    run_item = next(item for item in listed if item["activity"] == "running")
    assert run_item["has_route"] is True
    assert {item["detail"] for item in listed} == {"ready"}


def test_an_incomplete_row_is_rederived_but_a_tie_never_rewrites_it(tool, home, capsys):
    run(tool, capsys, "--home", str(home), "--apply")
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
        before = connection.execute("SELECT * FROM workout_detail ORDER BY id").fetchall()

    _, dry, _ = run(tool, capsys, "--home", str(home))
    _, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    for text in (dry, out):
        assert "derived: 0" in lines(text) and "skipped_current: 4" in lines(text)
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
        assert connection.execute("SELECT * FROM workout_detail ORDER BY id").fetchall() == before


def test_a_better_row_an_upload_wrote_during_the_run_is_kept(tmp_path, monkeypatch):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    SyncStore(home).save("apple", upload(without_route(load("run-route"))))
    forget_details(SyncStore(home))
    backfill = SyncStore(home)
    derive_row = backfill._derived_row

    def upload_meanwhile(*args, **kwargs):
        # The receiver stores the complete original after the backfill's first check.
        SyncStore(home).save("apple", upload(load("run-route")))
        return derive_row(*args, **kwargs)

    monkeypatch.setattr(backfill, "_derived_row", upload_meanwhile)

    counts = backfill.backfill_workout_details(apply=True)

    assert counts["derived"] == 0 and counts["skipped_current"] == 1
    assert SyncStore(home).list_workouts()["workouts"][0]["has_route"] is True


def test_a_workout_changed_during_the_run_counts_as_summary_only(tmp_path, monkeypatch):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    SyncStore(home).save("apple", upload(load("strength")))
    forget_details(SyncStore(home))
    backfill = SyncStore(home)
    derive_row = backfill._derived_row

    def change_meanwhile(key, *args, **kwargs):
        with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE records SET fingerprint = ? WHERE id = ?", (b"\x01" * 32, key)
            )
        return derive_row(key, *args, **kwargs)

    monkeypatch.setattr(backfill, "_derived_row", change_meanwhile)

    counts = backfill.backfill_workout_details(apply=True)

    assert counts["derived"] == 0 and counts["summary_only"] == 1
    assert detail_rows(SyncStore(home)) == []


@pytest.mark.parametrize("column", ["summary", "detail"])
def test_the_backfill_repairs_a_row_that_does_not_open(tool, home, capsys, column):
    run(tool, capsys, "--home", str(home), "--apply")
    store = SyncStore(home)
    refs = {item["activity"]: item["ref"] for item in store.list_workouts()["workouts"]}
    flip_last_byte(home / "records.sqlite3", column, refs["running"])
    if column == "summary":
        assert store.status(ZONE)["unmapped_workout_names"] == 1
        assert states(home) == ["ready", "ready", "unavailable"]
    with pytest.raises(UnreadableWorkoutDetail):
        store.workout_detail(refs["running"])

    _, dry, _ = run(tool, capsys, "--home", str(home))
    code, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    # Both originals of the run are derived again: the first repairs the row, the second,
    # with its route, betters it. The other two rows are a tie and stay as they were.
    assert code == 0
    for text in (dry, out):
        assert "derived: 2" in lines(text) and "skipped_current: 2" in lines(text)
    assert states(home) == ["ready", "ready", "ready"]
    repaired = store.workout_detail(refs["running"])
    assert repaired["detail"] == "ready" and repaired["route"] is not None


def test_a_derivation_version_bump_rederives(tool, home, capsys, monkeypatch):
    run(tool, capsys, "--home", str(home), "--apply")
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        connection.execute("UPDATE workout_detail SET version = 0")

    _, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    assert "derived: 4" in out.splitlines()
    assert {row[2] for row in detail_rows(SyncStore(home))} == {workout_detail.DERIVATION_VERSION}


def test_a_readable_older_version_row_loses_to_any_current_derivation(
    tool, home, capsys, monkeypatch
):
    # Re-review M1: completeness counted under an older derivation is not comparable, so a
    # readable older row is replaced even when the new derivation ranks as less complete.
    run(tool, capsys, "--home", str(home), "--apply")
    newer = workout_detail.DERIVATION_VERSION + 1
    derive = sync_store.derive

    def next_version(original):
        result = derive(original)
        return None if result is None else dataclasses.replace(result, version=newer)

    # The tool imports the application as `src.api`, a second copy of the module.
    for module in {sync_store, importlib.import_module("src.api.sync_store")}:
        monkeypatch.setattr(module, "DERIVATION_VERSION", newer)
        monkeypatch.setattr(module, "derive", next_version)
        monkeypatch.setattr(module, "_completeness", lambda detail: [0, 0, 0])

    _, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    # Three workouts; the fourth original is a second copy of one of them.
    assert "derived: 3" in out.splitlines()
    assert {row[2] for row in detail_rows(SyncStore(home))} == {newer}
    _, again, _ = run(tool, capsys, "--home", str(home), "--apply")
    assert "derived: 0" in again.splitlines()


def test_output_holds_counts_only(tool, home, capsys):
    _, out, err = run(tool, capsys, "--home", str(home), "--apply")

    for private in (CANARY_NAME, "Outdoor Run", "Strength", "2026-03", "10.0", "Synthetic Watch"):
        assert private not in out + err
    for (ref,) in [(item["ref"],) for item in SyncStore(home).list_workouts()["workouts"]]:
        assert ref not in out + err


@pytest.mark.parametrize("which", ["receiver", "dashboard", "mobile", "receiver default"])
def test_it_refuses_before_opening_the_store_while_a_service_listens(
    tool, home, capsys, monkeypatch, which
):
    receiver = json.loads((home / "profile.json").read_text(encoding="utf-8"))
    port = {
        "receiver": receiver["port"],
        "dashboard": tool.LOCAL_PORT,
        "mobile": tool.MOBILE_PORT,
        "receiver default": tool.RECEIVER_PORT,
    }[which]
    opened = []
    monkeypatch.setattr(tool, "SyncStore", lambda *args, **kwargs: opened.append(args))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen()
        code, _, err = run(tool, capsys, "--home", str(home), "--apply")
        dry_code, _, _ = run(tool, capsys, "--home", str(home))

    assert code == dry_code == tool.EXIT_REFUSED == 2
    assert "Running now" in err and "Nothing was changed" in err
    assert opened == []
    assert states(home) == ["pending", "pending", "pending"]


def test_apply_refuses_while_another_program_holds_the_store(tool, home, capsys, monkeypatch):
    reset = importlib.import_module("scripts.reset_local_health")
    monkeypatch.setattr(reset, "LOCK_TIMEOUT_SECONDS", 0.05)
    with closing(sqlite3.connect(home / "records.sqlite3", isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        code, _, err = run(tool, capsys, "--home", str(home), "--apply")
        holder.execute("ROLLBACK")

    assert code == tool.EXIT_REFUSED
    assert "in use by another program" in err


def test_a_store_key_that_does_not_open_the_store_is_unreadable(tool, home, capsys):
    (home / "store-key").write_bytes(bytes(range(32)))

    code, _, err = run(tool, capsys, "--home", str(home), "--apply")

    assert code == tool.EXIT_UNREADABLE == 1
    assert "store key" in err
    assert not has_detail_table(home)


def test_a_profile_inside_the_checkout_or_uninitialized_is_refused(tool, tmp_path, capsys):
    assert run(tool, capsys, "--home", str(CHECKOUT / "tests"))[0] == tool.EXIT_REFUSED
    assert run(tool, capsys, "--home", str(tmp_path / "missing"))[0] == tool.EXIT_REFUSED


def test_an_unreadable_original_is_counted_by_kind_and_the_rest_are_prepared(tool, home, capsys):
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        archive_id, data = connection.execute(
            "SELECT id, data FROM apple_archive ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        damaged = data[:-1] + bytes([data[-1] ^ 1])
        connection.execute("UPDATE apple_archive SET data = ? WHERE id = ?", (damaged, archive_id))

    code, out, _ = run(tool, capsys, "--home", str(home), "--apply")

    assert code == 0
    assert "failed: 1 (InvalidTag 1)" in out.splitlines()
    assert "derived: 3" in out.splitlines()
    # A failed original is treated as summary_only for its workout.
    assert states(home) == ["ready", "ready", "summary_only"]


def test_a_derive_failure_is_counted_as_failed(tool, home, capsys, monkeypatch):
    module = importlib.import_module("src.api.sync_store")

    def broken(original):
        raise RuntimeError("synthetic failure with a private message")

    monkeypatch.setattr(module, "derive", broken)

    code, out, err = run(tool, capsys, "--home", str(home), "--apply")

    assert code == 0
    assert "failed: 4 (RuntimeError 4)" in out.splitlines()
    assert "private message" not in out + err
