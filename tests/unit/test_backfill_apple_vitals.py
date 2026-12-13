"""`scripts/backfill_apple_vitals.py` (EXT-07, HEALTH_RECORD_EXTENSIONS.md 4.5).

Synthetic profiles in temporary directories, built from tests/fixtures/apple/hae_v2_vitals.json
without the records the parser now derives, as a store written before 4.3 holds them. None of
the owner's ports or profile is probed: the tool's ports are replaced with free ones.
"""

from __future__ import annotations

import importlib
import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path

import localdb_support
import pytest

from api.apple_full_export import parse_full_export
from api.local_sync import create_profile
from api.localdb.sync_store import SyncStore as PostgresSyncStore
from api.sync_store import SyncStore

CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURE = CHECKOUT / "tests" / "fixtures" / "apple" / "hae_v2_vitals.json"
DERIVED = ("blood_pressure_", "sleep_stage_")
# The fixture: 2 complete mmHg pairs, 1 kPa pair and 6 + 1 summary stages (test_vitals_backfill).
EXPECTED = 13
DRY_RUN = [
    "scanned: 10",
    "matched: 6",
    f"derived_records: {EXPECTED}",
    "already_present: 0",
    "unusable: 1",
    "failed: 0",
]
# Names, sources, units, dates and values from the fixture: none may reach the output.
CANARIES = (
    "blood",
    "pressure",
    "sleep",
    "stage",
    "Synthetic",
    "Cuff",
    "Watch",
    "mmHg",
    "kPa",
    "2026",
    "121",
    "79",
    "7.25",
)

local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def legacy_records() -> list[dict]:
    records = parse_full_export(FIXTURE.read_bytes())
    return [
        record
        for record in records
        if not (record["kind"] == "metric" and record["name"].startswith(DERIVED))
    ]


@pytest.fixture
def tool(monkeypatch, tmp_path):
    # The tools import the application as `src.api`, from the checkout root.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    module = importlib.import_module("scripts.backfill_apple_vitals")
    for name in ("LOCAL_PORT", "RECEIVER_PORT", "MOBILE_PORT"):
        monkeypatch.setattr(module, name, free_port())
    monkeypatch.setattr(module, "DEFAULT_PROFILE", tmp_path / "no-default-profile")
    return module


@pytest.fixture
def home(tmp_path):
    """A synthetic profile whose vitals were stored before the parser derived them."""
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    SyncStore(home).save("apple", legacy_records())
    return home


def run(tool, capsys, *arguments):
    code = tool.main([str(argument) for argument in arguments])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def lines(out: str) -> list[str]:
    return out.splitlines()


def assert_counts_only(*texts: str) -> None:
    for text in texts:
        # The profile directory line names the temporary path, which is not a stored value.
        shown = "\n".join(line for line in text.splitlines() if "Profile directory" not in line)
        for canary in CANARIES:
            assert canary not in shown, canary


def derived_rows(home: Path) -> int:
    store = SyncStore(home)
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
        rows = connection.execute("SELECT id, data FROM records").fetchall()
    return sum(
        json.loads(store.decrypt(data, key))["name"].startswith(DERIVED) for key, data in rows
    )


def test_the_dry_run_counts_and_changes_nothing(tool, home, capsys):
    database = home / "records.sqlite3"
    before = database.read_bytes()

    code, out, err = run(tool, capsys, "--home", home)

    assert code == 0 and err == ""
    assert database.read_bytes() == before
    assert "Dry run: nothing was changed." in lines(out)
    assert "Add --apply to store the derived records." in lines(out)
    for line in DRY_RUN:
        assert line in lines(out)
    assert derived_rows(home) == 0
    assert_counts_only(out, err)


def test_apply_stores_the_records_once_and_a_second_apply_adds_nothing(tool, home, capsys):
    code, out, err = run(tool, capsys, "--home", home, "--apply")

    assert code == 0 and err == ""
    assert "Applied." in lines(out)
    assert f"derived_records: {EXPECTED}" in lines(out)
    assert derived_rows(home) == EXPECTED
    assert_counts_only(out, err)

    code, out, err = run(tool, capsys, "--home", home, "--apply")

    assert code == 0
    assert "derived_records: 0" in lines(out)
    assert f"already_present: {EXPECTED}" in lines(out)
    assert derived_rows(home) == EXPECTED

    code, out, _ = run(tool, capsys, "--home", home)
    assert "derived_records: 0" in lines(out) and "Dry run: nothing was changed." in lines(out)


