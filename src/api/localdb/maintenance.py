"""Backup, restore drill, retention, research prune and reset (STORAGE-12, RESEARCH-16 backup).

Design: docs/architecture/LOCAL_STORAGE.md 6.1 to 6.3 and 9.1 (M1, M3, M4, M5, L8, L10);
docs/architecture/RESEARCH_LAYER.md 3.5 and 8. The command line is ``scripts/local_storage.py``;
this module holds the parts that need no Docker Compose wiring, so tests can drive them against
the disposable server of ``tests/conftest.py``.

Backup file format (version 1), one file per database::

    header  = b"PHIBKUP" || 0x01 || chunk_size (uint32 BE) || salt (32) || nonce_prefix (7)
    chunk_i = AES-256-GCM(subkey, nonce_prefix || i (uint32 BE) || last (0x00 / 0x01),
                          plaintext_i, associated data = header)

``subkey`` is HKDF-SHA256 of ``backup-key`` with the file's random salt. Every chunk but the last
holds exactly ``chunk_size`` bytes of plaintext; the last holds 0 to ``chunk_size`` and carries
the final flag. A truncated, reordered, appended or altered file fails authentication (the
STREAM construction). The plaintext is a ``pg_dump --format custom`` archive and is never
written to disk: it is encrypted as it streams out of the container and decrypted as it streams
into ``pg_restore``'s standard input.

Each file has a manifest beside it (``<name>.manifest.json``) with the store, kind, schema
version, identity, per-table row counts, size and SHA-256 of the encrypted file, authenticated
with HMAC-SHA256 under a key derived from ``backup-key``. No value from any table is in it.
A restore verifies the manifest and authenticates the whole file before ``pg_restore`` receives
a single byte.

Output from ``pg_dump`` and ``pg_restore`` is discarded: their messages can quote row values
(M1). Errors raised here carry fixed text, exit codes, SQLSTATEs and constraint names only.

Ask me deletion ledger (ASK_ME.md 7.5, C10, C13; ASKME-01). A ``phi_local`` manifest may carry
``askme_ledger: {count, head_mac, key_generation, copy}`` inside its MAC: ``copy`` is the
ledger file sealed with a key derived from ``backup-key``. ``restore_backup(..., askme=...)``
applies the ledger as the migrator, with ``phi_app`` locked out, before anything else can read
the restored rows, and stages the chosen chain in ``health.askme_ledger_staging`` for the
dashboard's re-seed. ``clear_scopes`` refuses a reset that deletes conversations unless the
ledger recorded it first (N2). The entry format, chain and decisions are ``api.askme.ledger``.

Container platform (CONTAINER_PLATFORM.md 7.1 to 7.5; CONT-07). The control store ``phi_ops``
is a third store (label ``phi-ops``) and ``pre-update`` a fifth kind. ``DumpSource.tcp`` and
``restore_backup(..., tcp=...)`` run ``pg_dump`` and ``pg_restore`` in the calling container over
TCP as the store's migrator, with a mode-0600 ``PGPASSFILE`` in a temporary directory that is
removed afterwards (``tcp_environment``). Manifests may carry ``set_id`` and, for the health
store, ``key_check``. Sets, the key envelope, the drill and the restore into an empty system are
``api.platform.backup_jobs``. Host mode (``scripts/local_storage.py``) passes neither and is
unchanged.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from psycopg import sql

from ..askme import ledger as askme_ledger
from .config import derive_key

# --------------------------------------------------------------------------- constants

BACKUP_KEY_BYTES = 32
STREAM_MAGIC = b"PHIBKUP"
STREAM_VERSION = 1
_HEADER = struct.Struct(">7sBI32s7s")
HEADER_SIZE = _HEADER.size
TAG_SIZE = 16
DEFAULT_CHUNK_SIZE = 1 << 20
MIN_CHUNK_SIZE = 16
MAX_CHUNK_SIZE = 1 << 24
MAX_CHUNKS = 1 << 32
STREAM_INFO = b"phi backup stream v1"
MANIFEST_INFO = b"phi backup manifest v1"
MANIFEST_FORMAT = "phi-backup-manifest/1"
#: 16 MiB: room for the sealed Ask me ledger copy (askme_ledger.MAX_BYTES, base64) and the rest.
MANIFEST_MAX_BYTES = 16 << 20
ASKME_LEDGER_INFO = b"phi backup askme ledger v1"
ASKME_LEDGER_AAD = b"phi backup askme ledger copy\x00"
DUMP_MAGIC = b"PGDMP"
READ_SIZE = 1 << 20

DUMP_SUFFIX = ".pgdump.enc"
MANIFEST_SUFFIX = ".manifest.json"
#: Kinds of backup and the prefix of their file names. Only ``scheduled`` is thinned by
#: retention; the others stay until the owner removes them (reset --purge-*).
KIND_PREFIX = {
    "scheduled": "",
    "manual": "manual-",
    "pre-migration": "pre-migration-",
    "reset": "reset-backup-",
    # CONT-07 (CONTAINER_PLATFORM 5.1 step 5): the set ``init`` takes before an image update.
    "pre-update": "pre-update-",
}
#: ``ops`` is the platform's control store ``phi_ops`` (CONT-07: in every container set).
STORE_LABEL = {"health": "phi-local", "research": "phi-research", "ops": "phi-ops"}
_LABEL_STORE = {label: store for store, label in STORE_LABEL.items()}
_PREFIX_KIND = {prefix: kind for kind, prefix in KIND_PREFIX.items()}
KIND_PREFIX_PATTERN = "manual-|pre-migration-|pre-update-|reset-backup-"
BACKUP_NAME = re.compile(
    rf"(?P<prefix>{KIND_PREFIX_PATTERN})?(?P<label>phi-local|phi-research|phi-ops)"
    r"-(?P<stamp>\d{8}T\d{6}Z)-v(?P<version>\d{4})\.pgdump\.enc"
)
_PARTIAL_NAME = re.compile(r"\.(?:" + BACKUP_NAME.pattern + r")\.partial")
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"

#: Schema, identity table and the role that owns the tables, per store.
STORES = {
    "health": ("health", "local_store_identity"),
    "research": ("research", "store_identity"),
    "ops": ("ops", "store_identity"),
}

RETAIN_DAILY = 7
RETAIN_WEEKLY = 4

#: RESEARCH_LAYER.md 3.5. Only the research migrator can delete from the first three tables;
#: the job also prunes outbound_request itself.
RESEARCH_RETENTION = (
    ("model_request", "at", 730, False),
    ("index_run", "started_at", 730, True),
    ("outbound_request", "at", 90, False),
    ("fetch_run", "started_at", 730, True),
)
RESEARCH_MIGRATOR_ROLE = "phi_research_migrator"

#: Reset scopes (LOCAL_STORAGE.md 6.3, L10): explicit lists, truncated without CASCADE, so a
#: table a later migration adds is refused (by its foreign key) or reported by the schema test
#: until it is placed here. Each list is closed under foreign keys between data tables.
RESET_SCOPES: Mapping[str, tuple[str, ...]] = {
    "apple": (
        "upload_batch",
        "health_sample",
        "sleep_segment",
        "apple_archive_record",
        "workout",
        "workout_conflict",
        "workout_detail",
        "daily_total_label",
        "sample_stat",
        "archive_stat",
        "metric",
        "unit",
        "source",
    ),
    "clinical": (
        "clinical_document",
        "clinical_document_content",
        "document_review",
        "review_candidate",
        "review_request_exam",
        "lab_result",
        "followup_item",
        "reminder",
        "document_crosscheck",
        "crosscheck_item",
        "model_draft",
        "calendar_event",
        # 0012 (PANEL_EXAM_PLANNING.md 6.1): the owner's plan for each exam's next sample.
        "exam_plan",
    ),
    "profile": (
        "owner_profile",
        "body_measurement",
        "daily_goal",
        "weekly_routine",
        "training_plan_day",
        "day_goal",
        "workout_preference",
        "training_plan_revision",
        "training_plan_revision_day",
    ),
    "medicines": (
        "medicine",
        "medicine_dose",
    ),
    "journal": ("journal_entry",),
    # 0011 (NUTRITION_AND_CALENDAR.md 3). The NUT-RA acceptance goes too, so the AI nutrition
    # features need a new in-app acceptance after a reset (RA-1 fails closed).
    "planning": (
        "nutrition_profile",
        "nutrition_meal_slot",
        "safety_bound",
        "target_proposal",
        "target_set",
        "meal_plan",
        "meal_plan_meal",
        "meal_plan_item",
        "calendar_entry",
        "risk_acceptance",
    ),
    # 0013 (ASK_ME.md 7.6). Conversations need the deletion ledger first (N2, clear_scopes).
    "askme": (
        "askme_turn",
        "askme_conversation",
        "askme_setting",
        "askme_chunk",
        "askme_index_state",
    ),
}
#: Derived tables also truncated with a scope whose rows they are built from (7.6): the Ask me
#: owner index is rebuilt from the journal and the documents. Not counted in the inventory.
RESET_DERIVED: Mapping[str, tuple[str, ...]] = {
    "clinical": ("askme_chunk", "askme_index_state"),
    "journal": ("askme_chunk", "askme_index_state"),
}
#: Scopes whose reset deletes Ask me conversations, so the ledger must record it first (C13).
CONVERSATION_SCOPES = frozenset(askme_ledger.CONVERSATION_SCOPES & set(RESET_SCOPES))
#: Never truncated: identity, migration history, fixed reference data, the record of what
#: left the PC (D4: kept, with document titles blanked when clinical records are cleared; the
#: Ask me share log, ADR-018 L1), the persisted stop latch (M2a: a reset does not clear a stop)
#: and the ledger staging rows (a reset must not lose a restore's re-seed).
RESET_KEPT = (
    "local_store_identity",
    "schema_migrations",
    "provider",
    "egress_log",
    "egress_completion",
    "ai_share_log",
    "ai_share_completion",
    "sharing_state",
    "askme_ledger_staging",
)
RESET_LABELS = {
    "apple": "Apple Health and Health Auto Export records",
    "clinical": "Clinical records (documents, results, reviews, cross-checks, checklist, reminder, "
    "exam plans)",
    "profile": "Personal profile (details, measurements, goals, routine, training plan, "
    "training settings)",
    "medicines": "Medicines and supplements you entered",
    "journal": "Journal notes",
    "planning": "Nutrition planning (profile, clinician bounds, targets, meal plans, calendar "
    "states, AI risk acceptance)",
    "askme": "Ask me conversations and settings",
}

ARCHIVE_ENCRYPTION = "pg archive encryption v1"
ARCHIVE_IDENTITY = "pg archive identity v1"
CLINICAL_CONTENT = "pg clinical content v1"
CLINICAL_IDENTITY = "pg clinical identity v1"
_NONCE_BYTES = 12

Popen = Callable[..., subprocess.Popen]


class MaintenanceError(Exception):
    """A refusal or failure. The message is safe to print: no value, secret or server text."""


class BackupFormatError(MaintenanceError):
    """A backup file or manifest is malformed, altered or encrypted with another key."""


class LedgerRefusal(MaintenanceError):
    """An Ask me ledger refusal. ``code``: ``ledger_unreadable`` (backup), ``ledger_unavailable``
    (reset), ``askme_door_open`` or ``askme_ledger_not_applied`` (restore)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


