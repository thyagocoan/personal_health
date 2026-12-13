"""Command-line setup, renewal and labelling tools with synthetic profiles."""

import importlib
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import localdb_support
import pytest

from api.local_sync import certificate_expires, create_profile
from api.localdb.sync_store import SyncStore as PostgresSyncStore
from api.sync_store import SyncStore

CHECKOUT = Path(__file__).resolve().parents[2]
DAY = date(2026, 1, 1)


def script(name, monkeypatch):
    # The tools import the application as `src.api`, from the checkout root.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    return importlib.import_module(f"scripts.{name}")


def run(module, monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", [module.__name__, *map(str, arguments)])
    module.main()


def total(steps=9000, start="2026-01-01 00:00:00 +0000"):
    return {"name": "step_count", "units": "count", "data": [{"date": start, "qty": steps}]}


def archive(path, *groups, extra=()):
    export = json.dumps({"data": {"metrics": list(groups)}})
    with ZipFile(path, "w") as output:
        output.writestr("HealthAutoExport/export.json", export)
        for name, content in extra:
            output.writestr(name, content)
    return path


def steps(home):
    store = SyncStore(home)
    return store.status(ZoneInfo("UTC"), DAY, require_interval_consistency=True)["daily"]["steps"]


def test_labelling_reads_one_export_beside_hidden_entries_and_unusual_groups(
    tmp_path, monkeypatch, capsys
):
    marker = script("mark_apple_daily_export", monkeypatch)
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    reading = {"kind": "metric", "name": "step_count", "unit": "count", "value": 9000}
    SyncStore(home).save(
        "apple",
        [
            {**reading, "start": "2026-01-01T00:00:00+00:00"},
            {**reading, "start": "2026-01-01T08:00:00+00:00", "value": 40},
        ],
    )
    assert steps(home) is None
    path = archive(
        tmp_path / "daily.zip",
        total(),
        {"name": ["step_count"], "units": "count", "data": []},
        {"name": {"synthetic": True}, "data": []},
        {"name": "heart_rate", "units": "bpm", "data": [{"date": "2026-01-01", "qty": 60}]},
        extra=[
            ("__MACOSX/HealthAutoExport/._export.json", "resource fork"),
            (".hidden.json", "{}"),
            ("HealthAutoExport/.settings/cache.json", "{}"),
            ("HealthAutoExport/readme.txt", "synthetic"),
        ],
    )
    assert [record["value"] for record in marker.cumulative_records(path)] == [9000]

    run(marker, monkeypatch, path, "--home", home)
    assert "Daily labels to add: 1." in capsys.readouterr().out
    assert steps(home) is None
    run(marker, monkeypatch, path, "--home", home, "--apply")
    assert "New daily labels: 1." in capsys.readouterr().out
    assert steps(home) == 9000


def test_labelling_refuses_ambiguous_incomplete_malformed_or_misplaced_input(
    tmp_path, monkeypatch, capsys
):
    marker = script("mark_apple_daily_export", monkeypatch)
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    today = datetime.now(UTC).strftime("%Y-%m-%d 00:00:00 +0000")

    two_exports = archive(tmp_path / "two.zip", total(), extra=[("second.json", "{}")])
    with pytest.raises(ValueError, match="Expected one bounded"):
        marker.cumulative_records(two_exports)
    with pytest.raises(ValueError, match="completed local days"):
        marker.cumulative_records(archive(tmp_path / "today.zip", total(start=today)))
    with pytest.raises(ValueError, match="plausible for one local day"):
        marker.cumulative_records(archive(tmp_path / "weekly.zip", total(steps=400_000)))

    nested = tmp_path / "nested.zip"
    with ZipFile(nested, "w") as output:
        output.writestr("export.json", "[" * 200_000)
    inside = CHECKOUT / "synthetic-profile-that-must-not-exist"
    for arguments in (
        (nested, "--home", home),
        (two_exports, "--home", home),
        (archive(tmp_path / "daily.zip", total()), "--home", inside),
        (archive(tmp_path / "unknown.zip", total()), "--home", tmp_path / "missing"),
    ):
        with pytest.raises(SystemExit) as stopped:
            run(marker, monkeypatch, *arguments)
        assert stopped.value.code == 1
        assert capsys.readouterr().err.startswith("Labeling failed.")
    assert not inside.exists()


def test_certificate_renewal_command_keeps_the_profile(tmp_path, monkeypatch, capsys):
    runner = script("run_local_sync", monkeypatch)
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    kept = {name: (home / name).read_bytes() for name in ("store-key", "upload-token", "profile.json")}
    certificate = (home / "server.pem").read_bytes()

    run(runner, monkeypatch, "--home", home, "renew-cert")
    output = capsys.readouterr().out
    assert certificate_expires(home) in output and "trust the new sync-ca.cer" in output
    assert (home / "server.pem").read_bytes() != certificate
    assert (home / "server.pem.previous").read_bytes() == certificate
    assert kept == {name: (home / name).read_bytes() for name in kept}

    with pytest.raises(SystemExit) as stopped:
        run(runner, monkeypatch, "--home", tmp_path / "missing", "renew-cert")
    assert stopped.value.code == 1
    assert "Initialize a sync profile" in capsys.readouterr().err
    assert not (tmp_path / "missing").exists()


def test_container_profile_is_created_whole_or_not_at_all(tmp_path, monkeypatch, capsys):
    initializer = script("init_mobile_health", monkeypatch)
    parent = tmp_path / "private"
    parent.mkdir()
    home = parent / "container"
    open_file = initializer.os.open

    def fail_on_second_file(path, *options, **keywords):
        if str(path).endswith("mobile-read-token"):
            raise OSError("synthetic failure")
        return open_file(path, *options, **keywords)

    with monkeypatch.context() as patch:
        patch.setattr(initializer.os, "open", fail_on_second_file)
        with pytest.raises(SystemExit) as stopped:
            run(initializer, monkeypatch, home, "--apple-upload")
    assert stopped.value.code == 1 and "synthetic failure" in capsys.readouterr().err
    assert list(parent.iterdir()) == []

    run(initializer, monkeypatch, home, "--apple-upload")
    assert sorted(path.relative_to(home).as_posix() for path in home.rglob("*")) == [
        "data",
        "secrets",
        "secrets/mobile-read-token",
        "secrets/store-key",
        "secrets/upload-token",
    ]
    assert len((home / "secrets" / "store-key").read_bytes()) == 32
    token = (home / "secrets" / "mobile-read-token").read_bytes()
    with pytest.raises(SystemExit) as stopped:
        run(initializer, monkeypatch, home)
    assert stopped.value.code == 2
    assert (home / "secrets" / "mobile-read-token").read_bytes() == token
    assert [path.name for path in parent.iterdir()] == ["container"]


# --------------------------------------------------------------------------- --storage postgres
# STORAGE-10. Tests marked `postgres` need `pytest --postgres`; synthetic data only.

local_store_template = localdb_support.local_store_template
local_store = localdb_support.local_store


def postgres_steps(pool):
    store = PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY)
    status = store.status(ZoneInfo("UTC"), DAY, require_interval_consistency=True)
    return status["daily"]["steps"]


