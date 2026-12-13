"""Encrypted upload spool for the receiver (LOCAL_STORAGE.md 1.4, 4.4 and 9.1 M2).

While the database is unreachable the receiver authenticates and validates an upload as usual,
then appends it here and answers ``202``. A drain replays the files oldest first through the
normal ``save`` path once the database is back.

Layout, under ``<profile>/spool/``::

    <spool_id>.spool            one upload, encrypted
    .tmp-<random>.part          a write in progress; removed at start-up
    quarantine/<spool_id>.spool a file that cannot be stored, still encrypted

``spool_id`` is ``YYYYMMDDTHHMMSSffffffZ-<16 hex>``: the UTC receipt time to the microsecond,
nudged forward when needed so that names sort in arrival order, and a random suffix.

File format (version 1)::

    b"PHISPOOL" || 0x01 || nonce (12 bytes) || AES-256-GCM ciphertext and tag

The key is derived from ``store-key`` under ``upload spool v1``. The associated data is the 9-byte
header followed by the ASCII ``spool_id``, so a file renamed to change its place in the order, or
moved between spools of different keys, fails to decrypt. The plaintext is a 4-byte big-endian
length, a UTF-8 JSON object ``{"route": ..., "received_at": ...}`` of that length, and the raw
request body.

Writes go to a temporary file, are flushed with ``fsync`` and renamed into place, so a crash
leaves either the whole file or none. A file is deleted only after ``replay`` returns, that is
after its transaction committed; a crash in between replays it again, which section 4.4 makes
harmless.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import struct
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import derive_key
from .contracts import LocalStorageError, LocalStorageUnavailable, StorageRejected, map_error

SPOOL_DIR = "spool"
QUARANTINE_DIR = "quarantine"
SPOOL_PURPOSE = "upload spool v1"
SUFFIX = ".spool"
MAX_FILES = 64
MAX_BYTES = 256 * 1024 * 1024
#: Failures (other than "database unavailable") after which a file is quarantined.
MAX_ATTEMPTS = 3
#: Seconds a client should wait after a "spool full" 503.
SPOOL_FULL_RETRY_AFTER = 60

MAGIC = b"PHISPOOL"
FORMAT_VERSION = 1
HEADER = MAGIC + bytes([FORMAT_VERSION])
_NONCE_BYTES = 12
_LENGTH = struct.Struct(">I")
_SPOOL_ID = re.compile(r"(\d{8}T\d{12})Z-[0-9a-f]{16}")
_ROUTE = re.compile(r"/[\x21-\x7e]{0,199}")
_STAMP = "%Y%m%dT%H%M%S%f"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class SpoolFull(Exception):
    """The spool holds ``MAX_FILES`` files or ``MAX_BYTES`` bytes. Maps to ``503``."""

    status_code = 503
    reason = "spool_full"

    def __init__(self, retry_after: int = SPOOL_FULL_RETRY_AFTER):
        self.retry_after = retry_after
        super().__init__("Upload spool is full")

    def headers(self) -> dict[str, str]:
        return {"Retry-After": str(self.retry_after)}


class SpoolFormatError(ValueError):
    """A spool file is not in the expected format or does not decrypt."""


@dataclass(frozen=True)
class SpooledUpload:
    """One upload as received. ``spool_id`` is stable across replays of the same file."""

    spool_id: str
    route: str
    received_at: datetime
    body: bytes = field(repr=False)


@dataclass
class DrainReport:
    replayed: int = 0
    #: ``(spool_id, cause)`` with cause ``sqlstate XXXXX``, ``rejected``, ``unreadable`` or
    #: ``attempts``. Never an exception text.
    quarantined: list[tuple[str, str]] = field(default_factory=list)
    #: Files still waiting after this pass.
    remaining: int = 0
    #: Why the pass stopped early: an unavailable reason code (``starting``, ...), ``failed``
    #: (retry later; counted towards ``MAX_ATTEMPTS``) or ``io``. ``None`` when it ran dry.
    stopped: str | None = None


Replay = Callable[[SpooledUpload], object]


class UploadSpool:
    def __init__(
        self,
        home: Path,
        root_key: bytes,
        *,
        max_files: int = MAX_FILES,
        max_bytes: int = MAX_BYTES,
        max_attempts: int = MAX_ATTEMPTS,
        clock: Callable[[], datetime] | None = None,
    ):
        if max_files < 1 or max_bytes < 1 or max_attempts < 1:
            raise ValueError("spool limits must be positive")
        self.directory = Path(home) / SPOOL_DIR
        self.quarantine_directory = self.directory / QUARANTINE_DIR
        self._cipher = AESGCM(derive_key(root_key, SPOOL_PURPOSE))
        self._max_files = max_files
        self._max_bytes = max_bytes
        self._max_attempts = max_attempts
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._drain_lock = threading.Lock()
        self._attempts: dict[str, int] = {}
        self._last_micros = 0
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.quarantine_directory.mkdir(mode=0o700, exist_ok=True)
        for leftover in self.directory.glob(".tmp-*.part"):
            # An interrupted write never became a spool file; nothing was acknowledged for it.
            leftover.unlink(missing_ok=True)

    # ----------------------------------------------------------------- state

    def pending(self) -> list[str]:
        """Spool IDs waiting to be replayed, oldest first."""
        names = (
            path.name[: -len(SUFFIX)]
            for path in self.directory.iterdir()
            if path.is_file() and path.name.endswith(SUFFIX)
        )
        return sorted(name for name in names if _SPOOL_ID.fullmatch(name))

    def depth(self) -> int:
        return len(self.pending())

    def size_bytes(self) -> int:
        return self._used_bytes(self.pending())

    def _used_bytes(self, pending: list[str]) -> int:
        total = 0
        for spool_id in pending:
            try:
                total += self._path(spool_id).stat().st_size
            except FileNotFoundError:
                continue  # replayed by the drain since the listing
        return total

    def quarantine_count(self) -> int:
        return sum(
            1
            for path in self.quarantine_directory.iterdir()
            if path.is_file() and path.name.endswith(SUFFIX)
        )

    def status(self) -> dict:
        """Counts only, for ``local_storage status`` and the status route."""
        pending = self.pending()
        return {
            "depth": len(pending),
            "bytes": self._used_bytes(pending),
            "quarantined": self.quarantine_count(),
        }

    # ----------------------------------------------------------------- write

    def append(self, route: str, body: bytes, *, received_at: datetime | None = None) -> str:
        """Store one upload. Returns its ``spool_id``. Raises :class:`SpoolFull`."""
        if not isinstance(route, str) or not _ROUTE.fullmatch(route):
            raise ValueError("route must be an absolute request path")
        if not isinstance(body, bytes | bytearray | memoryview):
            raise TypeError("body must be bytes")
        body = bytes(body)
        received_at = self._clock() if received_at is None else received_at
        if received_at.tzinfo is None or received_at.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        received_at = received_at.astimezone(UTC)
        meta = json.dumps(
            {"route": route, "received_at": received_at.isoformat()}, separators=(",", ":")
        ).encode("utf-8")
        plaintext = _LENGTH.pack(len(meta)) + meta + body
        size = len(HEADER) + _NONCE_BYTES + len(plaintext) + 16

        with self._lock:
            pending = self.pending()
            used = self._used_bytes(pending)
            if len(pending) >= self._max_files or used + size > self._max_bytes:
                raise SpoolFull()
            micros = _micros(received_at)
            newest = max([self._last_micros, *(_id_micros(spool_id) for spool_id in pending)])
            micros = max(micros, newest + 1)
            spool_id = _id_for(micros)
            nonce = secrets.token_bytes(_NONCE_BYTES)
            data = HEADER + nonce + self._cipher.encrypt(nonce, plaintext, _aad(spool_id))
            self._write_atomically(self._path(spool_id), data)
            self._last_micros = micros
        return spool_id

    def _write_atomically(self, destination: Path, data: bytes) -> None:
        temporary = self.directory / f".tmp-{secrets.token_hex(8)}.part"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        _fsync_directory(self.directory)

    # ----------------------------------------------------------------- read

    def read(self, spool_id: str) -> SpooledUpload:
        """Decrypt one pending file. Raises :class:`SpoolFormatError`."""
        return self._decode(spool_id, self._path(spool_id).read_bytes())

    def _decode(self, spool_id: str, data: bytes) -> SpooledUpload:
        if not _SPOOL_ID.fullmatch(spool_id):
            raise SpoolFormatError("bad spool id")
        if not data.startswith(MAGIC):
            raise SpoolFormatError("not a spool file")
        if data[: len(HEADER)] != HEADER:
            raise SpoolFormatError("unsupported spool format version")
        nonce = data[len(HEADER) : len(HEADER) + _NONCE_BYTES]
        try:
            plaintext = self._cipher.decrypt(
                nonce, data[len(HEADER) + _NONCE_BYTES :], _aad(spool_id)
            )
        except (InvalidTag, ValueError):
            raise SpoolFormatError("spool file does not decrypt") from None
        try:
            (length,) = _LENGTH.unpack_from(plaintext)
            meta = json.loads(plaintext[_LENGTH.size : _LENGTH.size + length].decode("utf-8"))
            route = meta["route"]
            received_at = datetime.fromisoformat(meta["received_at"])
        except (struct.error, ValueError, KeyError, TypeError):
            raise SpoolFormatError("spool file metadata is malformed") from None
        if not isinstance(route, str) or received_at.tzinfo is None:
            raise SpoolFormatError("spool file metadata is malformed")
        return SpooledUpload(
            spool_id=spool_id,
            route=route,
            received_at=received_at,
            body=plaintext[_LENGTH.size + length :],
        )

    # ----------------------------------------------------------------- drain

    def drain(self, replay: Replay, *, limit: int | None = None) -> DrainReport:
        """Replay pending files oldest first; delete each after ``replay`` returns.

        ``replay`` stores one upload in one transaction. How its outcome is handled:

        * returns: the file is deleted.
        * raises :class:`LocalStorageUnavailable`: the pass stops; nothing is counted.
        * raises :class:`StorageRejected`, or a ``psycopg.Error`` of SQLSTATE class 22 or 23:
          the file moves to ``quarantine/`` and the pass continues. ``replay`` should raise
          ``StorageRejected`` itself for any refusal that would repeat on every attempt.
        * raises anything else: the failure is counted. At ``max_attempts`` the file is
          quarantined and the pass continues; before that the pass stops, so later files keep
          their order behind it.

        A file that does not decrypt or parse is quarantined at once.
        """
        report = DrainReport()
        with self._drain_lock:
            while limit is None or report.replayed < limit:
                pending = self.pending()
                if not pending:
                    break
                spool_id = pending[0]
                outcome = self._replay_one(spool_id, replay, report)
                if outcome is not None:
                    report.stopped = outcome
                    break
            report.remaining = self.depth()
        return report

    def _replay_one(self, spool_id: str, replay: Replay, report: DrainReport) -> str | None:
        """Handle one file. Returns a stop reason, or ``None`` to continue."""
        try:
            upload = self.read(spool_id)
        except SpoolFormatError:
            return self._quarantine(spool_id, "unreadable", report)
        except OSError:
            return self._count_failure(spool_id, report)
        try:
            replay(upload)
        except Exception as error:  # noqa: BLE001 - classified below, never printed
            mapped = error if isinstance(error, LocalStorageError) else _maybe_map(error)
            if isinstance(mapped, LocalStorageUnavailable):
                return mapped.reason
            if isinstance(mapped, StorageRejected):
                cause = f"sqlstate {mapped.sqlstate}" if mapped.sqlstate else "rejected"
                return self._quarantine(spool_id, cause, report)
            return self._count_failure(spool_id, report)
        try:
            self._path(spool_id).unlink()
        except OSError:
            # Stored but not removed: the next pass replays it, which is idempotent.
            return "io"
        self._attempts.pop(spool_id, None)
        report.replayed += 1
        return None

    def _count_failure(self, spool_id: str, report: DrainReport) -> str | None:
        attempts = self._attempts.get(spool_id, 0) + 1
        self._attempts[spool_id] = attempts
        if attempts >= self._max_attempts:
            return self._quarantine(spool_id, "attempts", report)
        return "failed"

    def _quarantine(self, spool_id: str, cause: str, report: DrainReport) -> str | None:
        try:
            os.replace(self._path(spool_id), self.quarantine_directory / f"{spool_id}{SUFFIX}")
        except OSError:
            return "io"
        _fsync_directory(self.directory)
        self._attempts.pop(spool_id, None)
        report.quarantined.append((spool_id, cause))
        return None

    def _path(self, spool_id: str) -> Path:
        return self.directory / f"{spool_id}{SUFFIX}"


class DrainWorker:
    """Background thread that drains the spool, with back-off while the database is away.

    Call :meth:`wake` after appending or when the pool reports it is ready.
    """

    def __init__(
        self,
        spool: UploadSpool,
        replay: Replay,
        *,
        interval: float = 5.0,
        max_interval: float = 60.0,
        on_report: Callable[[DrainReport], None] | None = None,
    ):
        self._spool = spool
        self._replay = replay
        self._interval = interval
        self._max_interval = max_interval
        self._on_report = on_report
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="upload-spool-drain", daemon=True)

    def start(self) -> DrainWorker:
        self._thread.start()
        return self

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)

    def _run(self) -> None:
        delay = self._interval
        while not self._stop.is_set():
            report = None
            try:
                if self._spool.depth():
                    report = self._spool.drain(self._replay)
            except Exception:  # noqa: BLE001 - keep the worker alive; retry with back-off
                report = DrainReport(stopped="io")
            if report is not None and self._on_report is not None:
                self._on_report(report)
            delay = (
                min(delay * 2, self._max_interval)
                if report is not None and report.stopped
                else self._interval
            )
            self._wake.wait(delay)
            self._wake.clear()


def _maybe_map(error: Exception) -> LocalStorageError | None:
    try:
        import psycopg
    except ImportError:  # pragma: no cover - psycopg is a pinned dependency
        return None
    return map_error(error) if isinstance(error, psycopg.Error) else None


def _aad(spool_id: str) -> bytes:
    return HEADER + spool_id.encode("ascii")


def _micros(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1)


def _id_micros(spool_id: str) -> int:
    match = _SPOOL_ID.fullmatch(spool_id)
    stamp = datetime.strptime(match.group(1), _STAMP).replace(tzinfo=UTC)
    return _micros(stamp)


def _id_for(micros: int) -> str:
    stamp = (_EPOCH + timedelta(microseconds=micros)).strftime(_STAMP)
    return f"{stamp}Z-{secrets.token_hex(8)}"


def _fsync_directory(directory: Path) -> None:
    # Makes the rename durable on POSIX. Windows cannot open a directory this way; NTFS
    # journals the rename itself.
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
