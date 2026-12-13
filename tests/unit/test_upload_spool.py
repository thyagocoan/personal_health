"""Encrypted upload spool (STORAGE-04; LOCAL_STORAGE.md 1.4, 4.4 and 9.1 M2). Synthetic data only."""

from __future__ import annotations

import os
import threading
import traceback
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from api.localdb import spool as spool_module
from api.localdb.config import derive_key
from api.localdb.contracts import (
    KEY_MISMATCH,
    STARTING,
    LocalStorageUnavailable,
    StorageFailure,
    StorageRejected,
    map_error,
)
from api.localdb.spool import (
    HEADER,
    DrainReport,
    DrainWorker,
    SpooledUpload,
    SpoolFormatError,
    SpoolFull,
    UploadSpool,
)

ROOT_KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
ROUTE = "/v1/apple-health/export"
CANARY = b'{"metric":"synthetic_canary_7f3a","value":123.456}'
T0 = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)


def make_spool(tmp_path, **options) -> UploadSpool:
    return UploadSpool(tmp_path, ROOT_KEY, **options)


class Recorder:
    """A replay target that is idempotent per spool_id, like the store's ON CONFLICT path."""

    def __init__(self, fail: dict[int, BaseException] | None = None):
        self.calls: list[SpooledUpload] = []
        self.stored: dict[str, bytes] = {}
        self.fail = fail or {}

    def __call__(self, upload: SpooledUpload) -> None:
        self.calls.append(upload)
        error = self.fail.get(len(self.calls))
        if error is not None:
            raise error
        self.stored.setdefault(upload.spool_id, upload.body)


# --------------------------------------------------------------------------- encryption


def test_file_is_encrypted_and_round_trips(tmp_path):
    spool = make_spool(tmp_path)
    spool_id = spool.append(ROUTE, CANARY, received_at=T0)

    data = (spool.directory / f"{spool_id}.spool").read_bytes()
    assert data.startswith(HEADER)
    assert b"synthetic_canary_7f3a" not in data
    assert ROUTE.encode() not in data
    assert b"2026-12-11" not in data

    upload = spool.read(spool_id)
    assert upload == SpooledUpload(spool_id, ROUTE, T0, CANARY)
    assert "synthetic_canary" not in repr(upload)


def test_spool_key_is_derived_under_its_own_purpose(tmp_path):
    assert derive_key(ROOT_KEY, "upload spool v1") != derive_key(ROOT_KEY, "pg key check v1")
    spool_id = make_spool(tmp_path).append(ROUTE, CANARY, received_at=T0)
    with pytest.raises(SpoolFormatError):
        UploadSpool(tmp_path, OTHER_KEY).read(spool_id)


def test_renamed_file_does_not_decrypt(tmp_path):
    """The spool_id is in the associated data, so a file cannot be moved within the order."""
    spool = make_spool(tmp_path)
    first = spool.append(ROUTE, b"first", received_at=T0)
    second = spool.append(ROUTE, b"second", received_at=T0 + timedelta(seconds=1))
    path_first = spool.directory / f"{first}.spool"
    path_second = spool.directory / f"{second}.spool"
    first_bytes, second_bytes = path_first.read_bytes(), path_second.read_bytes()
    path_first.write_bytes(second_bytes)
    path_second.write_bytes(first_bytes)
    with pytest.raises(SpoolFormatError):
        spool.read(first)
    with pytest.raises(SpoolFormatError):
        spool.read(second)


def test_received_at_must_be_aware_and_route_a_path(tmp_path):
    spool = make_spool(tmp_path)
    with pytest.raises(ValueError):
        spool.append(ROUTE, b"x", received_at=datetime(2026, 12, 11, 9, 30))
    with pytest.raises(ValueError):
        spool.append("not a path", b"x", received_at=T0)
    with pytest.raises(TypeError):
        spool.append(ROUTE, "text", received_at=T0)
    assert spool.depth() == 0


def test_received_at_keeps_the_instant_in_utc(tmp_path):
    spool = make_spool(tmp_path)
    local = datetime.fromisoformat("2026-12-11T06:30:00-03:00")
    upload = spool.read(spool.append(ROUTE, b"x", received_at=local))
    assert upload.received_at == T0
    assert upload.received_at.utcoffset() == timedelta(0)


# --------------------------------------------------------------------------- atomic write


