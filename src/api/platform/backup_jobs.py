"""Backups, restore drill, restore into an empty system, recovery key and core secrets (CONT-07).

Design: docs/architecture/CONTAINER_PLATFORM.md 2.4 (M3, L4), 2.5 (secrets, one-shot channels,
recovery key, envelope), 4.1, 7.1 to 7.5; ADR-021; ASK_ME.md 7.5 (deletion ledger). Every job here
runs on ``health-worker`` (UID 10004), which has no internet route. The job kinds are in
:data:`JOBS`; the worker imports this module through ``job_modules`` and runs each kind as
``python -m api.platform.backup_jobs <command>``. Heavy modules (psycopg, cryptography,
``localdb.maintenance``) are imported inside functions, so loading the registry stays light.

Backup set (7.1). One set is the files of one ``(kind, stamp)`` in the backup folder:

* ``<prefix>phi-local-<stamp>-vNNNN.pgdump.enc``, ``phi-research-...``, ``phi-ops-...``: the
  ``localdb.maintenance`` STREAM format with signed per-file manifests. ``pg_dump`` runs here over
  TCP as each store's migrator with a private ``PGPASSFILE`` (``maintenance.TcpLogin``). Each
  manifest carries the ``set_id``; the ``phi_local`` one also the Ask me ledger copy and
  ``(count, head_mac, key_generation)`` inside its MAC, and the identity ``key_check``.
* ``<prefix>config-<stamp>.json.enc``: ``config-system`` and ``config-ui`` files, encrypted with
  ``backup-key`` (present only when those volumes are mounted read-only here).
* ``<prefix>keys-<stamp>.env.enc``: the **key envelope**, sealed to the active recovery public
  key (X25519, HKDF-SHA256, AES-256-GCM; the associated data binds the set ID and the digest of
  the set's database files). It holds exactly the six core secrets, named by registry name.
  Absent until the owner has confirmed a recovery key.
* ``<prefix>set-<stamp>.manifest.json``: the set manifest, HMAC-signed with ``backup-key``. It is
  written last; a set without it is incomplete and never used.

What each key opens (A-M8): a set plus ``backup-key`` opens the dumps (typed columns) but not the
envelope, so not ``store-key`` and nothing sealed with it (documents, Apple originals, Ask me,
journal). Only the recovery key opens the envelope.

Recovery key (2.5). 32 random bytes shown once as 13 groups of 4 Crockford base32 characters,
each followed by a check character (check v1: Luhn mod 32 over ``[group index, 4 values]``),
``XXXXC-XXXXC-...``. Only its X25519 public key is stored (``recovery`` volume:
``recovery-public-key.json`` active, ``recovery-public-key.pending.json`` pending). It travels
only through the one-shot channels:

* ``handoff/<file-id>.once`` (writer this worker, reader the dashboard): ``phi-handoff/1``.
* ``keyin/<file-id>.once`` (writer the dashboard, reader this worker): ``phi-keyin/1 <channel>``
  then the typed key, channel ``keyin_confirm``, ``keyin_rotate`` or ``keyin_restore``.

The file ID is ``format(n, "032x")`` of an integer job parameter the dashboard chose, so names
are a fixed pattern and never text from a request. Both sides open relative to a directory
descriptor with ``O_NOFOLLOW | O_NONBLOCK`` (``O_CREAT | O_EXCL`` when writing), ``fstat`` the
descriptor and refuse a non-regular file, the wrong owner or a size over 1 KiB without reading
it. The reader acknowledges in ``ops.oneshot_ack`` before it acts (a second acknowledgement
means "already consumed"); the writer deletes the file on the acknowledgement or after 10
minutes unread (:func:`sweep_handoff` here, :func:`sweep_written` for the dashboard). Pending
public keys expire after 24 hours.

Core secrets (2.5, H-1, M-6, N-1). ``secrets-core`` holds the six restorable secrets. At start,
before it reports healthy (:data:`START_HOOKS`), this worker rewrites every core file ``init``
created so that it owns it (temporary file, ``fsync``, ``rename``; mode 0440), then seeds
``secrets-receiver`` and ``secrets-dashboard``. It propagates again after a restore and a
rotation by the same write path.

Restore into an empty system (7.3), in this order (L-8): close the door (``REVOKE CONNECT ... FROM
PUBLIC, phi_app``, ``pg_terminate_backend`` through ``phi_migrator``'s ``phi_app`` membership,
``pause_uploads`` and ``restart`` service commands), re-check emptiness while closed
(``not_empty``), open the envelope with the typed key and check the set and the recovered
``store-key`` (``key_check``), only then replace secrets, restore, apply the Ask me ledger as the
migrator, check, stop the sharing latch, open the door. Any failure leaves the door closed; a
re-run resumes (``recovery/restore-state.json``).

Errors carry fixed codes; nothing printed or logged holds a key, a password, a value or a path
from a request.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import stat
import struct
import subprocess
import sys
import time as _time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

from .jobs import (
    EXIT_CONFIG,
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNAVAILABLE,
    CounterSource,
    EnumParam,
    IntParam,
    JobSpec,
    StartHook,
    secret_file,
)
from .scheduler import Schedule

# --------------------------------------------------------------------------- constants

#: The six restorable secrets (2.5, rev. 4 H-1): the only members of a key envelope. Registry
#: names; CONT-06's ``secrets_registry`` must list them with these names.
CORE_SECRETS = (
    "store-key",
    "backup-key",
    "upload-token",
    "server.pem",
    "server-key.pem",
    "sync-ca.cer",
)
#: Seeded copies (2.5): what the receiver and the dashboard need from ``secrets-core``.
RECEIVER_SECRETS = ("store-key", "upload-token", "server.pem", "server-key.pem")
DASHBOARD_SECRETS = ("store-key", "upload-token", "sync-ca.cer")
KEY_SIZES = {"store-key": 32, "backup-key": 32}
MAX_SECRET_BYTES = 64 << 10
SECRET_MODE = 0o440
PUBLIC_MODE = 0o640

WORKER_UID = 10004
DASHBOARD_UID = 10001

STORAGE_GROUP = "storage"
STORE_ORDER = ("health", "research", "ops")
#: Container mode (M2): hosts, ports and database names are constants, not configuration.
DATABASE_HOST = "postgres"
DRILL_HOST = "pg-drill"
DATABASE_PORT = 5432
DATABASES = {"health": "phi_local", "research": "phi_research", "ops": "phi_ops"}
MIGRATORS = {
    "health": "phi_migrator",
    "research": "phi_research_migrator",
    "ops": "phi_ops_migrator",
}
PASSWORD_SECRETS = {
    "health": "migrator-password",
    "research": "research-migrator-password",
    "ops": "ops-migrator-password",
}
DRILL_PASSWORD_SECRET = "drill-admin-password"  # noqa: S105, RUF100 - a file name
DRILL_ADMIN = "postgres"
DRILL_DATABASES = {
    "health": "phi_drill_local",
    "research": "phi_drill_research",
    "ops": "phi_drill_ops",
}
#: Roles a restored dump grants to or names in policies; the drill server gets them NOLOGIN.
DRILL_ROLES = (
    "phi_migrator",
    "phi_app",
    "phi_research_migrator",
    "phi_research_job",
    "phi_research_ui",
    "phi_ops_migrator",
    "phi_ops_dashboard",
    "phi_ops_research",
    "phi_ops_health",
    "phi_ops_receiver",
)
APP_ROLE = "phi_app"

CONTAINER_PATHS = {
    "core": "/run/phi/secrets/core",
    "receiver": "/run/phi/secrets/receiver",
    "dashboard": "/run/phi/secrets/dashboard",
    "health": "/run/phi/secrets/health",
    "recovery": "/var/lib/phi/recovery",
    "handoff": "/run/phi/handoff",
    "keyin": "/run/phi/keyin",
    "ledger_dir": "/var/lib/phi/askme-ledger",
    "backups": "/var/lib/phi/backups",
    "backup_copy": "/var/lib/phi/backup-copy",
    "migration_scratch": "/var/lib/phi/migration-scratch",
    "config_system": "/var/lib/phi/config-system",
    "config_ui": "/var/lib/phi/config-ui",
    "passfile_root": "/tmp",  # noqa: S108, RUF100 - a tmpfs (2.6)
}

ONESHOT_SUFFIX = ".once"
ONESHOT_MAX_BYTES = 1024
ONESHOT_MAX_AGE = timedelta(minutes=10)
PENDING_MAX_AGE = timedelta(hours=24)
FILE_ID = re.compile(r"[0-9a-f]{32}")
HANDOFF_FORMAT = "phi-handoff/1"
KEYIN_FORMAT = "phi-keyin/1"
KEYIN_CHANNELS = ("keyin_confirm", "keyin_rotate", "keyin_restore")
REFUSAL_CODES = ("refused_type", "refused_owner", "refused_size", "refused_link")
MAX_FILE_PARAM = 2**53 - 1

ACTIVE_FILE = "recovery-public-key.json"
PENDING_FILE = "recovery-public-key.pending.json"
#: Written by ``recovery.revoke`` (CONT-18-FIX-D): the next confirmed key is treated like a
#: rotation, so a backup set sealed to it is taken at once. Holds only the reset time.
RESET_MARK_FILE = "recovery-reset.json"
RESET_MARK_FORMAT = "phi-recovery-reset/1"
RESTORE_STATE_FILE = "restore-state.json"
#: ``restore-state.json`` steps a re-run of the same set resumes from (L3). ``secrets_replaced``
#: is what earlier builds wrote at the same point as ``restoring``.
RESUMABLE_STEPS = ("secrets_replaced", "restoring", "databases_restored", "checked")
PUBLIC_FORMAT = "phi-recovery-public/1"

SET_FORMAT = "phi-backup-set/1"
CONFIG_FORMAT = "phi-config-archive/1"
ENVELOPE_FORMAT = "phi-key-envelope/1"
ENVELOPE_MAGIC = b"PHIKEYS"
ENVELOPE_VERSION = 1
_ENVELOPE_HEADER = struct.Struct(">7sB32s12s")
ENVELOPE_INFO = b"phi key envelope v1"
RECOVERY_INFO = b"phi recovery x25519 v1"
FINGERPRINT_DOMAIN = b"phi recovery fingerprint v1\x00"
SET_AAD_DOMAIN = b"phi backup set v1\x00"
MAX_SET_MANIFEST_BYTES = 1 << 20
MAX_CONFIG_FILE_BYTES = 1 << 20
CONFIG_ARCHIVE_MAX_FILES = 64

#: Tables of ``phi_local`` that are not owner data: a fresh install has rows in some of them.
NON_DATA_TABLES = frozenset(
    {
        "local_store_identity",
        "schema_migrations",
        "provider",
        "sharing_state",
        "askme_ledger_staging",
    }
)
DOOR_WAIT_SECONDS = 60.0
SERVICE_RATE_WAIT_SECONDS = 75.0
RESTORE_STEPS = (
    "restore.door_closed",
    "restore.empty_checked",
    "restore.key_checked",
    "restore.secrets_replaced",
    "restore.databases_restored",
    "restore.checked",
    "restore.latch_stopped",
    "restore.door_opened",
)

#: Recovery key text (2.5): Crockford base32, 13 groups of 4 values plus a check character.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_VALUES = {char: index for index, char in enumerate(ALPHABET)}
_ALIASES = {"O": "0", "I": "1", "L": "1"}
KEY_BYTES = 32
KEY_GROUPS = 13
GROUP_VALUES = 4
KEY_SYMBOLS = KEY_GROUPS * GROUP_VALUES  # 52 values, 260 bits: 256 plus 4 zero bits

#: Count keys every kind here may report (progress and log lines; integers only, 4.6).
PROGRESS_KEYS = (
    "databases",
    "files",
    "bytes",
    "tables",
    "rows",
    "sets",
    "sets_deleted",
    "files_deleted",
    "rows_pruned",
    "conversations_deleted",
    "turns_deleted",
    "staged",
    "skipped_sets",
    "files_copied",
    "bytes_copied",
    "sessions_terminated",
    "written",
    "removed",
    "refused",
    "step",
)
STAMP_MIN, STAMP_MAX = 20000101000000, 99991231235959
SET_KINDS = ("scheduled", "manual", "pre-migration", "pre-update", "reset")


class BackupJobError(Exception):
    """A refusal or failure with a fixed ``code``; ``exit_code`` follows CONTAINER_PLATFORM 4.5."""

    def __init__(self, code: str, exit_code: int = EXIT_CONFIG) -> None:
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


class OneShotRefused(BackupJobError):
    """A one-shot file was refused (``refused_*``), missing, already consumed or malformed."""


class RecoveryKeyError(BackupJobError):
    """A recovery key text is malformed (``recovery_key_format``) or a group check failed."""


# --------------------------------------------------------------------------- file operations


def default_file_ops() -> SimpleNamespace:
    """The ``os`` functions the one-shot and secret code uses. Tests inject a fake (L-M-3)."""
    return SimpleNamespace(
        name=os.name,
        open=os.open,
        close=os.close,
        read=os.read,
        write=os.write,
        fstat=os.fstat,
        fsync=os.fsync,
        fchmod=getattr(os, "fchmod", None),
        chmod=os.chmod,
        replace=os.replace,
        unlink=os.unlink,
        lstat=os.lstat,
        listdir=os.listdir,
        dir_fd=os.open in os.supports_dir_fd and os.name != "nt",
        O_RDONLY=os.O_RDONLY,
        O_WRONLY=os.O_WRONLY,
        O_CREAT=os.O_CREAT,
        O_EXCL=os.O_EXCL,
        O_NOFOLLOW=getattr(os, "O_NOFOLLOW", 0),
        O_NONBLOCK=getattr(os, "O_NONBLOCK", 0),
        O_DIRECTORY=getattr(os, "O_DIRECTORY", 0),
        O_BINARY=getattr(os, "O_BINARY", 0),
    )


class _Dir:
    """A directory opened once; names are resolved relative to it (``openat``) where possible."""

    def __init__(self, path: Path, ops: SimpleNamespace) -> None:
        self.path = Path(path)
        self.ops = ops
        self.fd: int | None = None

    def __enter__(self) -> Self:
        if self.ops.dir_fd:
            try:
                self.fd = self.ops.open(
                    str(self.path), self.ops.O_RDONLY | self.ops.O_DIRECTORY | self.ops.O_NOFOLLOW
                )
            except OSError:
                raise BackupJobError("directory_unavailable", EXIT_UNAVAILABLE) from None
        elif not os.path.isdir(self.path) or os.path.islink(self.path):
            raise BackupJobError("directory_unavailable", EXIT_UNAVAILABLE)
        return self

    def __exit__(self, *exc: object) -> None:
        if self.fd is not None:
            self.ops.close(self.fd)
            self.fd = None

    def _where(self, name: str) -> tuple[str, dict[str, int]]:
        if "/" in name or "\\" in name or name in ("", ".", ".."):
            raise ValueError("a plain file name is required")
        if self.fd is not None:
            return name, {"dir_fd": self.fd}
        return str(self.path / name), {}

    def open(self, name: str, flags: int, mode: int = 0o600) -> int:
        where, extra = self._where(name)
        return self.ops.open(where, flags, mode, **extra)

    def lstat(self, name: str) -> Any:
        where, extra = self._where(name)
        if extra:
            return self.ops.lstat(where, dir_fd=extra["dir_fd"])
        return self.ops.lstat(where)

    def unlink(self, name: str) -> None:
        where, extra = self._where(name)
        self.ops.unlink(where, **extra)

    def replace(self, source: str, target: str) -> None:
        src, extra = self._where(source)
        dst, _ = self._where(target)
        if extra:
            self.ops.replace(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            self.ops.replace(src, dst)

    def listdir(self) -> list[str]:
        return list(self.ops.listdir(self.fd if self.fd is not None else str(self.path)))

    def sync(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                self.ops.fsync(self.fd)


def _write_all(ops: SimpleNamespace, descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = ops.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _read_capped(ops: SimpleNamespace, descriptor: int, cap: int) -> bytes:
    parts: list[bytes] = []
    remaining = cap + 1
    while remaining > 0:
        chunk = ops.read(descriptor, min(remaining, 65536))
        if not chunk:
            break
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def _is_link_error(exc: OSError) -> bool:
    return exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1))


# --------------------------------------------------------------------------- one-shot files


def file_id_from_param(value: int) -> str:
    """The 32-hex file ID of a one-shot job parameter (an integer the dashboard chose)."""
    if type(value) is not int or not 1 <= value <= MAX_FILE_PARAM:
        raise OneShotRefused("oneshot_invalid")
    return format(value, "032x")


def new_file_param() -> int:
    """A fresh parameter value for a one-shot file (for the dashboard routes)."""
    return secrets.randbelow(MAX_FILE_PARAM) + 1


def _oneshot_name(file_id: str) -> str:
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id):
        raise OneShotRefused("oneshot_invalid")
    return file_id + ONESHOT_SUFFIX


def read_oneshot(
    directory: Path,
    file_id: str,
    *,
    expected_uid: int | None,
    max_bytes: int = ONESHOT_MAX_BYTES,
    ops: SimpleNamespace | None = None,
) -> bytes:
    """Open ``<file_id>.once`` safely and return its bytes, or raise :class:`OneShotRefused`.

    Refusals (``refused_link``, ``refused_type``, ``refused_owner``, ``refused_size``) are
    decided on the descriptor before a single byte is read. ``oneshot_missing``: no such file.
    """
    ops = ops or default_file_ops()
    name = _oneshot_name(file_id)
    with _Dir(directory, ops) as folder:
        if not ops.O_NOFOLLOW:  # Windows test runs: no O_NOFOLLOW, check the link first
            try:
                if stat.S_ISLNK(folder.lstat(name).st_mode):
                    raise OneShotRefused("refused_link")
            except FileNotFoundError:
                raise OneShotRefused("oneshot_missing") from None
        try:
            descriptor = folder.open(
                name, ops.O_RDONLY | ops.O_NOFOLLOW | ops.O_NONBLOCK | ops.O_BINARY
            )
        except FileNotFoundError:
            raise OneShotRefused("oneshot_missing") from None
        except OSError as exc:
            raise OneShotRefused(
                "refused_link" if _is_link_error(exc) else "oneshot_unreadable"
            ) from None
        try:
            info = ops.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise OneShotRefused("refused_type")
            if expected_uid is not None and info.st_uid != expected_uid:
                raise OneShotRefused("refused_owner")
            if not 0 < info.st_size <= max_bytes:
                raise OneShotRefused("refused_size")
            data = _read_capped(ops, descriptor, max_bytes)
        finally:
            ops.close(descriptor)
    if not data or len(data) > max_bytes:
        raise OneShotRefused("refused_size")
    return data


def consume_oneshot(
    directory: Path,
    file_id: str,
    channel: str,
    *,
    expected_uid: int | None,
    ack: Callable[[str, str, str], bool],
    ops: SimpleNamespace | None = None,
) -> bytes:
    """Read a one-shot file and acknowledge it **before** the caller acts on it (M-2, M-3).

    A refused file is acknowledged with its refusal code and never read. ``ack`` returning
    ``False`` means another reader consumed it first: refuse (``oneshot_consumed``).
    """
    try:
        data = read_oneshot(directory, file_id, expected_uid=expected_uid, ops=ops)
    except OneShotRefused as refused:
        if refused.code in REFUSAL_CODES:
            ack(channel, file_id, refused.code)
        raise
    if not ack(channel, file_id, "consumed"):
        raise OneShotRefused("oneshot_consumed")
    return data


def write_oneshot(
    directory: Path,
    file_id: str,
    data: bytes,
    *,
    mode: int = SECRET_MODE,
    ops: SimpleNamespace | None = None,
) -> None:
    """Create ``<file_id>.once`` with ``O_CREAT | O_EXCL | O_NOFOLLOW`` (never replaces one)."""
    ops = ops or default_file_ops()
    name = _oneshot_name(file_id)
    if not isinstance(data, bytes) or not 0 < len(data) <= ONESHOT_MAX_BYTES:
        raise OneShotRefused("refused_size")
    flags = ops.O_WRONLY | ops.O_CREAT | ops.O_EXCL | ops.O_NOFOLLOW | ops.O_NONBLOCK | ops.O_BINARY
    with _Dir(directory, ops) as folder:
        try:
            descriptor = folder.open(name, flags, mode)
        except FileExistsError:
            raise OneShotRefused("oneshot_exists") from None
        except OSError:
            raise OneShotRefused("oneshot_unwritable", EXIT_UNAVAILABLE) from None
        try:
            if ops.fchmod is not None:
                ops.fchmod(descriptor, mode)
            _write_all(ops, descriptor, data)
            ops.fsync(descriptor)
        except OSError:
            ops.close(descriptor)
            with contextlib.suppress(OSError):
                folder.unlink(name)
            raise OneShotRefused("oneshot_unwritable", EXIT_UNAVAILABLE) from None
        ops.close(descriptor)
        folder.sync()


def remove_oneshot(directory: Path, file_id: str, *, ops: SimpleNamespace | None = None) -> bool:
    ops = ops or default_file_ops()
    name = _oneshot_name(file_id)
    with _Dir(directory, ops) as folder:
        if ops.name == "nt":  # Windows test runs: a read-only file cannot be unlinked
            with contextlib.suppress(OSError):
                ops.chmod(str(Path(directory) / name), 0o600)
        try:
            folder.unlink(name)
        except FileNotFoundError:
            return False
        folder.sync()
    return True


def list_oneshots(
    directory: Path, *, ops: SimpleNamespace | None = None
) -> list[tuple[str, float]]:
    """``(file_id, mtime)`` of each ``<32 hex>.once`` entry (by name; nothing is opened)."""
    ops = ops or default_file_ops()
    found = []
    with _Dir(directory, ops) as folder:
        for name in folder.listdir():
            if not name.endswith(ONESHOT_SUFFIX) or not FILE_ID.fullmatch(name[:-5]):
                continue
            try:
                found.append((name[:-5], folder.lstat(name).st_mtime))
            except OSError:
                continue
    return sorted(found)


def sweep_written(
    directory: Path,
    acknowledged: Iterable[str],
    *,
    now: datetime,
    max_age: timedelta = ONESHOT_MAX_AGE,
    keep: Iterable[str] = (),
    ops: SimpleNamespace | None = None,
) -> tuple[int, int]:
    """Writer side: delete files that were acknowledged or are older than ``max_age``.

    ``keep`` names files a live command still refers to: they are not deleted by age (they are
    still deleted once acknowledged). Returns ``(removed, left)``. The dashboard runs it on
    ``keyin``; this worker on ``handoff``.
    """
    done = set(acknowledged)
    kept = set(keep)
    if max_age == timedelta.max:
        limit = float("-inf")
    else:
        limit = now.timestamp() - max_age.total_seconds()
    removed = left = 0
    for file_id, mtime in list_oneshots(directory, ops=ops):
        if file_id in done or (mtime < limit and file_id not in kept):
            removed += remove_oneshot(directory, file_id, ops=ops)
        else:
            left += 1
    return removed, left


def keyin_content(channel: str, key_text: str) -> bytes:
    """What the dashboard writes into ``keyin`` (CONT-09): format line, channel, typed key."""
    if channel not in KEYIN_CHANNELS:
        raise ValueError("unknown keyin channel")
    text = str(key_text).strip()
    if not text or len(text) > 200 or not text.isascii() or "\n" in text or "\r" in text:
        raise RecoveryKeyError("recovery_key_format")
    return f"{KEYIN_FORMAT} {channel}\n{text}\n".encode("ascii")


def parse_keyin(data: bytes, channel: str) -> str:
    try:
        lines = data.decode("ascii").split("\n")
    except UnicodeDecodeError:
        raise OneShotRefused("oneshot_malformed") from None
    if len(lines) < 2 or lines[0] != f"{KEYIN_FORMAT} {channel}":
        raise OneShotRefused("oneshot_channel")
    return lines[1]


def handoff_content(key_text: str) -> bytes:
    return f"{HANDOFF_FORMAT}\n{key_text}\n".encode("ascii")


def parse_handoff(data: bytes) -> str:
    """The key text of a hand-off file (for the dashboard's single ``no-store`` response)."""
    try:
        lines = data.decode("ascii").split("\n")
    except UnicodeDecodeError:
        raise OneShotRefused("oneshot_malformed") from None
    if len(lines) < 2 or lines[0] != HANDOFF_FORMAT:
        raise OneShotRefused("oneshot_malformed")
    decode_recovery_key(lines[1])  # refuses anything that is not a well-formed key
    return lines[1]


# --------------------------------------------------------------------------- recovery key text


def check_value(index: int, values: Sequence[int]) -> int:
    """Check character v1: Luhn mod 32 over ``[group index, 4 values]``."""
    factor, total = 2, 0
    for code in reversed([index, *values]):
        addend = factor * code
        factor = 1 if factor == 2 else 2
        total += addend // 32 + addend % 32
    return (32 - total % 32) % 32


def encode_recovery_key(raw: bytes) -> str:
    if not isinstance(raw, bytes) or len(raw) != KEY_BYTES:
        raise ValueError("a recovery key is 32 bytes")
    number = int.from_bytes(raw, "big") << 4
    values = [(number >> (5 * (KEY_SYMBOLS - 1 - i))) & 31 for i in range(KEY_SYMBOLS)]
    groups = []
    for group in range(KEY_GROUPS):
        part = values[group * GROUP_VALUES : (group + 1) * GROUP_VALUES]
        groups.append("".join(ALPHABET[v] for v in part) + ALPHABET[check_value(group, part)])
    return "-".join(groups)


def _normalise_key(text: str) -> str | None:
    if not isinstance(text, str) or len(text) > 200:
        return None
    clean = "".join(_ALIASES.get(char, char) for char in text.upper() if char not in " -\t")
    if len(clean) != KEY_GROUPS * (GROUP_VALUES + 1) or any(c not in _VALUES for c in clean):
        return None
    return clean


def recovery_key_groups(text: str) -> list[bool] | None:
    """Per group, whether its check character matches (for the retype form). ``None``: not a
    complete key of the right alphabet and length."""
    clean = _normalise_key(text)
    if clean is None:
        return None
    result = []
    for group in range(KEY_GROUPS):
        chunk = [_VALUES[c] for c in clean[group * 5 : group * 5 + 5]]
        result.append(check_value(group, chunk[:4]) == chunk[4])
    return result


def decode_recovery_key(text: str) -> bytes:
    clean = _normalise_key(text)
    if clean is None:
        raise RecoveryKeyError("recovery_key_format")
    number = 0
    for group in range(KEY_GROUPS):
        chunk = [_VALUES[c] for c in clean[group * 5 : group * 5 + 5]]
        if check_value(group, chunk[:4]) != chunk[4]:
            raise RecoveryKeyError("recovery_key_check")
        for value in chunk[:4]:
            number = (number << 5) | value
    if number & 0xF:
        raise RecoveryKeyError("recovery_key_format")
    return (number >> 4).to_bytes(KEY_BYTES, "big")


def recovery_keypair(raw: bytes) -> tuple[Any, bytes]:
    """``(X25519 private key, raw public key)`` derived from the recovery key (HKDF-SHA256)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    if not isinstance(raw, bytes) or len(raw) != KEY_BYTES:
        raise ValueError("a recovery key is 32 bytes")
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=RECOVERY_INFO).derive(raw)
    private = X25519PrivateKey.from_private_bytes(seed)
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return private, public


def fingerprint(public: bytes) -> str:
    return hashlib.sha256(FINGERPRINT_DOMAIN + public).hexdigest()[:32]


# --------------------------------------------------------------------------- recovery public keys


@dataclass(frozen=True)
class PublicKey:
    public: bytes = field(repr=False)
    fingerprint: str
    created_at: datetime


class RecoveryKeys:
    """The ``recovery`` volume: active and pending public keys (never the key itself)."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def _path(self, which: str) -> Path:
        return self.directory / (ACTIVE_FILE if which == "active" else PENDING_FILE)

    def read(self, which: str) -> PublicKey | None:
        path = self._path(which)
        try:
            if path.is_symlink():
                raise BackupJobError("recovery_key_unreadable")
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise BackupJobError("recovery_key_unreadable", EXIT_UNAVAILABLE) from None
        try:
            document = json.loads(raw[:4096].decode("ascii"))
            public = base64.b64decode(document["public_key"], validate=True)
            created = datetime.fromisoformat(document["created_at"])
            if (
                document.get("format") != PUBLIC_FORMAT
                or len(public) != 32
                or document.get("fingerprint") != fingerprint(public)
                or created.tzinfo is None
            ):
                raise ValueError("bad public key file")
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            raise BackupJobError("recovery_key_unreadable") from None
        return PublicKey(public, fingerprint(public), created)

    def write(self, which: str, public: bytes, created_at: datetime) -> PublicKey:
        document = {
            "format": PUBLIC_FORMAT,
            "public_key": base64.b64encode(public).decode(),
            "fingerprint": fingerprint(public),
            "created_at": created_at.astimezone(UTC).isoformat(),
        }
        _write_file(
            self._path(which), (json.dumps(document, sort_keys=True) + "\n").encode(), PUBLIC_MODE
        )
        return PublicKey(public, fingerprint(public), created_at)

    def remove(self, which: str) -> bool:
        try:
            self._path(which).unlink()
        except FileNotFoundError:
            return False
        return True

    def activate_pending(self) -> PublicKey:
        pending = self.read("pending")
        if pending is None:
            raise BackupJobError("pending_missing")
        active = self.write("active", pending.public, pending.created_at)
        self.remove("pending")
        return active

    def mark_reset(self, at: datetime) -> None:
        """Note that the keys were reset; the next confirmation takes a backup set (FIX-D)."""
        document = {"format": RESET_MARK_FORMAT, "reset_at": at.astimezone(UTC).isoformat()}
        _write_file(
            self.directory / RESET_MARK_FILE,
            (json.dumps(document, sort_keys=True) + "\n").encode(),
            PUBLIC_MODE,
        )

    def reset_marked(self) -> bool:
        """Whether a reset mark exists (its content is never trusted, only its presence)."""
        try:
            info = os.lstat(self.directory / RESET_MARK_FILE)
        except FileNotFoundError:
            return False
        except OSError:
            raise BackupJobError("recovery_key_unreadable", EXIT_UNAVAILABLE) from None
        return stat.S_ISREG(info.st_mode)

    def clear_reset_mark(self) -> bool:
        try:
            (self.directory / RESET_MARK_FILE).unlink()
        except FileNotFoundError:
            return False
        return True


def _write_file(path: Path, data: bytes, mode: int) -> None:
    """Replace ``path``: ``O_EXCL`` temporary file with ``mode``, ``fsync``, ``rename``."""
    path = Path(path)
    staging = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(staging, flags, mode)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, mode)
            os.write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if os.name == "nt" and path.exists():
            os.chmod(path, 0o600)  # Windows test runs: a read-only target cannot be replaced
        os.replace(staging, path)
    except OSError:
        staging.unlink(missing_ok=True)
        raise BackupJobError("file_unwritable", EXIT_UNAVAILABLE) from None