# --------------------------------------------------------------------------- keys


def read_backup_key(path: Path) -> bytes:
    try:
        key = Path(path).read_bytes()
    except OSError:
        raise MaintenanceError(f"Cannot read the backup key at {path}.") from None
    if len(key) != BACKUP_KEY_BYTES:
        raise MaintenanceError(f"The backup key at {path} is not {BACKUP_KEY_BYTES} bytes.")
    return key


def _check_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) != BACKUP_KEY_BYTES:
        raise ValueError("the backup key must be 32 bytes")


def _hkdf(key: bytes, salt: bytes | None, info: bytes) -> bytes:
    _check_key(key)
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(key)


# --------------------------------------------------------------------------- stream format


def _nonce(prefix: bytes, counter: int, final: bool) -> bytes:
    return prefix + struct.pack(">I", counter) + (b"\x01" if final else b"\x00")


class StreamEncryptor:
    """Encrypts a byte stream into ``sink`` in the format above. Call :meth:`finish` once."""

    def __init__(
        self, backup_key: bytes, sink: BinaryIO, *, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> None:
        if not MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE:
            raise ValueError("unsupported chunk size")
        salt = secrets.token_bytes(32)
        self._prefix = secrets.token_bytes(7)
        self._header = _HEADER.pack(STREAM_MAGIC, STREAM_VERSION, chunk_size, salt, self._prefix)
        self._aead = AESGCM(_hkdf(backup_key, salt, STREAM_INFO))
        self._chunk_size = chunk_size
        self._sink = sink
        self._digest = hashlib.sha256()
        self._size = 0
        self._counter = 0
        self._buffer = bytearray()
        self._finished = False
        self._emit(self._header)

    def _emit(self, data: bytes) -> None:
        self._sink.write(data)
        self._digest.update(data)
        self._size += len(data)

    def _seal(self, chunk: bytes, final: bool) -> None:
        if self._counter >= MAX_CHUNKS:
            raise MaintenanceError("The dump is too large for one backup file.")
        nonce = _nonce(self._prefix, self._counter, final)
        self._emit(self._aead.encrypt(nonce, chunk, self._header))
        self._counter += 1

    def write(self, data: bytes) -> None:
        if self._finished:
            raise ValueError("the stream is finished")
        self._buffer += data
        # Hold back at least one byte, so the last chunk is sealed with the final flag.
        while len(self._buffer) > self._chunk_size:
            chunk = bytes(self._buffer[: self._chunk_size])
            del self._buffer[: self._chunk_size]
            self._seal(chunk, False)

    def finish(self) -> tuple[str, int]:
        """Seal the final chunk. Returns the SHA-256 (hex) and size of everything written."""
        if self._finished:
            raise ValueError("the stream is finished")
        self._seal(bytes(self._buffer), True)
        self._buffer.clear()
        self._finished = True
        return self._digest.hexdigest(), self._size


def _read_exact(source: BinaryIO, size: int) -> bytes:
    parts = []
    remaining = size
    while remaining:
        data = source.read(remaining)
        if not data:
            break
        parts.append(data)
        remaining -= len(data)
    return b"".join(parts)


def decrypt_chunks(backup_key: bytes, source: BinaryIO) -> Iterator[bytes]:
    """Yield the plaintext of each chunk once it has been authenticated.

    Reads ``source`` to its end: the final chunk is recognised by end of input, and its flag
    must agree. Raises :class:`BackupFormatError` on any mismatch.
    """
    header = _read_exact(source, HEADER_SIZE)
    if len(header) != HEADER_SIZE:
        raise BackupFormatError("The file is not a backup: its header is incomplete.")
    magic, version, chunk_size, salt, prefix = _HEADER.unpack(header)
    if magic != STREAM_MAGIC or version != STREAM_VERSION:
        raise BackupFormatError("The file is not a version 1 backup.")
    if not MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE:
        raise BackupFormatError("The backup header names an unsupported chunk size.")
    aead = AESGCM(_hkdf(backup_key, salt, STREAM_INFO))
    sealed_size = chunk_size + TAG_SIZE
    current = _read_exact(source, sealed_size)
    counter = 0
    while True:
        if len(current) < TAG_SIZE:
            raise BackupFormatError("The backup file is truncated.")
        following = _read_exact(source, sealed_size) if len(current) == sealed_size else b""
        final = not following
        try:
            plaintext = aead.decrypt(_nonce(prefix, counter, final), current, header)
        except InvalidTag:
            raise BackupFormatError(
                f"The backup file failed authentication at chunk {counter}: it is damaged, "
                "altered, truncated or encrypted with another backup key."
            ) from None
        yield plaintext
        if final:
            return
        counter += 1
        if counter >= MAX_CHUNKS:
            raise BackupFormatError("The backup file has too many chunks.")
        current = following


class _HashingReader:
    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


# --------------------------------------------------------------------------- manifest


def _canonical(document: Mapping[str, Any]) -> bytes:
    body = {key: value for key, value in document.items() if key != "mac"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def manifest_mac(backup_key: bytes, document: Mapping[str, Any]) -> str:
    key = _hkdf(backup_key, None, MANIFEST_INFO)
    return hmac.new(key, _canonical(document), hashlib.sha256).hexdigest()


def seal_manifest(backup_key: bytes, document: Mapping[str, Any]) -> dict[str, Any]:
    sealed = {key: value for key, value in document.items() if key != "mac"}
    sealed["mac"] = manifest_mac(backup_key, sealed)
    return sealed


def open_manifest(backup_key: bytes, path: Path) -> dict[str, Any]:
    """Read and authenticate a manifest. Raises :class:`BackupFormatError`."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MANIFEST_MAX_BYTES + 1)
    except OSError:
        raise BackupFormatError(f"Cannot read the manifest {path.name}.") from None
    if len(raw) > MANIFEST_MAX_BYTES:
        raise BackupFormatError(f"The manifest {path.name} is too large.")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BackupFormatError(f"The manifest {path.name} is not valid JSON.") from None
    if not isinstance(document, dict) or not isinstance(document.get("mac"), str):
        raise BackupFormatError(f"The manifest {path.name} is not signed.")
    expected = manifest_mac(backup_key, document)
    if not hmac.compare_digest(expected, document["mac"]):
        raise BackupFormatError(
            f"The manifest {path.name} failed authentication: it was altered or written with "
            "another backup key."
        )
    if document.get("format") != MANIFEST_FORMAT:
        raise BackupFormatError(f"The manifest {path.name} has an unknown format.")
    return document


# --------------------------------------------------------------------------- files


@dataclass(frozen=True)
class BackupFile:
    path: Path
    kind: str
    store: str
    stamp: datetime
    version: int

    @property
    def manifest(self) -> Path:
        return manifest_path(self.path)


def stamp_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(STAMP_FORMAT)


def backup_name(kind: str, store: str, stamp: datetime, version: int) -> str:
    if kind not in KIND_PREFIX or store not in STORE_LABEL or not 0 <= version <= 9999:
        raise ValueError("unknown backup kind, store or version")
    prefix = KIND_PREFIX[kind] + STORE_LABEL[store]
    return f"{prefix}-{stamp_text(stamp)}-v{version:04d}{DUMP_SUFFIX}"


def manifest_path(dump: Path) -> Path:
    if not dump.name.endswith(DUMP_SUFFIX):
        raise ValueError("not a backup file name")
    return dump.with_name(dump.name[: -len(DUMP_SUFFIX)] + MANIFEST_SUFFIX)


def parse_backup_name(path: Path) -> BackupFile | None:
    match = BACKUP_NAME.fullmatch(path.name)
    if match is None:
        return None
    stamp = datetime.strptime(match["stamp"], STAMP_FORMAT).replace(tzinfo=UTC)
    return BackupFile(
        path=path,
        kind=_PREFIX_KIND[match["prefix"] or ""],
        store=_LABEL_STORE[match["label"]],
        stamp=stamp,
        version=int(match["version"]),
    )


def list_backups(root: Path) -> list[BackupFile]:
    """Backup files directly in ``root`` (no recursion), oldest first. Others are ignored."""
    found = []
    try:
        entries = list(Path(root).iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        raise MaintenanceError(f"Cannot read the backup directory {root}.") from None
    for entry in entries:
        parsed = parse_backup_name(entry)
        if parsed is not None and entry.is_file() and not entry.is_symlink():
            found.append(parsed)
    return sorted(found, key=lambda item: (item.stamp, item.store, item.kind))


_CLOUD_SYNC = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "box sync")


def _inside(path: Path, other: Path) -> bool:
    return path == other or path.is_relative_to(other)


def check_backup_root(root: Path, checkout: Path, *, create: bool = False) -> Path:
    """L8: refuse a backup root under the checkout or a cloud-sync folder."""
    root = Path(root).expanduser().resolve()
    checkout = Path(checkout).resolve()
    if _inside(root, checkout) or _inside(checkout, root):
        raise MaintenanceError("Choose a backup directory outside the checkout.")
    lowered = [part.lower() for part in root.parts]
    if any(marker in part for part in lowered for marker in _CLOUD_SYNC):
        raise MaintenanceError("Choose a backup directory that is not in a cloud-sync folder.")
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(variable)
        if value and _inside(root, Path(value).resolve()):
            raise MaintenanceError("Choose a backup directory that is not in a cloud-sync folder.")
    if root.exists() and (not root.is_dir() or root.is_symlink()):
        raise MaintenanceError(f"The backup path {root} is not a directory.")
    if not root.exists():
        if not create:
            raise MaintenanceError(f"The backup directory {root} does not exist.")
        if not root.parent.is_dir():
            raise MaintenanceError(f"The parent of the backup directory {root} does not exist.")
        root.mkdir(mode=0o700)
    return root


def _private_open(path: Path) -> BinaryIO:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def _write_private(path: Path, data: bytes) -> None:
    """Write a new file beside ``path`` and rename it into place; never overwrites."""
    staging = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with _private_open(staging) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(staging, path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- processes


def _discard(stream: BinaryIO | None) -> threading.Thread | None:
    """Read and drop a child's output so it cannot block; its text may quote values (M1)."""
    if stream is None:
        return None

    def drain() -> None:
        try:
            while stream.read(65536):
                pass
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


# --------------------------------------------------------------------------- backup


_TCP_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
_ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_DATABASE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
#: Environment a dump or restore child keeps from ours (container mode: nothing else).
_CHILD_ENV = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")


@dataclass(frozen=True)
class TcpLogin:
    """CONT-07 (CONTAINER_PLATFORM 7.1): ``pg_dump`` and ``pg_restore`` run in the worker itself
    and connect over TCP as the store's migrator (or the drill server's superuser).

    The password is read from ``password_file`` at use time and handed to the child only
    through a ``PGPASSFILE`` written with mode 0600 into a new directory under
    ``passfile_root`` (a tmpfs in the container; ``None``: the system temporary directory) and
    deleted when the child has finished. It is never on a command line or in the environment.
    """

    host: str
    port: int
    user: str
    password_file: Path = field(repr=False)
    passfile_root: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not _TCP_HOST.fullmatch(self.host):
            raise ValueError("bad database host")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("bad database port")
        if not isinstance(self.user, str) or not _ROLE_NAME.fullmatch(self.user):
            raise ValueError("bad database role")


def read_password_file(path: Path) -> str:
    """One line of printable ASCII (a role password file of CONTAINER_PLATFORM 2.5)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        raise MaintenanceError("A database password file cannot be read.") from None
    try:
        password = raw.decode("ascii").rstrip("\r\n")
    except UnicodeDecodeError:
        password = ""
    if not password or len(raw) > 1024 or not password.isprintable():
        raise MaintenanceError("A database password file is not one line of printable text.")
    return password


def _pgpass_field(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _child_environment() -> dict[str, str]:
    env = {name: os.environ[name] for name in _CHILD_ENV if name in os.environ}
    env.setdefault("PATH", os.defpath)
    return env


@contextmanager
def tcp_environment(login: TcpLogin, database: str) -> Iterator[dict[str, str]]:
    """The child environment for ``login``: a private ``PGPASSFILE``, removed afterwards.

    ``require_auth`` is SCRAM-SHA-256 (``PGREQUIREAUTH``, CONTAINER_PLATFORM 4.11 M2).
    """
    if not _DATABASE_NAME.fullmatch(database):
        raise ValueError("bad database name")
    password = read_password_file(login.password_file)
    root = None if login.passfile_root is None else str(login.passfile_root)
    directory = Path(tempfile.mkdtemp(prefix="phi-pg-", dir=root))
    path = directory / "pgpass"
    try:
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0))
        descriptor = os.open(path, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            line = ":".join(_pgpass_field(value) for value in (
                login.host, str(login.port), database, login.user, password))
            os.write(descriptor, (line + "\n").encode("ascii"))
        finally:
            os.close(descriptor)
        env = _child_environment()
        env.update({
            "PGPASSFILE": str(path),
            "PGREQUIREAUTH": "scram-sha-256",
            "PGSSLMODE": "disable",
            "PGGSSENCMODE": "disable",
            "PGCONNECT_TIMEOUT": "10",
            "PGAPPNAME": "phi-backup",
        })
        yield env
    finally:
        path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            directory.rmdir()


def _tcp_arguments(login: TcpLogin) -> list[str]:
    return ["--host", login.host, "--port", str(login.port), "--username", login.user,
            "--no-password"]


@dataclass(frozen=True)
class DumpSource:
    """One database to back up.

    ``connect`` returns a new, non-autocommit psycopg connection as a role that can read every
    table of the store (its migrator, which owns them). Host mode: ``exec_prefix`` runs a
    command inside the PostgreSQL container, where ``pg_dump`` connects as ``postgres`` over the
    local socket. Container mode (CONT-07): ``tcp`` names the migrator login ``pg_dump`` uses
    over the ``db`` network, normally with an empty ``exec_prefix``; the snapshot is exported
    and imported by the same role.
    """

    store: str
    database: str
    connect: Callable[[], Any] = field(repr=False)
    exec_prefix: tuple[str, ...]
    tcp: TcpLogin | None = None


@dataclass(frozen=True)
class BackupResult:
    path: Path
    manifest: dict[str, Any] = field(repr=False)


def store_tables(conn: Any, store: str) -> list[str]:
    schema = STORES[store][0]
    rows = conn.execute(
        "SELECT c.relname FROM pg_catalog.pg_class c"
        " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = %s AND c.relkind IN ('r', 'p') ORDER BY c.relname",
        (schema,),
    ).fetchall()
    return [row[0] for row in rows]


def table_counts(conn: Any, store: str) -> dict[str, int]:
    """Row counts of every table in the store's schema, keyed ``schema.table``."""
    schema = STORES[store][0]
    counts = {}
    for table in store_tables(conn, store):
        counts[f"{schema}.{table}"] = conn.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table))
        ).fetchone()[0]
    return counts