def test_failed_rename_leaves_no_file(tmp_path, monkeypatch):
    spool = make_spool(tmp_path)

    def broken_replace(*args):
        raise OSError("disk full (synthetic)")

    monkeypatch.setattr(spool_module.os, "replace", broken_replace)
    with pytest.raises(OSError):
        spool.append(ROUTE, CANARY, received_at=T0)
    monkeypatch.undo()
    assert spool.depth() == 0
    assert list(spool.directory.glob(".tmp-*")) == []


def test_leftover_partial_write_is_removed_at_start_up(tmp_path):
    spool = make_spool(tmp_path)
    leftover = spool.directory / ".tmp-0123456789abcdef.part"
    leftover.write_bytes(b"partial")
    make_spool(tmp_path)
    assert not leftover.exists()
    assert spool.depth() == 0


def test_writes_are_flushed_to_disk(tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(spool_module.os, "fsync", lambda fd: synced.append(fd) or real_fsync(fd))
    make_spool(tmp_path).append(ROUTE, CANARY, received_at=T0)
    assert synced


# --------------------------------------------------------------------------- order


def test_names_sort_in_arrival_order_even_with_equal_or_earlier_times(tmp_path):
    spool = make_spool(tmp_path)
    ids = [
        spool.append(ROUTE, b"a", received_at=T0),
        spool.append(ROUTE, b"b", received_at=T0),
        spool.append(ROUTE, b"c", received_at=T0 - timedelta(hours=1)),  # clock stepped back
        spool.append(ROUTE, b"d", received_at=T0 + timedelta(seconds=5)),
    ]
    assert spool.pending() == ids
    recorder = Recorder()
    spool.drain(recorder)
    assert [upload.body for upload in recorder.calls] == [b"a", b"b", b"c", b"d"]
    # The recorded receipt time is the real one, not the nudged name.
    assert recorder.calls[2].received_at == T0 - timedelta(hours=1)


def test_order_survives_a_restart(tmp_path):
    first = make_spool(tmp_path)
    a = first.append(ROUTE, b"a", received_at=T0)
    second = make_spool(tmp_path)
    b = second.append(ROUTE, b"b", received_at=T0)
    assert second.pending() == [a, b]


# --------------------------------------------------------------------------- bounds


def test_full_by_file_count(tmp_path):
    spool = make_spool(tmp_path, max_files=3)
    for index in range(3):
        spool.append(ROUTE, b"x", received_at=T0 + timedelta(seconds=index))
    with pytest.raises(SpoolFull) as caught:
        spool.append(ROUTE, b"x", received_at=T0)
    assert caught.value.status_code == 503
    assert caught.value.headers() == {"Retry-After": "60"}
    assert spool.depth() == 3


def test_full_by_size(tmp_path):
    spool = make_spool(tmp_path, max_bytes=1024)
    spool.append(ROUTE, b"x" * 600, received_at=T0)
    with pytest.raises(SpoolFull):
        spool.append(ROUTE, b"x" * 600, received_at=T0)
    assert spool.depth() == 1
    assert spool.size_bytes() <= 1024


def test_default_bounds_match_the_design():
    assert spool_module.MAX_FILES == 64
    assert spool_module.MAX_BYTES == 256 * 1024 * 1024


def test_quarantined_files_do_not_count_towards_the_bound(tmp_path):
    spool = make_spool(tmp_path, max_files=1)
    spool.append(ROUTE, b"poison", received_at=T0)
    spool.drain(Recorder(fail={1: StorageRejected("23514", "synthetic_check")}))
    assert spool.quarantine_count() == 1
    spool.append(ROUTE, b"next", received_at=T0)
    assert spool.depth() == 1


# --------------------------------------------------------------------------- replay


def test_drain_replays_oldest_first_and_deletes_after_success(tmp_path):
    spool = make_spool(tmp_path)
    ids = [
        spool.append(ROUTE, bytes([65 + i]), received_at=T0 + timedelta(minutes=i))
        for i in range(3)
    ]
    recorder = Recorder()
    report = spool.drain(recorder)
    assert report == DrainReport(replayed=3, quarantined=[], remaining=0, stopped=None)
    assert [upload.spool_id for upload in recorder.calls] == ids
    assert spool.depth() == 0
    assert spool.status() == {"depth": 0, "bytes": 0, "quarantined": 0}


def test_replay_after_a_crash_before_delete_is_idempotent(tmp_path, monkeypatch):
    spool = make_spool(tmp_path)
    spool_id = spool.append(ROUTE, CANARY, received_at=T0)
    recorder = Recorder()
    real_unlink = type(spool.directory).unlink
    calls = {"n": 0}

    def unlink_once_fails(path, *args, **kwargs):
        if path.name.endswith(".spool") and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError("held open by a scanner (synthetic)")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(spool.directory), "unlink", unlink_once_fails)
    first = spool.drain(recorder)
    assert first.stopped == "io" and first.remaining == 1
    second = spool.drain(recorder)
    assert second.replayed == 1 and second.remaining == 0
    # Same file, same spool_id, same content: the store sees one logical upload.
    assert [upload.spool_id for upload in recorder.calls] == [spool_id, spool_id]
    assert recorder.stored == {spool_id: CANARY}


