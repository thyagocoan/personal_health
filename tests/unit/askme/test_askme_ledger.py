"""Unit tests for the Ask me deletion ledger (ASKME-01; ASK_ME.md 7.5, 7.6, C10, C13, M6, N2).

Acceptance covered here (no database; files live in pytest's temporary directory, standing in
for the ``askme-ledger`` volume named by ``PHI_ASKME_LEDGER_DIR``):

* item 2: ``askme ledger v1`` is a registered key purpose; each entry MAC covers the domain tag,
  the previous MAC and the entry; re-MAC on a ``store-key`` rotation, with an older copy still
  verifying under the generation it records;
* the chain is append-only, tampering and truncation are detected, a torn last append is dropped
  and repaired, and files are created with mode 0640 set explicitly (re-seed temp file too);
* N2: ``record_reset`` appends ``ALL <time>`` for a conversation-deleting reset only, and raises
  when it cannot, so the caller refuses the reset;
* M6 / M-5: a snapshot never reports 0 for an unreadable ledger; the longest valid chain is used;
  a fork keeps the deletions of both forks; an unverifiable, truncated or missing ledger fails
  toward deletion; the staged chain round-trips and re-seeds the live file without shortening it;
* the module imports no other ``api.askme`` module and no store.

Synthetic UUIDs and keys only.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import os
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.askme import ledger
from api.localdb import config

REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE = REPO_ROOT / "src" / "api" / "askme" / "ledger.py"
ROOT_A = bytes(range(1, 33))
ROOT_B = bytes(range(101, 133))
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


class Clock:
    """A clock that moves one second per call."""

    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def conv(number: int) -> uuid.UUID:
    return uuid.UUID(int=0x5E5E0000_0000_4000_8000_000000000000 + number)


@pytest.fixture
def directory(tmp_path) -> Path:
    path = tmp_path / "askme-ledger"
    path.mkdir()
    return path


@pytest.fixture
def book(directory) -> ledger.AskMeLedger:
    return ledger.AskMeLedger(directory / ledger.FILE_NAME, ROOT_A, clock=Clock())


def keys(*roots: bytes) -> dict[str, bytes]:
    return ledger.keyring(*(roots or (ROOT_A,)))


# --------------------------------------------------------------------------- keys and the chain


def test_the_three_key_purposes_are_registered_and_derive_distinct_keys():
    for purpose in ("pg askme v1", "pg askme index v1", "askme ledger v1"):
        assert purpose in config.KEY_PURPOSES
    derived = {config.derive_key(ROOT_A, p) for p in ("pg askme v1", "pg askme index v1",
                                                      "askme ledger v1")}
    assert len(derived) == 3
    assert ledger.ledger_key(ROOT_A) == config.derive_key(ROOT_A, "askme ledger v1")


def test_entry_macs_follow_the_specified_formula(book):
    book.record_delete(conv(1))
    book.record_delete_all()
    book.record_delete(conv(2))
    lines = book.path.read_text("ascii").splitlines()
    key = hmac.digest(ROOT_A, b"askme ledger v1", "sha256")  # derive_key, by hand
    generation = hmac.digest(key, b"phi askme ledger key id v1", "sha256")[:8].hex()
    assert lines[0] == f"phi-askme-ledger/1 {generation}"
    previous = bytes(32)
    expected_targets = [str(conv(1)), "ALL", str(conv(2))]
    for number, (line, target) in enumerate(zip(lines[1:], expected_targets, strict=True), 1):
        time_text, line_target, mac_hex = line.split(" ")
        assert line_target == target
        assert time_text == (T0 + timedelta(seconds=number)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        entry = f"{time_text} {line_target}".encode("ascii")
        mac = hmac.new(key, b"phi askme ledger entry v1" + b"\x00" + previous + entry,
                       hashlib.sha256).digest()
        assert mac.hex() == mac_hex
        previous = mac
    chain = book.read()
    assert chain.count == 3 and chain.head_mac == previous
    assert chain.key_generation == generation == book.generation


def test_the_ledger_is_append_only(book):
    sizes = []
    previous = b""
    for number in range(5):
        book.record_delete(conv(number))
        data = book.path.read_bytes()
        assert data.startswith(previous)
        sizes.append(len(data))
        previous = data
    assert sizes == sorted(sizes) and len(set(sizes)) == 5


def test_entries_hold_times_and_ids_only(book):
    with pytest.raises(TypeError):
        book.record_delete("not-a-uuid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ledger.Entry(datetime(2026, 1, 1), None)  # naive time
    entry = ledger.Entry.parse("2026-12-12T09:00:01.000000Z ALL")
    assert entry.target is None and entry.text == "2026-12-12T09:00:01.000000Z ALL"
    for bad in ("2026-12-12T09:00:01Z ALL", "2026-12-12T09:00:01.000000Z all",
                f"2026-12-12T09:00:01.000000Z {str(conv(1)).upper()}", "x"):
        with pytest.raises(ValueError):
            ledger.Entry.parse(bad)


def tamper(path: Path, line: int, change) -> None:
    lines = path.read_text("ascii").split("\n")
    lines[line] = change(lines[line])
    path.write_text("\n".join(lines), "ascii")


@pytest.mark.parametrize("variant", [
    "flip a mac", "change a target", "change a time", "drop a middle line", "swap lines",
    "duplicate a line", "bad header", "not ascii", "empty file",
])
def test_tampering_is_detected_and_appends_refuse(book, variant):
    for number in range(3):
        book.record_delete(conv(number))
    path = book.path
    lines = path.read_text("ascii").split("\n")
    if variant == "flip a mac":
        tamper(path, 2, lambda s: s[:-1] + ("0" if s[-1] != "0" else "1"))
    elif variant == "change a target":
        tamper(path, 2, lambda s: s.replace(str(conv(1)), str(conv(9))))
    elif variant == "change a time":
        tamper(path, 2, lambda s: s.replace("09:00:02", "09:00:09"))
    elif variant == "drop a middle line":
        path.write_text("\n".join(lines[:2] + lines[3:]), "ascii")
    elif variant == "swap lines":
        path.write_text("\n".join([lines[0], lines[2], lines[1], *lines[3:]]), "ascii")
    elif variant == "duplicate a line":
        path.write_text("\n".join([*lines[:3], lines[2], *lines[3:]]), "ascii")
    elif variant == "bad header":
        tamper(path, 0, lambda s: s.replace("ledger/1", "ledger/2"))
    elif variant == "not ascii":
        path.write_bytes(path.read_bytes().replace(b"ALL", b"\xc3\x84LL") + b"\xff\n")
    else:
        path.write_bytes(b"")
    before = path.read_bytes()
    reading = ledger.read(path, keys())
    assert reading.status == "damaged"
    assert reading.chain.count < 3
    with pytest.raises(ledger.LedgerError) as raised:
        book.record_delete(conv(7))
    assert raised.value.code == "ledger_damaged"
    assert path.read_bytes() == before  # nothing was appended to a broken chain


def test_another_key_is_reported_as_unknown(book):
    book.record_delete(conv(1))
    other = ledger.AskMeLedger(book.path, ROOT_B)
    with pytest.raises(ledger.LedgerError) as raised:
        other.record_delete(conv(2))
    assert raised.value.code == "ledger_key_unknown"
    assert ledger.read(book.path, keys(ROOT_B)).status == "key_unknown"


def test_a_torn_last_append_is_dropped_and_repaired(book):
    book.record_delete(conv(1))
    book.record_delete(conv(2))
    good = book.path.read_bytes()
    with open(book.path, "ab") as handle:
        handle.write(b"2026-12-12T09:00:09.000000Z 5e5e")  # power cut mid-append
    reading = ledger.read(book.path, keys())
    assert reading.status == "torn_tail" and reading.chain.count == 2
    book.record_delete(conv(3))
    data = book.path.read_bytes()
    assert data.startswith(good) and data.count(b"\n") == 4
    assert ledger.read(book.path, keys()).status == "ok"


def test_concurrent_appends_from_threads_keep_one_valid_chain(directory):
    book = ledger.AskMeLedger(directory / ledger.FILE_NAME, ROOT_A)
    threads = [threading.Thread(target=book.record_delete, args=(conv(n),)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    chain = book.read()
    assert chain.count == 20 and {e.target for e in chain.entries} == {conv(n) for n in range(20)}


def test_errors_carry_codes_and_fixed_text_only(book, directory):
    (directory / ledger.FILE_NAME).write_text("garbage " + str(conv(42)), "ascii")
    with pytest.raises(ledger.LedgerError) as raised:
        book.record_delete(conv(43))
    assert str(conv(42)) not in str(raised.value) and str(conv(43)) not in str(raised.value)
    assert str(directory) not in str(raised.value)


# --------------------------------------------------------------------------- files and modes


def test_the_path_comes_from_the_environment(tmp_path):
    for environ in ({}, {ledger.ENV_DIR: ""}, {ledger.ENV_DIR: "relative/dir"}):
        with pytest.raises(ledger.LedgerError) as raised:
            ledger.ledger_path(environ)
        assert raised.value.code == "ledger_unavailable"
    path = ledger.ledger_path({ledger.ENV_DIR: str(tmp_path)})
    assert path == tmp_path / "ledger"
    book = ledger.AskMeLedger.from_environment(ROOT_A, {ledger.ENV_DIR: str(tmp_path)})
    assert book.path == path


def test_a_missing_volume_directory_refuses_every_write(tmp_path):
    book = ledger.AskMeLedger(tmp_path / "not-mounted" / ledger.FILE_NAME, ROOT_A)
    for action in (book.record_delete_all, book.ensure, lambda: book.record_reset({"askme"})):
        with pytest.raises(ledger.LedgerError) as raised:
            action()
        assert raised.value.code == "ledger_unreadable"


class ModeSpy:
    """Records the mode of every os.open that creates a file, and every explicit chmod."""

    def __init__(self, monkeypatch) -> None:
        self.created: list[tuple[str, int]] = []
        self.explicit: list[int] = []
        real_open, real_fchmod, real_chmod = os.open, getattr(os, "fchmod", None), os.chmod

        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            if flags & os.O_CREAT:
                self.created.append((Path(path).name, mode))
            return real_open(path, flags, mode, *args, **kwargs)

        def spy_fchmod(descriptor, mode):
            self.explicit.append(mode)
            return real_fchmod(descriptor, mode)

        def spy_chmod(path, mode, *args, **kwargs):
            self.explicit.append(mode)
            return real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(ledger.os, "open", spy_open)
        if real_fchmod is not None:
            monkeypatch.setattr(ledger.os, "fchmod", spy_fchmod)
        monkeypatch.setattr(ledger.os, "chmod", spy_chmod)


def test_files_are_created_with_mode_0640_set_explicitly(book, monkeypatch):
    spy = ModeSpy(monkeypatch)
    book.ensure()  # creates the header-only file through a temporary file
    book.record_delete(conv(1))  # appends
    staged = ledger.staged_rows([ledger.Entry(T0, conv(1)), ledger.Entry(T0, conv(2))], ROOT_A)
    assert book.reseed(staged) == "merged"  # re-seed writes a new temporary file
    created = [name for name, _ in spy.created]
    assert len(created) == 2 and all(name.startswith(".ledger.") and name.endswith(".tmp")
                                     for name in created)
    assert {mode for _, mode in spy.created} == {0o640}
    assert spy.explicit and set(spy.explicit) == {0o640}  # not left to the umask
    assert len(spy.explicit) >= 3  # both temporary files and the append
    assert not list(book.path.parent.glob(".ledger.*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_files_have_mode_0640_on_disk_whatever_the_umask(book):
    previous = os.umask(0o077)
    try:
        book.record_delete(conv(1))
        assert (book.path.stat().st_mode & 0o777) == 0o640
        book.reseed(ledger.staged_rows([ledger.Entry(T0, conv(5))], ROOT_A))
        assert (book.path.stat().st_mode & 0o777) == 0o640
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_a_symlinked_ledger_is_refused(directory, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("x", "ascii")
    (directory / ledger.FILE_NAME).symlink_to(target)
    assert ledger.read(directory / ledger.FILE_NAME, keys()).status == "unreadable"


# --------------------------------------------------------------------------- reset (N2)


def test_record_reset_appends_all_only_for_conversation_deleting_scopes(book):
    assert book.record_reset({"clinical", "journal"}) is None
    assert not book.path.exists()
    entry = book.record_reset({"askme"})
    assert entry is not None and entry.target is None
    full = {"apple", "clinical", "profile", "medicines", "journal", "planning", "askme"}
    assert book.record_reset(full).target is None
    assert book.record_reset(["all"]).target is None
    assert [e.target for e in book.read().entries] == [None, None, None]
    with pytest.raises(TypeError):
        book.record_reset([1])  # type: ignore[list-item]


def test_record_reset_raises_when_the_ledger_cannot_be_written(book, monkeypatch):
    book.ensure()

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ledger, "_write_all", fail)
    with pytest.raises(ledger.LedgerError) as raised:
        book.record_reset({"askme"})
    assert raised.value.code == "ledger_unreadable"


def test_a_worker_checks_that_the_dashboard_recorded_the_reset(book):
    queued_at = T0 + timedelta(seconds=1)
    book.record_delete(conv(1))  # at T0 + 1 s, not an ALL line
    with pytest.raises(ledger.LedgerError) as raised:
        ledger.require_reset_recorded(book.path, [ROOT_A], queued_at)
    assert raised.value.code == "ledger_reset_unrecorded"
    entry = book.record_reset({"askme"})
    assert ledger.require_reset_recorded(book.path, [ROOT_A], queued_at) == entry
    with pytest.raises(ledger.LedgerError):
        ledger.require_reset_recorded(book.path, [ROOT_A], entry.at + timedelta(seconds=1))


# --------------------------------------------------------------------------- backup copies (M6)


def test_a_snapshot_never_reports_zero_for_an_unreadable_ledger(tmp_path, book):
    with pytest.raises(ledger.LedgerError) as raised:
        ledger.snapshot(tmp_path / "not-mounted" / "ledger", [ROOT_A])
    assert raised.value.code == "ledger_unreadable"
    with pytest.raises(ledger.LedgerError) as raised:
        ledger.snapshot(book.path, [ROOT_A])  # missing file in a mounted directory
    assert raised.value.code == "ledger_unreadable"
    empty = ledger.snapshot(book.path, [ROOT_A], missing_ok=True)
    assert (empty.count, empty.head_mac) == (0, "0" * 64)
    book.record_delete(conv(1))
    book.record_delete(conv(2))
    taken = ledger.snapshot(book.path, [ROOT_A])
    assert taken.count == 2 and taken.head_mac == book.read().head_mac.hex()
    assert taken.manifest_fields() == {"count": 2, "head_mac": taken.head_mac,
                                       "key_generation": book.generation}
    assert taken.data == book.path.read_bytes()
    tamper(book.path, 1, lambda s: s.replace(str(conv(1)), str(conv(3))))
    with pytest.raises(ledger.LedgerError) as raised:
        ledger.snapshot(book.path, [ROOT_A])
    assert raised.value.code == "ledger_damaged"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_a_snapshot_of_a_ledger_without_read_permission_refuses(book):
    book.record_delete(conv(1))
    book.path.chmod(0o000)
    try:
        if os.access(book.path, os.R_OK):
            pytest.skip("running as a user that ignores permission bits")
        with pytest.raises(ledger.LedgerError) as raised:
            ledger.snapshot(book.path, [ROOT_A])
        assert raised.value.code == "ledger_unreadable"
    finally:
        book.path.chmod(0o640)


def copy_reading(snap: ledger.Snapshot, *roots: bytes, data: bytes | None = None, **facts):
    fields = {**snap.manifest_fields(), **facts}
    return ledger.check_copy(snap.data if data is None else data, keys=keys(*roots), **fields)


def test_a_copy_verifies_only_against_its_manifest_facts(book):
    for number in range(3):
        book.record_delete(conv(number))
    snap = ledger.snapshot(book.path, [ROOT_A])
    assert copy_reading(snap).status == "ok"
    lines = snap.data.split(b"\n")
    truncated = b"\n".join(lines[:-2]) + b"\n"  # one entry cut off
    assert copy_reading(snap, data=truncated).status == "short"
    assert copy_reading(snap, head_mac="0" * 64).status == "short"
    assert copy_reading(snap, count=2).status == "short"
    assert copy_reading(snap, data=snap.data[:-1]).status == "damaged"  # torn copy
    assert copy_reading(snap, key_generation="0" * 16).status == "damaged"
    assert copy_reading(snap, count=-1).status == "damaged"
    assert copy_reading(snap, ROOT_B).status == "key_unknown"
    assert ledger.check_copy(None, count=0, head_mac="0" * 64, key_generation=snap.key_generation,
                             keys=keys()).status == "ok"
    assert ledger.check_copy(None, count=3, head_mac=snap.head_mac,
                             key_generation=snap.key_generation, keys=keys()).status == "missing"


def test_rotation_re_macs_the_live_chain_and_old_copies_verify_under_their_generation(book):
    for number in range(3):
        book.record_delete(conv(number))
    old_copy = ledger.snapshot(book.path, [ROOT_A])
    rotated = ledger.AskMeLedger(book.path, ROOT_B, clock=Clock(T0 + timedelta(hours=1)))
    chain = rotated.rekey(ROOT_A)
    assert chain.count == 3 and chain.key_generation == rotated.generation != book.generation
    assert ledger.read(book.path, keys(ROOT_B)).status == "ok"
    assert ledger.read(book.path, keys(ROOT_A)).status == "key_unknown"
    assert [e.target for e in chain.entries] == [conv(0), conv(1), conv(2)]
    rotated.record_delete(conv(3))
    new_copy = ledger.snapshot(book.path, [ROOT_B, ROOT_A])
    assert new_copy.key_generation == rotated.generation and new_copy.count == 4
    # The older set records generation A: it verifies with A in the key ring, not without it.
    assert copy_reading(old_copy, ROOT_B, ROOT_A).status == "ok"
    assert copy_reading(old_copy, ROOT_B).status == "key_unknown"
    assert rotated.rekey(ROOT_A).count == 4  # already rotated: nothing to do
    with pytest.raises(ledger.LedgerError):
        book.record_delete(conv(9))  # the old key can no longer extend the chain


# --------------------------------------------------------------------------- restore decisions


def readings(*chains: list[ledger.Entry]) -> list[ledger.Reading]:
    return [ledger.Reading("ok", ledger.Chain(tuple(c), "0" * 16, ())) for c in chains]


E = [ledger.Entry(T0 + timedelta(minutes=n), conv(n)) for n in range(10)]
ALL_AT_5 = ledger.Entry(T0 + timedelta(minutes=5, seconds=30), None)


def test_restore_deletes_listed_and_pre_all_conversations():
    live, = readings([E[0], E[1], ALL_AT_5, E[7]])
    restored, = readings([E[0]])
    plan = ledger.plan_restore(live=live, restored=restored)
    assert not plan.delete_all and plan.reason == "ledger_applied"
    assert plan.conversation_ids == {conv(0), conv(1), conv(7)}
    assert plan.cutoff == ALL_AT_5.at
    assert plan.entries == (E[0], E[1], ALL_AT_5, E[7])


@pytest.mark.parametrize("status", ["damaged", "short", "missing", "key_unknown"])
def test_an_unverifiable_or_truncated_copy_of_the_restored_set_deletes_everything(status):
    live, = readings([E[0]])
    restored = ledger.Reading(status)
    plan = ledger.plan_restore(live=live, restored=restored, now=T0 + timedelta(days=1))
    assert plan.delete_all and plan.reason == "restored_copy_unverifiable"
    assert plan.entries[:-1] == (E[0],)
    assert plan.entries[-1] == ledger.Entry(T0 + timedelta(days=1), None)  # ALL at restore time
    assert plan.cutoff == T0 + timedelta(days=1)


@pytest.mark.parametrize("status", ["damaged", "unreadable", "key_unknown", "too_large",
                                    "missing"])
def test_an_unverifiable_or_missing_live_ledger_deletes_everything(status):
    restored, = readings([E[0], E[1]])
    plan = ledger.plan_restore(live=ledger.Reading(status), restored=restored)
    assert plan.delete_all and plan.reason == "live_unverifiable"
    assert {conv(0), conv(1)} <= plan.conversation_ids


def test_a_missing_live_ledger_is_accepted_only_for_a_restore_into_an_empty_system():
    restored, newer = readings([E[0]], [E[0], E[1], E[2]])
    plan = ledger.plan_restore(live=ledger.Reading("missing"), restored=restored, others=[newer],
                               live_must_exist=False)
    assert not plan.delete_all
    assert plan.entries == (E[0], E[1], E[2])  # deletions after the restored set survive


def test_a_damaged_live_ledger_still_contributes_its_verified_prefix():
    damaged = ledger.Reading("damaged", ledger.Chain((E[3],), "0" * 16, ()))
    restored, = readings([])
    plan = ledger.plan_restore(live=damaged, restored=restored)
    assert plan.delete_all and conv(3) in plan.conversation_ids


def test_the_longest_valid_chain_is_used_across_the_live_file_and_every_set():
    live, restored, newer, newest = readings([E[0]], [E[0]], [E[0], E[1]], [E[0], E[1], E[2]])
    broken = ledger.Reading("damaged", ledger.Chain((E[0], E[1], E[2], E[3]), "0" * 16, ()))
    plan = ledger.plan_restore(live=live, restored=restored, others=[newer, broken, newest])
    assert plan.entries == (E[0], E[1], E[2])
    assert conv(3) not in plan.conversation_ids  # an unverified entry is never trusted
    assert plan.skipped == 1


def test_a_fork_keeps_the_deletions_of_both_forks():
    """Live and a set share E0 and then diverge: both forks' deletions survive (union)."""
    live, restored, other = readings([E[0], E[1], E[2]], [E[0]], [E[0], E[3], E[4]])
    plan = ledger.plan_restore(live=live, restored=restored, others=[other])
    assert plan.conversation_ids == {conv(0), conv(1), conv(2), conv(3), conv(4)}
    assert plan.entries[:3] == (E[0], E[1], E[2])  # the live chain stays a prefix
    assert not plan.delete_all