def read_identity_facts(conn: Any, store: str) -> tuple[UUID, str, int]:
    """(instance_id, data_class, newest schema version) of a store."""
    schema, identity_table = STORES[store]
    try:
        rows = conn.execute(
            sql.SQL("SELECT instance_id, data_class FROM {}").format(
                sql.Identifier(schema, identity_table)
            )
        ).fetchall()
        version = conn.execute(
            sql.SQL("SELECT coalesce(max(version), 0) FROM {}").format(
                sql.Identifier(schema, "schema_migrations")
            )
        ).fetchone()[0]
    except psycopg.Error as error:
        raise MaintenanceError(
            f"Cannot read the {store} store's identity ({_sqlstate(error)})."
        ) from None
    if len(rows) != 1:
        raise MaintenanceError(f"The {store} store has no identity row; nothing was backed up.")
    return rows[0][0], rows[0][1], int(version)


def _sqlstate(error: psycopg.Error) -> str:
    text = f"SQLSTATE {error.sqlstate or 'unknown'}"
    constraint = error.diag.constraint_name if error.sqlstate else None
    return f"{text}, constraint {constraint}" if constraint else text


def backup_database(
    source: DumpSource,
    *,
    backup_key: bytes,
    root: Path,
    kind: str,
    stamp: datetime,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    popen: Popen = subprocess.Popen,
    timeout_s: float = 3600.0,
    askme_ledger_snapshot: Callable[[], askme_ledger.Snapshot] | None = None,
    set_id: str | None = None,
) -> BackupResult:
    """Dump one database into an encrypted file with a signed manifest.

    Row counts and the dump come from one snapshot: a REPEATABLE READ transaction on the
    migrator's connection exports it and ``pg_dump --snapshot`` imports it, so the manifest
    matches the dump even while the applications write.

    ``set_id`` (CONT-07, L5): the backup set this file belongs to, recorded in the signed
    manifest. A health manifest also records the identity row's ``key_check`` (a ciphertext of a
    fixed marker, not a secret), so a recovered ``store-key`` can be checked against the set
    before anything is restored or replaced.

    ``askme_ledger_snapshot`` (``phi_local`` only; M6, C10): called after the database
    snapshot and before ``pg_dump``, typically ``lambda: askme_ledger.snapshot(path, keys)``.
    Its copy and ``(count, head_mac, key_generation)`` go into the manifest under its MAC. If it
    raises, nothing is written and :class:`LedgerRefusal` ``ledger_unreadable`` is raised: a
    set never records a count of 0 for a ledger it could not read. Without it the manifest has
    no ``askme_ledger`` entry at all.
    """
    _check_key(backup_key)
    if source.store not in STORES or kind not in KIND_PREFIX:
        raise ValueError("unknown store or kind")
    if askme_ledger_snapshot is not None and source.store != "health":
        raise ValueError("the Ask me ledger belongs to the health store")
    if set_id is not None:
        set_id = str(UUID(set_id))
    root = Path(root)
    try:
        conn = source.connect()
    except psycopg.Error as error:
        raise MaintenanceError(
            f"Cannot connect to {source.database} for the backup ({_sqlstate(error)})."
        ) from None
    partial: Path | None = None
    try:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        try:
            conn.execute("SELECT set_config('statement_timeout', '0', true)")
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            instance_id, data_class, version = read_identity_facts(conn, source.store)
            counts = table_counts(conn, source.store)
            key_check = (
                conn.execute("SELECT key_check FROM health.local_store_identity").fetchone()[0]
                if source.store == "health" else None
            )
        except psycopg.Error as error:
            raise MaintenanceError(
                f"Reading {source.database} for the backup failed ({_sqlstate(error)})."
            ) from None
        if not re.fullmatch(r"[0-9A-F]+-[0-9A-F]+-[0-9]+", snapshot):
            raise MaintenanceError("The server returned an unexpected snapshot name.")
        ledger_copy = _take_ledger_snapshot(askme_ledger_snapshot)
        name = backup_name(kind, source.store, stamp, version)
        final = root / name
        manifest = manifest_path(final)
        if final.exists() or manifest.exists():
            raise MaintenanceError(f"{name} exists already. Nothing was changed; run again.")
        partial = root / f".{name}.partial"
        login = (["--username", "postgres", "--no-password"] if source.tcp is None
                 else _tcp_arguments(source.tcp))
        command = [
            *source.exec_prefix,
            "pg_dump",
            *login,
            "--format",
            "custom",
            f"--snapshot={snapshot}",
            "--dbname",
            source.database,
        ]
        with contextlib.ExitStack() as stack, _private_open(partial) as handle:
            extra = ({} if source.tcp is None
                     else {"env": stack.enter_context(tcp_environment(source.tcp,
                                                                      source.database))})
            encryptor = StreamEncryptor(backup_key, handle, chunk_size=chunk_size)
            process = popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **extra,
            )
            _discard(process.stderr)
            head = b""
            try:
                while True:
                    data = process.stdout.read(READ_SIZE)
                    if not data:
                        break
                    if len(head) < len(DUMP_MAGIC):
                        head += data[: len(DUMP_MAGIC) - len(head)]
                    encryptor.write(data)
                code = process.wait(timeout=timeout_s)
            except BaseException:
                _stop(process)
                raise
            if code != 0:
                raise MaintenanceError(
                    f"pg_dump of {source.database} failed (exit {code}); no backup was written."
                )
            if head != DUMP_MAGIC:
                raise MaintenanceError(
                    f"pg_dump of {source.database} returned no archive; no backup was written."
                )
            digest, size = encryptor.finish()
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(partial, final)
        partial = None
        document = {
            "format": MANIFEST_FORMAT,
            "file": name,
            "kind": kind,
            "store": source.store,
            "database": source.database,
            "created_at": stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "schema_version": version,
            "data_class": data_class,
            "instance_id": str(instance_id),
            "tables": counts,
            "size": size,
            "sha256": digest,
            "encryption": {"scheme": "aes-256-gcm-stream/1", "chunk_size": chunk_size},
        }
        if set_id is not None:
            document["set_id"] = set_id
        if key_check is not None:
            document["key_check"] = bytes(key_check).hex()
        if ledger_copy is not None:
            document["askme_ledger"] = {
                **ledger_copy.manifest_fields(),
                "copy": seal_ledger_copy(backup_key, name, ledger_copy.data),
            }
        sealed = seal_manifest(backup_key, document)
        try:
            _write_private(manifest, (json.dumps(sealed, indent=2) + "\n").encode("utf-8"))
        except BaseException:
            final.unlink(missing_ok=True)
            raise
        return BackupResult(final, sealed)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
        try:
            conn.rollback()
        except psycopg.Error:
            pass
        conn.close()