def test_unavailable_stops_the_pass_without_counting(tmp_path):
    spool = make_spool(tmp_path, max_attempts=2)
    ids = [spool.append(ROUTE, b"x", received_at=T0 + timedelta(seconds=i)) for i in range(2)]
    for _ in range(5):
        report = spool.drain(Recorder(fail={1: LocalStorageUnavailable(STARTING)}))
        assert report.stopped == STARTING
        assert report.replayed == 0 and report.quarantined == []
    assert spool.pending() == ids
    assert spool.quarantine_count() == 0


def test_raw_connection_error_also_stops_the_pass(tmp_path):
    spool = make_spool(tmp_path)
    spool.append(ROUTE, b"x", received_at=T0)
    report = spool.drain(Recorder(fail={1: psycopg.OperationalError("synthetic")}))
    assert report.stopped == STARTING
    assert spool.depth() == 1


@pytest.mark.parametrize(
    "error",
    [
        StorageRejected("23505", "synthetic_unique"),
        psycopg.errors.CheckViolation(),
        psycopg.errors.NumericValueOutOfRange(),
        psycopg.errors.UntranslatableCharacter(),
    ],
    ids=["mapped-23505", "raw-23514", "raw-22003", "raw-22P05"],
)
def test_class_22_or_23_is_quarantined_at_once_and_the_drain_continues(tmp_path, error):
    spool = make_spool(tmp_path)
    poison = spool.append(ROUTE, b"poison", received_at=T0)
    good = spool.append(ROUTE, b"good", received_at=T0 + timedelta(seconds=1))
    original = (spool.directory / f"{poison}.spool").read_bytes()

    recorder = Recorder(fail={1: error})
    report = spool.drain(recorder)

    assert report.replayed == 1 and report.remaining == 0 and report.stopped is None
    assert [spool_id for spool_id, _ in report.quarantined] == [poison]
    assert report.quarantined[0][1].startswith("sqlstate 2")
    assert recorder.stored == {good: b"good"}
    assert spool.quarantine_count() == 1
    assert spool.status()["quarantined"] == 1
    moved = spool.quarantine_directory / f"{poison}.spool"
    assert moved.read_bytes() == original  # still encrypted, byte for byte


def test_repeated_failures_quarantine_after_max_attempts_and_keep_order_before(tmp_path):
    spool = make_spool(tmp_path, max_attempts=3)
    poison = spool.append(ROUTE, b"poison", received_at=T0)
    later = spool.append(ROUTE, b"later", received_at=T0 + timedelta(seconds=1))

    def always_fails(upload):
        if upload.body == b"poison":
            raise RuntimeError("synthetic defect")

    for _ in range(2):
        report = spool.drain(always_fails)
        assert report.stopped == "failed"
        assert report.replayed == 0  # `later` waits behind the failing file
        assert spool.pending() == [poison, later]

    report = spool.drain(always_fails)
    assert report.quarantined == [(poison, "attempts")]
    assert report.replayed == 1 and report.remaining == 0
    assert spool.quarantine_count() == 1


def test_transient_failure_then_success_resets_nothing_in_quarantine(tmp_path):
    spool = make_spool(tmp_path, max_attempts=3)
    spool.append(ROUTE, b"x", received_at=T0)
    recorder = Recorder(fail={1: StorageFailure("40001")})
    assert spool.drain(recorder).stopped == "failed"
    assert spool.drain(recorder).replayed == 1
    assert spool.quarantine_count() == 0


def test_unreadable_file_is_quarantined_and_the_drain_continues(tmp_path):
    spool = make_spool(tmp_path)
    bad = spool.append(ROUTE, b"bad", received_at=T0)
    good = spool.append(ROUTE, b"good", received_at=T0 + timedelta(seconds=1))
    path = spool.directory / f"{bad}.spool"
    data = bytearray(path.read_bytes())
    data[-1] ^= 0x01
    path.write_bytes(bytes(data))

    recorder = Recorder()
    report = spool.drain(recorder)
    assert report.quarantined == [(bad, "unreadable")]
    assert recorder.stored == {good: b"good"}