# --------------------------------------------------------------------------- key envelope


def _canonical(document: Any) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def envelope_aad(set_id: str, stores: Mapping[str, Any]) -> bytes:
    """Associated data of a set's envelope: its set ID and the digest of its database files."""
    return (
        SET_AAD_DOMAIN
        + str(uuid.UUID(set_id)).encode()
        + b"\x00"
        + hashlib.sha256(_canonical(stores)).digest()
    )


def _envelope_key(shared: bytes, ephemeral: bytes, recipient: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=ephemeral + recipient, info=ENVELOPE_INFO
    ).derive(shared)


def _check_members(members: Mapping[str, bytes]) -> None:
    unknown = set(members) - set(CORE_SECRETS)
    if unknown:
        raise BackupJobError("envelope_member_unknown")
    if set(members) != set(CORE_SECRETS):
        raise BackupJobError("envelope_member_missing")
    for name, value in members.items():
        if not isinstance(value, bytes) or not 0 < len(value) <= MAX_SECRET_BYTES:
            raise BackupJobError("envelope_member_invalid")
        if name in KEY_SIZES and len(value) != KEY_SIZES[name]:
            raise BackupJobError("envelope_member_invalid")


def seal_envelope(members: Mapping[str, bytes], recipient: bytes, aad: bytes) -> bytes:
    """Seal the six core secrets to the recovery public key ``recipient`` (M8)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _check_members(members)
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(recipient))
    key = _envelope_key(shared, ephemeral_public, recipient)
    nonce = secrets.token_bytes(12)
    header = _ENVELOPE_HEADER.pack(ENVELOPE_MAGIC, ENVELOPE_VERSION, ephemeral_public, nonce)
    body = _canonical(
        {
            "format": ENVELOPE_FORMAT,
            "recipient": fingerprint(recipient),
            "members": {name: base64.b64encode(members[name]).decode() for name in CORE_SECRETS},
        }
    )
    return header + AESGCM(key).encrypt(nonce, body, header + aad)


def open_envelope(data: bytes, recovery_raw: bytes, aad: bytes) -> dict[str, bytes]:
    """The six core secrets, or :class:`BackupJobError` (``envelope_unopenable``,
    ``envelope_member_unknown``, ``envelope_member_missing``, ``envelope_member_invalid``)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    size = _ENVELOPE_HEADER.size
    if not isinstance(data, bytes) or len(data) <= size + 16:
        raise BackupJobError("envelope_unopenable")
    magic, version, ephemeral, nonce = _ENVELOPE_HEADER.unpack(data[:size])
    if magic != ENVELOPE_MAGIC or version != ENVELOPE_VERSION:
        raise BackupJobError("envelope_unopenable")
    private, public = recovery_keypair(recovery_raw)
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral))
        body = AESGCM(_envelope_key(shared, ephemeral, public)).decrypt(
            nonce, data[size:], data[:size] + aad
        )
        document = json.loads(body.decode("ascii"))
    except (InvalidTag, ValueError, UnicodeDecodeError):
        raise BackupJobError("envelope_unopenable") from None
    if (
        not isinstance(document, dict)
        or document.get("format") != ENVELOPE_FORMAT
        or document.get("recipient") != fingerprint(public)
        or not isinstance(document.get("members"), dict)
    ):
        raise BackupJobError("envelope_unopenable")
    try:
        members = {
            str(name): base64.b64decode(value, validate=True)
            for name, value in document["members"].items()
        }
    except (ValueError, TypeError):
        raise BackupJobError("envelope_member_invalid") from None
    _check_members(members)
    return members


