"""Ask me deletion ledger (docs/architecture/ASK_ME.md 7.5, 7.6, C6, C10, C13; ADR-022, ADR-010).

A deleted conversation must stay deleted when an older backup is restored. The database cannot
remember that, so this file on the ``askme-ledger`` volume does: one line per deletion, never
rewritten except to re-key it or to extend it from a restore. It holds UTC times and
conversation UUIDs only, never a title, question or answer.

File format (``ledger`` in the directory named by ``PHI_ASKME_LEDGER_DIR``)::

    phi-askme-ledger/1 <key generation>\\n
    <UTC ISO time, microseconds> <conversation uuid or ALL> <mac_i, 64 hex>\\n
    ...

The MAC chain (security re-check item 2)::

    mac_i = HMAC-SHA256(K, "phi askme ledger entry v1" || 0x00 || mac_{i-1} || entry_i)
    mac_0 = 32 zero bytes;  K = derive_key(store-key, "askme ledger v1")

``entry_i`` is the ASCII text ``<time> <uuid or ALL>``. The key generation is the first 8
bytes (hex) of ``HMAC-SHA256(K, "phi askme ledger key id v1")``: it names K without revealing
it, so an older backup set verifies under the key it was written with (C10 e). An ``ALL`` line
means every conversation created at or before that time is gone (delete all, or a reset).

Rules this module enforces:

* Writes create files with mode 0640 set explicitly (``fchmod`` after ``O_EXCL``), never left
  to the umask, and replace files atomically (temporary file, ``fsync``, ``rename``).
* A chain is used only if every MAC verifies. A final line without its newline is a torn
  append that never returned, so it is dropped; any other damage is refused.
* Restore (C10 order: ``phi_app`` locked out, applied as ``phi_migrator``, then re-grant) takes
  the live chain and every verified copy. A copy is adopted when the chain so far is its
  prefix; on a fork the result is the union of deletion entries, because deletion is the safe
  direction. A restored set whose copy does not verify, or a live ledger that cannot be read,
  fails toward deletion: every restored conversation is removed.
* The live chain is never shortened.

Single writer: the dashboard (10001) appends; ``health-worker`` and ``init`` only read. This
module imports no other ``api.askme`` module and no store, so ``localdb.maintenance`` can use
it without loading the chat code. Errors carry fixed text and a code, never a value.
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from ..localdb.config import derive_key

ENV_DIR = "PHI_ASKME_LEDGER_DIR"
FILE_NAME = "ledger"
KEY_PURPOSE = "askme ledger v1"
ENTRY_DOMAIN = b"phi askme ledger entry v1"
KEY_ID_DOMAIN = b"phi askme ledger key id v1"
FORMAT = "phi-askme-ledger/1"
FILE_MODE = 0o640
MAC_BYTES = 32
ZERO_MAC = bytes(MAC_BYTES)
MAX_BYTES = 8 << 20
ALL = "ALL"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
#: Reset scopes that delete conversations (7.6, N2). A full reset lists every scope, so it
#: includes ``askme``; ``all`` is accepted for a route that names a full reset that way.
CONVERSATION_SCOPES = frozenset({"askme", "all"})

_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
_TARGET = r"ALL|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ENTRY = re.compile(rf"({_TIME}) ({_TARGET})", re.ASCII)
_LINE = re.compile(rf"({_TIME} (?:{_TARGET})) ([0-9a-f]{{64}})", re.ASCII)
_HEADER = re.compile(rf"{re.escape(FORMAT)} ([0-9a-f]{{16}})", re.ASCII)
_GENERATION = re.compile(r"[0-9a-f]{16}", re.ASCII)
_HEX_MAC = re.compile(r"[0-9a-f]{64}", re.ASCII)

#: Reading statuses. ``ok`` and ``torn_tail`` give a usable chain; ``missing`` is an empty one.
USABLE = frozenset({"ok", "torn_tail"})
_STATUS_CODE = {
    "unreadable": "ledger_unreadable",
    "missing": "ledger_unreadable",
    "damaged": "ledger_damaged",
    "short": "ledger_damaged",
    "key_unknown": "ledger_key_unknown",
    "too_large": "ledger_too_large",
}
_MESSAGES = {
    "ledger_unavailable": "The Ask me deletion ledger location is not configured.",
    "ledger_unreadable": "The Ask me deletion ledger could not be read.",
    "ledger_damaged": "The Ask me deletion ledger failed verification.",
    "ledger_key_unknown": "The Ask me deletion ledger was written with a key this PC does not "
    "hold.",
    "ledger_too_large": "The Ask me deletion ledger is larger than the limit.",
    "ledger_reset_unrecorded": "The Ask me deletion ledger has no entry for this reset.",
    "ledger_staged_invalid": "The staged Ask me deletion ledger failed verification.",
}


class LedgerError(Exception):
    """A refusal. ``code`` is one of the keys of ``_MESSAGES``; the text is safe to show."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