def test_progress_prints_counts_only(tool, home, capsys, monkeypatch):
    # The tool's own copy of the store module (imported as `src.api`).
    store_module = importlib.import_module(tool.SyncStore.__module__)
    monkeypatch.setattr(store_module, "VITALS_PROGRESS_EVERY", 4)

    code, out, err = run(tool, capsys, "--home", home)

    assert code == 0
    progress = [line for line in lines(out) if line.startswith("Progress: ")]
    assert [line.split(",")[0] for line in progress] == [
        "Progress: scanned 4",
        "Progress: scanned 8",
    ]
    for line in progress:
        parts = line.removeprefix("Progress: ").split(", ")
        assert [part.split(" ")[0] for part in parts] == list(tool.COUNTS[:3])
        assert all(part.split(" ")[1].isdecimal() for part in parts)
    assert_counts_only(out, err)


def test_a_damaged_original_is_counted_by_class(tool, home, capsys):
    store = SyncStore(home)
    store.initialize(verify_key=True)
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        (archive_id,) = connection.execute(
            "SELECT id FROM apple_archive ORDER BY rowid LIMIT 1"
        ).fetchone()
        connection.execute(
            "UPDATE apple_archive SET data = ? WHERE id = ?", (b"\0" * 40, archive_id)
        )

    code, out, err = run(tool, capsys, "--home", home, "--apply")

    assert code == 0
    assert "failed: 1 (InvalidTag 1)" in lines(out)
    assert "Originals that failed were skipped; the other records were stored." in lines(out)
    assert_counts_only(out, err)


def test_a_running_service_is_refused_before_the_store_is_opened(tool, home, capsys):
    database = home / "records.sqlite3"
    before = database.read_bytes()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        tool.LOCAL_PORT = listener.getsockname()[1]
        for arguments in ((), ("--apply",)):
            code, out, err = run(tool, capsys, "--home", home, *arguments)
            assert code == tool.EXIT_REFUSED
            assert out == ""
            assert "Running now: " in err and "Nothing was changed." in err
    assert database.read_bytes() == before
    assert derived_rows(home) == 0


def test_a_profile_without_a_store_is_refused(tool, tmp_path, capsys):
    home = tmp_path / "empty"
    create_profile(home, "127.0.0.1/32", free_port())
    (home / "records.sqlite3").unlink(missing_ok=True)

    code, out, err = run(tool, capsys, "--home", home)

    assert code == tool.EXIT_REFUSED and out == ""
    assert "There is no Apple Health store" in err and "Traceback" not in err


def test_a_key_that_does_not_open_the_store_is_unreadable(tool, home, capsys):
    SyncStore(home).initialize(verify_key=True)
    (home / "store-key").write_bytes(bytes([7]) * 32)

    code, out, err = run(tool, capsys, "--home", home, "--apply")

    assert code == tool.EXIT_UNREADABLE and out == ""
    assert "does not open the Apple Health store" in err and "Traceback" not in err


def test_storage_postgres_refuses_without_storage_settings(tool, home, capsys):
    code, out, err = run(tool, capsys, "--home", home, "--storage", "postgres")

    assert code == tool.EXIT_REFUSED and out == ""
    assert "not set up" in err and "Nothing was changed." in err and "Traceback" not in err


def test_the_help_names_both_storages_and_the_dry_run(tool, capsys):
    with pytest.raises(SystemExit) as stopped:
        tool.main(["--help"])
    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert "{sqlite,postgres}" in out and "--apply" in out and "dry run" in out


@pytest.mark.postgres
def test_storage_postgres_prints_the_sqlite_counts(tmp_path, capsys, local_store, tool):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    local_store.write_profile(home)
    # The SQLite store is made again under the store key the PostgreSQL identity expects.
    (home / "records.sqlite3").unlink()
    SyncStore(home).initialize()
    records = legacy_records()
    SyncStore(home).save("apple", json.loads(json.dumps(records)))
    pool = local_store.pool().open()
    try:
        postgres = PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY)
        postgres.save("apple", json.loads(json.dumps(records)))

        def both(*arguments):
            outputs = []
            for storage in ("sqlite", "postgres"):
                outputs.append(run(tool, capsys, "--home", home, *arguments, "--storage", storage))
            assert outputs[1] == outputs[0], outputs
            assert_counts_only(*outputs[1][1:])
            return outputs[1]

        code, out, _ = both()
        assert code == 0 and "Dry run: nothing was changed." in lines(out)
        for line in DRY_RUN:
            assert line in lines(out)
        code, out, _ = both("--apply")
        assert code == 0 and f"derived_records: {EXPECTED}" in lines(out)
        code, out, _ = both("--apply")
        assert code == 0 and "derived_records: 0" in lines(out)
        assert f"already_present: {EXPECTED}" in lines(out)
    finally:
        pool.close()