# --------------------------------------------------------------------------- core secrets


@dataclass(frozen=True)
class Layout:
    """Where the volumes are. :meth:`container` gives the CONTAINER_PLATFORM 2.4 mount points."""

    core: Path
    receiver: Path
    dashboard: Path
    recovery: Path
    handoff: Path
    keyin: Path
    ledger_dir: Path
    backups: Path
    backup_copy: Path | None = None
    migration_scratch: Path | None = None
    config_system: Path | None = None
    config_ui: Path | None = None
    passfile_root: Path | None = None
    health_secrets: Path | None = None
    worker_uid: int | None = WORKER_UID
    dashboard_uid: int | None = DASHBOARD_UID

    @classmethod
    def container(cls, environ: Mapping[str, str] | None = None) -> Layout:
        env = os.environ if environ is None else environ
        paths = {name: Path(value) for name, value in CONTAINER_PATHS.items()}

        def present(name: str) -> Path | None:
            return paths[name] if paths[name].is_dir() else None

        return cls(
            core=paths["core"],
            receiver=paths["receiver"],
            dashboard=paths["dashboard"],
            recovery=paths["recovery"],
            handoff=paths["handoff"],
            keyin=paths["keyin"],
            ledger_dir=Path(env.get("PHI_ASKME_LEDGER_DIR") or paths["ledger_dir"]),
            backups=paths["backups"],
            backup_copy=paths["backup_copy"] if env.get("PHI_BACKUP_COPY_ROOT") else None,
            migration_scratch=present("migration_scratch"),
            config_system=present("config_system"),
            config_ui=present("config_ui"),
            passfile_root=paths["passfile_root"],
            health_secrets=paths["health"],
        )

    @property
    def ledger_file(self) -> Path:
        return self.ledger_dir / "ledger"


def _read_secret_file(directory: Path, name: str, ops: SimpleNamespace) -> bytes:
    with _Dir(directory, ops) as folder:
        try:
            descriptor = folder.open(
                name, ops.O_RDONLY | ops.O_NOFOLLOW | ops.O_NONBLOCK | ops.O_BINARY
            )
        except FileNotFoundError:
            raise BackupJobError("core_secret_missing") from None
        except OSError:
            raise BackupJobError("core_secret_unreadable") from None
        try:
            info = ops.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_SECRET_BYTES:
                raise BackupJobError("core_secret_unreadable")
            data = _read_capped(ops, descriptor, MAX_SECRET_BYTES)
        finally:
            ops.close(descriptor)
    if name in KEY_SIZES and len(data) != KEY_SIZES[name]:
        raise BackupJobError("core_secret_invalid")
    return data


def read_core(
    layout: Layout, names: Sequence[str] = CORE_SECRETS, ops: SimpleNamespace | None = None
) -> dict[str, bytes]:
    ops = ops or default_file_ops()
    return {name: _read_secret_file(layout.core, name, ops) for name in names}


def write_secret(
    directory: Path, name: str, data: bytes, *, ops: SimpleNamespace | None = None
) -> None:
    """Replace ``directory/name``: ``O_EXCL`` temporary file 0440, ``fsync``, ``rename``."""
    ops = ops or default_file_ops()
    staging = f".{name}.{secrets.token_hex(6)}.tmp"
    flags = ops.O_WRONLY | ops.O_CREAT | ops.O_EXCL | ops.O_NOFOLLOW | ops.O_BINARY
    with _Dir(directory, ops) as folder:
        try:
            descriptor = folder.open(staging, flags, SECRET_MODE)
            try:
                if ops.fchmod is not None:
                    ops.fchmod(descriptor, SECRET_MODE)
                _write_all(ops, descriptor, data)
                ops.fsync(descriptor)
            finally:
                ops.close(descriptor)
            if ops.name == "nt":
                with contextlib.suppress(OSError):
                    ops.chmod(str(Path(directory) / name), 0o600)
            folder.replace(staging, name)
            folder.sync()
        except OSError:
            with contextlib.suppress(OSError):
                folder.unlink(staging)
            raise BackupJobError("secret_unwritable", EXIT_UNAVAILABLE) from None