# --------------------------------------------------------------------------- entries and keys


@dataclass(frozen=True)
class Entry:
    """One ledger line without its MAC. ``target`` is None for ``ALL``."""

    at: datetime
    target: UUID | None

    def __post_init__(self) -> None:
        if not isinstance(self.at, datetime) or self.at.tzinfo is None:
            raise ValueError("a ledger time must be timezone-aware")
        if self.target is not None and not isinstance(self.target, UUID):
            raise ValueError("a ledger target is a UUID or None")
        object.__setattr__(self, "at", self.at.astimezone(UTC))

    @property
    def text(self) -> str:
        target = ALL if self.target is None else str(self.target)
        return f"{self.at.strftime(TIME_FORMAT)} {target}"

    @classmethod
    def parse(cls, text: str) -> Entry:
        match = _ENTRY.fullmatch(text)
        if match is None:
            raise ValueError("not a ledger entry")
        at = datetime.strptime(match[1], TIME_FORMAT).replace(tzinfo=UTC)
        return cls(at, None if match[2] == ALL else UUID(match[2]))


def ledger_key(root_key: bytes) -> bytes:
    """``derive_key(store-key, "askme ledger v1")`` (C10 a)."""
    return derive_key(root_key, KEY_PURPOSE)


def key_generation(key: bytes) -> str:
    """The public name of a ledger MAC key: 16 hex characters."""
    return hmac.digest(key, KEY_ID_DOMAIN, "sha256")[:8].hex()


def keyring(*root_keys: bytes) -> dict[str, bytes]:
    """Ledger MAC keys by generation, for every ``store-key`` given (newest first)."""
    keys: dict[str, bytes] = {}
    for root_key in root_keys:
        key = ledger_key(root_key)
        keys.setdefault(key_generation(key), key)
    return keys


def next_mac(key: bytes, previous: bytes, entry: Entry) -> bytes:
    if len(previous) != MAC_BYTES:
        raise ValueError("a previous MAC is 32 bytes")
    return hmac.digest(key, ENTRY_DOMAIN + b"\x00" + previous + entry.text.encode("ascii"),
                       "sha256")


def chain_macs(entries: Iterable[Entry], key: bytes) -> list[bytes]:
    macs: list[bytes] = []
    previous = ZERO_MAC
    for entry in entries:
        previous = next_mac(key, previous, entry)
        macs.append(previous)
    return macs


@dataclass(frozen=True)
class Chain:
    """A verified chain. ``key_generation`` is None only for the empty chain of a missing file."""

    entries: tuple[Entry, ...] = ()
    key_generation: str | None = None
    macs: tuple[bytes, ...] = field(default=(), repr=False)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def head_mac(self) -> bytes:
        return self.macs[-1] if self.macs else ZERO_MAC


@dataclass(frozen=True)
class Reading:
    """What a file or a backup copy holds.

    ``status``: ``ok``; ``torn_tail`` (an unfinished last append, dropped); ``missing``;
    ``absent`` (a backup manifest without a ledger copy); ``short`` (fewer entries or another
    head MAC than the manifest records); ``damaged``; ``key_unknown``; ``unreadable``;
    ``too_large``. ``chain`` is the verified prefix, empty when nothing verified.
    """

    status: str
    chain: Chain = Chain()

    @property
    def entries(self) -> tuple[Entry, ...]:
        return self.chain.entries


