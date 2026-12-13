"""Moving the owner's legacy SQLite data into ``phi_local`` (CONT-13a; CONTAINER_PLATFORM.md 9).

Three job kinds on ``health-worker``, all ``web_allowed=false`` (M6): only
``docker compose exec health-worker python -m api.platform.cli run <kind>`` can start them, and
they share the exclusive group ``storage`` with the backup and restore kinds.

=========================  ==============================  =====================================
kind                       command                         phases (9.2)
=========================  ==============================  =====================================
``migration.legacy_backup`` ``legacy-backup``              A: encrypted archive and manifest
``migration.sqlite_import`` ``sqlite-import --mode M``     B, then C (``dry_run``) or D
                                                           (``apply``), then F
``migration.verify``        ``verify``                     B, then E (``api.platform
                                                           .legacy_verify``, CONT-13d), then F
=========================  ==============================  =====================================

**A. Legacy backup.** The legacy profile (read-only mount, ``backups/`` left out: 9.1) is written
as one tar stream, encrypted with ``backup-key`` in the backup STREAM format of
``api.localdb.maintenance``, to ``legacy-profile-<UTC>.tar.enc``, with
``legacy-profile-<UTC>.manifest.json`` beside it: every file's relative name, size and SHA-256,
the archive's size and SHA-256, authenticated with the backup manifest MAC. The archive is then
decrypted again and every member re-hashed against the manifest ("written and verified").
Backup retention never matches these names (``maintenance.BACKUP_NAME``).

**B. Private copy.** Each store's ``*.sqlite3`` with its ``-wal`` and ``-shm`` is copied into
``migration-scratch`` and hashed; every copied file must be in the newest phase A manifest with
the same size and SHA-256 (``legacy_changed`` otherwise). SQLite never opens the read-only mount:
a WAL database cannot be opened there.

**C. Dry run.** Per store: legacy counts, rows that do not decrypt (``decrypt_failures``),
legacy records PostgreSQL would refuse (``records_refused``) and rows already in the target
(``target_not_empty``). Globally: the target's schema and identity (``schema_behind``,
``wrong_class``, ``key_mismatch`` from the pool's start-up checks), the legacy upload spool
(``legacy_spool_not_empty``) and the legacy ``store-key`` against the platform's
(``store_key_differs``). Also rough ``estimated_seconds`` and ``estimated_bytes``. Exit 0 ready, 3
refused.

**D. Apply.** One transaction per store as ``phi_app`` (each store's ``import_all``, or the Apple
replay of :mod:`api.platform.legacy_apple`). A store whose phase ``d`` row is ``done`` is skipped,
so a re-run resumes; a failed store rolled back and can be re-run. Exit 0 all done, 2 some failed,
3 refused by the pre-checks, 4 the database is unavailable.

**F. Clean (L4).** ``migration-scratch`` is emptied in ``finally`` of every command above, and
again when ``health-worker`` starts (:data:`START_HOOKS`). While it holds anything the worker's
heartbeat counter ``migration_scratch_entries`` is above 0 (:data:`COUNTER_SOURCES`), which the
System page shows as the warning ``migration_scratch_not_empty`` (:func:`scratch_warnings`).

Progress goes to ``ops.migration_step`` (one row per store and phase, counts only; the counter
allowlists are :data:`MIGRATION_COUNT_KEYS`, which ``init`` seeds with
``ops_store.seed_catalogue(extra_count_keys=...)``) and to the run's progress. Standard output is
one JSON document of codes and integers; nothing here prints, logs or raises a value, a title or a
file name from the data.

The registry imports this module in every service, so it imports only :mod:`.jobs` at load time.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import io
import json
import os
import shutil
import stat
import sys
import tarfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from ..localdb import import_refusals  # constants only: no driver or store is loaded
from .jobs import (
    EXIT_CONFIG,
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNAVAILABLE,
    CounterSource,
    EnumParam,
    JobSpec,
    StartHook,
    secret_file,
)

# --------------------------------------------------------------------------- constants

STORES = ("apple", "clinical", "profile", "medicines", "journal", "planning")
#: The legacy SQLite files of each store (9.1). ``profile.sqlite3`` also holds the training
#: preferences, which move with the profile store.
LEGACY_FILES: Mapping[str, tuple[str, ...]] = {
    "apple": ("records.sqlite3",),
    "clinical": ("clinical.sqlite3",),
    "profile": ("profile.sqlite3",),
    "medicines": ("medicines.sqlite3",),
    "journal": ("journal.sqlite3",),
    "planning": ("planning.sqlite3",),
}
SQLITE_SIDECARS = ("", "-wal", "-shm")

#: Container mount points (2.4; the Dockerfile creates them).
LEGACY_PROFILE = Path("/var/lib/phi/legacy/profile")
SCRATCH = Path("/var/lib/phi/migration-scratch")
BACKUP_ROOT = Path("/var/lib/phi/backups")
HEALTH_DATABASE = "phi_local"
APP_ROLE = "phi_app"

STORE_KEY_SECRET = "store-key"  # noqa: S105, RUF100 - a secret's file name
BACKUP_KEY_SECRET = "backup-key"  # noqa: S105, RUF100 - a secret's file name
APP_PASSWORD_SECRET = "app-password"  # noqa: S105, RUF100 - a secret's file name

ARCHIVE_PREFIX = "legacy-profile-"
ARCHIVE_SUFFIX = ".tar.enc"
MANIFEST_SUFFIX = ".manifest.json"
MANIFEST_FORMAT = "phi-legacy-profile-manifest/1"
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
#: Top-level folders of the profile left out of the archive (9.1: not moved).
ARCHIVE_EXCLUDED = ("backups",)
MAX_MANIFEST_BYTES = 16 << 20
READ_SIZE = 1 << 20

KIND_BACKUP = "migration.legacy_backup"
KIND_IMPORT = "migration.sqlite_import"
KIND_VERIFY = "migration.verify"
MODES = ("dry_run", "apply")
EXCLUSIVE_GROUP = "storage"
SCRATCH_COUNTER = "migration_scratch_entries"
SCRATCH_WARNING = "migration_scratch_not_empty"

#: Count keys every store scope accepts, besides its importer's own (``migration:<store>``).
COMMON_COUNT_KEYS = (
    "files", "file_bytes", "present", "target_rows", "estimated_seconds", "estimated_bytes",
    "scratch_entries",
)  # fmt: skip
PROGRESS_KEYS = (
    "stores", "stores_done", "stores_failed", "stores_skipped", "stores_refused", "files",
    "file_bytes", "rows",
)  # fmt: skip
#: The verify run's progress keys: the common ones plus the running digest pair (9.3).
VERIFY_PROGRESS_KEYS = (*PROGRESS_KEYS, "digest_total", "digest_matches")
#: The owner's IANA zone (the scheduler's ``PHI_TZ``), the reporting zone of the verify reads.
ZONE_VARIABLE = "PHI_TZ"
#: The ``job_log`` code written when ``PHI_TZ`` is unset or invalid and verify reads in UTC.
ZONE_FALLBACK_CODE = "verify_zone_utc"


class MigrationError(Exception):
    """A refusal or failure with a fixed ``code`` (never a value)."""

    def __init__(self, code: str, exit_code: int = EXIT_CONFIG) -> None:
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


# --------------------------------------------------------------------------- job specs

JOBS: tuple[JobSpec, ...] = (
    JobSpec(
        kind=KIND_BACKUP,
        worker="health",
        argv=("api.platform.legacy_import", "legacy-backup"),
        max_minutes=240,
        exclusive_group=EXCLUSIVE_GROUP,
        progress_keys=PROGRESS_KEYS,
        secrets=(BACKUP_KEY_SECRET,),
        web_allowed=False,
    ),
    JobSpec(
        kind=KIND_IMPORT,
        worker="health",
        argv=("api.platform.legacy_import", "sqlite-import"),
        max_minutes=720,
        exclusive_group=EXCLUSIVE_GROUP,
        params={"mode": EnumParam(MODES, flag="--mode")},
        progress_keys=PROGRESS_KEYS,
        secrets=(STORE_KEY_SECRET, BACKUP_KEY_SECRET),
        db_roles=(APP_ROLE,),
        web_allowed=False,
    ),
    JobSpec(
        kind=KIND_VERIFY,
        worker="health",
        argv=("api.platform.legacy_import", "verify"),
        max_minutes=240,
        exclusive_group=EXCLUSIVE_GROUP,
        progress_keys=VERIFY_PROGRESS_KEYS,
        secrets=(STORE_KEY_SECRET, BACKUP_KEY_SECRET),
        db_roles=(APP_ROLE,),
        web_allowed=False,
    ),
)


# --------------------------------------------------------------------------- phase F (L4)


def scratch_entries(scratch: Path = SCRATCH) -> int:
    """Entries directly inside ``scratch`` (0 when it does not exist)."""
    try:
        with os.scandir(scratch) as entries:
            return sum(1 for _ in entries)
    except FileNotFoundError:
        return 0


def clean_scratch(scratch: Path = SCRATCH) -> int:
    """Empty ``scratch`` (the directory itself stays: it is a volume's mount point).

    Symbolic links are removed, never followed. Returns how many entries were removed.
    """
    scratch = Path(scratch)
    if scratch.is_symlink():
        raise MigrationError("scratch_invalid")
    removed = 0
    try:
        entries = list(os.scandir(scratch))
    except FileNotFoundError:
        return 0
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
        removed += 1
    return removed


def scratch_warnings(counters: Mapping[str, Any]) -> list[str]:
    """``["migration_scratch_not_empty"]`` when the health worker's counter is above 0."""
    value = counters.get(SCRATCH_COUNTER) if isinstance(counters, Mapping) else None
    return [SCRATCH_WARNING] if type(value) is int and value > 0 else []


def _clean_at_start() -> None:
    # Best effort: a failure keeps the counter (and the System page warning) up.
    with contextlib.suppress(OSError, MigrationError):
        clean_scratch(SCRATCH)


START_HOOKS = (StartHook("health", "migration_scratch", _clean_at_start),)
COUNTER_SOURCES = (
    CounterSource(
        "health",
        (SCRATCH_COUNTER,),
        lambda: {SCRATCH_COUNTER: scratch_entries(SCRATCH)},
        interval_seconds=60,
    ),
)


# --------------------------------------------------------------------------- step log


class StepLog(Protocol):
    def state(self, store: str, phase: str) -> str | None: ...

    def record(
        self,
        store: str,
        phase: str,
        state: str,
        counts: Mapping[str, int] | None = None,
        *,
        digest_matches: int | None = None,
        digest_total: int | None = None,
    ) -> None: ...


@dataclass
class MemoryStepLog:
    """A step log outside the worker (tests, rehearsal)."""

    rows: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    def state(self, store: str, phase: str) -> str | None:
        row = self.rows.get((store, phase))
        return None if row is None else row["state"]

    def record(
        self,
        store: str,
        phase: str,
        state: str,
        counts: Mapping[str, int] | None = None,
        *,
        digest_matches: int | None = None,
        digest_total: int | None = None,
    ) -> None:
        self.rows[(store, phase)] = {
            "state": state,
            "counts": _allowed_counts(store, counts),
            "digest_matches": digest_matches,
            "digest_total": digest_total,
        }


class OpsStepLog:
    """``ops.migration_step`` over an autocommit connection as ``phi_ops_health`` (4.2)."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def state(self, store: str, phase: str) -> str | None:
        row = self.conn.execute(
            "SELECT state FROM ops.migration_step WHERE store = %s AND phase = %s",
            (store, phase),
        ).fetchone()
        return None if row is None else row[0]

    def record(
        self,
        store: str,
        phase: str,
        state: str,
        counts: Mapping[str, int] | None = None,
        *,
        digest_matches: int | None = None,
        digest_total: int | None = None,
    ) -> None:
        from psycopg.types.json import Jsonb

        self.conn.execute(
            "INSERT INTO ops.migration_step"
            " (store, phase, state, counts, digest_matches, digest_total, at)"
            " VALUES (%s, %s, %s, %s, %s, %s, now())"
            " ON CONFLICT (store, phase) DO UPDATE SET state = excluded.state,"
            " counts = excluded.counts, digest_matches = excluded.digest_matches,"
            " digest_total = excluded.digest_total, at = excluded.at",
            (
                store,
                phase,
                state,
                Jsonb(_allowed_counts(store, counts)),
                digest_matches,
                digest_total,
            ),
        )


#: ``ops.check_documents`` refuses a step document with more keys or bytes than this.
STEP_MAX_KEYS = 64
STEP_MAX_BYTES = 4096
#: A bound on one ``jsonb`` pair's size besides the key text: two 4-byte entries and a
#: ``numeric`` below 2**53 (at most 11 bytes, then padding to 4).
_STEP_PAIR_BYTES = 24
_STEP_HEADER_BYTES = 8


def _allowed_counts(store: str, counts: Mapping[str, int] | None) -> dict[str, int]:
    """Only allow-listed integer counts (the ops trigger refuses anything else).

    Refusal and left-out reasons (``refused_<table>_<reason>``, ``dropped_<table>_<reason>``)
    fill what room the step document has left under the trigger's 64 keys and 4096 bytes,
    largest count first; any left out are in the run's report (standard output) all the same,
    and ``refused`` and ``drafts_dropped`` always hold the totals.
    """
    allowed = set(MIGRATION_COUNT_KEYS.get(f"migration:{store}", ()))
    found = {
        key: value
        for key, value in (counts or {}).items()
        if key in allowed and type(value) is int and 0 <= value < 2**53
    }
    flexible = (import_refusals.PREFIX, import_refusals.DROPPED_PREFIX)
    reasons = [key for key in found if key.startswith(flexible)]
    kept = {key: value for key, value in found.items() if key not in reasons}
    size = _STEP_HEADER_BYTES + sum(len(key) + _STEP_PAIR_BYTES for key in kept)
    for key in sorted(reasons, key=lambda name: (-found[name], name)):
        grown = size + len(key) + _STEP_PAIR_BYTES
        if len(kept) < STEP_MAX_KEYS and grown <= STEP_MAX_BYTES:
            kept[key] = found[key]
            size = grown
    return kept


# --------------------------------------------------------------------------- store importers


@dataclass(frozen=True)
class Importer:
    """How one store moves: legacy counts for the dry run, and the apply step.

    ``scan(home, root_key, pool)`` and ``apply(home, root_key, pool, now)`` both read the
    private copy in ``home``. ``scan`` writes nothing: it counts the legacy rows and has the
    target store check every one of them (``refused``). ``apply`` writes through ``pool``
    (``phi_app``) in one transaction and raises on any refusal. ``scope`` names the store's
    tables in ``maintenance.RESET_SCOPES``.
    """

    store: str
    count_keys: tuple[str, ...]
    scan: Callable[[Path, bytes, Any], dict[str, int]]
    apply: Callable[[Path, bytes, Any, Callable[[], datetime]], dict[str, int]]
    scope: str = ""

    @property
    def files(self) -> tuple[str, ...]:
        return LEGACY_FILES[self.store]


def _apple_scan(home: Path, root_key: bytes, pool: Any = None) -> dict[str, int]:
    from . import legacy_apple

    try:
        return legacy_apple.scan(home, root_key)
    except legacy_apple.LegacyAppleError as exc:
        raise MigrationError(exc.code) from None


def _apple_apply(
    home: Path, root_key: bytes, pool: Any, now: Callable[[], datetime]
) -> dict[str, int]:
    from ..localdb.sync_store import SyncStore
    from . import legacy_apple

    try:
        return legacy_apple.replay(home, root_key, SyncStore(pool, root_key=root_key), now=now)
    except legacy_apple.LegacyAppleError as exc:
        raise MigrationError(exc.code) from None


def _apple_keys() -> tuple[str, ...]:
    from . import legacy_apple

    return legacy_apple.COUNT_KEYS


def importers() -> dict[str, Importer]:
    """Every store's importer, in apply order (built on demand: the imports are heavy)."""
    found = {"apple": Importer("apple", _apple_keys(), _apple_scan, _apple_apply, "apple")}
    for store in STORES[1:]:
        found[store] = _record_importer(store)
    return found


#: The sections of each record store's ``export_all()`` (its SQLite tables, the clinical
#: ``entries`` split into documents and results). Each is a list of rows in ``rowid`` order.
RECORD_SECTIONS: Mapping[str, tuple[str, ...]] = {
    "clinical": (
        "documents",
        "results",
        "reminder",
        "followup",
        "egress",
        "calendar_events",
        "exam_plan",
    ),
    "profile": ("profile", "training_plan_revision", "training_preference"),
    "medicines": ("medicine", "medicine_dose"),
    "journal": ("journal_entry",),
    "planning": (
        "nutrition_profile",
        "safety_bound",
        "target_proposal",
        "target_set",
        "meal_plan",
        "calendar_entry",
        "risk_acceptance",
    ),
}
#: Counts every record importer may report besides its sections and target tables (the send
#: log is kept by a reset, so it is outside the clinical scope).
RECORD_COUNT_KEYS = (
    "rows",
    "content_bytes",
    "decrypt_failures",
    "refused",
    "egress_log",
    "egress_completion",
    "egress_kept",
    "followup_orphans",
    "calendar_orphans",
    "measurement_time_missing",
)
#: Fixed codes a store's ``import_all`` raises as ``ValueError(code)``; any other refusal
#: becomes ``records_refused`` (its text may hold a value and is never reported).
IMPORT_CODES = frozenset({"target_not_empty", "export_invalid", "records_refused"})
#: Phase C's reason when a store's checks raise instead of counting (the whole store).
SCAN_REFUSAL_TABLE = "store"


def _record_importer(store: str) -> Importer:
    from functools import partial

    from ..localdb.maintenance import RESET_SCOPES

    keys = (
        *RECORD_SECTIONS[store],
        *RESET_SCOPES[store],
        *RECORD_COUNT_KEYS,
        *import_refusals.count_keys(store),
        *(import_refusals.key(SCAN_REFUSAL_TABLE, code) for code in sorted(IMPORT_CODES)),
    )
    return Importer(
        store,
        tuple(dict.fromkeys(keys)),
        partial(_record_scan, store),
        partial(_record_apply, store),
        store,
    )


@contextlib.contextmanager
def _legacy_home(home: Path, root_key: bytes) -> Iterator[Path]:
    """The private copy as a legacy home: the SQLite stores read ``store-key`` from it.

    The key file lives in the scratch volume only while a store is read, and phase F removes
    it with everything else even when this process dies first.
    """
    key = Path(home) / STORE_KEY_SECRET
    with _private_create(key) as handle:
        handle.write(root_key)
    try:
        yield Path(home)
    finally:
        key.unlink(missing_ok=True)


def _export(store: str, home: Path, root_key: bytes) -> dict[str, list]:
    """``export_all()`` of the legacy SQLite store(s) of ``store``; raises codes only."""
    from cryptography.exceptions import InvalidTag

    try:
        with _legacy_home(home, root_key) as legacy:
            if store == "clinical":
                from ..personal_clinical import ClinicalStore

                export = ClinicalStore(legacy).export_all()
            elif store == "profile":
                from ..personal_profile import ProfileStore
                from ..training_preferences import TrainingPreferenceStore

                export = {
                    **ProfileStore(legacy).export_all(),
                    **TrainingPreferenceStore(legacy).export_all(),
                }
            elif store == "medicines":
                from ..medicines import MedicineStore

                export = MedicineStore(legacy).export_all()
            elif store == "journal":
                from ..journal import JournalStore

                export = JournalStore(legacy).export_all()
            elif store == "planning":
                from ..planning_store import PlanningStore

                export = PlanningStore(legacy).export_all()
            else:
                raise MigrationError("store_unknown")
    except InvalidTag:
        raise MigrationError("decrypt_failures") from None
    except (ValueError, TypeError, KeyError):
        # A row that decrypts but does not parse: its text is never reported.
        raise MigrationError("export_invalid") from None
    if set(export) != set(RECORD_SECTIONS[store]):
        raise MigrationError("export_invalid")
    return export


def _export_counts(store: str, export: Mapping[str, list]) -> dict[str, int]:
    counts = {section: len(export[section]) for section in RECORD_SECTIONS[store]}
    counts["rows"] = sum(counts.values())
    if store == "clinical":
        counts["content_bytes"] = sum(len(row.get("content") or b"") for row in export["documents"])
    return counts


def _record_scan(store: str, home: Path, root_key: bytes, pool: Any = None) -> dict[str, int]:
    """Legacy counts, then the target store's checks of every row without writing."""
    export = _export(store, home, root_key)
    counts = _export_counts(store, export)
    if pool is not None:
        try:
            checked = _import(
                store, export, home, root_key, pool, lambda: datetime.now(UTC), dry_run=True
            )
        except ValueError as exc:
            code = str(exc) if str(exc) in IMPORT_CODES else "records_refused"
            checked = {
                "refused": max(1, counts["rows"]),
                import_refusals.key(SCAN_REFUSAL_TABLE, code): 1,
            }
        counts.update(checked)
    return counts


def _record_apply(
    store: str, home: Path, root_key: bytes, pool: Any, now: Callable[[], datetime]
) -> dict[str, int]:
    export = _export(store, home, root_key)
    counts = _export_counts(store, export)
    try:
        counts.update(_import(store, export, home, root_key, pool, now))
    except ValueError as exc:
        code = str(exc) if str(exc) in IMPORT_CODES else "records_refused"
        raise MigrationError(code) from None
    return counts


def _import(
    store: str,
    export: Mapping[str, list],
    home: Path,
    root_key: bytes,
    pool: Any,
    now: Callable[[], datetime],
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """Each target store's ``import_all`` in one transaction (the profile store's two too)."""
    if store == "clinical":
        from ..localdb.clinical_store import ClinicalStore

        target = ClinicalStore(pool, home=home, root_key=root_key, clock=now)
        return target.import_all(dict(export), dry_run=dry_run)
    if store == "profile":
        from ..localdb.profile_store import ProfileStore
        from ..localdb.training_store import TrainingPreferenceStore

        profile = ProfileStore(pool, clock=now)
        preference = TrainingPreferenceStore(pool, root_key=root_key, clock=now)
        if dry_run:
            return _summed(
                profile.import_all(dict(export), dry_run=True),
                preference.import_all(dict(export), dry_run=True),
            )
        # One transaction for both, so a failure leaves neither half behind.
        with pool.transaction(write=True, lock="profile") as connection:
            return _summed(
                profile.import_all(dict(export), connection=connection),
                preference.import_all(dict(export), connection=connection),
            )
    if store == "medicines":
        from ..localdb.medicine_store import MedicineStore

        target = MedicineStore(pool, root_key=root_key, clock=now)
        return target.import_all(dict(export), dry_run=dry_run)
    if store == "journal":
        from ..localdb.journal_store import JournalStore

        target = JournalStore(pool, root_key=root_key, clock=now)
        return target.import_all(dict(export), dry_run=dry_run)
    if store == "planning":
        from ..localdb.planning_store import PlanningStore

        return PlanningStore(pool, root_key, now=now).import_all(dict(export), dry_run=dry_run)
    raise MigrationError("store_unknown")


def _summed(first: Mapping[str, int], second: Mapping[str, int]) -> dict[str, int]:
    counts = dict(first)
    for key, value in second.items():
        counts[key] = counts.get(key, 0) + value
    return counts


def _verify_keys() -> tuple[str, ...]:
    from . import legacy_verify

    return legacy_verify.COUNT_KEYS


def _count_keys() -> dict[str, tuple[str, ...]]:
    verify = _verify_keys()  # phase E's counts, the same for every store
    keys = {"migration:apple": (*COMMON_COUNT_KEYS, *_apple_keys(), *verify)}
    for store in STORES[1:]:
        keys[f"migration:{store}"] = (
            *COMMON_COUNT_KEYS,
            *_record_importer(store).count_keys,
            *verify,
        )
    keys["migration:secrets"] = COMMON_COUNT_KEYS
    return {scope: tuple(dict.fromkeys(values)) for scope, values in keys.items()}


class _LazyCountKeys(Mapping[str, tuple[str, ...]]):
    """:data:`MIGRATION_COUNT_KEYS`, computed on first use (the registry stays light)."""

    _value: dict[str, tuple[str, ...]] | None = None

    def _get(self) -> dict[str, tuple[str, ...]]:
        if self._value is None:
            self._value = _count_keys()
        return self._value

    def __getitem__(self, key: str) -> tuple[str, ...]:
        return self._get()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._get())

    def __len__(self) -> int:
        return len(self._get())


#: ``ops.count_key`` rows for the ``migration:<store>`` scopes: ``init`` passes this to
#: ``ops_store.seed_catalogue(extra_count_keys=MIGRATION_COUNT_KEYS)``.
MIGRATION_COUNT_KEYS: Mapping[str, tuple[str, ...]] = _LazyCountKeys()


# --------------------------------------------------------------------------- phase A


class _HashingReader:
    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


class _EncryptingWriter(io.RawIOBase):
    """A write-only file object over ``maintenance.StreamEncryptor`` (for ``tarfile``)."""

    def __init__(self, encryptor: Any) -> None:
        self._encryptor = encryptor

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        data = bytes(data)
        self._encryptor.write(data)
        return len(data)


class _ChunkReader(io.RawIOBase):
    """A read-only file object over an iterator of byte chunks."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._buffer = b""

    def readable(self) -> bool:
        return True

    def readinto(self, target: Any) -> int:
        while not self._buffer:
            try:
                self._buffer = next(self._chunks)
            except StopIteration:
                return 0
        size = min(len(target), len(self._buffer))
        target[:size] = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return size


def _private_create(path: Path) -> Any:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def _legacy_files(profile: Path) -> tuple[list[tuple[str, Path]], int]:
    """Regular files of the profile (relative POSIX names, sorted) and how many were skipped."""
    found: list[tuple[str, Path]] = []
    skipped = 0
    for root, dirs, files in os.walk(profile, followlinks=False):
        relative = Path(root).relative_to(profile)
        if relative == Path("."):
            dirs[:] = [d for d in dirs if d not in ARCHIVE_EXCLUDED]
        kept = []
        for name in dirs:
            if (Path(root) / name).is_symlink():
                skipped += 1
            else:
                kept.append(name)
        dirs[:] = kept
        for name in files:
            path = Path(root) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                skipped += 1
                continue
            found.append((PurePosixPath(*relative.parts, name).as_posix(), path))
    return sorted(found), skipped


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(STAMP_FORMAT)


def _read_key(path: Path | None) -> bytes:
    from ..localdb.maintenance import BACKUP_KEY_BYTES

    try:
        key = Path(path).read_bytes() if path is not None else b""
    except OSError:
        key = b""
    if len(key) != BACKUP_KEY_BYTES:
        raise MigrationError("key_unreadable")
    return key


def legacy_backup(
    profile: Path,
    backup_root: Path,
    backup_key: bytes,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, int]:
    """Phase A: write and verify the encrypted legacy archive and its manifest. Counts only."""
    from ..localdb.maintenance import StreamEncryptor, seal_manifest

    profile, backup_root = Path(profile), Path(backup_root)
    if not profile.is_dir() or profile.is_symlink():
        raise MigrationError("legacy_profile_missing")
    if not backup_root.is_dir() or backup_root.is_symlink():
        raise MigrationError("backup_root_missing")
    stamp = _stamp(now())
    archive = backup_root / f"{ARCHIVE_PREFIX}{stamp}{ARCHIVE_SUFFIX}"
    manifest = backup_root / f"{ARCHIVE_PREFIX}{stamp}{MANIFEST_SUFFIX}"
    if archive.exists() or manifest.exists():
        raise MigrationError("legacy_backup_exists")
    files, skipped = _legacy_files(profile)
    partial = backup_root / f".{archive.name}.partial"
    entries = []
    try:
        with _private_create(partial) as sink:
            encryptor = StreamEncryptor(backup_key, sink)
            writer = io.BufferedWriter(_EncryptingWriter(encryptor), buffer_size=READ_SIZE)
            with tarfile.open(fileobj=writer, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                for name, path in files:
                    with open(path, "rb") as handle:
                        size = os.fstat(handle.fileno()).st_size
                        info = tarfile.TarInfo(name)
                        info.size, info.mode, info.mtime = size, 0o600, 0
                        reader = _HashingReader(handle)
                        try:
                            tar.addfile(info, reader)
                        except (OSError, tarfile.TarError):
                            raise MigrationError("legacy_changed") from None
                        if handle.read(1):
                            raise MigrationError("legacy_changed")
                    entries.append(
                        {"name": name, "size": size, "sha256": reader.digest.hexdigest()}
                    )
            writer.flush()
            archive_sha, archive_size = encryptor.finish()
            sink.flush()
            os.fsync(sink.fileno())
        os.rename(partial, archive)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    document = seal_manifest(
        backup_key,
        {
            "format": MANIFEST_FORMAT,
            "kind": "legacy-profile",
            "created_at": stamp,
            "archive": archive.name,
            "archive_size": archive_size,
            "archive_sha256": archive_sha,
            "files": entries,
            "skipped": skipped,
        },
    )
    staging = backup_root / f".{manifest.name}.partial"
    try:
        with _private_create(staging) as handle:
            handle.write(json.dumps(document, sort_keys=True, indent=1).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(staging, manifest)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise
    verified = verify_legacy_backup(manifest, backup_key)
    return {"files": verified["files"], "file_bytes": verified["file_bytes"], "skipped": skipped}


def open_legacy_manifest(path: Path, backup_key: bytes) -> dict[str, Any]:
    """Read and authenticate a phase A manifest. Raises ``legacy_manifest_invalid``."""
    from ..localdb.maintenance import manifest_mac

    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise MigrationError("legacy_manifest_invalid") from None
    if (
        len(raw) > MAX_MANIFEST_BYTES
        or not isinstance(document, dict)
        or not isinstance(document.get("mac"), str)
        or not hmac.compare_digest(manifest_mac(backup_key, document), document["mac"])
        or document.get("format") != MANIFEST_FORMAT
        or not isinstance(document.get("files"), list)
    ):
        raise MigrationError("legacy_manifest_invalid")
    return document


def verify_legacy_backup(manifest: Path, backup_key: bytes) -> dict[str, int]:
    """Decrypt the archive and re-hash every member against the manifest."""
    from ..localdb.maintenance import BackupFormatError, decrypt_chunks

    document = open_legacy_manifest(manifest, backup_key)
    archive = Path(manifest).with_name(document.get("archive", ""))
    if archive.parent != Path(manifest).parent or not archive.name.startswith(ARCHIVE_PREFIX):
        raise MigrationError("legacy_manifest_invalid")
    expected = {entry["name"]: entry for entry in document["files"]}
    seen: dict[str, tuple[int, str]] = {}
    try:
        with open(archive, "rb") as raw:
            outer = _HashingReader(raw)
            reader = io.BufferedReader(_ChunkReader(decrypt_chunks(backup_key, outer)))
            with tarfile.open(fileobj=reader, mode="r|") as tar:
                for member in tar:
                    if not member.isfile() or member.name in seen:
                        raise MigrationError("legacy_backup_invalid")
                    extracted = tar.extractfile(member)
                    digest = hashlib.sha256()
                    size = 0
                    while chunk := extracted.read(READ_SIZE):  # type: ignore[union-attr]
                        digest.update(chunk)
                        size += len(chunk)
                    seen[member.name] = (size, digest.hexdigest())
            while outer.read(READ_SIZE):
                pass
    except (OSError, BackupFormatError, tarfile.TarError):
        raise MigrationError("legacy_backup_invalid") from None
    if (
        outer.digest.hexdigest() != document.get("archive_sha256")
        or outer.size != document.get("archive_size")
        or set(seen) != set(expected)
        or any(seen[n] != (expected[n]["size"], expected[n]["sha256"]) for n in seen)
    ):
        raise MigrationError("legacy_backup_invalid")
    return {"files": len(seen), "file_bytes": sum(size for size, _ in seen.values())}


def newest_legacy_manifest(backup_root: Path) -> Path:
    found = sorted(
        path
        for path in Path(backup_root).glob(f"{ARCHIVE_PREFIX}*{MANIFEST_SUFFIX}")
        if path.is_file() and not path.is_symlink()
    )
    if not found:
        raise MigrationError("legacy_backup_missing")
    return found[-1]


# --------------------------------------------------------------------------- phase B


def private_copy(
    profile: Path, scratch: Path, manifest: Mapping[str, Any], stores: Iterable[str] = STORES
) -> dict[str, dict[str, int]]:
    """Copy each store's SQLite files into ``scratch`` and check them against the manifest.

    Returns ``{store: {"present", "files", "file_bytes"}}``. Raises ``legacy_changed`` when a
    copied file is missing from the manifest or differs from it.
    """
    entries = {
        entry.get("name"): entry for entry in manifest.get("files", []) if isinstance(entry, dict)
    }
    copied: dict[str, dict[str, int]] = {}
    scratch = Path(scratch)
    if scratch.is_symlink() or not scratch.is_dir():
        raise MigrationError("scratch_invalid")
    for store in stores:
        counts = {"present": 0, "files": 0, "file_bytes": 0}
        for base in LEGACY_FILES[store]:
            for suffix in SQLITE_SIDECARS:
                name = base + suffix
                source = Path(profile) / name
                if source.is_symlink() or not source.is_file():
                    continue
                entry = entries.get(name)
                if entry is None:
                    raise MigrationError("legacy_changed")
                digest = hashlib.sha256()
                size = 0
                with open(source, "rb") as src, _private_create(scratch / name) as dst:
                    while chunk := src.read(READ_SIZE):
                        digest.update(chunk)
                        size += len(chunk)
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if (size, digest.hexdigest()) != (entry.get("size"), entry.get("sha256")):
                    raise MigrationError("legacy_changed")
                counts["files"] += 1
                counts["file_bytes"] += size
                if not suffix:
                    counts["present"] = 1
        copied[store] = counts
    return copied


# --------------------------------------------------------------------------- target


@dataclass
class Context:
    """Everything a migration command needs. Tests build one around a test database."""

    legacy_profile: Path
    scratch: Path
    backup_root: Path
    backup_key: bytes = field(repr=False)
    root_key: bytes = field(repr=False)
    pool: Any = None  # api.localdb.pool.LocalPool as phi_app, opened
    steps: StepLog = field(default_factory=MemoryStepLog)
    reporter: Any = None  # api.platform.progress.Reporter or None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    stores: tuple[str, ...] = STORES

    def progress(self, phase: str, step: int, steps: int, counts: Mapping[str, int]) -> None:
        if self.reporter is None:
            return
        # The run's own keys (its JobSpec's, in the reporter) when known: one key the spec
        # does not declare would refuse the whole update.
        declared = getattr(self.reporter, "allowed", None) or VERIFY_PROGRESS_KEYS
        allowed = {k: v for k, v in counts.items() if k in VERIFY_PROGRESS_KEYS and k in declared}
        with contextlib.suppress(ValueError):
            self.reporter.progress(phase=phase, step=step, steps=steps, counts=allowed, force=True)

    def log(self, code: str, *, level: str = "info") -> None:
        """One ``job_log`` line, a code only (nothing without a reporter)."""
        if self.reporter is None:
            return
        with contextlib.suppress(ValueError):
            self.reporter.log(code, level=level)


#: Pool reasons (``LocalStorageUnavailable.reason``) that are refusals, with their codes.
POOL_REFUSALS = {
    "schema_behind": "schema_behind",
    "wrong_database": "wrong_class",
    "key_mismatch": "key_mismatch",
}


def check_target(pool: Any) -> None:
    """The pool's start-up checks: schema current, identity class, key check (1.5, L4)."""
    from ..localdb.contracts import LocalStorageUnavailable

    try:
        with pool.connection() as connection:
            connection.execute("SELECT 1")
    except LocalStorageUnavailable as exc:
        code = POOL_REFUSALS.get(exc.reason)
        if code is None:
            raise MigrationError("database_unavailable", EXIT_UNAVAILABLE) from None
        raise MigrationError(code) from None


def target_rows(pool: Any, scope: str) -> int:
    from ..localdb.maintenance import remaining_rows

    with pool.transaction() as connection:
        return remaining_rows(connection, [scope])


def global_refusals(context: Context) -> list[str]:
    """Checks that hold for every store (9.2 C): spool and the store key."""
    from ..localdb.maintenance import spool_depth

    codes = []
    waiting, _ = spool_depth(context.legacy_profile)
    if waiting:
        codes.append("legacy_spool_not_empty")
    legacy_key = Path(context.legacy_profile) / STORE_KEY_SECRET
    if (
        legacy_key.is_file()
        and not legacy_key.is_symlink()
        and not hmac.compare_digest(legacy_key.read_bytes(), context.root_key)
    ):
        codes.append("store_key_differs")
    return codes


# --------------------------------------------------------------------------- phases C and D


@dataclass
class Report:
    exit_code: int = EXIT_OK
    error_codes: list[str] = field(default_factory=list)
    stores: dict[str, dict[str, int]] = field(default_factory=dict)

    def refuse(self, code: str, store: str | None = None) -> None:
        self.error_codes.append(code if store is None else f"{store}:{code}")

    def document(self, command: str) -> dict[str, Any]:
        return {
            "command": command,
            "exit_code": self.exit_code,
            "error_codes": list(dict.fromkeys(self.error_codes)),
            "stores": self.stores,
        }


def _estimates(store: str, counts: Mapping[str, int], copied: Mapping[str, int]) -> dict[str, int]:
    rows = sum(v for k, v in counts.items() if k in ("records", "originals", "rows"))
    rate = 4000 if store == "apple" else 1000  # rows a second; CONT-17 measures the real figure
    return {
        "estimated_seconds": rows // rate + 1,
        "estimated_bytes": int(copied.get("file_bytes", 0)) * 3,
    }


def _copy_phase(context: Context, report: Report) -> dict[str, dict[str, int]]:
    """Phase B for every store; records phase ``b`` rows."""
    manifest_path = newest_legacy_manifest(context.backup_root)
    manifest = open_legacy_manifest(manifest_path, context.backup_key)
    copied = private_copy(context.legacy_profile, context.scratch, manifest, context.stores)
    for store, counts in copied.items():
        context.steps.record(store, "b", "done", counts)
    return copied


def dry_run(context: Context) -> Report:
    """Phases B and C. Nothing is written to ``phi_local``."""
    report = Report()
    for code in global_refusals(context):
        report.refuse(code)
    check_target(context.pool)
    copied = _copy_phase(context, report)
    table = importers()
    for index, store in enumerate(context.stores, start=1):
        importer = table[store]
        counts: dict[str, int] = {**copied[store]}
        state = "done"
        try:
            if copied[store]["present"]:
                counts.update(importer.scan(context.scratch, context.root_key, context.pool))
            counts["target_rows"] = target_rows(context.pool, importer.scope or store)
        except MigrationError as exc:
            report.refuse(exc.code, store)
            state = "failed"
        counts.update(_estimates(store, counts, copied[store]))
        for key, code in (
            ("decrypt_failures", "decrypt_failures"),
            ("refused", "records_refused"),
            ("target_rows", "target_not_empty"),
        ):
            if counts.get(key):
                report.refuse(code, store)
                state = "failed"
        report.stores[store] = counts
        context.steps.record(store, "c", state, counts)
        context.progress(
            "migration.dry_run",
            index,
            len(context.stores),
            {"stores": len(context.stores), "stores_done": index},
        )
    if report.error_codes:
        report.exit_code = EXIT_CONFIG
    return report


def apply(context: Context) -> Report:
    """Phases B and D: each store in its own transaction; done stores are skipped."""
    report = Report()
    codes = global_refusals(context)
    if codes:
        for code in codes:
            report.refuse(code)
        report.exit_code = EXIT_CONFIG
        return report
    check_target(context.pool)
    copied = _copy_phase(context, report)
    table = importers()
    tally = {
        "stores": len(context.stores),
        "stores_done": 0,
        "stores_failed": 0,
        "stores_skipped": 0,
    }
    for index, store in enumerate(context.stores, start=1):
        importer = table[store]
        if context.steps.state(store, "d") == "done":
            tally["stores_skipped"] += 1
            report.stores[store] = {"present": copied[store]["present"]}
            continue
        if not copied[store]["present"]:
            context.steps.record(store, "d", "skipped", copied[store])
            tally["stores_skipped"] += 1
            report.stores[store] = {"present": 0}
            continue
        context.steps.record(store, "d", "running", copied[store])
        try:
            counts = importer.apply(context.scratch, context.root_key, context.pool, context.now)
        except MigrationError as exc:
            report.refuse(exc.code, store)
            context.steps.record(store, "d", "failed", copied[store])
            tally["stores_failed"] += 1
            report.stores[store] = {"present": 1}
            continue
        except Exception as exc:  # noqa: BLE001 - a storage error: its class only, never text
            from ..localdb.contracts import LocalStorageUnavailable

            report.refuse(_error_code(exc), store)
            context.steps.record(store, "d", "failed", copied[store])
            tally["stores_failed"] += 1
            report.stores[store] = {"present": 1}
            if isinstance(exc, LocalStorageUnavailable):
                report.exit_code = EXIT_UNAVAILABLE
                break
            continue
        counts = {**copied[store], **counts}
        context.steps.record(store, "d", "done", counts)
        tally["stores_done"] += 1
        report.stores[store] = counts
        context.progress("migration.apply", index, len(context.stores), tally)
    if report.exit_code == EXIT_OK and tally["stores_failed"]:
        report.exit_code = EXIT_PARTIAL
    return report


def _error_code(exc: BaseException) -> str:
    """A storage error as ``storage-error:<sqlstate or class>`` (codes only, M1)."""
    sqlstate = getattr(exc, "sqlstate", None)
    reason = getattr(exc, "reason", None)
    detail = sqlstate or reason or type(exc).__name__.lower()
    code = f"storage-error:{detail}"
    return code[:64] if all(c.isalnum() or c in "_.:-" for c in code) else "storage-error"


# --------------------------------------------------------------------------- command line


def _container_pool(root_key: bytes, data_class: str) -> Any:
    from ..localdb.config import (
        CONTAINER_POSTGRES_HOST,
        CONTAINER_POSTGRES_PORT,
        PostgresSettings,
    )
    from ..localdb.pool import LocalPool
    from .ops_store import read_password

    password_file = secret_file(APP_PASSWORD_SECRET)
    if password_file is None:
        raise MigrationError("secret_missing")
    settings = PostgresSettings(
        host=CONTAINER_POSTGRES_HOST,
        port=CONTAINER_POSTGRES_PORT,
        database=HEALTH_DATABASE,
        role=APP_ROLE,
        password=read_password(password_file),
    )
    return LocalPool(
        settings,
        root_key=root_key,
        expected_class=data_class,
        application_name="phi-legacy-import",
        min_size=1,
        max_size=2,
        timeout=30.0,
    ).open()


def _ops_steps(stack: contextlib.ExitStack) -> StepLog:
    from . import ops_store

    try:
        target = ops_store.OpsTarget.from_env(os.environ)
    except ValueError:
        return MemoryStepLog()
    return OpsStepLog(stack.enter_context(ops_store.connect(target, "phi-legacy-import")))


def _interrupt_on_break() -> None:
    import signal

    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:

        def _raise(signum: int, frame: Any) -> None:
            raise KeyboardInterrupt

        signal.signal(sigbreak, _raise)


def main(argv: Sequence[str] | None = None, *, out: Any = None) -> int:
    """``python -m api.platform.legacy_import legacy-backup | sqlite-import --mode M | verify``.

    The path options exist for the rehearsal and tests; the worker never passes them (its fixed
    arguments cannot hold a path), so a job always uses the container mount points.
    """
    out = out if out is not None else sys.stdout
    parser = argparse.ArgumentParser(prog="api.platform.legacy_import")
    parser.add_argument("command", choices=("legacy-backup", "sqlite-import", "verify"))
    parser.add_argument("--mode", choices=MODES, default="dry_run")
    parser.add_argument("--legacy-profile", type=Path, default=LEGACY_PROFILE)
    parser.add_argument("--scratch", type=Path, default=SCRATCH)
    parser.add_argument("--backup-root", type=Path, default=BACKUP_ROOT)
    args = parser.parse_args(argv)
    _interrupt_on_break()
    command = args.command
    report = Report()
    from . import progress

    reporter = progress.Reporter.from_env()
    try:
        with contextlib.ExitStack() as stack:
            if reporter is not None:
                stack.callback(reporter.close)
            stack.callback(_clean_quietly, args.scratch, report)
            backup_key = _read_key(secret_file(BACKUP_KEY_SECRET))
            if command == "legacy-backup":
                counts = legacy_backup(args.legacy_profile, args.backup_root, backup_key)
                report.stores["all"] = counts
                if reporter is not None:
                    reporter.progress(
                        phase="migration.legacy_backup",
                        step=1,
                        steps=1,
                        counts={"files": counts["files"], "file_bytes": counts["file_bytes"]},
                        force=True,
                    )
            else:
                root_key = _read_key(secret_file(STORE_KEY_SECRET))
                data_class = os.environ.get("PHI_DATA_CLASS", "real")
                pool = stack.enter_context(_container_pool(root_key, data_class))
                context = Context(
                    legacy_profile=args.legacy_profile,
                    scratch=args.scratch,
                    backup_root=args.backup_root,
                    backup_key=backup_key,
                    root_key=root_key,
                    pool=pool,
                    steps=_ops_steps(stack),
                    reporter=reporter,
                )
                clean_scratch(args.scratch)  # a leftover from an earlier run never counts
                if command == "sqlite-import":
                    report = _merge(
                        report, dry_run(context) if args.mode == "dry_run" else apply(context)
                    )
                else:
                    report = _merge(report, run_verify(context))
    except MigrationError as exc:
        report.refuse(exc.code)
        report.exit_code = exc.exit_code
    except KeyboardInterrupt:
        report.refuse("interrupted")
        report.exit_code = EXIT_PARTIAL
    except Exception as exc:  # noqa: BLE001 - reported by code only; the text may hold values
        from ..localdb.contracts import LocalStorageUnavailable

        report.refuse(_error_code(exc))
        report.exit_code = (
            EXIT_UNAVAILABLE if isinstance(exc, LocalStorageUnavailable) else EXIT_INTERNAL
        )
    print(
        json.dumps(report.document(command.replace("-", "_")), sort_keys=True), file=out, flush=True
    )
    return report.exit_code


def _merge(base: Report, other: Report) -> Report:
    """Fold ``other`` into ``base`` (the object phase F's ``finally`` reports on)."""
    base.error_codes.extend(other.error_codes)
    base.stores.update(other.stores)
    base.exit_code = other.exit_code
    return base


def _clean_quietly(scratch: Path, report: Report) -> None:
    try:
        clean_scratch(scratch)
    except (OSError, MigrationError):
        report.refuse("scratch_not_emptied")
        if report.exit_code == EXIT_OK:
            report.exit_code = EXIT_PARTIAL


def verify_zone(environ: Mapping[str, str]) -> tuple[Any, bool]:
    """The owner's zone from ``PHI_TZ`` (as the scheduler reads it), and whether it was used.

    ``(UTC, False)`` when the variable is unset or not a valid IANA name.
    """
    from zoneinfo import ZoneInfo

    from .scheduler import ScheduleError, load_zone

    try:
        return load_zone(environ.get(ZONE_VARIABLE)), True
    except ScheduleError:
        return ZoneInfo("UTC"), False


def run_verify(context: Context, *, environ: Mapping[str, str] | None = None) -> Report:
    """Phase B, then CONT-13d's checks (``api.platform.legacy_verify.verify``).

    The day-based reads use the owner's zone (``PHI_TZ``, which the worker passes to its
    children); without a valid one they use UTC and the run's log says ``verify_zone_utc``.
    """
    try:
        from . import legacy_verify  # type: ignore[attr-defined]
    except ImportError:
        raise MigrationError("verifier_missing") from None
    zone, configured = verify_zone(os.environ if environ is None else environ)
    if not configured:
        context.log(ZONE_FALLBACK_CODE, level="warn")
    report = Report()
    check_target(context.pool)
    _copy_phase(context, report)
    return legacy_verify.verify(context, zone=zone)


if __name__ == "__main__":
    raise SystemExit(main())
