"""Status projection, upload accounting and storage behaviour with synthetic readings."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from api.apple_full_export import parse_full_export
from api.sync_store import SyncStore

ZONE = ZoneInfo("Australia/Sydney")
DAY = date(2026, 10, 4)
NOW = datetime(2026, 10, 4, 2, 0, tzinfo=UTC)
OPTIONS = {"require_interval_consistency": True, "include_metric_trend": True, "now": NOW}


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def reading(name, start, value, unit="count/min"):
    return {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit}


def workout(identifier, name="Synthetic walk"):
    return {
        "kind": "workout",
        "id": identifier,
        "name": name,
        "start": "2026-10-03T08:00:00+10:00",
        "end": "2026-10-03T08:30:00+10:00",
        "duration_seconds": 1800,
    }


def ecg(identifier):
    return {
        "kind": "apple_detail",
        "section": "ecg",
        "name": "Synthetic ECG",
        "detail": {"id": identifier},
        "start": "2026-10-03T16:00:00+00:00",
    }


def count_decryptions(store, monkeypatch):
    calls = []
    decrypt = store.decrypt

    def counted(value, associated):
        calls.append(associated)
        return decrypt(value, associated)

    monkeypatch.setattr(store, "decrypt", counted)
    return calls


def test_unchanged_store_is_projected_once_and_matches_a_fresh_scan(store, tmp_path, monkeypatch):
    store.save(
        "apple",
        [
            reading("heart_rate", "2026-10-04T08:00:00+11:00", 66),
            reading("weight_body_mass", "2026-10-04T08:00:00+11:00", 70, "kg"),
            reading("step_count", "2026-10-04T08:00:00+11:00", 500, "count"),
            workout("synthetic-walk"),
            ecg("synthetic-ecg"),
        ],
    )
    calls = count_decryptions(store, monkeypatch)
    first = store.status(ZONE, DAY, **OPTIONS)
    scanned = len(calls)
    # Four records and one ECG, then the two upload entries read on every call.
    assert scanned == 4 + 1 + 2
    first["body"]["weight_kg"] = "changed by the caller"
    first["latest"].clear()
    second = store.status(ZONE, DAY, **OPTIONS)
    assert len(calls) == scanned + 2
    uncached = SyncStore(tmp_path, root_key=bytes(32)).status(ZONE, DAY, **OPTIONS)
    assert second == uncached
    assert second["body"]["weight_kg"] == 70 and second["latest"]["heart_rate"]["value"] == 66

    # Another zone, day or option is a different projection of the same rows.
    assert store.status(ZoneInfo("UTC"), DAY, **OPTIONS)["daily"]["steps"] is None
    assert "metric_trend" not in store.status(ZONE, DAY, now=NOW)
    assert store.status(ZONE, DAY, **OPTIONS) == uncached

    store.save("apple", [reading("heart_rate", "2026-10-04T09:00:00+11:00", 80)])
    changed = store.status(ZONE, DAY, **OPTIONS)
    assert changed["latest"]["heart_rate"]["value"] == 80
    assert changed["metric_trend"]["2026-10-04"]["heart_rate"]["value"] == 73
    assert changed == SyncStore(tmp_path, root_key=bytes(32)).status(ZONE, DAY, **OPTIONS)


def test_new_label_or_archive_row_invalidates_the_projection(store):
    total = reading("step_count", "2026-10-04T00:00:00+10:00", 9000, "count")
    store.save("apple", [total, reading("step_count", "2026-10-04T08:00:00+11:00", 5, "count")])
    assert store.status(ZONE, DAY, **OPTIONS)["daily"]["steps"] is None
    assert store.mark_daily_totals([total]) == 1
    assert store.status(ZONE, DAY, **OPTIONS)["daily"]["steps"] == 9000
    store.save("apple", [ecg("synthetic-ecg")])
    status = store.status(ZONE, DAY, **OPTIONS)
    assert status["sections"] == {"ecg": 1}
    assert status["metric_trend"]["2026-10-04"]["ecg_count"]["value"] == 1


def test_archived_ecgs_are_decrypted_once_while_other_data_changes(store, monkeypatch):
    store.save("apple", [ecg("synthetic-ecg")])
    calls = count_decryptions(store, monkeypatch)
    store.status(ZONE, DAY, **OPTIONS)
    store.save("apple", [reading("heart_rate", "2026-10-04T08:00:00+11:00", 66)])
    status = store.status(ZONE, DAY, **OPTIONS)
    assert status["metric_trend"]["2026-10-04"]["ecg_count"]["value"] == 1
    # Stored rows are bound to 32-byte identities: the ECG once, then the one new reading.
    row_reads = [associated for associated in calls if len(associated) == 32]
    assert len(row_reads) == 1 + 1


def test_latest_ignores_readings_dated_more_than_a_day_after_now(store, tmp_path):
    store.save(
        "apple",
        [
            reading("heart_rate", "2026-10-03T08:00:00+10:00", 66),
            reading("heart_rate", "2026-10-05T01:00:00+00:00", 70),
            reading("heart_rate", "2031-01-01T00:00:00+00:00", 250),
            reading("weight_body_mass", "2031-01-01T00:00:00+00:00", 250, "kg"),
        ],
    )
    status = store.status(ZONE, DAY, now=NOW)
    assert status["latest"]["heart_rate"]["value"] == 70
    assert status["counts"] == {"heart_rate": 3, "weight_body_mass": 1}
    assert "weight_body_mass" not in status["latest"] and status["body"]["weight_kg"] is None

    # The same store instance answers correctly as the clock moves in either direction.
    earlier = store.status(ZONE, DAY, now=NOW - timedelta(hours=2))
    assert earlier["latest"]["heart_rate"]["value"] == 66
    later = store.status(ZONE, DAY, now=datetime(2030, 12, 31, 0, 0, tzinfo=UTC))
    assert later["latest"]["heart_rate"]["value"] == 250 and later["body"]["weight_kg"] == 250
    assert store.status(ZONE, DAY, now=NOW) == status
    assert status == SyncStore(tmp_path, root_key=bytes(32)).status(ZONE, DAY, now=NOW)


def test_upload_result_counts_usable_and_archive_only_samples(store):
    assert store.status(ZONE, DAY, now=NOW)["last_upload_result"] is None
    start = "2026-10-03 08:00:00 +1000"
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "bpm",
                    "note": "synthetic descriptor",
                    "data": [
                        {"date": start, "qty": 66},
                        {"date": "not a timestamp", "qty": 67},
                        {"date": start},
                    ],
                },
                {"name": "blood_pressure", "units": "mmHg", "data": [{"date": start}]},
                {"name": "height", "units": "cm", "data": []},
            ],
            "workouts": [
                {"id": "synthetic", "name": "Running", "start": start, "end": start, "duration": 5}
            ],
            "ecg": [{"startDate": start}],
        }
    }
    records = parse_full_export(json.dumps(payload).encode())
    result = store.save("apple", records)
    assert result == {"received": 8, "stored": 8, "projected": 1, "unprojected": 4}
    assert store.status(ZONE, DAY, now=NOW)["last_upload_result"] == {
        "received": 8,
        "projected": 1,
        "unprojected": 4,
    }
    assert store.save("apple", records) == {**result, "stored": 0}

    store.save("apple", [reading("heart_rate", "2026-10-03T09:00:00+10:00", 70)])
    assert store.status(ZONE, DAY, now=NOW)["last_upload_result"] == {
        "received": 1,
        "projected": 1,
        "unprojected": 0,
    }
    # Other providers do not report as an Apple Health upload.
    store.save("strava", [workout("synthetic-other")])
    assert store.status(ZONE, DAY, now=NOW)["last_upload_result"]["received"] == 1


def test_workout_conflicts_accumulate_distinct_workouts_across_uploads(store):
    store.save("apple", [workout("first"), workout("second"), workout("third")])
    assert store.status(ZONE, DAY, now=NOW)["workout_conflicts"] == 0
    assert store.save("apple", [workout("first", "Changed")])["conflicts"] == 1
    assert store.save("apple", [workout("second", "Changed"), workout("third")])["conflicts"] == 1
    assert store.status(ZONE, DAY, now=NOW)["workout_conflicts"] == 2
    # A repeat of a known conflict, and an upload without conflicts, leave the total alone.
    store.save("apple", [workout("first", "Changed again"), workout("third")])
    store.save("apple", [workout("fourth")])
    assert store.status(ZONE, DAY, now=NOW)["workout_conflicts"] == 2


def test_rows_are_sealed_before_the_write_transaction_opens(store, monkeypatch):
    events = []
    encrypt, connect = store.encrypt, store.connect
    monkeypatch.setattr(
        store, "encrypt", lambda *args: events.append("encrypt") or encrypt(*args)
    )
    monkeypatch.setattr(
        store, "connect", lambda **options: events.append(options) or connect(**options)
    )
    store.save(
        "apple",
        [reading("heart_rate", "2026-10-03T08:00:00+10:00", 66), workout("first"), ecg("ecg")],
    )
    assert events.count("encrypt") == 3 + 2
    assert events[-1] == {"timeout": 30}


def legacy_database(tmp_path):
    """Create a store as the earlier receiver left it: rollback journal and old metadata."""
    store = SyncStore(tmp_path, root_key=bytes(32))
    first = reading("step_count", "2026-10-04T00:00:00+10:00", 9000, "count")
    rows = [
        (store._record_key("apple", record), b"fingerprint", {"provider": "apple", **record})
        for record in (first, workout("first"))
    ]
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "CREATE TABLE records (id BLOB PRIMARY KEY, fingerprint BLOB NOT NULL, data BLOB NOT NULL)"
        )
        connection.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, data BLOB NOT NULL)")
        connection.execute(
            "CREATE TABLE apple_archive "
            "(id BLOB PRIMARY KEY, section BLOB NOT NULL, data BLOB NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE apple_daily_totals "
            "(sequence INTEGER PRIMARY KEY, record_id BLOB NOT NULL UNIQUE)"
        )
        for key, fingerprint, row in rows:
            sealed = store.encrypt(json.dumps(row).encode(), key)
            connection.execute("INSERT INTO records VALUES (?, ?, ?)", (key, fingerprint, sealed))
        connection.execute("INSERT INTO apple_daily_totals (record_id) VALUES (?)", (rows[0][0],))
        for name, value in (("last_upload", "2026-10-04T01:00:00+00:00"), ("workout_conflicts", "3")):
            connection.execute(
                "INSERT INTO metadata VALUES (?, ?)",
                (name, store.encrypt(value.encode(), name.encode())),
            )
    return store


def table_rows(store):
    queries = {
        "records": "SELECT * FROM records ORDER BY 1",
        "metadata": "SELECT * FROM metadata ORDER BY 1",
        "apple_archive": "SELECT * FROM apple_archive ORDER BY 1",
        "apple_daily_totals": "SELECT * FROM apple_daily_totals ORDER BY 1",
    }
    with closing(sqlite3.connect(store.path)) as connection:
        return {table: connection.execute(query).fetchall() for table, query in queries.items()}


def test_existing_database_is_migrated_in_place_without_changing_rows(tmp_path):
    store = legacy_database(tmp_path)
    before = table_rows(store)
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)

    for _ in range(2):
        SyncStore(tmp_path, root_key=bytes(32)).initialize(verify_key=True)
        with closing(sqlite3.connect(store.path)) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    after = table_rows(store)
    verifier = [row for row in after["metadata"] if row[0] == "store_key_verifier"]
    assert len(verifier) == 1
    assert {**after, "metadata": [row for row in after["metadata"] if row not in verifier]} == before

    status = store.status(ZONE, DAY, now=NOW)
    assert status["daily"]["steps"] == 9000
    assert status["last_upload"] == "2026-10-04T01:00:00+00:00"
    assert status["last_upload_result"] is None
    # The earlier receiver kept only a count. It stays as a floor for identities found later.
    assert status["workout_conflicts"] == 3
    store.save("apple", [workout("first", "Changed")])
    assert store.status(ZONE, DAY, now=NOW)["workout_conflicts"] == 3
    assert table_rows(store)["records"] == before["records"]


def test_reader_holding_a_snapshot_does_not_block_an_upload(store):
    store.save("apple", [reading("heart_rate", "2026-10-03T08:00:00+10:00", 66)])
    with closing(store.connect()) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM records").fetchone() == (1,)
        writer = SyncStore(store.path.parent, root_key=bytes(32))
        later = reading("heart_rate", "2026-10-03T09:00:00+10:00", 70)
        assert writer.save("apple", [later])["stored"] == 1
        assert reader.execute("SELECT count(*) FROM records").fetchone() == (1,)
    assert store.status(ZONE, DAY, now=NOW)["counts"] == {"heart_rate": 2}