def _take_ledger_snapshot(
    take: Callable[[], askme_ledger.Snapshot] | None,
) -> askme_ledger.Snapshot | None:
    if take is None:
        return None
    try:
        copy = take()
    except askme_ledger.LedgerError as error:
        raise LedgerRefusal(
            "ledger_unreadable",
            f"The Ask me deletion ledger could not be read or verified ({error.code}); no "
            "backup was written.",
        ) from None
    if not isinstance(copy, askme_ledger.Snapshot):
        raise TypeError("the ledger snapshot callable must return askme_ledger.Snapshot")
    return copy


def _ledger_cipher(backup_key: bytes) -> AESGCM:
    return AESGCM(_hkdf(backup_key, None, ASKME_LEDGER_INFO))


def seal_ledger_copy(backup_key: bytes, file_name: str, data: bytes) -> str:
    """The ledger copy for a manifest: base64(nonce || AES-256-GCM), bound to the dump name."""
    nonce = secrets.token_bytes(_NONCE_BYTES)
    sealed = _ledger_cipher(backup_key).encrypt(
        nonce, data, ASKME_LEDGER_AAD + file_name.encode("ascii"))
    return base64.b64encode(nonce + sealed).decode("ascii")


def askme_ledger_copy(
    manifest: Mapping[str, Any], backup_key: bytes, root_keys: Sequence[bytes]
) -> askme_ledger.Reading:
    """Open and verify the ledger copy of an authenticated ``phi_local`` manifest.

    Returns status ``absent`` when the manifest has no copy, ``ok`` when the copy matches its
    ``(count, head_mac, key_generation)`` under one of ``root_keys`` (C10 e: an older set
    verifies under the key generation it records), and a failing status otherwise. Pass the
    copies of the other openable sets to :class:`AskMeRestore` ``others``.
    """
    facts = manifest.get("askme_ledger")
    if facts is None:
        return askme_ledger.Reading("absent")
    if not isinstance(facts, Mapping) or not isinstance(facts.get("copy"), str):
        return askme_ledger.Reading("damaged")
    try:
        raw = base64.b64decode(facts["copy"].encode("ascii"), validate=True)
        name = str(manifest.get("file", "")).encode("ascii")
        data = _ledger_cipher(backup_key).decrypt(
            raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], ASKME_LEDGER_AAD + name)
    except (ValueError, UnicodeEncodeError, InvalidTag):
        return askme_ledger.Reading("damaged")
    return askme_ledger.check_copy(
        data, count=facts.get("count"), head_mac=facts.get("head_mac"),
        key_generation=facts.get("key_generation"), keys=askme_ledger.keyring(*root_keys))