def encode(entries: Sequence[Entry], key: bytes) -> bytes:
    """Canonical file bytes for ``entries`` under ``key``."""
    lines = [f"{FORMAT} {key_generation(key)}"]
    for entry, mac in zip(entries, chain_macs(entries, key), strict=True):
        lines.append(f"{entry.text} {mac.hex()}")
    return ("\n".join(lines) + "\n").encode("ascii")


def decode(data: bytes, keys: Mapping[str, bytes]) -> Reading:
    """Verify file bytes. Never raises for bad input; the status says what was wrong."""
    if len(data) > MAX_BYTES:
        return Reading("too_large")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return Reading("damaged")
    lines = text.split("\n")
    tail = lines.pop()  # "" when the file ends with a newline
    if not lines:
        return Reading("damaged")
    header = _HEADER.fullmatch(lines[0])
    if header is None:
        return Reading("damaged")
    generation = header[1]
    key = keys.get(generation)
    if key is None:
        return Reading("key_unknown", Chain((), generation, ()))
    entries: list[Entry] = []
    macs: list[bytes] = []
    previous = ZERO_MAC
    for line in lines[1:]:
        match = _LINE.fullmatch(line)
        entry = _entry_or_none(match[1]) if match else None
        if entry is None:
            return Reading("damaged", Chain(tuple(entries), generation, tuple(macs)))
        mac = next_mac(key, previous, entry)
        if not hmac.compare_digest(mac.hex(), match[2]):
            return Reading("damaged", Chain(tuple(entries), generation, tuple(macs)))
        entries.append(entry)
        macs.append(mac)
        previous = mac
    chain = Chain(tuple(entries), generation, tuple(macs))
    return Reading("torn_tail" if tail else "ok", chain)


def _entry_or_none(text: str) -> Entry | None:
    try:
        return Entry.parse(text)
    except ValueError:
        return None


# --------------------------------------------------------------------------- files


def ledger_path(environ: Mapping[str, str] | None = None) -> Path:
    """The ledger file from ``PHI_ASKME_LEDGER_DIR`` (M6). Unset or relative: refused."""
    value = (os.environ if environ is None else environ).get(ENV_DIR, "")
    if not value or not Path(value).is_absolute():
        raise LedgerError("ledger_unavailable")
    return Path(value) / FILE_NAME


_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes, or None if it does not exist in an existing directory."""
    if not path.parent.is_dir():
        raise LedgerError("ledger_unreadable")
    if not _O_NOFOLLOW and path.is_symlink():
        raise LedgerError("ledger_unreadable")
    try:
        descriptor = os.open(path, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        raise LedgerError("ledger_unreadable") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LedgerError("ledger_unreadable")
        parts = []
        remaining = MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 1 << 20))
            if not chunk:
                break
            parts.append(chunk)
            remaining -= len(chunk)
        return b"".join(parts)
    except OSError:
        raise LedgerError("ledger_unreadable") from None
    finally:
        os.close(descriptor)


def read(path: Path, keys: Mapping[str, bytes]) -> Reading:
    """Read and verify the ledger file. Never raises; see :class:`Reading` for statuses."""
    try:
        data = _read_bytes(Path(path))
    except LedgerError:
        return Reading("unreadable")
    if data is None:
        return Reading("missing")
    return decode(data, keys)


def _set_mode(descriptor: int, path: Path) -> None:
    """Mode 0640, set explicitly so the umask has no say (CONT-00S3 N-2)."""
    if hasattr(os, "fchmod"):
        os.fchmod(descriptor, FILE_MODE)
    else:  # Windows: only the read-only bit exists, and 0640 leaves the file writable.
        os.chmod(path, FILE_MODE)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return  # directories cannot be opened for fsync on Windows
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data``: ``O_EXCL`` temporary file, mode 0640, fsync, rename."""
    path = Path(path)
    staging = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY | _O_NOFOLLOW
    try:
        descriptor = os.open(staging, flags, FILE_MODE)
        try:
            _set_mode(descriptor, staging)
            _write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(staging, path)
        _sync_directory(path.parent)
    except OSError:
        staging.unlink(missing_ok=True)
        raise LedgerError("ledger_unreadable") from None