def test_forks_across_backup_sets_are_unioned_too():
    live, restored, set_b, set_c = readings([E[0]], [E[0]], [E[0], E[5], E[6]], [E[0], E[7]])
    plan = ledger.plan_restore(live=live, restored=restored, others=[set_b, set_c])
    assert plan.conversation_ids == {conv(0), conv(5), conv(6), conv(7)}
    assert plan.entries[:3] == (E[0], E[5], E[6])  # the longest is adopted, then the union


def test_merge_outcomes():
    assert ledger.merge([E[0]], [E[0], E[1]]) == ((E[0], E[1]), "extended")
    assert ledger.merge([E[0], E[1]], [E[0]]) == ((E[0], E[1]), "unchanged")
    assert ledger.merge([E[0], E[1]], [E[0], E[1]]) == ((E[0], E[1]), "unchanged")
    assert ledger.merge([E[0], E[1]], [E[0], E[2]]) == ((E[0], E[1], E[2]), "merged")
    assert ledger.merge([E[0], E[1]], [E[1], E[0]]) == ((E[0], E[1]), "unchanged")
    assert ledger.merge([], [E[3]]) == ((E[3],), "extended")


# --------------------------------------------------------------------------- staging and re-seed


def test_staged_rows_round_trip_and_refuse_tampering():
    entries = [E[0], ALL_AT_5, E[7]]
    rows = ledger.staged_rows(entries, ROOT_A)
    assert [row.ordinal for row in rows] == [1, 2, 3]
    assert all(len(row.mac) == 32 and row.key_generation == rows[0].key_generation
               for row in rows)
    assert ledger.verify_staged(list(reversed(rows)), keys()) == tuple(entries)
    assert ledger.verify_staged([], keys()) == ()
    variants = {
        "flipped mac": [rows[0],
                        ledger.StagedRow(2, rows[1].entry, bytes(32), rows[1].key_generation),
                        rows[2]],
        "gap": [rows[0], rows[2]],
        "other entry": [ledger.StagedRow(1, E[1].text, rows[0].mac, rows[0].key_generation),
                        *rows[1:]],
        "mixed generations": [*rows[:2], ledger.StagedRow(3, rows[2].entry, rows[2].mac,
                                                          "f" * 16)],
        "unknown key": ledger.staged_rows(entries, ROOT_B),
        "non-canonical text": [ledger.StagedRow(1, E[0].text + " ", rows[0].mac,
                                                rows[0].key_generation), *rows[1:]],
    }
    for name, staged in variants.items():
        with pytest.raises(ledger.LedgerError) as raised:
            ledger.verify_staged(staged, keys())
        assert raised.value.code == "ledger_staged_invalid", name


