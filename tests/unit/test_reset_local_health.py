"""Reset tool checks against synthetic profiles in temporary directories."""

import hashlib
import importlib
import itertools
import json
import os
import shutil
import socket
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from api.journal import JournalStore
from api.local_sync import create_profile
from api.medicines import MedicineStore
from api.personal_clinical import ClinicalStore
from api.personal_profile import ProfileStore
from api.planning_store import PlanningStore
from api.sync_store import SyncStore
from api.training_preferences import TrainingPreferenceStore

CHECKOUT = Path(__file__).resolve().parents[2]
KEPT = ("store-key", "upload-token", "profile.json", "sync-ca.cer", "server.pem", "server-key.pem")
PDF = b"%PDF-1.4\nSynthetic zebrafish document bytes\n%%EOF"
READING = {
    "kind": "metric",
    "name": "step_count",
    "unit": "count",
    "value": 7341,
    "start": "2026-01-01T00:00:00+00:00",
}
DOCUMENT = {
    "title": "Synthetic zebrafish panel",
    "filename": "synthetic zebrafish panel.pdf",
    "date": "2026-02-11",
    "category": "lab",
    "media_type": "application/pdf",
}
RESULT = {"date": "2026-02-12", "name": "Synthetic ferritin", "value": "4242.5", "unit": "ug/L"}
FOLLOWUP = {"label": "Synthetic quokka question", "status": "discuss"}
REMINDER = {"next_date": "2027-03-04", "interval_days": 90}
PROFILE = {
    "name": "Synthetic Wombat",
    "dob": "1980-02-29",
    "location": "Numbat City",
    "weight_kg": 81.5,
    "height_cm": 172,
}
PRIVATE = (
    "zebrafish",
    "ferritin",
    "4242.5",
    "2026-02-1",
    "quokka",
    "2027-03-04",
    "Wombat",
    "1980-02-29",
    "Numbat",
    "81.5",
    "step_count",
)
EMPTY = {"apple": {}, "documents": [], "results": [], "followup": [], "reminder": None}


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def tool(monkeypatch, tmp_path):
    # The tools import the application as `src.api`, from the checkout root.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    module = importlib.import_module("scripts.reset_local_health")
    # Neither the owner's dashboard port nor the owner's profile is ever probed by a test.
    monkeypatch.setattr(module, "LOCAL_PORT", free_port())
    monkeypatch.setattr(module, "DEFAULT_PROFILE", tmp_path / "no-default-profile")
    monkeypatch.setattr(module, "LOCK_TIMEOUT_SECONDS", 0.05)
    stamps = (f"20260101T0000{number:02d}Z" for number in itertools.count())
    monkeypatch.setattr(module, "_timestamp", lambda: next(stamps))
    return module


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "sync"
    create_profile(home, "127.0.0.1/32", free_port())
    fill(home)
    return home


def fill(home):
    SyncStore(home).save("apple", [dict(READING)])
    clinical = ClinicalStore(home)
    clinical.capture_document(dict(DOCUMENT), PDF)
    clinical.save_entry(dict(RESULT))
    clinical.add_followup(dict(FOLLOWUP))
    clinical.save_reminder(dict(REMINDER))
    ProfileStore(home).save(dict(PROFILE))


def stored(home):
    """Read every store back through its own class, which decrypts with the profile's key."""
    clinical = ClinicalStore(home).status()
    return {
        "apple": SyncStore(home).status()["counts"],
        "documents": [entry["title"] for entry in clinical["documents"]],
        "results": [entry["value"] for entry in clinical["results"]],
        "followup": [entry["label"] for entry in clinical["followup"]],
        "reminder": clinical["reminder"],
        "profile": (ProfileStore(home).get() or {}).get("name"),
    }


FULL = {
    "apple": {"step_count": 1},
    "documents": [DOCUMENT["title"]],
    "results": [RESULT["value"]],
    "followup": [FOLLOWUP["label"]],
    "reminder": REMINDER,
    "profile": PROFILE["name"],
}