def _append_line(path: Path, line: bytes) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | _O_BINARY | _O_NOFOLLOW)
    except OSError:
        raise LedgerError("ledger_unreadable") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LedgerError("ledger_unreadable")
        _set_mode(descriptor, path)
        _write_all(descriptor, line)
        os.fsync(descriptor)
    except OSError:
        raise LedgerError("ledger_unreadable") from None
    finally:
        os.close(descriptor)


def _raise_for(reading: Reading) -> None:
    if reading.status not in USABLE and reading.status != "missing":
        raise LedgerError(_STATUS_CODE.get(reading.status, "ledger_damaged"))


# --------------------------------------------------------------------------- merging


def merge(base: Sequence[Entry], other: Sequence[Entry]) -> tuple[tuple[Entry, ...], str]:
    """Combine two chains without ever dropping an entry of ``base``.

    Returns ``(entries, outcome)``: ``extended`` when ``base`` is a prefix of ``other`` (adopt
    it), ``unchanged`` when ``other`` adds nothing, ``merged`` on a fork (``base`` followed by
    the entries of ``other`` it lacks: the union, because deletion is the safe direction).
    """
    base, other = tuple(base), tuple(other)
    if other[: len(base)] == base:
        return other, "extended" if len(other) > len(base) else "unchanged"
    if base[: len(other)] == other:
        return base, "unchanged"
    seen = set(base)
    extra: list[Entry] = []
    for entry in other:
        if entry not in seen:
            seen.add(entry)
            extra.append(entry)
    return base + tuple(extra), "merged" if extra else "unchanged"


def combine(base: Sequence[Entry], candidates: Iterable[Sequence[Entry]]) -> tuple[Entry, ...]:
    """Fold every candidate chain into ``base``, longest first (CONT 7.5, M-5)."""
    result = tuple(base)
    ordered = sorted((tuple(c) for c in candidates),
                     key=lambda chain: (-len(chain), [entry.text for entry in chain]))
    for candidate in ordered:
        result, _ = merge(result, candidate)
    return result


def deletions(entries: Iterable[Entry]) -> tuple[frozenset[UUID], datetime | None]:
    """(listed conversation IDs, the latest ``ALL`` time or None)."""
    listed: set[UUID] = set()
    cutoff: datetime | None = None
    for entry in entries:
        if entry.target is None:
            cutoff = entry.at if cutoff is None or entry.at > cutoff else cutoff
        else:
            listed.add(entry.target)
    return frozenset(listed), cutoff


# --------------------------------------------------------------------------- the writer