def test_reseed_extends_a_live_prefix_and_never_shortens(book):
    book.record_delete(conv(1))
    live = book.read().entries
    longer = ledger.staged_rows([*live, E[2], E[3]], ROOT_A)
    assert book.reseed(longer) == "extended"
    assert book.read().entries == (*live, E[2], E[3])
    before = book.path.read_bytes()
    shorter = ledger.staged_rows(live, ROOT_A)
    assert book.reseed(shorter) == "unchanged"
    assert book.path.read_bytes() == before  # untouched, never shortened


def test_reseed_takes_the_union_on_a_fork(book):
    book.record_delete(conv(1))
    book.record_delete(conv(2))
    live = book.read().entries
    fork = ledger.staged_rows([live[0], E[8]], ROOT_A)
    assert book.reseed(fork) == "merged"
    assert book.read().entries == (*live, E[8])


def test_reseed_into_an_empty_volume_and_refusals(book):
    assert book.reseed(ledger.staged_rows([E[4]], ROOT_A)) == "extended"
    assert book.read().entries == (E[4],)
    before = book.path.read_bytes()
    with pytest.raises(ledger.LedgerError) as raised:
        book.reseed(ledger.staged_rows([E[4], E[5]], ROOT_B))
    assert raised.value.code == "ledger_staged_invalid"
    assert book.path.read_bytes() == before
    tamper(book.path, 1, lambda s: s[:-1] + ("0" if s[-1] != "0" else "1"))
    with pytest.raises(ledger.LedgerError) as raised:
        book.reseed(ledger.staged_rows([E[4], E[5]], ROOT_A))
    assert raised.value.code == "ledger_damaged"


# --------------------------------------------------------------------------- import boundary


def test_the_ledger_imports_no_other_askme_module_and_no_store():
    tree = ast.parse(MODULE.read_text("utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    allowed_stdlib = {"__future__", "hmac", "os", "re", "secrets", "stat", "threading",
                      "collections.abc", "dataclasses", "datetime", "pathlib", "uuid"}
    assert imported - allowed_stdlib == {"..localdb.config"}
    code = ("import sys; import api.askme.ledger; "
            "print('\\n'.join(sorted(m for m in sys.modules if m.startswith(('api', 'psycopg')))))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
                            timeout=60, check=True)
    loaded = set(result.stdout.split())
    assert loaded == {"api", "api.askme", "api.askme.ledger", "api.localdb", "api.localdb.config"}