def own_core_files(layout: Layout, *, ops: SimpleNamespace | None = None) -> int:
    """N-1: rewrite every core file this worker does not own (or not 0440) as its own.

    ``init`` (10005) creates missing core files through its group; this worker (10004) is the
    single writer afterwards. Returns the number rewritten. A missing core file raises
    ``core_secret_missing``, so the worker stays unhealthy.
    """
    ops = ops or default_file_ops()
    rewritten = 0
    for name in CORE_SECRETS:
        with _Dir(layout.core, ops) as folder:
            try:
                info = folder.lstat(name)
            except FileNotFoundError:
                raise BackupJobError("core_secret_missing") from None
        if not stat.S_ISREG(info.st_mode):
            raise BackupJobError("core_secret_unreadable")
        owned = layout.worker_uid is None or info.st_uid == layout.worker_uid
        mode_ok = ops.name == "nt" or stat.S_IMODE(info.st_mode) == SECRET_MODE
        if owned and mode_ok:
            continue
        write_secret(layout.core, name, _read_secret_file(layout.core, name, ops), ops=ops)
        rewritten += 1
    return rewritten


def _digest_or_none(directory: Path, name: str, ops: SimpleNamespace) -> str | None:
    try:
        return hashlib.sha256(_read_secret_file(directory, name, ops)).hexdigest()
    except BackupJobError:
        return None


def propagate(layout: Layout, *, ops: SimpleNamespace | None = None) -> int:
    """H-1/M-6: copy the core secrets the receiver and the dashboard need into their volumes.

    Writes only files whose content differs. Returns the number written.
    """
    ops = ops or default_file_ops()
    core = read_core(layout, ops=ops)
    written = 0
    for directory, names in (
        (layout.receiver, RECEIVER_SECRETS),
        (layout.dashboard, DASHBOARD_SECRETS),
    ):
        for name in names:
            if _digest_or_none(directory, name, ops) != hashlib.sha256(core[name]).hexdigest():
                write_secret(directory, name, core[name], ops=ops)
                written += 1
    return written


def seed_secrets(layout: Layout, *, ops: SimpleNamespace | None = None) -> dict[str, int]:
    """The ``health-worker`` start hook: own the core files, then seed the consumer volumes."""
    return {"rewritten": own_core_files(layout, ops=ops), "written": propagate(layout, ops=ops)}


def secret_digests(
    directory: Path, names: Sequence[str], ops: SimpleNamespace | None = None
) -> dict[str, str | None]:
    """SHA-256 per secret file (for parity checks); ``None`` where missing."""
    ops = ops or default_file_ops()
    return {name: _digest_or_none(directory, name, ops) for name in names}


def replace_core(
    layout: Layout, members: Mapping[str, bytes], *, ops: SimpleNamespace | None = None
) -> int:
    """Write recovered core secrets (only those that differ) and propagate them."""
    ops = ops or default_file_ops()
    _check_members(members)
    written = 0
    for name in CORE_SECRETS:
        if _digest_or_none(layout.core, name, ops) != hashlib.sha256(members[name]).hexdigest():
            write_secret(layout.core, name, members[name], ops=ops)
            written += 1
    return written + propagate(layout, ops=ops)


# --------------------------------------------------------------------------- host paths (M3)


@dataclass(frozen=True)
class HostPaths:
    """Host path strings Compose passes in (2.4 M3). Never opened; only compared."""

    backup_root: str | None
    backup_copy_root: str | None
    checkout: str | None
    userprofile: str | None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> HostPaths:
        env = os.environ if environ is None else environ
        return cls(
            env.get("PHI_BACKUP_ROOT") or None,
            env.get("PHI_BACKUP_COPY_ROOT") or None,
            env.get("PHI_CHECKOUT") or None,
            env.get("PHI_USERPROFILE") or env.get("USERPROFILE") or None,
        )


def validate_host_root(value: str | None, *, checkout: str | None, userprofile: str | None) -> None:
    """M3 (2.4): ``home_layout.check_backup_root`` (inside the checkout, under
    ``%USERPROFILE%\\OneDrive*``, a cloud-sync folder name), as :class:`BackupJobError`."""
    from . import home_layout

    try:
        home_layout.check_backup_root(value or "", checkout=checkout, userprofile=userprofile)
    except home_layout.HomeLayoutError as refused:
        raise BackupJobError(refused.code) from None


def check_host_paths(host: HostPaths | None, *, copy: bool = False) -> None:
    if host is None:
        return
    validate_host_root(host.backup_root, checkout=host.checkout, userprofile=host.userprofile)
    if copy:
        validate_host_root(
            host.backup_copy_root, checkout=host.checkout, userprofile=host.userprofile
        )


# --------------------------------------------------------------------------- database logins


@dataclass(frozen=True)
class Endpoint:
    """One database login. In container mode the host, port and database are constants (M2)."""

    host: str
    port: int
    database: str
    user: str
    password_file: Path = field(repr=False)

    def with_database(self, database: str) -> Endpoint:
        return Endpoint(self.host, self.port, database, self.user, self.password_file)

    def tcp(self, passfile_root: Path | None) -> Any:
        from ..localdb import maintenance

        return maintenance.TcpLogin(
            self.host, self.port, self.user, self.password_file, passfile_root
        )


def connect_endpoint(endpoint: Endpoint, autocommit: bool = True) -> Any:
    """A psycopg connection with ``require_auth=scram-sha-256`` (4.11 M2)."""
    import psycopg

    from ..localdb import maintenance

    return psycopg.connect(
        host=endpoint.host,
        port=endpoint.port,
        dbname=endpoint.database,
        user=endpoint.user,
        password=maintenance.read_password_file(endpoint.password_file),
        require_auth="scram-sha-256",
        sslmode="disable",
        gssencmode="disable",
        connect_timeout=10,
        application_name="phi-backup",
        autocommit=autocommit,
    )


class ServiceRefused(BackupJobError):
    """A service command could not be queued (``rate_limited`` or ``not_permitted``)."""


class OpsControl:
    """``phi_ops`` as ``phi_ops_health``: one-shot acknowledgements and service commands."""

    def __init__(
        self,
        connect: Callable[[], Any],
        *,
        sleep: Callable[[float], None] = _time.sleep,
        clock: Callable[[], float] = _time.monotonic,
    ) -> None:
        self._connect = connect
        self._sleep = sleep
        self._clock = clock

    def ack(self, channel: str, file_id: str, code: str) -> bool:
        from . import ops_store

        with self._connect() as conn:
            return ops_store.ack_oneshot(conn, channel, file_id, code)

    def acknowledged(self, channel: str) -> set[str]:
        with self._connect() as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT file_id FROM ops.oneshot_ack WHERE channel = %s", (channel,)
                )
            }

    def reject_pending(self, kinds: Sequence[str], code: str) -> int:
        """Decide the undecided, unexpired ``health`` commands of ``kinds`` as ``rejected``.

        Uses the claim columns ``phi_ops_health`` may update, with ``SKIP LOCKED`` like the
        worker's sweep, so a command the worker is deciding right now is left to it. The
        ``claimed_by`` is a fresh id: the job child is not the worker instance.
        """
        with self._connect() as conn:
            result = conn.execute(
                "WITH due AS (SELECT id FROM ops.job_command WHERE worker = 'health' "
                "AND kind = ANY(%(kinds)s) AND claimed_at IS NULL AND expires_at > now() "
                "FOR UPDATE SKIP LOCKED) "
                "UPDATE ops.job_command AS c SET claimed_at = now(), claimed_by = %(me)s, "
                "outcome = 'rejected', outcome_code = %(code)s FROM due WHERE c.id = due.id",
                {"kinds": list(kinds), "me": uuid.uuid4(), "code": code},
            )
            return int(result.rowcount)

    def service(
        self, service: str, action: str, *, wait_seconds: float = SERVICE_RATE_WAIT_SECONDS
    ) -> None:
        """Queue a service command; waits out the 60-second per-service rate limit."""
        import psycopg

        from . import ops_store

        deadline = self._clock() + wait_seconds
        while True:
            try:
                with self._connect() as conn:
                    ops_store.queue_service_command(conn, service, action, source="worker")
                return
            except ops_store.RateLimited:
                if self._clock() >= deadline:
                    raise ServiceRefused("rate_limited", EXIT_PARTIAL) from None
                self._sleep(5.0)
            except psycopg.errors.InsufficientPrivilege:
                raise ServiceRefused("not_permitted", EXIT_PARTIAL) from None


# --------------------------------------------------------------------------- runtime


def _no_log(code: str, counts: Mapping[str, int] | None = None, level: str = "info") -> None:
    return None


def _no_progress(**_: Any) -> None:
    return None


@dataclass
class Runtime:
    """Everything a job here needs. :meth:`container` builds the ``health-worker`` one."""

    layout: Layout
    stores: Mapping[str, Endpoint]
    drill: Endpoint | None = None
    control: Any = None
    host: HostPaths | None = None
    data_class: str = "real"
    app_role: str = APP_ROLE
    connect: Callable[[Endpoint, bool], Any] = connect_endpoint
    popen: Any = subprocess.Popen
    exec_prefix: tuple[str, ...] = ()
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = _time.sleep
    monotonic: Callable[[], float] = _time.monotonic
    log: Callable[..., None] = _no_log
    progress: Callable[..., None] = _no_progress
    on_step: Callable[[str], None] | None = None
    ops: SimpleNamespace | None = None
    door_wait_seconds: float = DOOR_WAIT_SECONDS
    service_wait_seconds: float = SERVICE_RATE_WAIT_SECONDS

    @classmethod
    def container(cls, environ: Mapping[str, str] | None = None) -> Runtime:
        env = os.environ if environ is None else environ
        layout = Layout.container(env)

        def password(name: str) -> Path:
            found = secret_file(name, env)
            if found is not None:
                return found
            return (layout.health_secrets or Path(CONTAINER_PATHS["health"])) / name

        stores = {
            store: Endpoint(
                DATABASE_HOST,
                DATABASE_PORT,
                DATABASES[store],
                MIGRATORS[store],
                password(PASSWORD_SECRETS[store]),
            )
            for store in STORE_ORDER
        }
        drill = Endpoint(
            DRILL_HOST, DATABASE_PORT, "postgres", DRILL_ADMIN, password(DRILL_PASSWORD_SECRET)
        )
        from . import ops_store

        control = None
        target = None
        if env.get(ops_store.ENV_HOST):  # a job child: the worker passed its target
            target = ops_store.OpsTarget.from_env(env)
        else:  # the worker process itself (start hooks and counter sources)
            fallback = ops_store.OpsTarget.container(ops_store.HEALTH_WORKER_ROLE)
            if fallback.password_file.is_file():
                target = fallback
        if target is not None:
            control = OpsControl(lambda: ops_store.connect(target, "phi-backup-jobs"))
        return cls(
            layout=layout,
            stores=stores,
            drill=drill,
            control=control,
            host=HostPaths.from_env(env),
            data_class=env.get("PHI_DATA_CLASS") or "real",
        )

    def step(self, code: str) -> None:
        index = RESTORE_STEPS.index(code) + 1 if code in RESTORE_STEPS else 0
        self.progress(phase=code, step=index, steps=len(RESTORE_STEPS))
        self.log(code, {"step": index})
        if self.on_step is not None:
            self.on_step(code)

    def require_control(self) -> Any:
        if self.control is None:
            raise BackupJobError("ops_unavailable", EXIT_UNAVAILABLE)
        return self.control

    def services(self, commands: Sequence[tuple[str, str]]) -> list[str]:
        """Queue service commands; a refusal is logged (warn) and returned, never raised."""
        refused = []
        for service, action in commands:
            if self.control is None:
                refused.append(f"service.{action}_unavailable")
                continue
            try:
                self.control.service(service, action, wait_seconds=self.service_wait_seconds)
            except ServiceRefused as exc:
                code = f"service.{action}_{exc.code}"
                refused.append(code)
                self.log(code, None, "warn")
        return refused


# --------------------------------------------------------------------------- backup sets

_SET_PART = None


def _set_part_pattern() -> re.Pattern[str]:
    global _SET_PART
    if _SET_PART is None:
        from ..localdb import maintenance

        _SET_PART = re.compile(
            rf"(?P<prefix>{maintenance.KIND_PREFIX_PATTERN})?(?P<part>set|keys|config)"
            r"-(?P<stamp>\d{8}T\d{6}Z)\.(?P<ext>manifest\.json|env\.enc|json\.enc)"
        )
    return _SET_PART


_PART_EXT = {"set": "manifest.json", "keys": "env.enc", "config": "json.enc"}


@dataclass(frozen=True)
class SetRef:
    kind: str
    stamp: datetime
    root: Path

    @property
    def prefix(self) -> str:
        from ..localdb import maintenance

        return maintenance.KIND_PREFIX[self.kind]

    def part(self, part: str) -> Path:
        from ..localdb import maintenance

        return self.root / (
            f"{self.prefix}{part}-{maintenance.stamp_text(self.stamp)}.{_PART_EXT[part]}"
        )

    @property
    def manifest(self) -> Path:
        return self.part("set")

    @property
    def stamp_param(self) -> int:
        return int(self.stamp.strftime("%Y%m%d%H%M%S"))