class AskMeLedger:
    """The dashboard's handle on the live ledger. Thread-safe within one process."""

    def __init__(self, path: Path, root_key: bytes,
                 *, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path)
        self._key = ledger_key(root_key)
        self.generation = key_generation(self._key)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    @classmethod
    def from_environment(cls, root_key: bytes,
                         environ: Mapping[str, str] | None = None) -> AskMeLedger:
        return cls(ledger_path(environ), root_key)

    def _keys(self) -> dict[str, bytes]:
        return {self.generation: self._key}

    def read(self) -> Chain:
        """The verified chain (a torn last line dropped). Raises :class:`LedgerError`."""
        reading = read(self.path, self._keys())
        _raise_for(reading)
        return reading.chain

    def ensure(self) -> Chain:
        """Create the header-only file if it is missing (dashboard start), then read it."""
        with self._lock:
            reading = read(self.path, self._keys())
            _raise_for(reading)
            if reading.status != "ok":
                write_atomic(self.path, encode(reading.entries, self._key))
            return reading.chain

    def append(self, target: UUID | None) -> Entry:
        """Append one entry. Call it before committing the deletion it records."""
        with self._lock:
            reading = read(self.path, self._keys())
            _raise_for(reading)
            entry = Entry(self._clock(), target)
            if reading.status == "ok":
                mac = next_mac(self._key, reading.chain.head_mac, entry)
                _append_line(self.path, f"{entry.text} {mac.hex()}\n".encode("ascii"))
            else:  # missing, or a torn last line: rewrite the verified chain with the entry
                write_atomic(self.path, encode((*reading.entries, entry), self._key))
            return entry

    def record_delete(self, conversation_id: UUID) -> Entry:
        if not isinstance(conversation_id, UUID):
            raise TypeError("conversation_id must be a UUID")
        return self.append(conversation_id)

    def record_delete_all(self) -> Entry:
        return self.append(None)

    def record_reset(self, scopes: Iterable[str]) -> Entry | None:
        """N2 (C13): append ``ALL <now>`` before a reset that deletes conversations.

        Returns the entry, or None when the scopes only touch derived index data. Raises
        :class:`LedgerError` if the append fails; the caller must then refuse the reset.
        """
        chosen = frozenset(scopes)
        if not all(isinstance(scope, str) for scope in chosen):
            raise TypeError("scopes are names")
        if chosen & CONVERSATION_SCOPES:
            return self.append(None)
        return None

    def rekey(self, old_root_key: bytes) -> Chain:
        """Re-MAC the live chain under this handle's key (``store-key`` rotation, C10 e)."""
        keys = {**keyring(old_root_key), **self._keys()}
        with self._lock:
            reading = read(self.path, keys)
            _raise_for(reading)
            if reading.status == "ok" and reading.chain.key_generation == self.generation:
                return reading.chain
            write_atomic(self.path, encode(reading.entries, self._key))
            return Chain(reading.entries, self.generation,
                         tuple(chain_macs(reading.entries, self._key)))

    def reseed(self, staged: Sequence[StagedRow]) -> str:
        """Fold the chain a restore staged in ``phi_local`` into the live file (M-5).

        Returns ``unchanged``, ``extended`` or ``merged``; the caller then deletes the staged
        rows. Never shortens the live chain. Raises :class:`LedgerError` when the staged rows
        do not verify (``ledger_staged_invalid``) or the live file is damaged.
        """
        entries = verify_staged(staged, self._keys())
        with self._lock:
            reading = read(self.path, self._keys())
            _raise_for(reading)
            merged, outcome = merge(reading.entries, entries)
            if outcome != "unchanged" or reading.status != "ok":
                write_atomic(self.path, encode(merged, self._key))
            return outcome


# --------------------------------------------------------------------------- readers


@dataclass(frozen=True)
class Snapshot:
    """A verified copy for a backup set: canonical file bytes plus the manifest facts."""

    data: bytes = field(repr=False)
    count: int
    head_mac: str
    key_generation: str

    def manifest_fields(self) -> dict[str, object]:
        return {"count": self.count, "head_mac": self.head_mac,
                "key_generation": self.key_generation}


def snapshot(path: Path, root_keys: Sequence[bytes], *, missing_ok: bool = False) -> Snapshot:
    """Read the live ledger for a backup set (M6). Never reports 0 for an unreadable file.

    ``root_keys``: the current ``store-key`` first, then older ones. A missing file raises
    ``ledger_unreadable`` unless ``missing_ok`` (the dashboard creates the file at start, so a
    missing file usually means the volume is not mounted).
    """
    if not root_keys:
        raise ValueError("snapshot needs the store key")
    keys = keyring(*root_keys)
    reading = read(path, keys)
    if reading.status == "missing" and missing_ok:
        key = next(iter(keys.values()))
        return Snapshot(encode((), key), 0, ZERO_MAC.hex(), key_generation(key))
    _raise_for(reading)
    if reading.status == "missing":
        raise LedgerError("ledger_unreadable")
    chain = reading.chain
    key = keys[chain.key_generation]
    return Snapshot(encode(chain.entries, key), chain.count, chain.head_mac.hex(),
                    chain.key_generation)


def check_copy(data: bytes | None, *, count: int, head_mac: str, key_generation: str,
               keys: Mapping[str, bytes]) -> Reading:
    """Verify a backup set's copy against the facts in its authenticated manifest."""
    if (isinstance(count, bool) or not isinstance(count, int) or count < 0
            or not isinstance(head_mac, str) or not _HEX_MAC.fullmatch(head_mac)
            or not isinstance(key_generation, str) or not _GENERATION.fullmatch(key_generation)):
        return Reading("damaged")
    if data is None:
        return Reading("ok", Chain((), key_generation, ())) if count == 0 else Reading("missing")
    reading = decode(data, keys)
    if reading.status != "ok":
        return Reading("damaged" if reading.status == "torn_tail" else reading.status,
                       reading.chain)
    chain = reading.chain
    if chain.key_generation != key_generation:
        return Reading("damaged", chain)
    if chain.count != count or not hmac.compare_digest(chain.head_mac.hex(), head_mac):
        return Reading("short", chain)
    return reading