def remove_stale_partials(root: Path, *, older_than: timedelta = timedelta(days=1)) -> int:
    """Delete ``.<backup>.partial`` files an interrupted backup left behind."""
    removed = 0
    limit = datetime.now(UTC).timestamp() - older_than.total_seconds()
    try:
        entries = list(Path(root).iterdir())
    except OSError:
        return 0
    for entry in entries:
        if _PARTIAL_NAME.fullmatch(entry.name) and entry.is_file():
            try:
                if entry.stat().st_mtime < limit:
                    entry.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


# --------------------------------------------------------------------------- verify, restore


def verify_backup(path: Path, backup_key: bytes) -> dict[str, Any]:
    """Authenticate a backup without a database: manifest MAC, size, SHA-256, every chunk.

    Returns the manifest. Nothing is written anywhere.
    """
    _check_key(backup_key)
    path = Path(path)
    if parse_backup_name(path) is None:
        raise BackupFormatError(f"{path.name} is not a backup file name.")
    manifest = open_manifest(backup_key, manifest_path(path))
    if manifest.get("file") != path.name:
        raise BackupFormatError(f"The manifest beside {path.name} names another file.")
    head = b""
    try:
        with open(path, "rb") as raw:
            reader = _HashingReader(raw)
            for chunk in decrypt_chunks(backup_key, reader):
                if len(head) < len(DUMP_MAGIC):
                    head += chunk[: len(DUMP_MAGIC) - len(head)]
    except OSError:
        raise BackupFormatError(f"Cannot read {path.name}.") from None
    if reader.size != manifest.get("size") or not hmac.compare_digest(
        reader.digest.hexdigest(), str(manifest.get("sha256"))
    ):
        raise BackupFormatError(f"{path.name} does not match its manifest.")
    if head != DUMP_MAGIC:
        raise BackupFormatError(f"{path.name} does not hold a PostgreSQL archive.")
    return manifest


def restore_backup(
    path: Path,
    backup_key: bytes,
    *,
    exec_prefix: Sequence[str],
    database: str,
    popen: Popen = subprocess.Popen,
    timeout_s: float = 3600.0,
    askme: AskMeRestore | None = None,
    tcp: TcpLogin | None = None,
) -> dict[str, Any]:
    """Verify ``path`` completely, then stream it into ``pg_restore`` in one transaction.

    ``pg_restore`` is started only after the whole file and its manifest authenticated (M5),
    and reads the plaintext from its standard input: no decrypted copy touches the disk (M4).

    ``tcp`` (CONT-07): connect over TCP as that login (the store's migrator, or the drill
    server's superuser) with ``--no-owner``, so every object belongs to the restoring role.

    ``askme`` (``phi_local``; C10, M6): after ``pg_restore``, apply the Ask me deletion ledger
    as the migrator before anything is exposed (:func:`apply_askme_ledger`). ``phi_app`` must
    already be locked out (``REVOKE CONNECT``, no sessions); re-grant only after this returns.
    The returned manifest then has the expected row counts after the deletions and the staged
    chain, plus ``askme_ledger_applied``, so :func:`check_restored` still compares exactly.
    A live restore must pass it; a scratch drill may leave it out.
    """
    if askme is not None:
        _check_askme_restore(askme)
    manifest = verify_backup(path, backup_key)
    if askme is not None and manifest.get("store") != "health":
        raise ValueError("the Ask me ledger belongs to the health store")
    login = (["--username", "postgres", "--no-password"] if tcp is None
             else [*_tcp_arguments(tcp), "--no-owner"])
    command = [
        *exec_prefix,
        "pg_restore",
        *login,
        "--dbname",
        database,
        "--exit-on-error",
        "--single-transaction",
    ]
    with contextlib.ExitStack() as stack:
        extra = {} if tcp is None else {"env": stack.enter_context(tcp_environment(tcp,
                                                                                   database))}
        process = popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            **extra,
        )
        _discard(process.stderr)
        try:
            with open(path, "rb") as raw:
                for chunk in decrypt_chunks(backup_key, raw):
                    process.stdin.write(chunk)
            process.stdin.close()
            code = process.wait(timeout=timeout_s)
        except (BrokenPipeError, ConnectionResetError, OSError):
            _stop(process)
            raise MaintenanceError(
                f"pg_restore into {database} stopped early (exit {process.returncode})."
            ) from None
        except BaseException:
            _stop(process)
            raise
    if code != 0:
        raise MaintenanceError(f"pg_restore into {database} failed (exit {code}).")
    if askme is None:
        return manifest
    applied = apply_askme_ledger(manifest, backup_key, askme)
    return expected_after_askme(manifest, applied)