@pytest.mark.postgres
def test_labelling_writes_to_postgres_with_storage_postgres(
    tmp_path, monkeypatch, capsys, local_store
):
    marker = script("mark_apple_daily_export", monkeypatch)
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    records = home / "records.sqlite3"
    before = records.read_bytes() if records.exists() else None
    reading = {"kind": "metric", "name": "step_count", "unit": "count", "value": 9000}
    pool = local_store.pool().open()
    try:
        PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY).save(
            "apple",
            [
                {**reading, "start": "2026-01-01T00:00:00+00:00"},
                {**reading, "start": "2026-01-01T08:00:00+00:00", "value": 40},
            ],
        )
        assert postgres_steps(pool) is None
        path = archive(tmp_path / "daily.zip", total())
        run(marker, monkeypatch, path, "--home", home, "--storage", "postgres")
        assert "Daily labels to add: 1." in capsys.readouterr().out
        assert postgres_steps(pool) is None
        run(marker, monkeypatch, path, "--home", home, "--storage", "postgres", "--apply")
        assert "New daily labels: 1." in capsys.readouterr().out
        assert postgres_steps(pool) == 9000
    finally:
        pool.close()
    assert (records.read_bytes() if records.exists() else None) == before


@pytest.mark.postgres
def test_clinical_import_archives_into_postgres_with_storage_postgres(
    tmp_path, monkeypatch, capsys, local_store
):
    importer = script("import_clinical_folder", monkeypatch)
    from src.api import clinical_exams as script_exams

    monkeypatch.setattr(
        importer,
        "inspect_pdf",
        lambda *_args, **_kwargs: script_exams._manual("pdf-text-unavailable"),
    )
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    folder = tmp_path / "documents"
    folder.mkdir()
    (folder / "Synthetic report.pdf").write_bytes(b"%PDF-1.4\n% synthetic\n")
    arguments = (folder, "--home", home, "--apply", "--storage", "postgres")
    run(importer, monkeypatch, *arguments)
    output = capsys.readouterr().out
    assert "added: 1" in output and "unavailable" not in output
    run(importer, monkeypatch, *arguments)
    assert "already_saved: 1" in capsys.readouterr().out
    assert local_store.rows("SELECT count(*) FROM health.clinical_document") == [(1,)]
    assert not (home / "clinical.sqlite3").exists()