def snapshot(home, *, times=True):
    """Every entry under the profile with its content, and its modification time if asked."""
    state = {".": home.stat().st_mtime_ns if times else None}
    for path in sorted(home.rglob("*")):
        content = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        state[path.relative_to(home).as_posix()] = (
            content,
            path.stat().st_mtime_ns if times else None,
        )
    return state


def backups(home):
    return sorted(path.name for path in home.glob("reset-backup-*"))


def run(tool, monkeypatch, capsys, *arguments):
    """Run the tool; return its exit status and everything it printed."""
    monkeypatch.setattr(sys, "argv", ["reset_local_health", *map(str, arguments)])
    status = 0
    try:
        tool.main()
    except SystemExit as stopped:
        status = stopped.code
    captured = capsys.readouterr()
    output = captured.out + captured.err
    # Counts and sizes only: nothing from the records, the profile or the credentials.
    lowered = output.casefold()
    assert not [text for text in PRIVATE if text.casefold() in lowered]
    return status, output


def apply(tool, monkeypatch, capsys, home, *arguments):
    return run(
        tool, monkeypatch, capsys, "--home", home, "--apply", "--confirm", tool.PHRASE, *arguments
    )


def test_dry_run_is_the_default_and_changes_nothing(tool, home, monkeypatch, capsys):
    (home / "reset-backup-20250101T000000Z").mkdir()
    (home / "reset-backup-20250101T000000Z" / "records.sqlite3").write_bytes(b"x" * 2048)
    before = snapshot(home)
    for arguments in (
        (),
        ("--include-profile",),
        ("--only", "apple"),
        ("--only", "clinical", "--delete"),
        ("--purge-backups",),
        ("--confirm", tool.PHRASE),
    ):
        status, output = run(tool, monkeypatch, capsys, "--home", home, *arguments)
        assert status == 0 and "Dry run: nothing was changed." in output
        assert snapshot(home) == before

    status, output = run(tool, monkeypatch, capsys, "--home", home)
    assert "Would be moved to a new reset backup folder:" in output
    assert "Apple Health and Health Auto Export records: 1 database, 0 side files" in output
    assert "Personal profile (name, date of birth, measurements, goals, routine, training plan, training settings): kept" in output
    assert "Store key, certificates, tokens and settings: 6 files" in output
    assert "Earlier reset backups: 1 folder, 2.0 KB" in output
    assert "Left untouched (unrecognised): 0 items" in output
    assert tool.PHRASE in output
    _, output = run(tool, monkeypatch, capsys, "--home", home, "--delete")
    assert "Would be permanently deleted:" in output
    assert stored(home) == FULL


def test_apply_needs_the_confirmation_phrase(tool, home, monkeypatch, capsys):
    class Terminal:
        @staticmethod
        def isatty():
            return True

    before = snapshot(home)
    for arguments in ((), ("--confirm", "yes"), ("--confirm", tool.PHRASE.upper())):
        status, output = run(tool, monkeypatch, capsys, "--home", home, "--apply", *arguments)
        assert status == 1 and "Nothing was changed." in output
        assert "confirmation phrase was not given" in output
    answers = iter(["yes", EOFError, tool.PHRASE])

    def typed(_prompt):
        answer = next(answers)
        if answer is EOFError:
            raise EOFError
        return answer

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", typed)
    for _ in range(2):
        status, _ = run(tool, monkeypatch, capsys, "--home", home, "--apply")
        assert status == 1
    assert snapshot(home) == before

    status, output = run(tool, monkeypatch, capsys, "--home", home, "--apply")
    assert status == 0 and "Cleared:" in output
    assert stored(home) == EMPTY | {"profile": PROFILE["name"]}


