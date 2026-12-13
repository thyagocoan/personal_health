"""CONT-07: backup jobs, recovery key, key envelope, one-shot files and core secrets (no database).

CONTAINER_PLATFORM.md 2.4 (M3, L4), 2.5 (H-1, M-6, N-1, M-2, M-3, M7, M8), 4.9, 7.1 and 7.4.
The database parts (sets, drill, restore into an empty system, ledger continuity) are in
``tests/integration/platform/test_backup_jobs.py``. Here:

* the job specs (kinds, worker, group, schedules, params, credentials, env) and the import
  boundary (loading the registry imports no psycopg, cryptography, ``localdb`` or ``askme``);
* the recovery key text: round trip, aliases, every single wrong character caught by its group;
* the key envelope: only the recovery key opens it (A-M8: not ``backup-key``), bound to its set,
  members by registry name;
* test (b), portable part: a link, a non-regular file, a wrong owner and an oversize file in
  ``handoff`` and in ``keyin`` are refused with their code through injected ``os`` functions,
  acknowledged with that code and never read; the POSIX part runs the real calls;
* N-1: core files are rewritten as the worker's (temporary file 0440, ``fsync``, rename), the
  same through injected functions and, on POSIX, through the real ones (``st_uid``);
* test (a), portable part: restore secrets, an ``init`` re-run (create missing only), the start
  hook; every core secret has the same digest in the three volumes;
* recovery issue, confirm and rotation with a fake acknowledgement store; M3 root refusals;
  retention never touches ``legacy-profile-*``; L4 scratch emptied on every exit path.

Synthetic keys and files only; the temp directories stand in for the volumes.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import secrets
import stat
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.platform import backup_jobs as bj
from api.platform import intervals_jobspec, jobs

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
T0 = datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX file semantics")


# --------------------------------------------------------------------------- specs


def test_job_specs_follow_the_design():
    kinds = {spec.kind: spec for spec in bj.JOBS}
    assert set(kinds) == {
        "backup.scheduled",
        "backup.manual",
        "backup.restore_drill",
        "backup.offsite_copy",
        "backup.rotate_key",
        "recovery.issue",
        "recovery.confirm",
        "restore.into_empty",
    }
    for spec in bj.JOBS:
        assert spec.worker == "health"
        assert spec.exclusive_group == "storage"
        assert spec.argv[0] == "api.platform.backup_jobs"
        assert spec.argv[1] in bj.COMMANDS
        assert set(spec.env) == {
            "PHI_BACKUP_ROOT",
            "PHI_BACKUP_COPY_ROOT",
            "PHI_CHECKOUT",
            "PHI_USERPROFILE",
            "PHI_ASKME_LEDGER_DIR",
        }
    daily = kinds["backup.scheduled"].schedule
    assert (daily.local_time.hour, daily.local_time.minute, daily.weekdays) == (13, 0, 127)
    drill = kinds["backup.restore_drill"].schedule
    assert (drill.weekdays, drill.months, drill.first_week_only) == (64, 585, True)
    assert kinds["backup.offsite_copy"].schedule.weekdays == 64
    for kind in ("backup.manual", "recovery.issue", "recovery.confirm", "restore.into_empty"):
        assert kinds[kind].schedule is None
    assert kinds["backup.restore_drill"].secret_names == (
        "store-key",
        "backup-key",
        "drill-admin-password",
    )
    assert set(kinds["backup.scheduled"].secret_names) == {
        "store-key",
        "backup-key",
        "migrator-password",
        "research-migrator-password",
        "ops-migrator-password",
    }
    assert kinds["recovery.issue"].secret_names == ()  # never holds store-key or backup-key
    assert jobs.build_argv(
        kinds["restore.into_empty"], {"file": 7, "stamp": 20261206130000, "set_kind": "manual"}
    )[2:] == [
        "api.platform.backup_jobs",
        "restore-into-empty",
        "--file",
        "7",
        "--stamp",
        "20261206130000",
        "--set-kind",
        "manual",
    ]
    registry = jobs.build_registry([intervals_jobspec, bj])
    assert {hook.name for hook in registry.start_hooks} == {
        "seed_core_secrets",
        "empty_migration_scratch",
    }
    assert "backup_root_refused" in registry.count_keys()["counters:health-worker"]


def test_loading_the_module_imports_no_storage_or_crypto_module():
    code = (
        "import sys; import api.platform.backup_jobs as m; "
        "bad = [n for n in sys.modules if n.split('.')[0] in ('psycopg', 'cryptography') "
        "or n.startswith(('api.localdb', 'api.askme'))]; print(len(m.JOBS), bad)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SRC,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert done.stdout.strip() == "8 []"


# --------------------------------------------------------------------------- recovery key


def test_recovery_key_text_round_trips_with_aliases():
    raw = secrets.token_bytes(32)
    text = bj.encode_recovery_key(raw)
    groups = text.split("-")
    assert len(groups) == 13 and all(len(group) == 5 for group in groups)
    assert bj.decode_recovery_key(text) == raw
    loose = " ".join(groups).lower().replace("0", "o").replace("1", "l")
    assert bj.decode_recovery_key(loose) == raw
    for value in (bytes(32), b"\xff" * 32):
        assert bj.decode_recovery_key(bj.encode_recovery_key(value)) == value


def test_every_single_wrong_character_is_caught_by_its_group():
    text = bj.encode_recovery_key(secrets.token_bytes(32))
    clean = text.replace("-", "")
    for position, char in enumerate(clean):
        for other in bj.ALPHABET:
            if other == char:
                continue
            wrong = clean[:position] + other + clean[position + 1 :]
            with pytest.raises(bj.RecoveryKeyError) as refused:
                bj.decode_recovery_key(wrong)
            assert refused.value.code == "recovery_key_check"
            groups = bj.recovery_key_groups(wrong)
            assert [i for i, ok in enumerate(groups) if not ok] == [position // 5]


@pytest.mark.parametrize("text", ["", "ABC", "U" * 65, "x" * 300, None])
def test_malformed_recovery_keys_are_refused(text):
    with pytest.raises(bj.RecoveryKeyError) as refused:
        bj.decode_recovery_key(text)
    assert refused.value.code == "recovery_key_format"


def test_the_fingerprint_names_the_public_key_only():
    raw = secrets.token_bytes(32)
    _, public = bj.recovery_keypair(raw)
    assert bj.recovery_keypair(raw)[1] == public
    assert len(bj.fingerprint(public)) == 32
    assert bj.fingerprint(public) != bj.fingerprint(bj.recovery_keypair(bytes(32))[1])


# --------------------------------------------------------------------------- key envelope


def core_members() -> dict[str, bytes]:
    return {
        "store-key": secrets.token_bytes(32),
        "backup-key": secrets.token_bytes(32),
        "upload-token": secrets.token_urlsafe(32).encode(),
        "server.pem": b"-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----\n",
        "server-key.pem": b"-----BEGIN " + b"PRIVATE KEY-----\nsynthetic\n-----END " + b"PRIVATE KEY-----\n",
        "sync-ca.cer": b"-----BEGIN CERTIFICATE-----\nsynthetic ca\n-----END CERTIFICATE-----\n",
    }


SET_ID = "6a1f8f0e-3f9b-4c8e-9a51-0b8f0c1d2e3f"
STORES = {"health": {"file": "manual-phi-local-x.pgdump.enc", "sha256": "ab" * 32}}


def test_only_the_recovery_key_opens_the_envelope():
    members = core_members()
    raw = secrets.token_bytes(32)
    _, public = bj.recovery_keypair(raw)
    aad = bj.envelope_aad(SET_ID, STORES)
    sealed = bj.seal_envelope(members, public, aad)
    assert bj.open_envelope(sealed, raw, aad) == members
    for secret in members.values():
        assert secret not in sealed
    # A-M8: backup-key and the set alone do not open it; neither does another key.
    for wrong in (members["backup-key"], members["store-key"], secrets.token_bytes(32)):
        with pytest.raises(bj.BackupJobError) as refused:
            bj.open_envelope(sealed, wrong, aad)
        assert refused.value.code == "envelope_unopenable"
    # Bound to its set ID and to the digest of the set's database files (L5).
    other_id = bj.envelope_aad("00000000-0000-4000-8000-000000000000", STORES)
    other_files = bj.envelope_aad(SET_ID, {"health": {**STORES["health"], "sha256": "cd" * 32}})
    for aad_wrong in (other_id, other_files):
        with pytest.raises(bj.BackupJobError):
            bj.open_envelope(sealed, raw, aad_wrong)
    flipped = bytearray(sealed)
    flipped[-1] ^= 1
    with pytest.raises(bj.BackupJobError):
        bj.open_envelope(bytes(flipped), raw, aad)


def test_envelope_members_are_exactly_the_core_secrets_by_name():
    _, public = bj.recovery_keypair(secrets.token_bytes(32))
    aad = bj.envelope_aad(SET_ID, STORES)
    extra = {**core_members(), "owner-token": b"x" * 10}
    with pytest.raises(bj.BackupJobError) as refused:
        bj.seal_envelope(extra, public, aad)
    assert refused.value.code == "envelope_member_unknown"
    missing = core_members()
    missing.pop("sync-ca.cer")
    with pytest.raises(bj.BackupJobError) as refused:
        bj.seal_envelope(missing, public, aad)
    assert refused.value.code == "envelope_member_missing"
    short = {**core_members(), "store-key": b"short"}
    with pytest.raises(bj.BackupJobError) as refused:
        bj.seal_envelope(short, public, aad)
    assert refused.value.code == "envelope_member_invalid"


# --------------------------------------------------------------------------- injected os functions


class FakeFs:
    """An in-memory directory tree behind the ``os`` calls the module makes (portable tests)."""

    O_RDONLY, O_WRONLY, O_CREAT, O_EXCL = 0x0, 0x1, 0x40, 0x80
    O_NOFOLLOW, O_NONBLOCK, O_DIRECTORY, O_BINARY = 0x100, 0x200, 0x400, 0

    def __init__(self) -> None:
        self.dirs: dict[str, dict[str, dict]] = {}
        self.fds: dict[int, tuple] = {}
        self.next_fd = 100
        self.reads: list[str] = []
        self.calls: list[tuple] = []
        self.uid = 10004

    def ops(self) -> SimpleNamespace:
        return SimpleNamespace(
            name="posix",
            open=self.open,
            close=self.close,
            read=self.read,
            write=self.write,
            fstat=self.fstat,
            fsync=self.fsync,
            fchmod=self.fchmod,
            chmod=lambda *a: None,
            replace=self.replace,
            unlink=self.unlink,
            lstat=self.lstat,
            listdir=self.listdir,
            dir_fd=True,
            **{k: getattr(self, k) for k in ("O_RDONLY", "O_WRONLY", "O_CREAT", "O_EXCL")},
            **{k: getattr(self, k) for k in ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY")},
            O_BINARY=0,
        )

    def add(self, directory, name, kind="file", data=b"", uid=10004, mode=0o440, mtime=0.0):
        self.entries(directory)[name] = {
            "kind": kind,
            "data": data,
            "uid": uid,
            "mode": mode,
            "mtime": mtime,
        }

    def entries(self, directory) -> dict[str, dict]:
        return self.dirs.setdefault(str(Path(directory)), {})

    def _fd(self, value) -> int:
        self.next_fd += 1
        self.fds[self.next_fd] = value
        return self.next_fd

    def open(self, where, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is None:
            assert flags & self.O_DIRECTORY and flags & self.O_NOFOLLOW
            self.dirs.setdefault(str(where), {})
            return self._fd(("dir", str(where)))
        directory = self.fds[dir_fd][1]
        entries = self.dirs[directory]
        entry = entries.get(where)
        if flags & self.O_CREAT:
            assert flags & self.O_EXCL and flags & self.O_NOFOLLOW
            if entry is not None:
                raise FileExistsError(errno.EEXIST, "exists")
            entry = entries[where] = {
                "kind": "file",
                "data": b"",
                "uid": self.uid,
                "mode": mode,
                "mtime": 0.0,
            }
            self.calls.append(("create", where, mode))
            return self._fd(("file", directory, where))
        if entry is None:
            raise FileNotFoundError(errno.ENOENT, "missing")
        assert flags & self.O_NOFOLLOW and flags & self.O_NONBLOCK
        if entry["kind"] == "link":
            raise OSError(errno.ELOOP, "link")
        return self._fd(("file", directory, where))

    def _entry(self, fd):
        _, directory, name = self.fds[fd][:3]
        return self.dirs[directory][name]

    def fstat(self, fd):
        entry = self._entry(fd)
        kind = {"file": stat.S_IFREG, "fifo": stat.S_IFIFO, "dir": stat.S_IFDIR}[entry["kind"]]
        size = entry.get("size", len(entry["data"]))
        return SimpleNamespace(st_mode=kind | entry["mode"], st_uid=entry["uid"], st_size=size)

    def lstat(self, where, *, dir_fd=None):
        entry = self.dirs[self.fds[dir_fd][1]].get(where)
        if entry is None:
            raise FileNotFoundError(errno.ENOENT, "missing")
        kind = {"file": stat.S_IFREG, "fifo": stat.S_IFIFO, "link": stat.S_IFLNK}[entry["kind"]]
        return SimpleNamespace(
            st_mode=kind | entry["mode"], st_uid=entry["uid"], st_mtime=entry["mtime"]
        )

    def read(self, fd, size):
        entry = self._entry(fd)
        self.reads.append(self.fds[fd][2])
        offset = self.fds[fd][3] if len(self.fds[fd]) > 3 else 0
        chunk = entry["data"][offset : offset + size]
        self.fds[fd] = (*self.fds[fd][:3], offset + len(chunk))
        return chunk

    def write(self, fd, data):
        self._entry(fd)["data"] += bytes(data)
        return len(data)

    def fsync(self, fd):
        self.calls.append(
            ("fsync", self.fds[fd][-1] if self.fds[fd][0] == "dir" else self.fds[fd][2])
        )

    def fchmod(self, fd, mode):
        self._entry(fd)["mode"] = mode
        self.calls.append(("fchmod", self.fds[fd][2], mode))

    def replace(self, src, dst, *, src_dir_fd, dst_dir_fd):
        entries = self.dirs[self.fds[src_dir_fd][1]]
        entries[dst] = entries.pop(src)
        self.calls.append(("replace", src, dst))

    def unlink(self, where, *, dir_fd=None):
        entries = self.dirs[self.fds[dir_fd][1]]
        if where not in entries:
            raise FileNotFoundError(errno.ENOENT, "missing")
        del entries[where]

    def listdir(self, fd):
        return list(self.dirs[self.fds[fd][1]])

    def close(self, fd):
        self.fds.pop(fd)


FILE_ID = "0" * 31 + "7"


def refusals(fs: FakeFs, directory: str, uid: int) -> None:
    fs.add(directory, "1" * 32 + ".once", kind="link", uid=uid)
    fs.add(directory, "2" * 32 + ".once", kind="fifo", uid=uid)
    fs.add(directory, "3" * 32 + ".once", data=b"phi-keyin/1 x\n", uid=uid + 7)
    big = fs.entries(directory)
    fs.add(directory, "4" * 32 + ".once", data=b"x" * 10, uid=uid)
    big["4" * 32 + ".once"]["size"] = 4096
    fs.add(directory, "5" * 32 + ".once", data=b"", uid=uid)


EXPECTED = {
    "1" * 32: "refused_link",
    "2" * 32: "refused_type",
    "3" * 32: "refused_owner",
    "4" * 32: "refused_size",
    "5" * 32: "refused_size",
}


@pytest.mark.parametrize(
    ("directory", "channel", "uid"),
    [("/run/phi/keyin", "keyin_confirm", 10001), ("/run/phi/handoff", "handoff_reveal", 10004)],
)
def test_b_refused_one_shot_files_are_acknowledged_with_their_code_and_never_read(
    directory, channel, uid
):
    fs = FakeFs()
    refusals(fs, directory, uid)
    acks: list[tuple] = []
    for file_id, code in EXPECTED.items():
        with pytest.raises(bj.OneShotRefused) as refused:
            bj.consume_oneshot(
                Path(directory),
                file_id,
                channel,
                expected_uid=uid,
                ack=lambda *a: acks.append(a) or True,
                ops=fs.ops(),
            )
        assert refused.value.code == code
    assert fs.reads == []
    assert acks == [(channel, file_id, code) for file_id, code in EXPECTED.items()]
    assert not fs.fds  # every descriptor was closed


def test_a_good_one_shot_file_is_acknowledged_before_use_and_only_once():
    fs = FakeFs()
    data = bj.keyin_content("keyin_restore", "ABCD")
    fs.add("/k", FILE_ID + ".once", data=data, uid=10001)
    acks: dict[str, str] = {}

    def ack(channel, file_id, code):
        if file_id in acks:
            return False
        acks[file_id] = code
        return True

    got = bj.consume_oneshot(
        Path("/k"), FILE_ID, "keyin_restore", expected_uid=10001, ack=ack, ops=fs.ops()
    )
    assert bj.parse_keyin(got, "keyin_restore") == "ABCD"
    with pytest.raises(bj.OneShotRefused) as refused:
        bj.parse_keyin(got, "keyin_confirm")  # bound to its channel
    assert refused.value.code == "oneshot_channel"
    with pytest.raises(bj.OneShotRefused) as refused:
        bj.consume_oneshot(
            Path("/k"), FILE_ID, "keyin_restore", expected_uid=10001, ack=ack, ops=fs.ops()
        )
    assert refused.value.code == "oneshot_consumed"
    with pytest.raises(bj.OneShotRefused) as refused:
        bj.read_oneshot(Path("/k"), "../etc/passwd", expected_uid=None, ops=fs.ops())
    assert refused.value.code == "oneshot_invalid"


def test_one_shot_writes_are_exclusive_and_read_only():
    fs = FakeFs()
    bj.write_oneshot(Path("/h"), FILE_ID, b"phi-handoff/1\nX\n", ops=fs.ops())
    assert ("create", FILE_ID + ".once", 0o440) in fs.calls
    assert ("fchmod", FILE_ID + ".once", 0o440) in fs.calls
    with pytest.raises(bj.OneShotRefused) as refused:
        bj.write_oneshot(Path("/h"), FILE_ID, b"again", ops=fs.ops())
    assert refused.value.code == "oneshot_exists"
    assert fs.entries("/h")[FILE_ID + ".once"]["data"] == b"phi-handoff/1\nX\n"


def test_the_writer_sweeps_acknowledged_and_stale_files():
    fs = FakeFs()
    now = T0
    fresh = now.timestamp() - 60
    stale = now.timestamp() - 11 * 60
    fs.add("/h", "a" * 32 + ".once", data=b"x", mtime=fresh)
    fs.add("/h", "b" * 32 + ".once", data=b"x", mtime=fresh)
    fs.add("/h", "c" * 32 + ".once", data=b"x", mtime=stale)
    fs.add("/h", "notes.txt", data=b"x", mtime=stale)
    removed, left = bj.sweep_written(Path("/h"), {"a" * 32}, now=now, ops=fs.ops())
    assert (removed, left) == (2, 1)
    assert set(fs.entries("/h")) == {"b" * 32 + ".once", "notes.txt"}


@POSIX
def test_b_posix_refusals_with_the_real_calls(tmp_path):
    for channel in ("keyin_confirm", "handoff_reveal"):
        folder = tmp_path / channel
        folder.mkdir()
        target = tmp_path / f"{channel}-target"
        target.write_bytes(b"secret target")
        (folder / ("1" * 32 + ".once")).symlink_to(target)
        os.mkfifo(folder / ("2" * 32 + ".once"))
        (folder / ("3" * 32 + ".once")).write_bytes(b"x")
        (folder / ("4" * 32 + ".once")).write_bytes(b"x" * 2048)
        acks = []
        for file_id, code in list(EXPECTED.items())[:4]:
            uid = os.getuid() + (1 if file_id == "3" * 32 else 0)
            with pytest.raises(bj.OneShotRefused) as refused:
                bj.consume_oneshot(
                    folder,
                    file_id,
                    channel,
                    expected_uid=uid,
                    ack=lambda *a, acks=acks: acks.append(a) or True,
                )
            assert refused.value.code == code
        assert [a[2] for a in acks] == list(EXPECTED.values())[:4]


# --------------------------------------------------------------------------- core secrets


def layout(tmp_path: Path, **kwargs) -> bj.Layout:
    folders = {}
    for name in (
        "core",
        "receiver",
        "dashboard",
        "recovery",
        "handoff",
        "keyin",
        "ledger",
        "backups",
        "scratch",
    ):
        folders[name] = tmp_path / name
        folders[name].mkdir(exist_ok=True)
    return bj.Layout(
        core=folders["core"],
        receiver=folders["receiver"],
        dashboard=folders["dashboard"],
        recovery=folders["recovery"],
        handoff=folders["handoff"],
        keyin=folders["keyin"],
        ledger_dir=folders["ledger"],
        backups=folders["backups"],
        migration_scratch=folders["scratch"],
        **{"worker_uid": None, "dashboard_uid": None, **kwargs},
    )


def init_rerun(core: Path) -> None:
    """``init``: create a core secret only when it is missing (never replace one)."""
    for name in bj.CORE_SECRETS:
        path = core / name
        if not path.exists():
            path.write_bytes(secrets.token_bytes(32) if name in bj.KEY_SIZES else b"synthetic")


def digests(lay: bj.Layout) -> dict[str, set]:
    found = {}
    for name in bj.CORE_SECRETS:
        values = set()
        for folder, names in (
            (lay.core, bj.CORE_SECRETS),
            (lay.receiver, bj.RECEIVER_SECRETS),
            (lay.dashboard, bj.DASHBOARD_SECRETS),
        ):
            if name in names:
                values.add(bj.secret_digests(folder, [name])[name])
        found[name] = values
    return found


def test_a_restored_secrets_survive_an_init_rerun_with_equal_digests_in_three_volumes(tmp_path):
    lay = layout(tmp_path)
    init_rerun(lay.core)
    assert bj.seed_secrets(lay)["written"] == len(bj.RECEIVER_SECRETS) + len(bj.DASHBOARD_SECRETS)
    restored = core_members()
    bj.replace_core(lay, restored)
    init_rerun(lay.core)  # the containers start again: init leaves existing files alone
    assert bj.seed_secrets(lay) == {"rewritten": 0, "written": 0}
    for name, values in digests(lay).items():
        assert values == {hashlib.sha256(restored[name]).hexdigest()}, name
    assert sorted(p.name for p in lay.receiver.iterdir()) == sorted(bj.RECEIVER_SECRETS)
    assert sorted(p.name for p in lay.dashboard.iterdir()) == sorted(bj.DASHBOARD_SECRETS)
    # A consumer copy that drifted is rewritten at the next start (M-6).
    (lay.dashboard / "upload-token").chmod(0o600)
    (lay.dashboard / "upload-token").write_bytes(b"stale")
    assert bj.seed_secrets(lay)["written"] == 1


def test_a_missing_core_secret_keeps_the_worker_unhealthy(tmp_path):
    lay = layout(tmp_path)
    init_rerun(lay.core)
    (lay.core / "sync-ca.cer").unlink()
    with pytest.raises(bj.BackupJobError) as refused:
        bj.seed_secrets(lay)
    assert refused.value.code == "core_secret_missing"


def test_n1_core_files_from_init_are_rewritten_through_a_temporary_file():
    fs = FakeFs()
    lay = SimpleNamespace(core=Path("/run/phi/secrets/core"), worker_uid=10004)
    for name in bj.CORE_SECRETS:
        data = secrets.token_bytes(32) if name in bj.KEY_SIZES else b"synthetic"
        owner = 10005 if name != "server.pem" else 10004
        fs.add("/run/phi/secrets/core", name, data=data, uid=owner, mode=0o440)
    before = {n: e["data"] for n, e in fs.entries("/run/phi/secrets/core").items()}
    assert bj.own_core_files(lay, ops=fs.ops()) == 5
    entries = fs.entries("/run/phi/secrets/core")
    assert {n: e["data"] for n, e in entries.items()} == before
    assert {e["uid"] for e in entries.values()} == {10004}
    assert {e["mode"] for e in entries.values()} == {0o440}
    # Each rewrite: O_EXCL temporary file 0440, fchmod, fsync, then rename over the old one.
    first = [c for c in fs.calls if "store-key" in str(c[1]) or "store-key" in str(c[-1])]
    kinds = [c[0] for c in first]
    assert kinds[:4] == ["create", "fchmod", "fsync", "replace"]
    assert first[-1][2] == "store-key" and first[0][1].startswith(".store-key.")
    assert bj.own_core_files(lay, ops=fs.ops()) == 0


@POSIX
def test_n1_posix_rewrite_gives_the_worker_the_files(tmp_path):
    lay = layout(tmp_path, worker_uid=os.getuid() + 1)  # "init" owns them in this stand-in
    init_rerun(lay.core)
    for path in lay.core.iterdir():
        path.chmod(0o640)
    before = {p.name: p.read_bytes() for p in lay.core.iterdir()}
    assert bj.own_core_files(lay) == len(bj.CORE_SECRETS)
    for path in lay.core.iterdir():
        info = path.stat()
        assert info.st_uid == os.getuid()
        assert stat.S_IMODE(info.st_mode) == 0o440
        assert path.read_bytes() == before[path.name]
    lay = layout(tmp_path, worker_uid=os.getuid())
    assert bj.own_core_files(lay) == 0


# --------------------------------------------------------------------------- recovery jobs


class FakeControl:
    def __init__(self) -> None:
        self.acks: dict[tuple[str, str], str] = {}
        self.commands: list[tuple[str, str]] = []

    def ack(self, channel, file_id, code):
        if (channel, file_id) in self.acks:
            return False
        self.acks[(channel, file_id)] = code
        return True

    def acknowledged(self, channel):
        return {f for (c, f) in self.acks if c == channel}

    def service(self, service, action, *, wait_seconds=0):
        self.commands.append((service, action))


def runtime(tmp_path: Path, now: datetime = T0, **kwargs) -> bj.Runtime:
    clock = {"now": now}
    rt = bj.Runtime(
        layout=layout(tmp_path),
        stores={},
        control=FakeControl(),
        clock=lambda: clock["now"],
        **kwargs,
    )
    rt.test_clock = clock  # type: ignore[attr-defined]
    return rt


def keyin(rt: bj.Runtime, channel: str, text: str, file_id: str) -> None:
    bj.write_oneshot(rt.layout.keyin, file_id, bj.keyin_content(channel, text))


def reveal(rt: bj.Runtime, file_id: str) -> str:
    data = bj.consume_oneshot(
        rt.layout.handoff, file_id, "handoff_reveal", expected_uid=None, ack=rt.control.ack
    )
    return bj.parse_handoff(data)


def test_issue_confirm_and_rotate_the_recovery_key(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    keys = bj.RecoveryKeys(rt.layout.recovery)
    bj.issue_recovery_key(rt, handoff_id="a" * 32)
    assert keys.read("pending") is not None and keys.read("active") is None
    first = reveal(rt, "a" * 32)
    assert first.count("-") == 12
    # Only public keys are on the recovery volume.
    stored = b"".join(p.read_bytes() for p in rt.layout.recovery.iterdir())
    assert bj.decode_recovery_key(first) not in stored and first.encode() not in stored
    # A retype with one wrong group is refused and leaves the key pending.
    wrong = bj.encode_recovery_key(secrets.token_bytes(32))
    keyin(rt, "keyin_confirm", wrong, "b" * 32)
    with pytest.raises(bj.BackupJobError) as refused:
        bj.confirm_recovery_key(rt, file_id="b" * 32)
    assert refused.value.code == "confirm_mismatch"
    keyin(rt, "keyin_confirm", first, "c" * 32)
    assert bj.confirm_recovery_key(rt, file_id="c" * 32)["replaced"] is False
    assert keys.read("active").fingerprint == bj.fingerprint(
        bj.recovery_keypair(bj.decode_recovery_key(first))[1]
    )
    assert rt.control.acks[("keyin_confirm", "c" * 32)] == "consumed"

    # Rotation needs the current key (M-1): 403 without it, 409 with a wrong one.
    with pytest.raises(bj.BackupJobError) as refused:
        bj.issue_recovery_key(rt, handoff_id="d" * 32)
    assert refused.value.code == "current_key_required"
    keyin(rt, "keyin_rotate", wrong, "e" * 32)
    with pytest.raises(bj.BackupJobError) as refused:
        bj.issue_recovery_key(rt, handoff_id="d" * 32, current_id="e" * 32)
    assert refused.value.code == "current_key_mismatch"
    assert keys.read("pending") is None and not (rt.layout.handoff / ("d" * 32 + ".once")).exists()
    keyin(rt, "keyin_rotate", first, "f" * 32)
    bj.issue_recovery_key(rt, handoff_id="d" * 32, current_id="f" * 32)
    second = reveal(rt, "d" * 32)
    taken = []
    monkeypatch.setattr(bj, "take_backup_set", lambda rt_, kind: taken.append(kind) or "set")
    keyin(rt, "keyin_confirm", second, "9" * 32)
    outcome = bj.confirm_recovery_key(rt, file_id="9" * 32)
    assert outcome["replaced"] is True and taken == ["manual"]
    assert keys.read("active").fingerprint == bj.fingerprint(
        bj.recovery_keypair(bj.decode_recovery_key(second))[1]
    )


def test_l2_rotate_backup_key_takes_the_set_first_then_commits_the_key(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    init_rerun(rt.layout.core)
    _, public = bj.recovery_keypair(secrets.token_bytes(32))
    bj.RecoveryKeys(rt.layout.recovery).write("active", public, T0)
    before = (rt.layout.core / "backup-key").read_bytes()

    def failing(rt_, kind, *, core_override=None):
        assert (rt_.layout.core / "backup-key").read_bytes() == before  # not committed yet
        raise bj.BackupJobError("dump_failed", bj.EXIT_UNAVAILABLE)

    monkeypatch.setattr(bj, "take_backup_set", failing)
    with pytest.raises(bj.BackupJobError):
        bj.rotate_backup_key(rt)
    assert (rt.layout.core / "backup-key").read_bytes() == before  # a failed set keeps the key

    used = {}

    def succeeding(rt_, kind, *, core_override=None):
        assert (rt_.layout.core / "backup-key").read_bytes() == before
        used["key"], used["kind"] = core_override["backup-key"], kind
        return "set"

    monkeypatch.setattr(bj, "take_backup_set", succeeding)
    assert bj.rotate_backup_key(rt) == "set"
    after = (rt.layout.core / "backup-key").read_bytes()
    assert after == used["key"] != before and used["kind"] == "manual"


def test_f2_backup_figures_come_from_the_set_files(tmp_path):
    from api.localdb import maintenance

    root = tmp_path / "backups"
    root.mkdir()
    old = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
    new = datetime(2026, 12, 11, 9, 30, 5, tzinfo=UTC)
    for kind, stamp, size in (("scheduled", old, 100), ("manual", new, 10)):
        ref = bj.SetRef(kind, stamp, root)
        ref.part("set").write_bytes(b"m" * size)
        ref.part("keys").write_bytes(b"k" * size)
        dump = root / (f"{maintenance.KIND_PREFIX[kind]}phi-local-"
                       f"{maintenance.stamp_text(stamp)}-v0001.pgdump.enc")  # fmt: skip
        dump.write_bytes(b"d" * size)
        (root / (dump.name[: -len(maintenance.DUMP_SUFFIX)] + maintenance.MANIFEST_SUFFIX)
         ).write_bytes(b"j" * size)  # fmt: skip
    (root / "notes.txt").write_bytes(b"x" * 999)  # not part of a set
    # A dump without a set manifest is counted in bytes but is not a set.
    (root / f"phi-ops-{maintenance.stamp_text(T0)}-v0001.pgdump.enc").write_bytes(b"o" * 7)
    figures = bj.backup_figures(root, new + timedelta(minutes=90))
    assert figures == {
        "backup_sets": 2,
        "backup_bytes": 4 * 100 + 4 * 10 + 7,
        "backup_newest_age_minutes": 90,
        "backup_newest_stamp": 20261211093005,
        "backup_newest_kind": bj.SET_KINDS.index("manual"),
        "backup_newest_bytes": 40,
    }
    assert bj.backup_figures(tmp_path / "missing", T0) == {"backup_sets": 0, "backup_bytes": 0}


def test_f4_the_sweep_reports_when_the_active_key_was_issued(tmp_path):
    rt = runtime(tmp_path)
    assert "recovery_key_issued" not in bj.sweep_handoff(rt)
    _, public = bj.recovery_keypair(secrets.token_bytes(32))
    bj.RecoveryKeys(rt.layout.recovery).write(
        "active", public, datetime(2026, 12, 1, 9, 30, 15, tzinfo=UTC)
    )
    assert bj.sweep_handoff(rt)["recovery_key_issued"] == 20261201093015
    registry = jobs.build_registry([bj])
    keys = registry.count_keys()["counters:health-worker"]
    for key in (
        "recovery_key_issued",
        "backup_bytes",
        "backup_newest_stamp",
        "backup_newest_kind",
        "backup_newest_bytes",
    ):
        assert key in keys


def test_pending_keys_expire_after_a_day_and_hand_off_files_after_ten_minutes(tmp_path):
    rt = runtime(tmp_path)
    bj.issue_recovery_key(rt, handoff_id="a" * 32)
    handoff = rt.layout.handoff / ("a" * 32 + ".once")
    assert bj.sweep_handoff(rt)["oneshot_pending"] == 1
    old = (T0 - timedelta(minutes=11)).timestamp()
    os.utime(handoff, (old, old))
    figures = bj.sweep_handoff(rt)
    assert (figures["oneshot_removed"], figures["recovery_key_pending"]) == (1, 1)
    assert not handoff.exists()
    rt.test_clock["now"] = T0 + timedelta(hours=25)
    assert bj.sweep_handoff(rt)["recovery_key_pending"] == 0
    bj.issue_recovery_key(rt, handoff_id="b" * 32)
    text = reveal(rt, "b" * 32)
    assert bj.sweep_handoff(rt)["oneshot_removed"] == 1  # acknowledged: gone at once
    rt.test_clock["now"] += timedelta(hours=25)
    keyin(rt, "keyin_confirm", text, "c" * 32)
    with pytest.raises(bj.BackupJobError) as refused:
        bj.confirm_recovery_key(rt, file_id="c" * 32)
    assert refused.value.code == "pending_expired"


def test_main_reports_codes_only(tmp_path):
    rt = runtime(tmp_path)
    out = io.StringIO()
    with redirect_stdout(out):
        code = bj.main(["recovery-confirm"], runtime=rt)
    assert code == 3
    assert json.loads(out.getvalue()) == {
        "command": "recovery-confirm",
        "exit_code": 3,
        "error_codes": ["param_missing"],
    }
    out = io.StringIO()
    with redirect_stdout(out):
        code = bj.main(["recovery-confirm", "--file", "5"], runtime=rt)
    assert (code, json.loads(out.getvalue())["error_codes"]) == (3, ["oneshot_missing"])
    assert bj.file_id_from_param(5) == "0" * 31 + "5"
    with pytest.raises(bj.OneShotRefused):
        bj.file_id_from_param(0)


# --------------------------------------------------------------------------- M3, L4, retention


@pytest.mark.parametrize(
    "root",
    [
        r"C:\Users\synthetic\OneDrive\PHI backups",
        r"C:\Users\synthetic\OneDrive - Contoso\b",
        r"D:\Dropbox\phi",
        r"D:\sync\Google Drive\phi",
        r"D:\iCloudDrive\phi",
        r"D:\Box\phi",
        r"C:\GitHub\personal_health\backups",
        "relative\\path",
        "",
    ],
)
def test_m3_backup_roots_are_refused(root):
    with pytest.raises(bj.BackupJobError) as refused:
        bj.validate_host_root(
            root, checkout=r"C:\GitHub\personal_health", userprofile=r"C:\Users\synthetic"
        )
    assert refused.value.code == "backup_root_refused"


@pytest.mark.parametrize(
    "root",
    [r"D:\PHI\backups", r"C:\Users\synthetic\PHI-backups", r"E:\Boxes\phi", "/srv/phi/backups"],
)
def test_m3_ordinary_roots_are_accepted(root):
    bj.validate_host_root(
        root, checkout=r"C:\GitHub\personal_health", userprofile=r"C:\Users\synthetic"
    )


def test_l4_scratch_is_emptied_on_every_exit_path(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "left-over").write_bytes(b"x")
    with pytest.raises(RuntimeError), bj.scratch_session(scratch) as path:
        assert list(path.iterdir()) == []
        (path / "part").mkdir()
        (path / "part" / "file").write_bytes(b"x")
        raise RuntimeError("synthetic")
    assert list(scratch.iterdir()) == [] and scratch.is_dir()


def test_retention_never_touches_legacy_profile_files(tmp_path):
    from api.localdb import maintenance

    for day in range(20):
        stamp = T0 - timedelta(days=day)
        text = maintenance.stamp_text(stamp)
        for store in ("health", "research", "ops"):
            name = maintenance.backup_name("scheduled", store, stamp, 13)
            (tmp_path / name).write_bytes(b"x")
            maintenance.manifest_path(tmp_path / name).write_text("{}")
        (tmp_path / f"set-{text}.manifest.json").write_text("{}")
        (tmp_path / f"keys-{text}.env.enc").write_bytes(b"x")
    legacy = [
        tmp_path / "legacy-profile-20261101T000000Z.zip",
        tmp_path / "legacy-profile-20261101T000000Z.manifest.json",
    ]
    for path in legacy:
        path.write_bytes(b"synthetic")
    manual = (
        tmp_path / f"manual-set-{maintenance.stamp_text(T0 - timedelta(days=40))}.manifest.json"
    )
    manual.write_text("{}")
    sets_deleted, files_deleted = bj.prune_sets(tmp_path)
    assert all(path.exists() for path in legacy) and manual.exists()
    remaining = bj.list_sets(tmp_path)
    stamps = {r.stamp for r in remaining if r.kind == "scheduled"}
    dumps = {item.stamp for item in maintenance.list_backups(tmp_path)}
    assert stamps == dumps  # no companion without its dumps, no dump without its manifest
    assert sets_deleted == 20 - len(stamps) and sets_deleted > 0
    assert files_deleted == sets_deleted * (3 * 2 + 2)


def test_the_container_runtime_uses_fixed_hosts_and_the_secret_paths_it_is_given(tmp_path):
    secret = tmp_path / "migrator-password"
    env = {
        jobs.secret_env_name("migrator-password"): str(secret),
        "PHI_OPS_HOST": "postgres",
        "PHI_OPS_PORT": "5432",
        "PHI_OPS_DATABASE": "phi_ops",
        "PHI_OPS_ROLE": "phi_ops_health",
        "PHI_OPS_PASSWORD_FILE": str(tmp_path / "ops"),
        "PHI_ASKME_LEDGER_DIR": str(tmp_path / "ledger"),
        "PHI_DATA_CLASS": "test",
    }
    rt = bj.Runtime.container(env)
    assert {s: (e.host, e.port, e.database, e.user) for s, e in rt.stores.items()} == {
        "health": ("postgres", 5432, "phi_local", "phi_migrator"),
        "research": ("postgres", 5432, "phi_research", "phi_research_migrator"),
        "ops": ("postgres", 5432, "phi_ops", "phi_ops_migrator"),
    }
    assert rt.stores["health"].password_file == secret
    assert (rt.drill.host, rt.drill.user) == ("pg-drill", "postgres")
    assert rt.layout.ledger_file == tmp_path / "ledger" / "ledger"
    assert rt.control is not None and rt.data_class == "test"
    assert bj.Runtime.container({}).control is None  # no ops password file on this machine