def test_postgres_tools_refuse_a_profile_without_storage_settings(tmp_path, monkeypatch, capsys):
    marker = script("mark_apple_daily_export", monkeypatch)
    importer = script("import_clinical_folder", monkeypatch)
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", 8743)
    folder = tmp_path / "documents"
    folder.mkdir()
    for module, arguments in (
        (marker, (archive(tmp_path / "daily.zip", total()), "--home", home)),
        (importer, (folder, "--home", home, "--apply")),
        (importer, ("--refresh", "--home", home)),
    ):
        with pytest.raises(SystemExit) as stopped:
            run(module, monkeypatch, *arguments, "--storage", "postgres")
        assert stopped.value.code == 1
        assert "Traceback" not in capsys.readouterr().err
    assert not (home / "clinical.sqlite3").exists()


@pytest.fixture
def backfill_tool(monkeypatch, tmp_path):
    from test_workout_store import free_port

    module = script("backfill_workout_details", monkeypatch)
    # None of the owner's ports, nor the owner's profile, is ever probed by a test.
    for name in ("LOCAL_PORT", "RECEIVER_PORT", "MOBILE_PORT"):
        monkeypatch.setattr(module, name, free_port())
    monkeypatch.setattr(module, "DEFAULT_PROFILE", tmp_path / "no-default-profile")
    return module


@pytest.mark.postgres
def test_backfill_storage_postgres_prints_the_sqlite_counts(
    tmp_path, capsys, local_store, backfill_tool
):
    from test_workout_store import forget_details, free_port, load, shifted, upload, without_route

    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    local_store.write_profile(home)
    originals = upload(
        without_route(load("run-route")),
        load("run-route"),
        load("strength"),
        shifted(load("indoor-walk"), "synthetic-other-walk", 4),
    )
    sqlite = SyncStore(home)
    pool = local_store.pool().open()
    try:
        postgres_store = PostgresSyncStore(pool, root_key=localdb_support.STORE_KEY)
        assert postgres_store.save("apple", json.loads(json.dumps(originals))) == sqlite.save(
            "apple", json.loads(json.dumps(originals))
        )
        forget_details(sqlite)
        with local_store.admin() as conn:
            conn.execute("DELETE FROM health.workout_detail")

        def both(*arguments):
            outputs = []
            for storage in ("sqlite", "postgres"):
                code = backfill_tool.main(["--home", str(home), *arguments, "--storage", storage])
                captured = capsys.readouterr()
                outputs.append((code, captured.out, captured.err))
            assert outputs[1] == outputs[0]
            return outputs[1]

        code, out, _ = both()
        assert code == 0 and "Dry run: nothing was changed." in out and "derived: 4" in out
        assert local_store.rows("SELECT count(*) FROM health.workout_detail") == [(0,)]
        code, out, _ = both("--apply")
        assert code == 0 and "Applied." in out and "derived: 4" in out
        assert local_store.rows("SELECT count(*) FROM health.workout_detail") == [(3,)]
        assert {item["detail"] for item in postgres_store.list_workouts()["workouts"]} == {"ready"}
        code, out, _ = both("--apply")
        assert code == 0 and "derived: 0" in out
    finally:
        pool.close()


def test_backfill_storage_postgres_refuses_without_storage_settings(
    tmp_path, capsys, backfill_tool
):
    from test_workout_store import free_port

    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    code = backfill_tool.main(["--home", str(home), "--storage", "postgres"])
    err = capsys.readouterr().err
    assert code == backfill_tool.EXIT_REFUSED
    assert "not set up" in err and "Nothing was changed." in err and "Traceback" not in err