def test_default_scope_moves_health_and_clinical_data_into_a_backup(
    tool, home, monkeypatch, capsys, tmp_path
):
    kept = {name: (home / name).read_bytes() for name in KEPT}
    profile = (home / "profile.sqlite3").read_bytes()
    originals = {name: (home / name).read_bytes() for name in ("clinical.sqlite3",)}

    status, output = apply(tool, monkeypatch, capsys, home)
    assert status == 0
    assert kept == {name: (home / name).read_bytes() for name in KEPT}
    assert (home / "profile.sqlite3").read_bytes() == profile
    assert stored(home) == EMPTY | {"profile": PROFILE["name"]}

    backup = home / "reset-backup-20260101T000000Z"
    assert backups(home) == [backup.name] and str(backup) in output
    assert sorted(path.name for path in backup.iterdir()) == ["clinical.sqlite3", "records.sqlite3"]
    assert (backup / "clinical.sqlite3").read_bytes() == originals["clinical.sqlite3"]
    for task in ("Personal Health Dashboard", "Personal Health Receiver"):
        assert f"Start-ScheduledTask -TaskName '{task}'" in output
    assert "Run Now" in output and "scripts.import_clinical_folder" in output

    # The backup is complete: beside the kept key it reads back as the original stores.
    restored = tmp_path / "restored"
    shutil.copytree(backup, restored)
    shutil.copy(home / "store-key", restored)
    assert stored(restored) == FULL | {"profile": None}


@pytest.mark.parametrize(
    ("arguments", "cleared", "moved"),
    [
        (("--include-profile",), ("apple", "clinical", "profile"), 3),
        (("--only", "apple"), ("apple",), 1),
        (("--only", "clinical"), ("clinical",), 1),
    ],
)
def test_scope_flags_choose_the_stores(tool, home, monkeypatch, capsys, arguments, cleared, moved):
    kept = {name: (home / name).read_bytes() for name in KEPT}
    expected = dict(FULL)
    if "apple" in cleared:
        expected["apple"] = {}
    if "clinical" in cleared:
        expected.update(documents=[], results=[], followup=[], reminder=None)
    if "profile" in cleared:
        expected["profile"] = None

    status, output = apply(tool, monkeypatch, capsys, home, *arguments)
    assert status == 0
    assert stored(home) == expected
    assert kept == {name: (home / name).read_bytes() for name in KEPT}
    assert len(list((home / "reset-backup-20260101T000000Z").iterdir())) == moved
    assert ("Enter your profile again" in output) == ("profile" in cleared)
    assert ("Run Now" in output) == ("apple" in cleared)
    assert ("scripts.import_clinical_folder" in output) == ("clinical" in cleared)


def test_stores_work_with_the_kept_key_after_a_reset(tool, home, monkeypatch, capsys):
    assert apply(tool, monkeypatch, capsys, home, "--include-profile")[0] == 0
    assert stored(home) == EMPTY | {"profile": None}

    records = SyncStore(home)
    records.initialize(verify_key=True)
    assert records.save("apple", [dict(READING)])["stored"] == 1
    saved, created = ClinicalStore(home).capture_document(dict(DOCUMENT), PDF)
    assert created and ClinicalStore(home).document(saved["id"])[1] == PDF
    fill(home)
    assert stored(home) == FULL
    # The receiver's store is created the way a new profile creates it.
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_profile_reset_clears_training_settings_only_when_asked(tool, home, monkeypatch, capsys):
    off = {"map_mode": "off", "map_max_zoom": 13, "hr_zone_upper": None, "hr_zone_note": None}
    TrainingPreferenceStore(home).save(off)
    assert apply(tool, monkeypatch, capsys, home)[0] == 0
    assert TrainingPreferenceStore(home).get()["map_mode"] == "off"

    assert apply(tool, monkeypatch, capsys, home, "--include-profile")[0] == 0
    assert TrainingPreferenceStore(home).get()["saved"] is False