def test_drain_handles_files_appended_while_it_runs(tmp_path):
    spool = make_spool(tmp_path)
    spool.append(ROUTE, b"first", received_at=T0)
    seen = []

    def replay(upload):
        seen.append(upload.body)
        if upload.body == b"first":
            spool.append(ROUTE, b"second")

    assert spool.drain(replay).replayed == 2
    assert seen == [b"first", b"second"]


def test_drain_limit(tmp_path):
    spool = make_spool(tmp_path)
    for i in range(3):
        spool.append(ROUTE, b"x", received_at=T0 + timedelta(seconds=i))
    report = spool.drain(Recorder(), limit=2)
    assert report.replayed == 2 and report.remaining == 1


def test_report_never_carries_exception_text(tmp_path):
    spool = make_spool(tmp_path, max_attempts=1)
    spool.append(ROUTE, b"x", received_at=T0)
    report = spool.drain(Recorder(fail={1: RuntimeError("synthetic_canary_7f3a")}))
    assert "synthetic_canary" not in repr(report)


def test_drain_worker_drains_in_the_background(tmp_path):
    spool = make_spool(tmp_path)
    spool.append(ROUTE, b"x", received_at=T0)
    done = threading.Event()
    reports = []

    def on_report(report):
        reports.append(report)
        if spool.depth() == 0:
            done.set()

    worker = DrainWorker(spool, Recorder(), interval=0.05, on_report=on_report).start()
    try:
        assert done.wait(5)
    finally:
        worker.stop()
    assert reports[0].replayed == 1


# --------------------------------------------------------------------------- error mapping (M1)


def test_map_error_keeps_sqlstate_and_constraint_only():
    error = psycopg.errors.CheckViolation("synthetic_canary_7f3a in a message")
    mapped = map_error(error)
    assert isinstance(mapped, StorageRejected)
    assert mapped.sqlstate == "23514"
    assert "synthetic_canary" not in str(mapped)
    assert mapped.public_body() == {
        "detail": "Local storage rejected the data",
        "sqlstate": "23514",
    }


def test_mapped_error_raised_from_none_hides_the_original_in_tracebacks():
    def store_method():
        try:
            raise psycopg.errors.UniqueViolation("Key (value)=(synthetic_canary_7f3a) exists")
        except psycopg.Error as error:
            raise map_error(error) from None

    with pytest.raises(StorageRejected) as caught:
        store_method()
    rendered = "".join(traceback.format_exception(caught.value))
    assert "synthetic_canary" not in rendered
    assert "23505" in rendered


@pytest.mark.parametrize(
    ("error", "expected", "reason"),
    [
        (psycopg.OperationalError("synthetic"), LocalStorageUnavailable, STARTING),
        (psycopg.errors.AdminShutdown(), LocalStorageUnavailable, STARTING),
        (psycopg.errors.CannotConnectNow(), LocalStorageUnavailable, STARTING),
        (psycopg.errors.UndefinedTable(), LocalStorageUnavailable, "schema_behind"),
        (psycopg.errors.UndefinedColumn(), LocalStorageUnavailable, "schema_behind"),
        (psycopg.errors.InvalidCatalogName(), LocalStorageUnavailable, "wrong_database"),
        (psycopg.errors.SerializationFailure(), StorageFailure, None),
        (psycopg.errors.QueryCanceled(), StorageFailure, None),
        (psycopg.DataError("NUL byte (synthetic)"), StorageRejected, None),
        (psycopg.errors.InvalidTextRepresentation(), StorageRejected, None),
    ],
)
def test_map_error_classes(error, expected, reason):
    mapped = map_error(error)
    assert type(mapped) is expected
    if reason is not None:
        assert mapped.reason == reason
        assert mapped.public_body() == {"detail": "Local storage unavailable", "storage": reason}
        # Lead decision (STORAGE-10b): Retry-After only while the database is starting.
        expected_headers = {"Retry-After": "5"} if reason == STARTING else {}
        assert mapped.headers() == expected_headers


def test_unavailable_reason_is_allowlisted():
    assert LocalStorageUnavailable(KEY_MISMATCH).public_body()["storage"] == "key_mismatch"
    with pytest.raises(ValueError):
        LocalStorageUnavailable("<script>")


def test_constraint_name_is_sanitised():
    assert StorageRejected("23505", "ok_name").constraint == "ok_name"
    assert StorageRejected("23505", "bad name; value=1").constraint is None
    assert StorageRejected("not-a-state").sqlstate is None