# --------------------------------------------------------------------------- Ask me ledger


@dataclass(frozen=True)
class AskMeRestore:
    """How to apply the Ask me deletion ledger during a restore (ASK_ME.md 7.5, C10, M-5).

    ``connect`` returns a new autocommit connection to the restored database as the migrator.
    ``root_keys`` is the recovered ``store-key`` first (in disaster recovery: only after it was
    unwrapped from the envelope, C10 d), then older generations. ``live`` is the ledger file
    (``askme_ledger.ledger_path()``). ``others`` are :func:`askme_ledger_copy` readings of every
    other set this restore could open; ``skipped_sets`` counts those it could not. Set
    ``live_must_exist`` false only for a restore into an empty system, where the volume is new.
    """

    connect: Callable[[], Any] = field(repr=False)
    root_keys: tuple[bytes, ...] = field(repr=False)
    live: Path
    others: tuple[askme_ledger.Reading, ...] = ()
    live_must_exist: bool = True
    app_role: str = "phi_app"
    skipped_sets: int = 0


@dataclass(frozen=True)
class AskMeApplied:
    """The outcome of applying the ledger. Counts only, no ID."""

    applied: bool
    delete_all: bool = False
    reason: str = "no_askme_tables"
    conversations_deleted: int = 0
    turns_deleted: int = 0
    staged: int = 0
    skipped_sets: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied, "delete_all": self.delete_all, "reason": self.reason,
            "conversations_deleted": self.conversations_deleted,
            "turns_deleted": self.turns_deleted, "staged": self.staged,
            "skipped_sets": self.skipped_sets,
        }


#: Shown to the owner when a restore failed toward deletion (CONTAINER_PLATFORM 7.5).
ASKME_REMOVED_TEXT = (
    "Saved Ask me conversations could not be safely restored and were removed"
)


def _check_askme_restore(askme: AskMeRestore) -> None:
    if not isinstance(askme, AskMeRestore) or not askme.root_keys:
        raise ValueError("an Ask me restore needs the store key")
    for key in askme.root_keys:
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("a store key is 32 bytes")


def apply_askme_ledger(
    manifest: Mapping[str, Any], backup_key: bytes, askme: AskMeRestore
) -> AskMeApplied:
    """Verify the sources, decide (``askme_ledger.plan_restore``) and apply as the migrator."""
    _check_askme_restore(askme)
    restored = askme_ledger_copy(manifest, backup_key, askme.root_keys)
    live = askme_ledger.read(askme.live, askme_ledger.keyring(*askme.root_keys))
    plan = askme_ledger.plan_restore(
        live=live, restored=restored, others=askme.others,
        live_must_exist=askme.live_must_exist)
    try:
        conn = askme.connect()
    except psycopg.Error as error:
        raise LedgerRefusal(
            "askme_ledger_not_applied",
            f"Cannot connect to apply the Ask me ledger ({_sqlstate(error)}). Keep the "
            "application locked out.",
        ) from None
    with conn:
        applied = apply_askme_plan(conn, plan, root_key=askme.root_keys[0],
                                   app_role=askme.app_role)
    if askme.skipped_sets:
        applied = AskMeApplied(**{**applied.as_dict(),
                                  "skipped_sets": applied.skipped_sets + askme.skipped_sets})
    return applied


# Parameters: (listed IDs, the latest ALL time or None, the same time again).
_ASKME_TURNS_TO_DELETE = (
    "SELECT count(*) FROM health.askme_turn WHERE conversation_id IN ("
    "SELECT conversation_id FROM health.askme_conversation"
    " WHERE conversation_id = ANY(%s::uuid[])"
    " OR (%s::timestamptz IS NOT NULL AND created_at <= %s::timestamptz))"
)
_ASKME_DELETE_LEDGERED = (
    "DELETE FROM health.askme_conversation WHERE conversation_id = ANY(%s::uuid[])"
    " OR (%s::timestamptz IS NOT NULL AND created_at <= %s::timestamptz)"
)
_ASKME_LEDGERED_LEFT = (
    "SELECT count(*) FROM health.askme_conversation WHERE conversation_id = ANY(%s::uuid[])"
    " OR (%s::timestamptz IS NOT NULL AND created_at <= %s::timestamptz)"
)


def apply_askme_plan(
    conn: Any, plan: askme_ledger.RestorePlan, *, root_key: bytes, app_role: str = "phi_app"
) -> AskMeApplied:
    """Delete what the plan names and stage its chain, in one transaction (7.5, M-5).

    ``conn`` is an autocommit connection as the migrator. Refuses (``askme_door_open``) while
    ``app_role`` can connect to the database or has a session. A database restored from a set
    older than 0013 has no Ask me tables; nothing is done and ``applied`` is false.
    """
    present = conn.execute(
        "SELECT to_regclass('health.askme_conversation') IS NOT NULL"
        " AND to_regclass('health.askme_ledger_staging') IS NOT NULL"
    ).fetchone()[0]
    if not present:
        return AskMeApplied(applied=False)
    current = conn.execute("SELECT current_user").fetchone()[0]
    door_open = conn.execute(
        "SELECT has_database_privilege(%s, current_database(), 'CONNECT')", (app_role,)
    ).fetchone()[0]
    if current == app_role or door_open or application_sessions(conn, app_role):
        raise LedgerRefusal(
            "askme_door_open",
            "The application role can still reach the restored database. Revoke CONNECT and "
            "end its sessions before the Ask me ledger is applied; nothing was changed.",
        )
    ids = sorted(plan.conversation_ids)
    targets = (ids, plan.cutoff, plan.cutoff)
    rows = askme_ledger.staged_rows(plan.entries, root_key)
    try:
        with conn.transaction():
            if plan.delete_all:
                turns = conn.execute("SELECT count(*) FROM health.askme_turn").fetchone()[0]
                deleted = conn.execute("DELETE FROM health.askme_conversation").rowcount
                left = conn.execute(
                    "SELECT count(*) FROM health.askme_conversation").fetchone()[0]
            else:
                turns = conn.execute(_ASKME_TURNS_TO_DELETE, targets).fetchone()[0]
                deleted = conn.execute(_ASKME_DELETE_LEDGERED, targets).rowcount
                left = conn.execute(_ASKME_LEDGERED_LEFT, targets).fetchone()[0]
            conn.execute("DELETE FROM health.askme_ledger_staging")
            if rows:
                with conn.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO health.askme_ledger_staging"
                        " (ordinal, entry, mac, key_generation) VALUES (%s, %s, %s, %s)",
                        [(row.ordinal, row.entry, row.mac, row.key_generation) for row in rows],
                    )
            if left:
                raise LedgerRefusal(
                    "askme_ledger_not_applied",
                    "Ledgered Ask me conversations are still present; the change was rolled "
                    "back. Keep the application locked out.",
                )
    except psycopg.Error as error:
        raise LedgerRefusal(
            "askme_ledger_not_applied",
            f"Applying the Ask me ledger failed and was rolled back ({_sqlstate(error)}). "
            "Keep the application locked out.",
        ) from None
    return AskMeApplied(
        applied=True, delete_all=plan.delete_all, reason=plan.reason,
        conversations_deleted=deleted, turns_deleted=turns, staged=len(rows),
        skipped_sets=plan.skipped)