def test_delete_keeps_no_backup(tool, home, monkeypatch, capsys):
    kept = {name: (home / name).read_bytes() for name in KEPT}
    status, output = apply(tool, monkeypatch, capsys, home, "--delete")
    assert status == 0 and "Permanently deleted that folder. No backup was kept." in output
    assert backups(home) == []
    assert stored(home) == EMPTY | {"profile": PROFILE["name"]}
    assert kept == {name: (home / name).read_bytes() for name in KEPT}
    assert sorted(path.name for path in home.iterdir()) == sorted(
        [*KEPT, "records.sqlite3", "clinical.sqlite3", "profile.sqlite3"]
    )


def test_two_resets_in_one_second_do_not_share_a_backup(tool, home, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_timestamp", lambda: "20260101T000000Z")
    assert apply(tool, monkeypatch, capsys, home)[0] == 0
    fill(home)
    before = snapshot(home, times=False)
    status, output = apply(tool, monkeypatch, capsys, home)
    assert status == 1 and "was made a moment ago" in output and "Nothing was changed." in output
    assert snapshot(home, times=False) == before
    assert stored(home) == FULL


def test_purge_backups_deletes_only_earlier_reset_backups(tool, home, monkeypatch, capsys):
    assert apply(tool, monkeypatch, capsys, home)[0] == 0
    fill(home)
    assert apply(tool, monkeypatch, capsys, home, "--only", "clinical")[0] == 0
    fill(home)
    (home / "reset-backup-notes").mkdir()
    (home / "reset-backup-notes" / "keep.txt").write_text("synthetic")
    assert backups(home) == [
        "reset-backup-20260101T000000Z",
        "reset-backup-20260101T000001Z",
        "reset-backup-notes",
    ]
    before = snapshot(home)

    for arguments in (("--delete",), ("--only", "apple"), ("--include-profile",)):
        status, _ = run(
            tool, monkeypatch, capsys, "--home", home, "--purge-backups", "--apply", *arguments
        )
        assert status == 2
    status, output = run(tool, monkeypatch, capsys, "--home", home, "--purge-backups")
    assert status == 0 and "Earlier reset backups: 2 folders" in output
    status, output = run(tool, monkeypatch, capsys, "--home", home, "--purge-backups", "--apply")
    assert status == 1 and "Nothing was changed." in output
    assert snapshot(home) == before

    status, output = apply(tool, monkeypatch, capsys, home, "--purge-backups")
    assert status == 0 and "Permanently deleted 2 reset backup folders." in output
    assert backups(home) == ["reset-backup-notes"]
    assert (home / "reset-backup-notes" / "keep.txt").read_text() == "synthetic"
    assert stored(home) == FULL
    status, output = apply(tool, monkeypatch, capsys, home, "--purge-backups")
    assert status == 0 and "There is nothing to delete." in output


@pytest.mark.parametrize(
    ("database", "arguments"),
    [
        ("records.sqlite3", ()),
        ("clinical.sqlite3", ()),
        ("profile.sqlite3", ("--include-profile",)),
    ],
)
def test_refuses_while_another_connection_holds_a_write_lock(
    tool, home, monkeypatch, capsys, database, arguments
):
    before = snapshot(home, times=False)
    with closing(sqlite3.connect(home / database)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        status, output = apply(tool, monkeypatch, capsys, home, *arguments)
        holder.execute("ROLLBACK")
    assert status == 1 and "In use by another program" in output
    assert "Stop-ScheduledTask -TaskName 'Personal Health Dashboard'" in output
    assert "Stop-ScheduledTask -TaskName 'Personal Health Receiver'" in output
    assert "Nothing was changed." in output
    assert snapshot(home, times=False) == before
    assert stored(home) == FULL


@pytest.mark.parametrize("service", ["Personal Health Dashboard", "Personal Health Receiver"])
def test_refuses_while_the_dashboard_or_receiver_listens(tool, home, monkeypatch, capsys, service):
    receiver = json.loads((home / "profile.json").read_text())["port"]
    port = tool.LOCAL_PORT if service.endswith("Dashboard") else receiver
    before = snapshot(home)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen(1)
        status, output = apply(tool, monkeypatch, capsys, home)
        assert status == 1 and f"Running now: {service}." in output
        assert "Stop-ScheduledTask -TaskName 'Personal Health Dashboard'" in output
        assert "Stop-ScheduledTask -TaskName 'Personal Health Receiver'" in output
        status, output = run(tool, monkeypatch, capsys, "--home", home)
        assert (
            status == 0 and f"--apply would refuse at the moment. Running now: {service}." in output
        )
    assert snapshot(home) == before


def test_an_address_this_computer_does_not_hold_is_not_a_listener(tool):
    # 192.0.2.0/24 is reserved for documentation and is never assigned to an interface.
    assert tool._listening("192.0.2.1", free_port()) is False


def test_refuses_a_directory_in_the_checkout_or_without_a_profile(
    tool, home, monkeypatch, capsys, tmp_path
):
    inside = CHECKOUT / "synthetic-profile-that-must-not-exist"
    status, output = apply(tool, monkeypatch, capsys, inside)
    assert status == 1 and "outside the checkout" in output and not inside.exists()

    container = tmp_path / "container"
    (container / "secrets").mkdir(parents=True)
    shutil.copy(home / "store-key", container / "secrets")
    keyless = tmp_path / "keyless"
    keyless.mkdir()
    shutil.copy(home / "profile.json", keyless)
    damaged = tmp_path / "damaged"
    shutil.copytree(home, damaged)
    (damaged / "profile.json").write_text('{"bind": "not an address", "port": 8743}')
    for directory in (tmp_path / "missing", container, keyless, damaged):
        before = snapshot(directory) if directory.exists() else None
        for arguments in ((), ("--apply", "--confirm", tool.PHRASE), ("--purge-backups",)):
            status, output = run(tool, monkeypatch, capsys, "--home", directory, *arguments)
            assert status == 1 and "not an initialized Personal Health profile" in output
        assert (snapshot(directory) if directory.exists() else None) == before
    assert not (tmp_path / "missing").exists()


def test_files_it_does_not_recognise_are_left_alone(tool, home, monkeypatch, capsys):
    others = {
        "notes.txt": b"synthetic notes",
        "crosscheck-key": b"synthetic credential",
        "exports/kept.csv": b"synthetic export",
        "reset-backup-notes/keep.txt": b"synthetic",
        "mobile-read-token": b"synthetic-read-token\n",
        "server.pem.previous": b"synthetic earlier certificate",
        "records.sqlite3.copy": b"synthetic copy",
    }
    for name, content in others.items():
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_bytes(content)
    leftover = home / "ph-extract-synthetic.pdf"
    leftover.write_bytes(PDF)
    old = time.time() - 3600
    os.utime(leftover, (old, old))

    status, output = run(tool, monkeypatch, capsys, "--home", home)
    assert status == 0 and leftover.exists()
    assert "Left untouched (unrecognised): 5 items" in output
    assert "Store key, certificates, tokens and settings: 8 files" in output
    assert f"Temporary extraction copies: 1 file, {len(PDF)} B" in output

    status, output = apply(tool, monkeypatch, capsys, home, "--include-profile")
    assert status == 0
    assert {name: (home / name).read_bytes() for name in others} == others
    assert not leftover.exists()
    backup = home / "reset-backup-20260101T000000Z"
    assert sorted(path.name for path in backup.iterdir()) == [
        "clinical.sqlite3",
        "profile.sqlite3",
        "records.sqlite3",
    ]


def test_refuses_while_a_document_is_being_read(tool, home, monkeypatch, capsys):
    (home / "ph-extract-synthetic.pdf").write_bytes(PDF)
    before = snapshot(home)
    status, output = apply(tool, monkeypatch, capsys, home)
    assert status == 1 and "A document import is running" in output
    status, output = run(tool, monkeypatch, capsys, "--home", home)
    assert status == 0 and "--apply would refuse at the moment. A document import" in output
    assert snapshot(home) == before
    # The Apple Health store has no part in reading documents.
    assert apply(tool, monkeypatch, capsys, home, "--only", "apple")[0] == 0
    assert (home / "ph-extract-synthetic.pdf").read_bytes() == PDF


def test_side_files_move_with_their_database(tool, home, monkeypatch, capsys):
    # Uploads that an interrupted receiver left only in the write-ahead log.
    crashed = home.with_name("crashed")
    with closing(sqlite3.connect(home / "records.sqlite3")) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("INSERT INTO metadata VALUES ('synthetic', x'00')")
        shutil.copytree(home, crashed, ignore=shutil.ignore_patterns("*-shm"))
    assert (crashed / "records.sqlite3-wal").stat().st_size > 0
    # Side files without a readable database are moved as they are.
    (crashed / "clinical.sqlite3").write_bytes(b"not a database, synthetic")
    (crashed / "profile.sqlite3").unlink()
    (crashed / "profile.sqlite3-journal").write_bytes(b"synthetic journal")

    status, output = apply(tool, monkeypatch, capsys, crashed, "--include-profile")
    assert status == 0
    assert "(name, date of birth, measurements, goals, routine, training plan, training settings): 0 databases, 1 side file" in output
    backup = crashed / "reset-backup-20260101T000000Z"
    assert (backup / "profile.sqlite3-journal").read_bytes() == b"synthetic journal"
    assert (backup / "clinical.sqlite3").read_bytes() == b"not a database, synthetic"
    with closing(sqlite3.connect(backup / "records.sqlite3")) as connection:
        assert connection.execute(
            "SELECT count(*) FROM metadata WHERE name = 'synthetic'"
        ).fetchone() == (1,)
    assert not list(crashed.glob("*-wal")) and not list(crashed.glob("*-journal"))
    assert stored(crashed) == EMPTY | {"profile": None}


@pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses to rename an open file")
def test_refuses_while_another_program_keeps_a_database_open(tool, home, monkeypatch, capsys):
    before = snapshot(home, times=False)
    with closing(sqlite3.connect(home / "clinical.sqlite3")) as holder:
        # An idle connection holds no lock, only the open file.
        assert holder.execute("SELECT count(*) FROM entries").fetchone() == (2,)
        status, output = apply(tool, monkeypatch, capsys, home, "--include-profile")
    assert status == 1 and "every file was put back" in output and "Nothing was changed." in output
    assert "Stop-ScheduledTask -TaskName 'Personal Health Dashboard'" in output
    assert backups(home) == []
    assert snapshot(home, times=False) == before
    assert stored(home) == FULL


@pytest.mark.parametrize(
    "failure", [PermissionError("synthetic sharing violation"), KeyboardInterrupt()]
)
def test_a_failed_move_puts_every_file_back(tool, home, monkeypatch, capsys, failure):
    before = snapshot(home, times=False)
    replace = os.replace
    calls = []

    def fail_on_second_file(source, target):
        calls.append(Path(source).name)
        if len(calls) == 2:
            raise failure
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(tool.os, "replace", fail_on_second_file)
        status, output = apply(tool, monkeypatch, capsys, home, "--include-profile")
    assert status == 1 and "every file was put back" in output and "Nothing was changed." in output
    assert "Stop-ScheduledTask -TaskName 'Personal Health Receiver'" in output
    assert len(calls) == 3
    assert snapshot(home, times=False) == before
    assert stored(home) == FULL


def test_a_failure_that_cannot_be_undone_loses_nothing_and_is_reported(
    tool, home, monkeypatch, capsys
):
    names = ("clinical.sqlite3", "profile.sqlite3", "records.sqlite3")
    originals = {name: (home / name).read_bytes() for name in names}
    replace = os.replace
    calls = []

    def fail_after_first_file(source, target):
        calls.append(Path(source).name)
        if len(calls) > 1:
            raise PermissionError("synthetic sharing violation")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(tool.os, "replace", fail_after_first_file)
        status, output = apply(tool, monkeypatch, capsys, home, "--include-profile", "--delete")
    backup = home / "reset-backup-20260101T000000Z"
    assert status == 3 and "No data was deleted" in output
    assert f"Moved to {backup}: records.sqlite3" in output
    assert "Still in the profile directory: clinical.sqlite3, profile.sqlite3" in output
    assert (backup / "records.sqlite3").read_bytes() == originals["records.sqlite3"]
    assert not (home / "records.sqlite3").exists()
    for name in names[:2]:
        assert (home / name).read_bytes() == originals[name]


def test_a_store_that_cannot_be_recreated_leaves_the_complete_backup(
    tool, home, monkeypatch, capsys
):
    originals = {name: (home / name).read_bytes() for name in ("clinical.sqlite3",)}

    def unavailable(directory):
        if directory == home:
            raise sqlite3.OperationalError("synthetic failure")
        return ClinicalStore(directory)

    stores = tuple(
        tool.Store(store.scope, store.label, unavailable, store.path_attribute)
        if store.scope == "clinical"
        else store
        for store in tool.STORES
    )
    monkeypatch.setattr(tool, "STORES", stores)
    status, output = apply(tool, monkeypatch, capsys, home, "--delete")
    backup = home / "reset-backup-20260101T000000Z"
    assert status == 3 and "An empty store could not be created for: Clinical" in output
    assert f"The cleared files were therefore kept in {backup}." in output
    assert sorted(path.name for path in backup.iterdir()) == ["clinical.sqlite3", "records.sqlite3"]
    assert (backup / "clinical.sqlite3").read_bytes() == originals["clinical.sqlite3"]
    assert not (home / "clinical.sqlite3").exists()
    assert SyncStore(home).status()["counts"] == {}


def test_a_backup_that_cannot_be_deleted_is_reported(tool, home, monkeypatch, capsys):
    remove = shutil.rmtree

    def denied(path, **options):
        if Path(path).is_relative_to(home):
            raise PermissionError("synthetic")
        return remove(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(tool.shutil, "rmtree", denied)
        status, output = apply(tool, monkeypatch, capsys, home, "--delete")
        backup = home / "reset-backup-20260101T000000Z"
        assert status == 3 and f"What remains is in {backup}." in output
        assert stored(home) == EMPTY | {"profile": PROFILE["name"]}
        status, output = apply(tool, monkeypatch, capsys, home, "--purge-backups")
        assert status == 3 and "1 reset backup folder could not be deleted" in output
    assert backups(home) == [backup.name]
    assert apply(tool, monkeypatch, capsys, home, "--purge-backups")[0] == 0
    assert backups(home) == []


def test_a_new_profile_holds_nothing_the_tool_does_not_know(tool, monkeypatch, capsys, tmp_path):
    home = tmp_path / "new"
    create_profile(home, "127.0.0.1/32", free_port())
    status, output = run(tool, monkeypatch, capsys, "--home", home)
    assert status == 0 and "Left untouched (unrecognised): 0 items" in output
    assert "Store key, certificates, tokens and settings: 6 files" in output
    # The file names come from the store classes themselves.
    assert tool._database_names() == {
        "apple": SyncStore(home).path.name,
        "clinical": "clinical.sqlite3",
        "profile": "profile.sqlite3",
        "medicines": "medicines.sqlite3",
        "journal": "journal.sqlite3",
        "planning": "planning.sqlite3",
    }
    assert apply(tool, monkeypatch, capsys, home, "--include-profile")[0] == 0
    assert stored(home) == EMPTY | {"profile": None}


def test_a_store_that_claims_a_kept_file_is_refused(tool, home, monkeypatch, capsys):
    class Misplaced:
        def __init__(self, directory):
            self._path = directory / "profile.json"

    stores = (*tool.STORES[:2], tool.Store("profile", "Synthetic store", Misplaced, "_path"))
    monkeypatch.setattr(tool, "STORES", stores)
    before = snapshot(home)
    for arguments in ((), ("--apply", "--confirm", tool.PHRASE, "--include-profile")):
        status, output = run(tool, monkeypatch, capsys, "--home", home, *arguments)
        assert status == 1 and "file layout could not be determined" in output
    assert snapshot(home) == before


# --------------------------------------------------------------------------- SEC-FIX-1 L-4

ENTERED = {
    "medicines": "Medicines and supplements (entries and logged doses)",
    "journal": "Journal notes",
    "planning": "Nutrition planning (targets, bounds and plans)",
}


def entered_stores(home):
    """The three stores the owner enters by hand, each left with a write-ahead log."""
    for store in (MedicineStore, JournalStore, PlanningStore):
        store(home)
    crashed = home.with_name("crashed")
    writers = [sqlite3.connect(home / f"{name}.sqlite3") for name in ENTERED]
    try:
        for writer in writers:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            with writer:
                writer.execute("CREATE TABLE synthetic_marker (n INTEGER)")
                writer.execute("INSERT INTO synthetic_marker VALUES (1)")
        shutil.copytree(home, crashed, ignore=shutil.ignore_patterns("*-shm"))
    finally:
        for writer in writers:
            writer.close()
    # A shared-memory index beside each, as a stopped dashboard can leave behind.
    for name in ENTERED:
        assert (crashed / f"{name}.sqlite3-wal").stat().st_size > 0
        (crashed / f"{name}.sqlite3-shm").write_bytes(b"")
    return crashed


def test_sec_fix_1_l4_a_dry_run_lists_the_entered_stores_and_keeps_them_by_default(
    tool, home, monkeypatch, capsys
):
    crashed = entered_stores(home)
    before = snapshot(crashed)
    for arguments in ((), ("--include-profile",)):
        status, output = run(tool, monkeypatch, capsys, "--home", crashed, *arguments)
        assert status == 0 and "Dry run: nothing was changed." in output
        kept = output.split("Not part of this reset:")[1].split("Never touched:")[0]
        for label in ENTERED.values():
            assert f"  {label}: kept" in kept
        assert "Left untouched (unrecognised): 0 items" in output
    for scope, label in ENTERED.items():
        status, output = run(tool, monkeypatch, capsys, "--home", crashed, "--only", scope)
        assert status == 0
        cleared = output.split("Would be moved to a new reset backup folder:")[1]
        cleared = cleared.split("Not part of this reset:")[0]
        assert f"  {label}: 1 database, 2 side files" in cleared
        assert "Apple Health" not in cleared and "Clinical" not in cleared
    assert snapshot(crashed) == before


def test_sec_fix_1_l4_only_journal_moves_only_the_journal_files(tool, home, monkeypatch, capsys):
    crashed = entered_stores(home)
    others = {
        path.name: path.read_bytes()
        for path in crashed.iterdir()
        if path.is_file() and not path.name.startswith("journal.sqlite3")
    }
    assert {"medicines.sqlite3-wal", "planning.sqlite3-shm", "records.sqlite3"} <= set(others)
    status, output = apply(tool, monkeypatch, capsys, crashed, "--only", "journal")
    assert status == 0, output
    backup = crashed / "reset-backup-20260101T000000Z"
    moved = sorted(path.name for path in backup.iterdir())
    assert moved and all(name.startswith("journal.sqlite3") for name in moved)
    assert "journal.sqlite3" in moved
    # The cleared journal reads back from the backup, write-ahead log included.
    with closing(sqlite3.connect(backup / "journal.sqlite3")) as connection:
        assert connection.execute("SELECT n FROM synthetic_marker").fetchall() == [(1,)]
    # Every other file is where it was, byte for byte, and an empty journal store is in place.
    assert {name: (crashed / name).read_bytes() for name in others} == others
    with closing(sqlite3.connect(crashed / "journal.sqlite3")) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "synthetic_marker" not in tables
    assert "/timeline" in output and "Run Now" not in output
    assert stored(crashed) == FULL
