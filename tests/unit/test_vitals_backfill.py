"""Vitals backfill on SQLite (EXT-05, HEALTH_RECORD_EXTENSIONS.md 4.5). Synthetic data only.

A store written before the parser emitted blood-pressure and sleep-stage records holds them only
in the encrypted archive. These tests build such a store by saving a parsed upload without the
derived records, then check the dry run, `apply`, idempotence and the counts-only output.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from cryptography.exceptions import InvalidTag

from api import sync_store as sync_store_module
from api.apple_full_export import parse_full_export
from api.sync_store import SyncStore

MELBOURNE = ZoneInfo("Australia/Melbourne")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "apple" / "hae_v2_vitals.json"
DERIVED = ("blood_pressure_", "sleep_stage_")
WINDOW = (MELBOURNE, date(2026, 1, 1), date(2026, 1, 5))
KEYS = [
    "scanned",
    "matched",
    "derived_records",
    "already_present",
    "unusable",
    "failed",
    "failed_kinds",
    "applied",
]


def parsed():
    return parse_full_export(FIXTURE.read_bytes())


def is_derived(record):
    return record["kind"] == "metric" and record["name"].startswith(DERIVED)


def make_store(path: Path, *, legacy: bool) -> SyncStore:
    path.mkdir()
    store = SyncStore(path, root_key=bytes(32))
    store.initialize()
    records = parsed()
    if legacy:
        records = [record for record in records if not is_derived(record)]
    store.save("apple", records)
    return store


@pytest.fixture
def legacy(tmp_path):
    return make_store(tmp_path / "legacy", legacy=True)


@pytest.fixture
def current(tmp_path):
    return make_store(tmp_path / "current", legacy=False)


def table_counts(store):
    with closing(sqlite3.connect(store.path)) as connection:
        return tuple(
            connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("records", "apple_archive", "metadata")
        )


def metadata(store, name):
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute("SELECT data FROM metadata WHERE name = ?", (name,)).fetchone()


EXPECTED_DERIVED = sum(is_derived(record) for record in parsed())


def test_fixture_has_records_to_derive():
    # 2 complete mmHg pairs, 1 kPa pair and 6 + 1 summary stages.
    assert EXPECTED_DERIVED == 13


def test_dry_run_counts_and_writes_nothing(legacy):
    before = table_counts(legacy)
    size = legacy.path.stat().st_size
    result = legacy.backfill_derived_metrics()
    assert list(result) == KEYS
    assert result == {
        "scanned": 10,
        "matched": 6,
        "derived_records": EXPECTED_DERIVED,
        "already_present": 0,
        "unusable": 1,  # the blood-pressure sample without a diastolic value
        "failed": 0,
        "failed_kinds": {},
        "applied": False,
    }
    assert table_counts(legacy) == before
    assert legacy.path.stat().st_size == size
    payload = legacy.metric_history("blood_pressure", *WINDOW)
    assert payload["readings"] == []


def test_apply_derives_the_records_an_upload_stores_today(legacy, current):
    upload = current.metric_history("blood_pressure", *WINDOW)
    stages = current.metric_history("sleep_stage", *WINDOW)
    last_upload = metadata(legacy, "last_upload")
    result = legacy.backfill_derived_metrics(apply=True)
    assert result["derived_records"] == EXPECTED_DERIVED and result["applied"] is True
    assert result["already_present"] == 0 and result["failed"] == 0
    assert table_counts(legacy)[0] == table_counts(current)[0]
    assert legacy.metric_history("blood_pressure", *WINDOW) == upload
    assert legacy.metric_history("sleep_stage", *WINDOW) == stages
    assert legacy.metric_units() == current.metric_units()
    # The backfill is not an upload.
    assert metadata(legacy, "last_upload") == last_upload


def test_a_second_apply_and_a_current_store_derive_nothing(legacy, current):
    legacy.backfill_derived_metrics(apply=True)
    for store in (legacy, current):
        before = table_counts(store)
        result = store.backfill_derived_metrics(apply=True)
        assert result["derived_records"] == 0
        assert result["already_present"] == EXPECTED_DERIVED
        assert table_counts(store) == before
        assert store.backfill_derived_metrics()["derived_records"] == 0


def test_batches_and_progress(legacy, monkeypatch):
    monkeypatch.setattr(sync_store_module, "VITALS_BACKFILL_BATCH", 1)
    monkeypatch.setattr(sync_store_module, "VITALS_PROGRESS_EVERY", 4)
    seen = []
    result = legacy.backfill_derived_metrics(apply=True, progress=seen.append)
    assert result["derived_records"] == EXPECTED_DERIVED
    assert [report["scanned"] for report in seen] == [4, 8]
    assert all(list(report) == KEYS for report in seen)


def test_the_same_record_from_two_originals_is_stored_once(tmp_path):
    store = make_store(tmp_path / "twice", legacy=True)
    # The same sample in a group with an extra descriptor field is a second archived original.
    payload = json.loads(FIXTURE.read_bytes())
    payload["data"]["metrics"][0]["note"] = "synthetic descriptor field"
    second = [record for record in parse_full_export(json.dumps(payload).encode())]
    store.save("apple", [record for record in second if not is_derived(record)])
    result = store.backfill_derived_metrics()
    assert result["derived_records"] == EXPECTED_DERIVED
    assert result["already_present"] == 4  # two complete mmHg pairs, seen twice
    applied = store.backfill_derived_metrics(apply=True)
    assert applied["derived_records"] == EXPECTED_DERIVED


def test_a_bad_original_is_counted_by_class_and_the_run_continues(legacy):
    # With the key verifier, the key check does not read the damaged row itself.
    legacy.initialize(verify_key=True)
    with closing(sqlite3.connect(legacy.path)) as connection, connection:
        (archive_id,) = connection.execute(
            "SELECT id FROM apple_archive ORDER BY rowid LIMIT 1"
        ).fetchone()
        connection.execute(
            "UPDATE apple_archive SET data = ? WHERE id = ?", (b"\0" * 40, archive_id)
        )
    result = legacy.backfill_derived_metrics(apply=True)
    assert result["failed"] == 1 and result["failed_kinds"] == {"InvalidTag": 1}
    assert result["scanned"] == 10
    assert result["derived_records"] == EXPECTED_DERIVED - 2  # the first pair was lost


def test_a_wrong_key_is_refused_before_anything_is_read(legacy):
    other = SyncStore(legacy.path.parent, root_key=bytes([1]) * 32)
    before = table_counts(legacy)
    with pytest.raises(InvalidTag):
        other.backfill_derived_metrics(apply=True)
    assert table_counts(legacy) == before


def test_output_is_counts_only(legacy):
    result = legacy.backfill_derived_metrics(apply=True)
    text = json.dumps(result)
    for value in ("blood_pressure", "sleep", "Synthetic", "2026", "mmHg", "121"):
        assert value not in text
    assert all(isinstance(result[key], int) for key in KEYS[:6])