def parse_set_part(path: Path) -> tuple[str, str, datetime] | None:
    """``(kind, part, stamp)`` of a set companion file name, or ``None``."""
    from ..localdb import maintenance

    match = _set_part_pattern().fullmatch(Path(path).name)
    if match is None or _PART_EXT[match["part"]] != match["ext"]:
        return None
    kind = {prefix: kind for kind, prefix in maintenance.KIND_PREFIX.items()}[match["prefix"] or ""]
    stamp = datetime.strptime(match["stamp"], maintenance.STAMP_FORMAT).replace(tzinfo=UTC)
    return kind, match["part"], stamp


def list_sets(root: Path) -> list[SetRef]:
    """Complete sets (a set manifest is present), newest first."""
    found = []
    try:
        entries = list(Path(root).iterdir())
    except OSError:
        return []
    for entry in entries:
        parsed = parse_set_part(entry)
        if parsed and parsed[1] == "set" and entry.is_file() and not entry.is_symlink():
            found.append(SetRef(parsed[0], parsed[2], Path(root)))
    return sorted(found, key=lambda ref: (ref.stamp, ref.kind), reverse=True)


def choose_set(root: Path, *, kind: str | None = None, stamp: int | None = None) -> SetRef:
    sets = list_sets(root)
    if stamp is not None:
        sets = [ref for ref in sets if ref.stamp_param == stamp]
    if kind is not None:
        sets = [ref for ref in sets if ref.kind == kind]
    if not sets:
        raise BackupJobError("set_missing")
    return sets[0]


def _read_document(path: Path, cap: int = MAX_SET_MANIFEST_BYTES) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(cap + 1)
    except OSError:
        raise BackupJobError("set_unverified") from None
    try:
        document = json.loads(raw.decode("utf-8")) if len(raw) <= cap else None
    except (UnicodeDecodeError, ValueError):
        document = None
    if not isinstance(document, dict):
        raise BackupJobError("set_unverified")
    return document


def _file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@dataclass
class VerifiedSet:
    ref: SetRef
    document: dict[str, Any]
    manifests: dict[str, dict[str, Any]]

    @property
    def set_id(self) -> str:
        return str(self.document["set_id"])

    def path(self, store: str) -> Path:
        return self.ref.root / self.document["stores"][store]["file"]


def open_set_manifest(ref: SetRef, backup_key: bytes) -> dict[str, Any]:
    """The set manifest, authenticated with ``backup-key`` (``set_unverified`` otherwise)."""
    from ..localdb import maintenance

    document = _read_document(ref.manifest)
    mac = document.get("mac")
    if not isinstance(mac, str) or not hmac.compare_digest(
        maintenance.manifest_mac(backup_key, document), mac
    ):
        raise BackupJobError("set_unverified")
    if document.get("format") != SET_FORMAT or document.get("kind") != ref.kind:
        raise BackupJobError("set_unverified")
    try:
        uuid.UUID(str(document.get("set_id")))
    except ValueError:
        raise BackupJobError("set_unverified") from None
    if not isinstance(document.get("stores"), dict) or "health" not in document["stores"]:
        raise BackupJobError("set_unverified")
    return document


def _store_file(ref: SetRef, store: str, facts: Any) -> Path:
    from ..localdb import maintenance

    if not isinstance(facts, dict) or not isinstance(facts.get("file"), str):
        raise BackupJobError("set_unverified")
    path = ref.root / facts["file"]
    parsed = maintenance.parse_backup_name(path)
    if (
        parsed is None
        or parsed.store != store
        or parsed.kind != ref.kind
        or parsed.stamp != ref.stamp
    ):
        raise BackupJobError("set_unverified")
    return path


def open_set(ref: SetRef, backup_key: bytes, *, full: bool = True) -> VerifiedSet:
    """Authenticate a whole set offline (7.2 step 1; L5): the set manifest, each store file and
    manifest (every chunk when ``full``), the set ID in each signed manifest, the envelope and
    configuration digests."""
    from ..localdb import maintenance

    document = open_set_manifest(ref, backup_key)
    manifests = {}
    for store, facts in document["stores"].items():
        if store not in STORE_ORDER:
            raise BackupJobError("set_unverified")
        path = _store_file(ref, store, facts)
        try:
            if full:
                manifest = maintenance.verify_backup(path, backup_key)
            else:
                manifest = maintenance.open_manifest(backup_key, maintenance.manifest_path(path))
        except maintenance.BackupFormatError:
            raise BackupJobError("set_unverified") from None
        if manifest.get("set_id") != document["set_id"]:
            raise BackupJobError("set_id_mismatch")
        if manifest.get("sha256") != facts.get("sha256") or manifest.get("file") != path.name:
            raise BackupJobError("set_unverified")
        manifests[store] = manifest
    if full:
        for part in ("envelope", "config"):
            facts = document.get(part)
            if facts is None:
                continue
            path = ref.root / str(facts.get("file"))
            if parse_set_part(path) is None or not path.is_file():
                raise BackupJobError("set_unverified")
            digest, size = _file_sha256(path)
            if digest != facts.get("sha256") or size != facts.get("size"):
                raise BackupJobError("set_unverified")
    return VerifiedSet(ref, document, manifests)


def _write_new(path: Path, data: bytes) -> None:
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    staging = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        descriptor = os.open(staging, flags, 0o600)
        try:
            os.write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if path.exists():
            raise BackupJobError("set_exists")
        os.rename(staging, path)
    except OSError:
        raise BackupJobError("file_unwritable", EXIT_UNAVAILABLE) from None
    finally:
        staging.unlink(missing_ok=True)


def _config_archive(rt: Runtime, ref: SetRef, backup_key: bytes) -> dict[str, Any] | None:
    from ..localdb import maintenance

    sources = [
        (label, folder)
        for label, folder in (
            ("config-system", rt.layout.config_system),
            ("config-ui", rt.layout.config_ui),
        )
        if folder is not None
    ]
    if not sources:
        return None
    files: dict[str, str] = {}
    for label, folder in sources:
        for entry in sorted(Path(folder).iterdir()):
            if entry.is_symlink() or not entry.is_file() or entry.name.startswith("."):
                continue
            if len(files) >= CONFIG_ARCHIVE_MAX_FILES:
                raise BackupJobError("config_too_large")
            data = entry.read_bytes()
            if len(data) > MAX_CONFIG_FILE_BYTES:
                raise BackupJobError("config_too_large")
            files[f"{label}/{entry.name}"] = base64.b64encode(data).decode()
    path = ref.part("config")
    if path.exists():
        raise BackupJobError("set_exists")
    sink = io.BytesIO()
    encryptor = maintenance.StreamEncryptor(backup_key, sink)
    encryptor.write(_canonical({"format": CONFIG_FORMAT, "files": files}))
    digest, size = encryptor.finish()
    _write_new(path, sink.getvalue())
    return {"file": path.name, "sha256": digest, "size": size, "entries": len(files)}


def open_config_archive(path: Path, backup_key: bytes) -> dict[str, bytes]:
    from ..localdb import maintenance

    with open(path, "rb") as handle:
        plaintext = b"".join(maintenance.decrypt_chunks(backup_key, handle))
    document = json.loads(plaintext)
    if document.get("format") != CONFIG_FORMAT:
        raise BackupJobError("set_unverified")
    return {name: base64.b64decode(value) for name, value in document["files"].items()}


def _ledger_snapshot_callable(
    rt: Runtime, store_key: bytes, backup_key: bytes
) -> Callable[[], Any]:
    """The Ask me ledger snapshot for the ``phi_local`` dump (7.5). ``missing_ok`` only when no
    ledger can exist yet: a store before 0013, or one that never held a conversation while no
    other set in the folder records a ledger entry."""
    from ..askme import ledger as askme_ledger

    missing_ok = False
    endpoint = rt.stores["health"]
    with rt.connect(endpoint, True) as conn:
        version = conn.execute(
            "SELECT coalesce(max(version), 0) FROM health.schema_migrations"
        ).fetchone()[0]
        if version < 13:
            missing_ok = True
        else:
            held = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM health.askme_conversation)"
            ).fetchone()[0]
            missing_ok = not held and not _any_set_has_ledger(rt.layout.backups, backup_key)
    path = rt.layout.ledger_file
    return lambda: askme_ledger.snapshot(path, [store_key], missing_ok=missing_ok)


def _any_set_has_ledger(root: Path, backup_key: bytes) -> bool:
    from ..localdb import maintenance

    for item in maintenance.list_backups(root):
        if item.store != "health":
            continue
        try:
            manifest = maintenance.open_manifest(backup_key, item.manifest)
        except maintenance.BackupFormatError:
            return True  # unknown: assume it might, so a missing ledger is refused
        facts = manifest.get("askme_ledger")
        if isinstance(facts, dict) and facts.get("count") != 0:
            return True
    return False


@dataclass(frozen=True)
class SetResult:
    ref: SetRef
    set_id: str
    files: tuple[Path, ...]
    envelope: bool
    ledger_count: int | None
    bytes: int


def take_backup_set(
    rt: Runtime, kind: str, *, core_override: Mapping[str, bytes] | None = None
) -> SetResult:
    """Dump the three stores, the configuration and the key envelope into one set (7.1).

    ``kind``: ``scheduled``, ``manual``, ``pre-update`` (``init``, 5.1 step 5) or
    ``pre-migration``. On any failure every file of the set is removed; nothing half-written
    is ever picked by a restore, because the set manifest is written last.
    """
    from ..localdb import maintenance

    if kind not in maintenance.KIND_PREFIX:
        raise ValueError("unknown backup kind")
    check_host_paths(rt.host)
    root = Path(rt.layout.backups)
    if not root.is_dir() or root.is_symlink():
        raise BackupJobError("backup_root_unavailable", EXIT_UNAVAILABLE)
    ops = rt.ops or default_file_ops()
    core = {**read_core(rt.layout, ops=ops), **(core_override or {})}
    backup_key, store_key = core["backup-key"], core["store-key"]
    stamp = rt.clock().astimezone(UTC).replace(microsecond=0)
    ref = SetRef(kind, stamp, root)
    if ref.manifest.exists() or any(
        i.stamp == stamp and i.kind == kind for i in maintenance.list_backups(root)
    ):
        raise BackupJobError("set_exists", EXIT_UNAVAILABLE)
    set_id = str(uuid.uuid4())
    written: list[Path] = []
    stores: dict[str, Any] = {}
    total = 0
    ledger_count = None
    try:
        snapshot = _ledger_snapshot_callable(rt, store_key, backup_key)
        for store in STORE_ORDER:
            endpoint = rt.stores[store]
            source = maintenance.DumpSource(
                store,
                endpoint.database,
                lambda e=endpoint: rt.connect(e, False),
                rt.exec_prefix,
                tcp=endpoint.tcp(rt.layout.passfile_root),
            )
            result = maintenance.backup_database(
                source,
                backup_key=backup_key,
                root=root,
                kind=kind,
                stamp=stamp,
                popen=rt.popen,
                set_id=set_id,
                askme_ledger_snapshot=snapshot if store == "health" else None,
            )
            written += [result.path, maintenance.manifest_path(result.path)]
            manifest_digest, _ = _file_sha256(maintenance.manifest_path(result.path))
            stores[store] = {
                "file": result.path.name,
                "sha256": result.manifest["sha256"],
                "size": result.manifest["size"],
                "manifest_sha256": manifest_digest,
            }
            total += result.manifest["size"]
            if store == "health":
                facts = result.manifest.get("askme_ledger")
                ledger_count = facts.get("count") if isinstance(facts, dict) else None
            rt.log("backup.database_done", {"databases": 1, "bytes": result.manifest["size"]})
        config = _config_archive(rt, ref, backup_key)
        if config is not None:
            written.append(ref.root / config["file"])
        active = RecoveryKeys(rt.layout.recovery).read("active")
        envelope = None
        if active is not None:
            sealed = seal_envelope(core, active.public, envelope_aad(set_id, stores))
            path = ref.part("keys")
            _write_new(path, sealed)
            written.append(path)
            envelope = {
                "file": path.name,
                "sha256": hashlib.sha256(sealed).hexdigest(),
                "size": len(sealed),
                "recipient": active.fingerprint,
            }
        else:
            rt.log("backup.envelope_absent", None, "warn")
        document = maintenance.seal_manifest(
            backup_key,
            {
                "format": SET_FORMAT,
                "set_id": set_id,
                "kind": kind,
                "created_at": stamp.isoformat().replace("+00:00", "Z"),
                "data_class": rt.data_class,
                "stores": stores,
                "config": config,
                "envelope": envelope,
                "askme_ledger_count": ledger_count,
            },
        )
        _write_new(ref.manifest, (json.dumps(document, indent=2) + "\n").encode("utf-8"))
        written.append(ref.manifest)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return SetResult(ref, set_id, tuple(written), envelope is not None, ledger_count, total)


def newest_set_age(root: Path, now: datetime) -> timedelta | None:
    """Age of the newest complete set (``init`` skips a pre-update set under 60 minutes)."""
    sets = list_sets(root)
    return None if not sets else now - sets[0].stamp