def expected_after_askme(manifest: Mapping[str, Any], applied: AskMeApplied) -> dict[str, Any]:
    """The manifest with the row counts the database must have after the ledger was applied."""
    result = dict(manifest)
    result["askme_ledger_applied"] = applied.as_dict()
    tables = manifest.get("tables")
    if applied.applied and isinstance(tables, Mapping):
        expected = dict(tables)
        for table, removed in (("health.askme_conversation", applied.conversations_deleted),
                               ("health.askme_turn", applied.turns_deleted)):
            if table in expected:
                expected[table] = expected[table] - removed
        if "health.askme_ledger_staging" in expected:
            expected["health.askme_ledger_staging"] = applied.staged
        result["tables"] = expected
    return result


def manifest_key_check(manifest: Mapping[str, Any], root_key: bytes) -> bool | None:
    """Whether ``root_key`` opens the ``key_check`` an authenticated health manifest records.

    ``None`` when the manifest has no ``key_check`` (written before CONT-07). Nothing is read
    from any database: this is the L5 check a restore runs before it replaces a secret.
    """
    from .identity import key_check_matches

    value, instance = manifest.get("key_check"), manifest.get("instance_id")
    if not isinstance(value, str) or not isinstance(instance, str):
        return None
    try:
        return key_check_matches(root_key, UUID(instance), bytes.fromhex(value))
    except ValueError:
        return False