def require_reset_recorded(path: Path, root_keys: Sequence[bytes], since: datetime) -> Entry:
    """For a reader (``health-worker``): the ``ALL`` entry the dashboard wrote at or after
    ``since`` before queueing a reset. Raises ``ledger_reset_unrecorded`` if there is none."""
    reading = read(path, keyring(*root_keys))
    _raise_for(reading)
    found = [entry for entry in reading.entries if entry.target is None and entry.at >= since]
    if not found:
        raise LedgerError("ledger_reset_unrecorded")
    return found[-1]


# --------------------------------------------------------------------------- restore


@dataclass(frozen=True)
class StagedRow:
    """One row of ``health.askme_ledger_staging``."""

    ordinal: int
    entry: str
    mac: bytes = field(repr=False)
    key_generation: str


def staged_rows(entries: Sequence[Entry], root_key: bytes) -> list[StagedRow]:
    key = ledger_key(root_key)
    generation = key_generation(key)
    return [StagedRow(number, entry.text, mac, generation)
            for number, (entry, mac) in enumerate(zip(entries, chain_macs(entries, key),
                                                      strict=True), start=1)]


def verify_staged(rows: Sequence[StagedRow], keys: Mapping[str, bytes]) -> tuple[Entry, ...]:
    """Entries of a staged chain, in order. Raises ``ledger_staged_invalid``."""
    rows = sorted(rows, key=lambda row: row.ordinal)
    if not rows:
        return ()
    generations = {row.key_generation for row in rows}
    key = keys.get(next(iter(generations))) if len(generations) == 1 else None
    if key is None or [row.ordinal for row in rows] != list(range(1, len(rows) + 1)):
        raise LedgerError("ledger_staged_invalid")
    entries = []
    previous = ZERO_MAC
    for row in rows:
        entry = _entry_or_none(row.entry) if isinstance(row.entry, str) else None
        if entry is None or entry.text != row.entry:
            raise LedgerError("ledger_staged_invalid")
        mac = next_mac(key, previous, entry)
        if not hmac.compare_digest(mac, bytes(row.mac)):
            raise LedgerError("ledger_staged_invalid")
        entries.append(entry)
        previous = mac
    return tuple(entries)


@dataclass(frozen=True)
class RestorePlan:
    """What a restore must delete, and the chain to stage for the dashboard's re-seed."""

    delete_all: bool
    reason: str
    conversation_ids: frozenset[UUID]
    cutoff: datetime | None
    entries: tuple[Entry, ...]
    skipped: int


def plan_restore(*, live: Reading, restored: Reading, others: Sequence[Reading] = (),
                 live_must_exist: bool = True, now: datetime | None = None) -> RestorePlan:
    """Decide a restore (7.5, CONT 7.5 M-5).

    ``live``: :func:`read` of the volume file. ``restored``: the set being restored
    (``absent`` when its manifest has no ledger copy). ``others``: copies from every other set
    this restore could open. Fails toward deletion when the restored set's copy does not verify
    or is shorter than its manifest, or the live file cannot be read or verified (or is missing
    while ``live_must_exist``). On deletion of everything an ``ALL <now>`` entry is appended to
    the staged chain, so a later restore of another older set removes them too.
    """
    reason = "ledger_applied"
    if restored.status not in ("ok", "absent"):
        reason = "restored_copy_unverifiable"
    elif live.status not in USABLE and not (live.status == "missing" and not live_must_exist):
        reason = "live_unverifiable"
    usable = [reading.entries for reading in (restored, *others) if reading.status == "ok"]
    skipped = sum(1 for reading in others if reading.status != "ok")
    entries = combine(live.entries, usable)
    delete_all = reason != "ledger_applied"
    if delete_all:
        entries = (*entries, Entry(now or datetime.now(UTC), None))
    listed, cutoff = deletions(entries)
    return RestorePlan(delete_all, reason, listed, cutoff, entries, skipped)