def prune_sets(root: Path) -> tuple[int, int]:
    """Retention (7.1): 7 daily and 4 weekly ``scheduled`` sets; other kinds are kept.

    Deletes the store files ``maintenance.retention_plan`` drops and the companions (envelope,
    configuration, set manifest) of every scheduled stamp no store file keeps. Only names of
    the set formats match, so ``legacy-profile-*`` files are never touched (L4).
    """
    from ..localdb import maintenance

    files = maintenance.list_backups(root)
    keep, delete = maintenance.retention_plan(files)
    kept = {item.stamp for item in keep}
    gone = {item.stamp for item in delete} - kept
    deleted, _failed = maintenance.delete_backups(delete)
    files_deleted = deleted * 2
    for entry in list(Path(root).iterdir()):
        parsed = parse_set_part(entry)
        if parsed and parsed[0] == "scheduled" and parsed[2] in gone:
            with contextlib.suppress(OSError):
                entry.unlink()
                files_deleted += 1
    return len(gone), files_deleted


# --------------------------------------------------------------------------- ledger sources


def _ledger_others(
    rt: Runtime,
    chosen: SetRef,
    keys_for: Callable[[SetRef], tuple[bytes, tuple[bytes, ...]] | None],
) -> tuple[tuple[Any, ...], int]:
    """Readings of the ledger copy of every other set this restore can open (M-5); sets it
    cannot open are counted. A set without a copy adds nothing and is not counted."""
    from ..localdb import maintenance

    readings = []
    skipped = 0
    for ref in list_sets(chosen.root):
        if ref == chosen:
            continue
        opened = keys_for(ref)
        if opened is None:
            skipped += 1
            continue
        backup_key, root_keys = opened
        try:
            document = open_set_manifest(ref, backup_key)
            path = _store_file(ref, "health", document["stores"]["health"])
            manifest = maintenance.open_manifest(backup_key, maintenance.manifest_path(path))
        except (BackupJobError, maintenance.BackupFormatError):
            skipped += 1
            continue
        if manifest.get("set_id") != document["set_id"]:
            skipped += 1
            continue
        reading = maintenance.askme_ledger_copy(manifest, backup_key, root_keys)
        if reading.status != "absent":
            readings.append(reading)
    return tuple(readings), skipped


# --------------------------------------------------------------------------- drill (7.2)


def _ensure_drill_roles(conn: Any) -> None:
    from psycopg import sql

    for role in DRILL_ROLES:
        exists = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
        ).fetchone()[0]
        if not exists:
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))


def _drop_drill_databases(conn: Any) -> None:
    from psycopg import sql

    for database in DRILL_DATABASES.values():
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database))
        )


def run_drill(rt: Runtime, ref: SetRef | None = None) -> dict[str, Any]:
    """The restore drill against the second server ``pg-drill`` (7.2).

    Returns ``{"codes": [...], "counts": {...}}``; an empty ``codes`` list means it passed.
    Scratch databases are dropped in ``finally``.
    """
    from psycopg import sql

    from ..localdb import maintenance

    if rt.drill is None:
        raise BackupJobError("drill_unavailable", EXIT_UNAVAILABLE)
    if (rt.drill.host, rt.drill.port) == (rt.stores["health"].host, rt.stores["health"].port):
        raise BackupJobError("drill_server_is_live")
    ops = rt.ops or default_file_ops()
    core = read_core(rt.layout, ("store-key", "backup-key"), ops=ops)
    backup_key, store_key = core["backup-key"], core["store-key"]
    ref = ref or choose_set(rt.layout.backups)
    verified = open_set(ref, backup_key)
    codes: list[str] = []
    counts = {"databases": 0, "tables": 0, "rows": 0}

    def keys_for(other: SetRef) -> tuple[bytes, tuple[bytes, ...]] | None:
        try:
            open_set_manifest(other, backup_key)
        except BackupJobError:
            return None
        return backup_key, (store_key,)

    others, skipped = _ledger_others(rt, ref, keys_for)
    counts["skipped_sets"] = skipped
    try:
        admin = rt.connect(rt.drill, True)
    except Exception:  # noqa: BLE001 - psycopg errors; no server text is kept
        raise BackupJobError("drill_unavailable", EXIT_UNAVAILABLE) from None
    with admin:
        live = admin.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)", (DATABASES["health"],)
        ).fetchone()[0]
        if live:
            raise BackupJobError("drill_server_is_live")
        _ensure_drill_roles(admin)
        try:
            _drop_drill_databases(admin)
            for store in verified.document["stores"]:
                database = DRILL_DATABASES[store]
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
                admin.execute(
                    sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
                        sql.Identifier(database)
                    )
                )
            for store in sorted(verified.document["stores"], key=STORE_ORDER.index):
                database = DRILL_DATABASES[store]
                target = rt.drill.with_database(database)
                askme = None
                if store == "health":
                    askme = maintenance.AskMeRestore(
                        connect=lambda t=target: rt.connect(t, True),
                        root_keys=(store_key,),
                        live=rt.layout.ledger_file,
                        others=others,
                        live_must_exist=False,
                        skipped_sets=skipped,
                    )
                    copy = maintenance.askme_ledger_copy(
                        verified.manifests["health"], backup_key, [store_key]
                    )
                    if copy.status not in ("ok", "absent"):
                        codes.append(f"ledger_copy_{copy.status}")
                expected = maintenance.restore_backup(
                    verified.path(store),
                    backup_key,
                    exec_prefix=rt.exec_prefix,
                    database=database,
                    popen=rt.popen,
                    askme=askme,
                    tcp=rt.drill.tcp(rt.layout.passfile_root),
                )
                with rt.connect(target, True) as conn:
                    maintenance.check_restored(
                        conn, expected, root_key=store_key if store == "health" else None
                    )
                tables = expected.get("tables") or {}
                counts["databases"] += 1
                counts["tables"] += len(tables)
                counts["rows"] += sum(tables.values())
                applied = expected.get("askme_ledger_applied")
                if isinstance(applied, dict):
                    counts["conversations_deleted"] = applied["conversations_deleted"]
                    if applied["delete_all"]:
                        codes.append("ledger_delete_all")
                rt.log("drill.database_checked", {"databases": 1, "tables": len(tables)})
        except maintenance.MaintenanceError:
            codes.append("drill_check_failed")
        finally:
            with contextlib.suppress(Exception):
                _drop_drill_databases(admin)
    envelope = verified.document.get("envelope")
    active = RecoveryKeys(rt.layout.recovery).read("active")
    if envelope is None:
        codes.append("envelope_absent")
    elif active is None:
        codes.append("recovery_key_missing")
    elif envelope.get("recipient") != active.fingerprint:
        codes.append("envelope_recipient_stale")
    return {"codes": codes, "counts": counts, "set_id": verified.set_id}


# --------------------------------------------------------------------------- restore (7.3)


def _consume_keyin(rt: Runtime, channel: str, file_id: str) -> str:
    control = rt.require_control()
    data = consume_oneshot(
        rt.layout.keyin,
        file_id,
        channel,
        expected_uid=rt.layout.dashboard_uid,
        ack=control.ack,
        ops=rt.ops,
    )
    return parse_keyin(data, channel)


def close_door(rt: Runtime) -> int:
    """7.3 step 4.1: revoke ``CONNECT`` from PUBLIC and ``phi_app``, end its sessions."""
    from psycopg import sql

    endpoint = rt.stores["health"]
    with rt.connect(endpoint, True) as conn:
        conn.execute(
            sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC, {}").format(
                sql.Identifier(endpoint.database), sql.Identifier(rt.app_role)
            )
        )
        rt.services([("receiver", "pause_uploads"), ("dashboard", "restart")])
        deadline = rt.monotonic() + rt.door_wait_seconds
        terminated = 0
        while True:
            rows = conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity"
                " WHERE usename = %s AND pid <> pg_backend_pid()",
                (rt.app_role,),
            ).fetchall()
            terminated += sum(1 for row in rows if row[0])
            left = conn.execute(
                "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE usename = %s",
                (rt.app_role,),
            ).fetchone()[0]
            if not left:
                return terminated
            if rt.monotonic() >= deadline:
                raise BackupJobError("sessions_open", EXIT_UNAVAILABLE)
            rt.sleep(0.5)


def open_door(rt: Runtime) -> None:
    from psycopg import sql

    endpoint = rt.stores["health"]
    with rt.connect(endpoint, True) as conn:
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(endpoint.database), sql.Identifier(rt.app_role)
            )
        )


def _reopen_door(rt: Runtime) -> None:
    """Undo 4.1 after a refusal that changed nothing (H1): grant ``CONNECT`` again, resume
    uploads and restart the dashboard. Best effort; a failure leaves the door closed and the run
    reports its own code."""
    try:
        open_door(rt)
    except Exception:  # noqa: BLE001 - the original refusal is what the run reports
        rt.log("restore.door_reopen_failed", None, "warn")
        return
    rt.services([("receiver", "resume_uploads"), ("dashboard", "restart")])
    rt.log("restore.door_reopened", None, "warn")


def health_data_rows(conn: Any) -> list[str]:
    """Data tables of ``phi_local`` that hold rows (``NON_DATA_TABLES`` excluded)."""
    from psycopg import sql

    from ..localdb import maintenance

    busy = []
    for table in maintenance.store_tables(conn, "health"):
        if table in NON_DATA_TABLES:
            continue
        if conn.execute(
            sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier("health", table))
        ).fetchone()[0]:
            busy.append(table)
    return busy


def _restore_state(layout: Layout) -> dict[str, Any] | None:
    path = layout.recovery / RESTORE_STATE_FILE
    try:
        document = json.loads(path.read_bytes()[:MAX_SET_MANIFEST_BYTES])
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _save_state(layout: Layout, document: Mapping[str, Any]) -> None:
    _write_file(
        layout.recovery / RESTORE_STATE_FILE,
        (json.dumps(document, sort_keys=True) + "\n").encode(),
        PUBLIC_MODE,
    )


def _drop_schema(rt: Runtime, store: str) -> None:
    import psycopg
    from psycopg import sql

    schema = {"health": "health", "research": "research", "ops": "ops"}[store]
    try:
        with rt.connect(rt.stores[store], True) as conn:
            conn.execute("SET lock_timeout = '30s'")
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    except psycopg.errors.LockNotAvailable:
        raise BackupJobError(f"{store}_busy", EXIT_UNAVAILABLE) from None


def _migrate_pending(rt: Runtime, store: str, data_class: str) -> None:
    from ..localdb import migrate

    out = io.StringIO()
    with rt.connect(rt.stores[store], True) as conn:
        code = migrate.apply(conn, schema=store, expect_class=data_class, no_backup=True, out=out)
    if code != migrate.EXIT_OK:
        raise BackupJobError("migrate_failed")


def stop_sharing(conn: Any) -> bool:
    """7.3 step 4.8: the sharing latch to stopped (M2(a)). ``False`` if the store has no latch."""
    present = conn.execute("SELECT to_regclass('health.sharing_state') IS NOT NULL").fetchone()[0]
    if not present:
        return False
    conn.execute(
        "UPDATE health.sharing_state SET stopped = true, changed_at = now(),"
        " revision = revision + 1"
    )
    return True