def check_restored(
    conn: Any,
    manifest: Mapping[str, Any],
    *,
    root_key: bytes | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Check a restored database against its manifest (LOCAL_STORAGE.md 6.2 step 3).

    ``conn`` is an autocommit connection as the store's migrator. Returns the lines to print;
    raises :class:`MaintenanceError` on the first failed check. The health store also needs
    ``root_key`` (``store-key``) for the key check and the decrypt checks.
    """
    from . import migrate
    from .identity import read_identity

    store = manifest.get("store")
    if store not in STORES:
        raise MaintenanceError("The manifest names an unknown store.")
    lines = []
    instance_id, data_class, version = read_identity_facts(conn, store)
    if str(instance_id) != manifest.get("instance_id") or data_class != manifest.get(
        "data_class"
    ):
        raise MaintenanceError("The restored identity row does not match the manifest.")
    if version != manifest.get("schema_version"):
        raise MaintenanceError(
            f"The restored schema is at {version:04d}, the manifest says "
            f"{manifest.get('schema_version')}."
        )
    try:
        code = migrate.status(
            conn, migrations_dir, expect_class=data_class, schema=STORES[store][0]
        )
    except migrate.MigrationError as error:
        raise MaintenanceError(
            f"migrate status on the restored {store} store failed (exit {error.code})."
        ) from None
    if code == migrate.EXIT_OK:
        lines.append(f"migrate status: current at {version:04d}")
    elif code == migrate.EXIT_PENDING:
        lines.append(
            f"migrate status: at {version:04d}; newer migrations in this checkout are pending "
            "(expected for an older backup)"
        )
    else:
        raise MaintenanceError(f"migrate status on the restored {store} store exited {code}.")
    counts = table_counts(conn, store)
    expected = manifest.get("tables")
    if counts != expected:
        differing = sorted(
            set(counts) ^ set(expected or {})
            | {name for name in counts if expected and counts[name] != expected.get(name)}
        )
        raise MaintenanceError(
            "Row counts differ from the manifest in: " + ", ".join(differing[:20])
        )
    lines.append(f"row counts: {len(counts)} tables, {sum(counts.values())} rows, all equal")
    if store == "health":
        if root_key is None:
            raise MaintenanceError("The key check needs the store key.")
        from .contracts import LocalStorageUnavailable

        try:
            read_identity(conn, root_key, data_class)
        except LocalStorageUnavailable as error:
            raise MaintenanceError(
                f"The key check failed on the restored database ({error.reason})."
            ) from None
        lines.append("key check: passed")
        lines.append(_check_archive(conn, root_key))
        lines.append(_check_document(conn, root_key))
    return lines


def _check_archive(conn: Any, root_key: bytes) -> str:
    row = conn.execute(
        "SELECT content_key, payload_enc FROM health.apple_archive_record"
        " ORDER BY archive_id LIMIT 1"
    ).fetchone()
    if row is None:
        return "archived record: none stored, nothing to decrypt"
    content_key, sealed = bytes(row[0]), bytes(row[1])
    cipher = AESGCM(derive_key(root_key, ARCHIVE_ENCRYPTION))
    try:
        payload = cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], content_key)
    except InvalidTag:
        raise MaintenanceError("An archived record did not decrypt.") from None
    expected = hmac.digest(derive_key(root_key, ARCHIVE_IDENTITY), payload, "sha256")
    if not hmac.compare_digest(expected, content_key):
        raise MaintenanceError("An archived record does not match its digest.")
    return "archived record: one decrypted and matched its digest"


def _check_document(conn: Any, root_key: bytes) -> str:
    row = conn.execute(
        "SELECT d.document_id, d.byte_size, d.content_key, c.content_enc"
        " FROM health.clinical_document d"
        " JOIN health.clinical_document_content c USING (document_id)"
        " ORDER BY d.created_at, d.document_id LIMIT 1"
    ).fetchone()
    if row is None:
        return "document: none stored, nothing to decrypt"
    document_id, byte_size, content_key, sealed = row[0], row[1], bytes(row[2]), bytes(row[3])
    cipher = AESGCM(derive_key(root_key, CLINICAL_CONTENT))
    associated = f"content:{document_id.hex}".encode("ascii")
    try:
        content = cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], associated)
    except InvalidTag:
        raise MaintenanceError("A document did not decrypt.") from None
    expected = hmac.digest(derive_key(root_key, CLINICAL_IDENTITY), content, "sha256")
    if len(content) != byte_size or not hmac.compare_digest(expected, content_key):
        raise MaintenanceError("A document does not match its size or digest.")
    return "document: one decrypted and matched its size and digest"


# --------------------------------------------------------------------------- retention


def retention_plan(
    files: Iterable[BackupFile], *, daily: int = RETAIN_DAILY, weekly: int = RETAIN_WEEKLY
) -> tuple[list[BackupFile], list[BackupFile]]:
    """Split scheduled backups into (keep, delete): ``daily`` days and ``weekly`` more weeks.

    Per store: the newest backup of each of the ``daily`` most recent days that have one, then
    the newest of each of the ``weekly`` most recent ISO weeks not already covered by a kept
    daily. The newest backup is always kept. Other kinds are never returned.
    """
    keep: list[BackupFile] = []
    delete: list[BackupFile] = []
    scheduled = [item for item in files if item.kind == "scheduled"]
    for store in STORE_LABEL:
        mine = sorted(
            (item for item in scheduled if item.store == store),
            key=lambda item: item.stamp,
            reverse=True,
        )
        kept: list[BackupFile] = []
        days: list = []
        for item in mine:
            day = item.stamp.date()
            if day not in days and len(days) < daily:
                days.append(day)
                kept.append(item)
        covered = {item.stamp.isocalendar()[:2] for item in kept}
        weeks: list = []
        for item in mine:
            week = item.stamp.isocalendar()[:2]
            if item in kept or week in covered or week in weeks or len(weeks) >= weekly:
                continue
            weeks.append(week)
            kept.append(item)
        if mine and mine[0] not in kept:
            kept.append(mine[0])
        keep.extend(kept)
        delete.extend(item for item in mine if item not in kept)
    return keep, delete


def delete_backups(files: Iterable[BackupFile]) -> tuple[int, int]:
    """Delete backup files and their manifests. Returns (deleted, failed)."""
    deleted = failed = 0
    for item in files:
        try:
            item.path.unlink(missing_ok=True)
            item.manifest.unlink(missing_ok=True)
            deleted += 1
        except OSError:
            failed += 1
    return deleted, failed


# --------------------------------------------------------------------------- research prune


def prune_research(
    conn: Any,
    *,
    now: datetime | None = None,
    apply: bool = False,
    migrator_role: str = RESEARCH_MIGRATOR_ROLE,
) -> dict[str, int]:
    """Count, or with ``apply`` delete, research rows past retention (RESEARCH_LAYER.md 3.5).

    Runs as the research migrator, the only role that can delete ``model_request``,
    ``fetch_run`` and ``index_run``. Runs and builds still open are kept. One transaction.
    """
    now = datetime.now(UTC) if now is None else now
    current = conn.execute("SELECT current_user").fetchone()[0]
    if current != migrator_role:
        raise MaintenanceError(f"prune must connect as {migrator_role}, not another role.")
    present = conn.execute(
        "SELECT to_regclass('research.store_identity') IS NOT NULL"
    ).fetchone()[0]
    if not present or conn.execute("SELECT count(*) FROM research.store_identity").fetchone()[
        0
    ] != 1:
        raise MaintenanceError("This is not a migrated research database with an identity row.")
    results: dict[str, int] = {}
    try:
        with conn.transaction():
            for table, column, days, finished_only in RESEARCH_RETENTION:
                condition = sql.SQL("{} < %s").format(sql.Identifier(column))
                if finished_only:
                    condition += sql.SQL(" AND finished_at IS NOT NULL")
                target = sql.Identifier("research", table)
                cutoff = now - timedelta(days=days)
                if apply:
                    cursor = conn.execute(
                        sql.SQL("DELETE FROM {} WHERE ").format(target) + condition, (cutoff,)
                    )
                    results[table] = cursor.rowcount
                else:
                    results[table] = conn.execute(
                        sql.SQL("SELECT count(*) FROM {} WHERE ").format(target) + condition,
                        (cutoff,),
                    ).fetchone()[0]
    except psycopg.Error as error:
        raise MaintenanceError(f"Research prune failed ({_sqlstate(error)}).") from None
    return results


# --------------------------------------------------------------------------- reset


@dataclass(frozen=True)
class ScopeSize:
    scope: str
    tables: int
    rows: int
    bytes: int


def reset_tables(scopes: Iterable[str]) -> list[str]:
    """The tables a reset of ``scopes`` truncates, with their derived tables, each once."""
    chosen = set(scopes)
    tables: list[str] = []
    for scope in RESET_SCOPES:
        if scope in chosen:
            for table in (*RESET_SCOPES[scope], *RESET_DERIVED.get(scope, ())):
                if table not in tables:
                    tables.append(table)
    return tables


def check_identity_present(conn: Any, expected_class: str) -> None:
    present = conn.execute(
        "SELECT to_regclass('health.local_store_identity') IS NOT NULL"
    ).fetchone()[0]
    rows = (
        conn.execute("SELECT data_class FROM health.local_store_identity").fetchall()
        if present
        else []
    )
    if len(rows) != 1:
        raise MaintenanceError("The database has no identity row; reset refuses to touch it.")
    if rows[0][0] != expected_class:
        raise MaintenanceError(
            f"The database's class is not '{expected_class}'; reset refuses to touch it."
        )


def application_sessions(conn: Any, app_role: str = "phi_app") -> int:
    """Other sessions on this database as the application role (dashboard, receiver, scripts)."""
    return conn.execute(
        "SELECT count(*) FROM pg_catalog.pg_stat_activity"
        " WHERE datname = current_database() AND pid <> pg_backend_pid() AND usename = %s",
        (app_role,),
    ).fetchone()[0]


def reset_inventory(conn: Any, scopes: Iterable[str]) -> list[ScopeSize]:
    sizes = []
    for scope in RESET_SCOPES:
        if scope not in scopes:
            continue
        rows = size = 0
        for table in RESET_SCOPES[scope]:
            name = sql.Identifier("health", table)
            rows += conn.execute(sql.SQL("SELECT count(*) FROM {}").format(name)).fetchone()[0]
            size += conn.execute(
                "SELECT pg_total_relation_size(%s::regclass)", (f"health.{table}",)
            ).fetchone()[0]
        sizes.append(ScopeSize(scope, len(RESET_SCOPES[scope]), rows, size))
    return sizes


def egress_titles(conn: Any) -> tuple[int, int]:
    """(sends recorded, sends whose document title is still present)."""
    return conn.execute(
        "SELECT count(*), count(document_title) FROM health.egress_log"
    ).fetchone()


def clear_scopes(
    conn: Any,
    scopes: Iterable[str],
    *,
    lock_timeout_ms: int = 5000,
    record_reset: Callable[[frozenset[str]], object] | None = None,
) -> int:
    """Truncate the scopes' tables in one transaction as the migrator (L10: no CASCADE).

    When clinical records are cleared, the send record is kept with its titles blanked (D4);
    ``phi_app`` cannot UPDATE ``egress_log``, so this runs as the migrator. Returns the number
    of titles blanked. ``conn`` must be in autocommit mode.

    N2 (C13): a reset of a conversation-deleting scope (``askme``; a full reset lists it)
    first calls ``record_reset(scopes)``. In host mode that is
    ``AskMeLedger.from_environment(store_key).record_reset``, which appends ``ALL <now>``; a
    worker that cannot write the ledger passes a check that the dashboard recorded it, such as
    ``lambda _: askme_ledger.require_reset_recorded(path, keys, queued_at)``. Without it, or if
    it raises, the reset is refused with :class:`LedgerRefusal` ``ledger_unavailable`` and
    nothing is truncated. Resets of derived index data only (``clinical``, ``journal``) need no
    ledger entry.
    """
    scopes = set(scopes)
    tables = reset_tables(scopes)
    if not tables:
        raise ValueError("no scope chosen")
    if scopes & CONVERSATION_SCOPES:
        refusal = LedgerRefusal(
            "ledger_unavailable",
            "The Ask me deletion ledger did not record this reset, so it was refused; nothing "
            "was changed.",
        )
        if record_reset is None:
            raise refusal
        try:
            record_reset(frozenset(scopes))
        except Exception:  # noqa: BLE001 - any failure to record refuses the reset (N2)
            raise refusal from None
    blanked = 0
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{lock_timeout_ms}ms",))
            conn.execute(
                sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY").format(
                    sql.SQL(", ").join(sql.Identifier("health", table) for table in tables)
                )
            )
            if "clinical" in scopes:
                blanked = conn.execute(
                    "UPDATE health.egress_log SET document_title = NULL"
                    " WHERE document_title IS NOT NULL"
                ).rowcount
    except psycopg.Error as error:
        raise MaintenanceError(
            f"Clearing the database failed and was rolled back ({_sqlstate(error)})."
        ) from None
    return blanked


def vacuum_scopes(conn: Any, scopes: Iterable[str]) -> None:
    for table in reset_tables(set(scopes)):
        conn.execute(sql.SQL("VACUUM (ANALYZE) {}").format(sql.Identifier("health", table)))


def remaining_rows(conn: Any, scopes: Iterable[str]) -> int:
    return sum(
        conn.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
        ).fetchone()[0]
        for table in reset_tables(set(scopes))
    )


def empty_spool(home: Path) -> tuple[int, int]:
    """Delete spooled uploads and quarantined files. Returns (deleted, failed)."""
    from .spool import _SPOOL_ID, QUARANTINE_DIR, SPOOL_DIR, SUFFIX

    deleted = failed = 0
    directory = Path(home) / SPOOL_DIR
    for folder in (directory, directory / QUARANTINE_DIR):
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.endswith(SUFFIX) and _SPOOL_ID.fullmatch(name[: -len(SUFFIX)]):
                try:
                    entry.unlink()
                    deleted += 1
                except OSError:
                    failed += 1
    return deleted, failed


def spool_depth(home: Path) -> tuple[int, int]:
    """(waiting, quarantined) spool files, counted by name only."""
    from .spool import _SPOOL_ID, QUARANTINE_DIR, SPOOL_DIR, SUFFIX

    counts = []
    directory = Path(home) / SPOOL_DIR
    for folder in (directory, directory / QUARANTINE_DIR):
        try:
            names = [entry.name for entry in folder.iterdir() if entry.is_file()]
        except OSError:
            names = []
        counts.append(
            sum(
                1
                for name in names
                if name.endswith(SUFFIX) and _SPOOL_ID.fullmatch(name[: -len(SUFFIX)])
            )
        )
    return counts[0], counts[1]