def restore_into_empty(
    rt: Runtime, *, file_id: str, kind: str | None = None, stamp: int | None = None
) -> dict[str, Any]:
    """Restore a set into an empty system (7.3). The recovery key comes only from a
    ``keyin_restore`` file (M7b) and lives in memory for this call only."""
    from ..localdb import maintenance

    layout = rt.layout
    ops = rt.ops or default_file_ops()
    check_host_paths(rt.host)
    ref = choose_set(layout.backups, kind=kind, stamp=stamp)
    raw_document = _read_document(ref.manifest)
    recovery_raw = decode_recovery_key(_consume_keyin(rt, "keyin_restore", file_id))
    _, typed_public = recovery_keypair(recovery_raw)
    typed_fp = fingerprint(typed_public)
    state = _restore_state(layout)
    # A run that stopped after the secrets were replaced resumes (L3): ``restoring`` redoes the
    # databases, ``databases_restored`` and ``checked`` continue after them. Only this worker
    # writes the state file (``recovery`` volume), and only for the set it is restoring.
    resume_step = (
        state.get("step")
        if state
        and state.get("set_id") == raw_document.get("set_id")
        and state.get("step") in RESUMABLE_STEPS
        else None
    )
    resumed = resume_step in ("databases_restored", "checked")
    counts: dict[str, int] = {}

    # 4.3 first (review H1): everything that only reads comes before the door closes, so a wrong
    # recovery key, a damaged or foreign set or a failed key check refuses with the door open and
    # the owner can retry from the web. The envelope with the typed key, then the set with the
    # recovered backup-key, the set ID in the signed manifests and the recovered store-key
    # against the set (L5).
    envelope = raw_document.get("envelope")
    if not isinstance(envelope, dict):
        raise BackupJobError("envelope_absent")
    if envelope.get("recipient") != typed_fp:
        raise BackupJobError("recovery_key_mismatch")
    envelope_path = ref.root / str(envelope.get("file"))
    if parse_set_part(envelope_path) is None:
        raise BackupJobError("set_unverified")
    stores_section = raw_document.get("stores")
    if not isinstance(stores_section, dict):
        raise BackupJobError("set_unverified")
    try:
        sealed = envelope_path.read_bytes()
    except OSError:
        raise BackupJobError("envelope_absent") from None
    members = open_envelope(
        sealed, recovery_raw, envelope_aad(str(raw_document.get("set_id")), stores_section)
    )
    backup_key, store_key = members["backup-key"], members["store-key"]
    verified = open_set(ref, backup_key)
    if verified.document["stores"] != stores_section:
        raise BackupJobError("set_unverified")
    health_manifest = verified.manifests["health"]
    if health_manifest.get("data_class") != rt.data_class:
        raise BackupJobError("data_class_mismatch")
    check = maintenance.manifest_key_check(health_manifest, store_key)
    if check is None:
        raise BackupJobError("key_check_unavailable")
    if not check:
        raise BackupJobError("key_check_failed")
    # A first look at emptiness with the door open: a store holding data is refused before
    # anything is closed or restarted. The check that counts is 4.2, while closed (M6).
    if resume_step is None:
        with rt.connect(rt.stores["health"], True) as conn:
            if health_data_rows(conn):
                raise BackupJobError("not_empty")

    try:
        # 4.1 Close the door.
        counts["sessions_terminated"] = close_door(rt)
        rt.step("restore.door_closed")

        # 4.2 Re-check emptiness while closed (M6). A resumed run already replaced secrets.
        if resume_step is None:
            with rt.connect(rt.stores["health"], True) as conn:
                if health_data_rows(conn):
                    raise BackupJobError("not_empty")
        rt.step("restore.empty_checked")
    except BaseException:
        if resume_step is None:
            _reopen_door(rt)  # nothing has changed yet: the system goes back to normal
        raise
    rt.step("restore.key_checked")

    # 4.4 Only now replace secrets (core, then the consumer copies), and keep the recovery
    # public key that matches the typed key.
    try:
        fresh_store_key = read_core(layout, ("store-key",), ops=ops)["store-key"]
    except BackupJobError:
        fresh_store_key = None
    counts["written"] = replace_core(layout, members, ops=ops)
    keys = RecoveryKeys(layout.recovery)
    active = keys.read("active")
    if active is None or active.fingerprint != typed_fp:
        keys.write("active", typed_public, rt.clock())
    keys.remove("pending")
    rt.step("restore.secrets_replaced")

    # 4.5 and 4.6 Restore, then the Ask me ledger as the migrator, door still closed.
    root_keys = tuple(dict.fromkeys(k for k in (store_key, fresh_store_key) if k is not None))
    if not resumed:
        # L3: written before any schema is dropped, so a run that stops during pg_restore
        # resumes here instead of finding a half-restored store "not empty".
        _save_state(layout, {"set_id": verified.set_id, "step": "restoring"})

        def keys_for(other: SetRef) -> tuple[bytes, tuple[bytes, ...]] | None:
            try:
                document = _read_document(other.manifest)
                facts = document.get("envelope")
                if isinstance(facts, dict) and facts.get("recipient") == typed_fp:
                    path = other.root / str(facts.get("file"))
                    if parse_set_part(path) is None:
                        return None
                    found = open_envelope(
                        path.read_bytes(),
                        recovery_raw,
                        envelope_aad(str(document.get("set_id")), document.get("stores") or {}),
                    )
                    return found["backup-key"], (found["store-key"], *root_keys)
                open_set_manifest(other, backup_key)
                return backup_key, root_keys
            except (BackupJobError, OSError):
                return None

        others, skipped = _ledger_others(rt, ref, keys_for)
        expected: dict[str, Any] = {}
        for store in ("research", "health"):
            if store not in verified.document["stores"]:
                continue
            _drop_schema(rt, store)
            endpoint = rt.stores[store]
            askme = None
            if store == "health":
                askme = maintenance.AskMeRestore(
                    connect=lambda e=endpoint: rt.connect(e, True),
                    root_keys=root_keys,
                    live=layout.ledger_file,
                    others=others,
                    live_must_exist=False,
                    app_role=rt.app_role,
                    skipped_sets=skipped,
                )
            manifest = maintenance.restore_backup(
                verified.path(store),
                backup_key,
                exec_prefix=rt.exec_prefix,
                database=endpoint.database,
                popen=rt.popen,
                askme=askme,
                tcp=endpoint.tcp(layout.passfile_root),
            )
            expected[store] = manifest.get("tables") or {}
            applied = manifest.get("askme_ledger_applied")
            if isinstance(applied, dict):
                for key in ("conversations_deleted", "turns_deleted", "staged", "skipped_sets"):
                    counts[key] = int(applied[key])
                if applied["delete_all"]:
                    rt.log("restore.askme_removed", None, "warn")
        _save_state(
            layout, {"set_id": verified.set_id, "step": "databases_restored", "expected": expected}
        )
    else:
        expected = dict(state.get("expected") or {})
    rt.step("restore.databases_restored")

    # 4.7 The drill checks on the live databases, then bring an older set to this code. A
    # re-run after this step (the migrations may have moved the version on) does not repeat it.
    if resume_step != "checked":
        for store in ("research", "health"):
            if store not in verified.document["stores"]:
                continue
            manifest = {**verified.manifests[store], "tables": expected.get(store)}
            with rt.connect(rt.stores[store], True) as conn:
                maintenance.check_restored(
                    conn, manifest, root_key=store_key if store == "health" else None
                )
            _migrate_pending(rt, store, verified.manifests[store]["data_class"])
        _save_state(layout, {"set_id": verified.set_id, "step": "checked", "expected": expected})
    rt.step("restore.checked")

    # 4.8 The sharing latch to stopped before anyone can connect.
    with rt.connect(rt.stores["health"], True) as conn:
        stop_sharing(conn)
    rt.step("restore.latch_stopped")

    # 4.9 Open the door (PUBLIC stays revoked), resume uploads, restart the consumers.
    open_door(rt)
    (layout.recovery / RESTORE_STATE_FILE).unlink(missing_ok=True)
    refused = rt.services(
        [("receiver", "resume_uploads"), ("dashboard", "restart"), ("receiver", "restart")]
    )
    rt.step("restore.door_opened")
    return {"set_id": verified.set_id, "counts": counts, "codes": refused}


# --------------------------------------------------------------------------- recovery jobs


def issue_recovery_key(rt: Runtime, *, handoff_id: str, current_id: str | None = None) -> None:
    """``recovery.issue`` (2.5, 7.4): a new key, its pending public key and the hand-off file.

    With an active key, the current key must arrive first through ``keyin_rotate`` (M-1):
    ``current_key_required`` without it, ``current_key_mismatch`` when it does not match.
    """
    keys = RecoveryKeys(rt.layout.recovery)
    active = keys.read("active")
    if active is not None:
        if current_id is None:
            raise BackupJobError("current_key_required")
        current = decode_recovery_key(_consume_keyin(rt, "keyin_rotate", current_id))
        if fingerprint(recovery_keypair(current)[1]) != active.fingerprint:
            raise BackupJobError("current_key_mismatch")
    raw = secrets.token_bytes(KEY_BYTES)
    _, public = recovery_keypair(raw)
    keys.write("pending", public, rt.clock())
    try:
        write_oneshot(
            rt.layout.handoff, handoff_id, handoff_content(encode_recovery_key(raw)), ops=rt.ops
        )
    except BackupJobError:
        keys.remove("pending")
        raise
    del raw
    rt.log("recovery.issued", None)


def confirm_recovery_key(rt: Runtime, *, file_id: str) -> dict[str, Any]:
    """``recovery.confirm``: activate the pending key only if the retyped key matches (M7d)."""
    keys = RecoveryKeys(rt.layout.recovery)
    typed = decode_recovery_key(_consume_keyin(rt, "keyin_confirm", file_id))
    pending = keys.read("pending")
    if pending is None:
        raise BackupJobError("pending_missing")
    if rt.clock() - pending.created_at > PENDING_MAX_AGE:
        keys.remove("pending")
        raise BackupJobError("pending_expired")
    if fingerprint(recovery_keypair(typed)[1]) != pending.fingerprint:
        raise BackupJobError("confirm_mismatch")
    replaced = keys.read("active") is not None
    after_reset = not replaced and keys.reset_marked()
    keys.activate_pending()
    result: dict[str, Any] = {"replaced": replaced, "after_reset": after_reset, "codes": []}
    if replaced or after_reset:
        # A rotation, or the first key after ``recovery.revoke`` (FIX-D): sets taken since the
        # reset have no envelope, so one sealed to the new key is taken at once.
        rt.log("recovery_key_replaced" if replaced else "recovery_key_after_reset", None)
        try:
            result["set"] = take_backup_set(rt, "manual")
        except Exception as exc:  # noqa: BLE001 - the key stays active; the set is reported
            result["codes"].append(getattr(exc, "code", "backup_after_rotation_failed"))
        with contextlib.suppress(OSError):
            keys.clear_reset_mark()
    return result


def sweep_handoff(rt: Runtime) -> dict[str, int]:
    """Writer side of ``handoff`` (counter source): delete acknowledged files and files older
    than 10 minutes; drop a pending public key older than 24 hours."""
    acknowledged: set[str] = set()
    if rt.control is not None:
        acknowledged = rt.control.acknowledged("handoff_reveal")
    removed, left = sweep_written(rt.layout.handoff, acknowledged, now=rt.clock(), ops=rt.ops)
    keys = RecoveryKeys(rt.layout.recovery)
    pending = keys.read("pending")
    if pending is not None and rt.clock() - pending.created_at > PENDING_MAX_AGE:
        keys.remove("pending")
        pending = None
    active = keys.read("active")
    figures = {
        "oneshot_removed": removed,
        "oneshot_pending": left,
        "recovery_key_pending": int(pending is not None),
        "recovery_key_active": int(active is not None),
    }
    if active is not None:  # when the active key was issued (CONT-16 F4), YYYYMMDDHHMMSS UTC
        figures["recovery_key_issued"] = stamp_number(active.created_at)
    return figures


# --------------------------------------------------------------------------- other jobs


def offsite_copy(rt: Runtime) -> dict[str, int]:
    """Copy set files (``.enc`` and manifests only) to ``PHI_BACKUP_COPY_ROOT``; verify SHA-256."""
    from ..localdb import maintenance

    if rt.layout.backup_copy is None:
        raise BackupJobError("copy_root_unset", EXIT_OK)
    check_host_paths(rt.host, copy=True)
    target = Path(rt.layout.backup_copy)
    if not target.is_dir() or target.is_symlink():
        raise BackupJobError("copy_root_unavailable", EXIT_UNAVAILABLE)
    copied = copied_bytes = 0
    for entry in sorted(Path(rt.layout.backups).iterdir()):
        name = entry.name
        wanted = (
            maintenance.parse_backup_name(entry) is not None
            or parse_set_part(entry) is not None
            or (
                name.endswith(maintenance.MANIFEST_SUFFIX)
                and maintenance.BACKUP_NAME.fullmatch(
                    name[: -len(maintenance.MANIFEST_SUFFIX)] + maintenance.DUMP_SUFFIX
                )
            )
        )
        if not wanted or entry.is_symlink() or not entry.is_file():
            continue
        digest, size = _file_sha256(entry)
        destination = target / name
        if destination.is_file() and _file_sha256(destination)[0] == digest:
            continue
        _write_file(destination, entry.read_bytes(), 0o600)
        if _file_sha256(destination)[0] != digest:
            raise BackupJobError("copy_mismatch", EXIT_UNAVAILABLE)
        copied += 1
        copied_bytes += size
    return {"files_copied": copied, "bytes_copied": copied_bytes}


def rotate_backup_key(rt: Runtime) -> SetResult:
    """``backup.rotate_key`` (7.4): a full set sealed with a new ``backup-key``, then the key.

    Review L2: the set comes first, so a failed set leaves the previous key in place and every
    existing set verifiable with the live key. Only after the set is complete is the new key
    committed to ``secrets-core``; its envelope already carries it.
    """
    if RecoveryKeys(rt.layout.recovery).read("active") is None:
        raise BackupJobError("recovery_key_missing")
    new_key = secrets.token_bytes(32)
    result = take_backup_set(rt, "manual", core_override={"backup-key": new_key})
    write_secret(rt.layout.core, "backup-key", new_key, ops=rt.ops)
    rt.log("backup.key_rotated", None)
    return result


def empty_directory(path: Path | None) -> int:
    """L4: remove everything inside ``path`` (not the directory itself). Returns entries removed."""
    import shutil

    if path is None or not Path(path).is_dir():
        return 0
    removed = 0
    for entry in list(Path(path).iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        removed += 1
    return removed


@contextlib.contextmanager
def scratch_session(path: Path | None) -> Iterator[Path | None]:
    """For the ``migration.*`` jobs (CONT-13a): ``migration-scratch`` emptied on every exit path."""
    empty_directory(path)
    try:
        yield path
    finally:
        empty_directory(path)


# --------------------------------------------------------------------------- job specs

_STAMP = IntParam(STAMP_MIN, STAMP_MAX, "--stamp")
_SET_KIND = EnumParam(SET_KINDS, flag="--set-kind")
_FILE = IntParam(1, MAX_FILE_PARAM, "--file")
_BACKUP_SECRETS = ("store-key", "backup-key")
_MIGRATORS = ("phi_migrator", "phi_research_migrator", "phi_ops_migrator")
_ENV = (
    "PHI_BACKUP_ROOT",
    "PHI_BACKUP_COPY_ROOT",
    "PHI_CHECKOUT",
    "PHI_USERPROFILE",
    "PHI_ASKME_LEDGER_DIR",
)
MODULE = "api.platform.backup_jobs"


def _spec(
    kind: str,
    command: str,
    *,
    max_minutes: int,
    schedule: Schedule | None = None,
    params: Mapping[str, Any] | None = None,
    secrets_: tuple[str, ...] = (),
    db_roles: tuple[str, ...] = (),
) -> JobSpec:
    return JobSpec(
        kind=kind,
        worker="health",
        argv=(MODULE, command),
        max_minutes=max_minutes,
        exclusive_group=STORAGE_GROUP,
        schedule=schedule,
        params=params or {},
        progress_keys=PROGRESS_KEYS,
        secrets=secrets_,
        db_roles=db_roles,
        web_allowed=True,
        env=_ENV,
    )


JOBS: tuple[JobSpec, ...] = (
    _spec(
        "backup.scheduled",
        "scheduled",
        max_minutes=120,
        schedule=Schedule(time(13, 0), catch_up_hours=20),
        secrets_=_BACKUP_SECRETS,
        db_roles=_MIGRATORS,
    ),
    _spec(
        "backup.manual", "manual", max_minutes=120, secrets_=_BACKUP_SECRETS, db_roles=_MIGRATORS
    ),
    _spec(
        "backup.restore_drill",
        "drill",
        max_minutes=180,
        schedule=Schedule(
            time(13, 30), weekdays=64, months=585, first_week_only=True, catch_up_hours=72
        ),
        params={"stamp": _STAMP, "set_kind": _SET_KIND},
        secrets_=(*_BACKUP_SECRETS, DRILL_PASSWORD_SECRET),
    ),
    _spec(
        "backup.offsite_copy",
        "offsite-copy",
        max_minutes=120,
        schedule=Schedule(time(14, 0), weekdays=64, catch_up_hours=48),
    ),
    _spec(
        "backup.rotate_key",
        "rotate-backup-key",
        max_minutes=120,
        secrets_=_BACKUP_SECRETS,
        db_roles=_MIGRATORS,
    ),
    _spec(
        "recovery.issue",
        "recovery-issue",
        max_minutes=5,
        params={
            "handoff": IntParam(1, MAX_FILE_PARAM, "--handoff"),
            "current": IntParam(1, MAX_FILE_PARAM, "--current"),
        },
    ),
    _spec(
        "recovery.confirm",
        "recovery-confirm",
        max_minutes=120,
        params={"file": _FILE},
        secrets_=_BACKUP_SECRETS,
        db_roles=_MIGRATORS,
    ),
    _spec(
        "restore.into_empty",
        "restore-into-empty",
        max_minutes=240,
        params={"file": _FILE, "stamp": _STAMP, "set_kind": _SET_KIND},
        secrets_=_BACKUP_SECRETS,
        db_roles=_MIGRATORS,
    ),
)


def _hook_seed() -> None:
    seed_secrets(Layout.container())


def _hook_scratch() -> None:
    empty_directory(Layout.container().migration_scratch)


START_HOOKS: tuple[StartHook, ...] = (
    StartHook("health", "seed_core_secrets", _hook_seed),
    StartHook("health", "empty_migration_scratch", _hook_scratch),
)


def _counter_sweep() -> Mapping[str, int]:
    return sweep_handoff(Runtime.container())


def stamp_number(moment: datetime) -> int:
    """A UTC time as the integer ``YYYYMMDDHHMMSS`` (heartbeat counters are integers only)."""
    return int(moment.astimezone(UTC).strftime("%Y%m%d%H%M%S"))


def backup_figures(root: Path, now: datetime) -> dict[str, int]:
    """Backup-folder figures for the heartbeat (4.8), read from the set files themselves.

    ``backup_sets`` counts complete sets (a set manifest is present). ``backup_bytes`` is the size
    of every file that belongs to a set (dumps, their manifests, set manifest, key envelope and
    configuration archive). For the newest set: ``backup_newest_stamp`` (its exact UTC stamp as
    ``YYYYMMDDHHMMSS``), ``backup_newest_kind`` (index in ``SET_KINDS``), ``backup_newest_bytes``
    and ``backup_newest_age_minutes``.
    """
    from ..localdb import maintenance

    sets = list_sets(root)
    figures = {"backup_sets": len(sets), "backup_bytes": 0}
    per_set: dict[tuple[str, datetime], int] = {}
    try:
        entries = list(Path(root).iterdir())
    except OSError:
        entries = []
    for entry in entries:
        parsed = parse_set_part(entry)
        if parsed is not None:
            key = (parsed[0], parsed[2])
        else:
            name = entry.name
            if name.endswith(maintenance.MANIFEST_SUFFIX):
                name = name[: -len(maintenance.MANIFEST_SUFFIX)] + maintenance.DUMP_SUFFIX
            dump = maintenance.parse_backup_name(Path(name))
            if dump is None:
                continue
            key = (dump.kind, dump.stamp)
        try:
            info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        figures["backup_bytes"] += info.st_size
        per_set[key] = per_set.get(key, 0) + info.st_size
    if sets:
        newest = sets[0]
        age = now - newest.stamp
        figures["backup_newest_age_minutes"] = max(0, int(age.total_seconds() // 60))
        figures["backup_newest_stamp"] = stamp_number(newest.stamp)
        figures["backup_newest_bytes"] = per_set.get((newest.kind, newest.stamp), 0)
        if newest.kind in SET_KINDS:
            figures["backup_newest_kind"] = SET_KINDS.index(newest.kind)
    return figures


def _counter_backups() -> Mapping[str, int]:
    layout = Layout.container()
    figures = {"migration_scratch_entries": 0, "backup_root_refused": 0}
    if layout.migration_scratch is not None:
        figures["migration_scratch_entries"] = len(list(layout.migration_scratch.iterdir()))
    try:
        check_host_paths(HostPaths.from_env())
    except BackupJobError:
        figures["backup_root_refused"] = 1
    figures.update(backup_figures(layout.backups, datetime.now(UTC)))
    return figures


COUNTER_SOURCES: tuple[CounterSource, ...] = (
    CounterSource(
        "health",
        (
            "oneshot_removed",
            "oneshot_pending",
            "recovery_key_pending",
            "recovery_key_active",
            "recovery_key_issued",
        ),
        _counter_sweep,
        interval_seconds=30,
    ),
    CounterSource(
        "health",
        (
            "migration_scratch_entries",
            "backup_root_refused",
            "backup_sets",
            "backup_bytes",
            "backup_newest_age_minutes",
            "backup_newest_stamp",
            "backup_newest_kind",
            "backup_newest_bytes",
        ),
        _counter_backups,
        # A minute, not ten (CONT-16 F2): a new set shows on /system within about a minute.
        interval_seconds=60,
    ),
)


# --------------------------------------------------------------------------- child entry point


def _counts(values: Mapping[str, Any]) -> dict[str, int]:
    return {
        k: int(v)
        for k, v in values.items()
        if k in PROGRESS_KEYS and type(v) is int and 0 <= v < 2**53
    }


def run_command(rt: Runtime, command: str, args: argparse.Namespace) -> tuple[int, list[str]]:
    """Run one job command. Returns ``(exit code, error codes)`` (4.5)."""
    from ..localdb import maintenance

    if command in ("scheduled", "manual"):
        result = take_backup_set(rt, command)
        rt.log("backup.set_done", {"files": len(result.files), "bytes": result.bytes})
        codes = [] if result.envelope else ["envelope_absent"]
        if command == "scheduled":
            sets_deleted, files_deleted = prune_sets(rt.layout.backups)
            rt.log(
                "backup.retention", {"sets_deleted": sets_deleted, "files_deleted": files_deleted}
            )
            with rt.connect(rt.stores["research"], True) as conn:
                pruned = maintenance.prune_research(conn, apply=True)
            rt.log("backup.research_pruned", {"rows_pruned": sum(pruned.values())})
        return EXIT_OK, codes
    if command == "drill":
        ref = (
            choose_set(rt.layout.backups, kind=args.set_kind, stamp=args.stamp)
            if args.stamp or args.set_kind
            else None
        )
        outcome = run_drill(rt, ref)
        rt.log("drill.done", _counts(outcome["counts"]), "warn" if outcome["codes"] else "info")
        return (EXIT_PARTIAL if outcome["codes"] else EXIT_OK), outcome["codes"]
    if command == "offsite-copy":
        rt.log("offsite.done", offsite_copy(rt))
        return EXIT_OK, []
    if command == "rotate-backup-key":
        result = rotate_backup_key(rt)
        rt.log("backup.set_done", {"files": len(result.files), "bytes": result.bytes})
        return EXIT_OK, []
    if command == "recovery-issue":
        if args.handoff is None:
            raise BackupJobError("param_missing")
        issue_recovery_key(
            rt,
            handoff_id=file_id_from_param(args.handoff),
            current_id=None if args.current is None else file_id_from_param(args.current),
        )
        return EXIT_OK, []
    if command == "recovery-confirm":
        if args.file is None:
            raise BackupJobError("param_missing")
        outcome = confirm_recovery_key(rt, file_id=file_id_from_param(args.file))
        return (EXIT_PARTIAL if outcome["codes"] else EXIT_OK), outcome["codes"]
    if command == "restore-into-empty":
        if args.file is None:
            raise BackupJobError("param_missing")
        outcome = restore_into_empty(
            rt, file_id=file_id_from_param(args.file), kind=args.set_kind, stamp=args.stamp
        )
        rt.log("restore.done", _counts(outcome["counts"]))
        return (EXIT_PARTIAL if outcome["codes"] else EXIT_OK), outcome["codes"]
    raise BackupJobError("command_unknown")


COMMANDS = (
    "scheduled",
    "manual",
    "drill",
    "offsite-copy",
    "rotate-backup-key",
    "recovery-issue",
    "recovery-confirm",
    "restore-into-empty",
)


def _error_codes(exc: BaseException) -> tuple[int, list[str]]:
    import psycopg

    from ..askme import ledger as askme_ledger
    from ..localdb import maintenance

    if isinstance(exc, BackupJobError):
        return exc.exit_code, [exc.code]
    if isinstance(exc, maintenance.LedgerRefusal):
        return EXIT_CONFIG, [exc.code]
    if isinstance(exc, askme_ledger.LedgerError):
        return EXIT_CONFIG, [exc.code]
    if isinstance(exc, maintenance.BackupFormatError):
        return EXIT_CONFIG, ["backup_format"]
    if isinstance(exc, maintenance.MaintenanceError):
        return EXIT_UNAVAILABLE, ["storage-error:maintenance"]
    if isinstance(exc, psycopg.Error):
        return EXIT_UNAVAILABLE, [f"storage-error:{type(exc).__name__.lower()}"[:64]]
    return EXIT_INTERNAL, ["internal"]


def main(argv: Sequence[str] | None = None, *, runtime: Runtime | None = None) -> int:
    """``python -m api.platform.backup_jobs <command> [--stamp N] [--set-kind K] [--file N]
    [--handoff N] [--current N]``. Prints one JSON line: command, exit code and error codes."""
    from . import progress

    parser = argparse.ArgumentParser(prog="api.platform.backup_jobs")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--stamp", type=int)
    parser.add_argument("--set-kind", choices=SET_KINDS)
    for name in ("--file", "--handoff", "--current"):
        parser.add_argument(name, type=int)
    args = parser.parse_args(argv)
    reporter = None
    try:
        rt = runtime or Runtime.container()
        reporter = progress.Reporter.from_env() if runtime is None else None
        if reporter is not None:
            rt.log = lambda code, counts=None, level="info": reporter.log(
                code, _counts(counts or {}), level=level
            )
            rt.progress = lambda **kw: reporter.progress(**kw)
        code, codes = run_command(rt, args.command, args)
    except KeyboardInterrupt:
        code, codes = EXIT_PARTIAL, ["interrupted"]
    except Exception as exc:  # noqa: BLE001 - mapped to fixed codes, never echoed
        code, codes = _error_codes(exc)
    finally:
        if reporter is not None:
            reporter.close()
    report: dict[str, Any] = {"command": args.command, "exit_code": code, "error_codes": codes}
    if reporter is not None and reporter.failures:
        report["reporter_failures"] = reporter.failures  # counted by the worker
    print(json.dumps(report))
    return code


if __name__ == "__main__":
    sys.exit(main())
