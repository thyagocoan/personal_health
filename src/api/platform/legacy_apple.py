"""Apple Health replay from the legacy ``records.sqlite3`` (CONT-13a; CONTAINER_PLATFORM.md 9.1-9.3).

The legacy SQLite store (:class:`api.sync_store.SyncStore`) keeps no upload batches and no receipt
time per record: ``records`` holds each normalised record once (sealed, keyed by its identity),
``apple_archive`` each original once, ``apple_daily_totals`` the daily-total labels with their
``sequence``, and ``metadata`` the newest upload's time and counts plus the conflicting workout
identities. Arrival order survives only as each table's ``rowid``. The replay therefore keeps what
exists and reconstructs nothing it cannot know:

1. **Originals**, in ``apple_archive`` rowid order, in batches of :data:`CHUNK`.
2. **Records**, in ``records`` rowid order, in batches of one provider. Samples and segments get
   their identities (and so their arrival order, ``sample_id``) in the legacy order.
3. **Workout details**, derived from the archived workout originals in archive order with the
   upload rule of TRAINING_WORKOUTS.md 2.3 (most complete original wins; on a tie the earliest).
4. **Daily-total labels** with the legacy order: rank = ``sequence``. PostgreSQL refuses rank 0,
   which SQLite can assign (a snapshot after only backfilled labels gets ``max(rowid) + 1``);
   when a legacy 0 exists every sequence up to 0 moves down by one, so the order is unchanged.
5. **Workout conflicts** for the legacy conflicting identities.
6. **The last upload**: one empty ``detail`` batch whose ``received_at`` and counts are the legacy
   ``last_upload`` and ``last_upload_result``, so ``status`` reports the same last upload.

Every batch written in steps 1 to 5 has route ``backfill`` (``last_upload`` ignores it) and the
migration's clock as ``received_at``: the legacy store never recorded when each was received.
Everything runs in **one transaction** under the ``sync`` lock, as ``phi_app``, so a failure rolls
the whole store back and a re-run starts clean; a non-empty target is refused. The batch writes go
through the PostgreSQL store's own statements and sealing (``parse_upload``, ``_seal``,
``_write_*``), so encryption, keys and validation stay in :mod:`api.localdb.sync_store`.

Only counts leave this module; nothing here logs, prints or raises a value. Legacy records that
the PostgreSQL validation refuses (for example zero-length workouts) are counted as ``refused``
by :func:`scan`, and :func:`replay` refuses the store when any exists (decision for the lead).

Verification inputs (9.3 items 1 and 4, for CONT-13d): :func:`legacy_figures` and
:func:`target_figures` return the per-entity counts and the multiset of SHA-256 digests of the
decrypted originals, computed in memory.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LEGACY_FILE = "records.sqlite3"
STORE = "apple"
#: Records per replayed batch: small enough to keep every statement far below the 30 s
#: statement timeout, large enough that a two-million-sample store is a few thousand batches.
CHUNK = 2000
#: Legacy metadata the replay carries (``api.sync_store._STATUS_METADATA``).
METADATA = ("last_upload", "last_upload_result", "workout_conflicts", "workout_conflict_ids")
#: Every count key :func:`scan`, :func:`replay` and the figures may report (``migration:apple``).
COUNT_KEYS = (
    "records", "originals", "labels", "conflicts", "decrypt_failures", "refused",
    "apple_metric", "apple_sleep", "apple_workout", "strava_metric", "strava_sleep",
    "strava_workout", "other_records", "batches", "samples_new", "sleep_new", "workouts_new",
    "archive_new", "labels_new", "labels_missing", "conflicts_new", "conflicts_missing",
    "conflict_floor", "details_written", "details_summary_only", "last_upload",
    "target_rows",
)  # fmt: skip


class LegacyAppleError(Exception):
    """A refusal or failure with a fixed ``code``; never a value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- legacy side


class LegacyApple:
    """Read-only view of a private copy of ``records.sqlite3`` (never the read-only mount)."""

    def __init__(self, home: Path, root_key: bytes) -> None:
        from ..sync_store import SyncStore as SqliteSyncStore

        self.path = Path(home) / LEGACY_FILE
        # Construction reads and writes nothing; only the key derivations are used.
        self._store = SqliteSyncStore(Path(home), root_key=root_key)

    @property
    def present(self) -> bool:
        return self.path.is_file()

    def connect(self) -> sqlite3.Connection:
        if not self.present:
            raise LegacyAppleError("legacy_missing")
        connection = sqlite3.connect(
            f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=30
        )
        return connection

    def _has_table(self, connection: sqlite3.Connection, name: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
            ).fetchone()
            is not None
        )

    def check_key(self) -> None:
        """Raise ``key_mismatch`` unless the root key opens this store."""
        from cryptography.exceptions import InvalidTag

        with closing(self.connect()) as connection:
            if not self._has_table(connection, "metadata"):
                return
            try:
                self._store._check_store_key(connection)
            except (InvalidTag, ValueError):
                raise LegacyAppleError("key_mismatch") from None

    def _open(self, data: bytes, associated: bytes) -> bytes:
        return self._store.decrypt(bytes(data), bytes(associated))

    def originals(self) -> Iterator[tuple[int, bytes]]:
        """``(rowid, decrypted payload)`` of every archived original, oldest first."""
        with closing(self.connect()) as connection:
            if not self._has_table(connection, "apple_archive"):
                return
            for rowid, key, data in connection.execute(
                "SELECT rowid, id, data FROM apple_archive ORDER BY rowid"
            ):
                yield rowid, self._open(data, key)

    def records(self) -> Iterator[tuple[int, bytes, str, dict]]:
        """``(rowid, legacy id, provider, record)`` of every record, oldest first."""
        with closing(self.connect()) as connection:
            if not self._has_table(connection, "records"):
                return
            for rowid, key, data in connection.execute(
                "SELECT rowid, id, data FROM records ORDER BY rowid"
            ):
                row = json.loads(self._open(data, key))
                provider = row.pop("provider")
                yield rowid, bytes(key), provider, row

    def record(self, legacy_id: bytes) -> tuple[str, dict] | None:
        with closing(self.connect()) as connection:
            found = connection.execute(
                "SELECT data FROM records WHERE id = ?", (legacy_id,)
            ).fetchone()
        if found is None:
            return None
        row = json.loads(self._open(found[0], legacy_id))
        return row.pop("provider"), row

    def labels(self) -> list[tuple[int, bytes]]:
        """``(sequence, legacy record id)`` of every daily-total label, in sequence order."""
        with closing(self.connect()) as connection:
            if not self._has_table(connection, "apple_daily_totals"):
                return []
            return [
                (int(sequence), bytes(record_id))
                for sequence, record_id in connection.execute(
                    "SELECT sequence, record_id FROM apple_daily_totals ORDER BY sequence"
                )
            ]

    def metadata(self) -> dict[str, str]:
        with closing(self.connect()) as connection:
            if not self._has_table(connection, "metadata"):
                return {}
            marks = ",".join("?" * len(METADATA))
            return {
                name: self._open(data, name.encode()).decode()
                for name, data in connection.execute(
                    f"SELECT name, data FROM metadata WHERE name IN ({marks})",  # noqa: S608, RUF100
                    METADATA,
                )
            }


def _conflict_ids(metadata: dict[str, str]) -> list[bytes]:
    raw = metadata.get("workout_conflict_ids")
    if not raw:
        return []
    return [bytes.fromhex(value) for value in json.loads(raw)]


def _conflict_floor(metadata: dict[str, str]) -> int:
    try:
        return max(0, int(metadata.get("workout_conflicts", "0")))
    except ValueError:
        return 0


def scan(home: Path, root_key: bytes) -> dict[str, int]:
    """Counts for the dry run (9.2 C): rows, decrypt failures and records PostgreSQL refuses."""
    from cryptography.exceptions import InvalidTag

    from ..localdb.sync_store import parse_upload

    legacy = LegacyApple(home, root_key)
    counts: Counter = Counter(
        {
            key: 0
            for key in (
                "records",
                "originals",
                "labels",
                "conflicts",
                "decrypt_failures",
                "refused",
            )
        }
    )
    if not legacy.present:
        return dict(counts)
    legacy.check_key()
    with closing(legacy.connect()) as connection:
        tables = {
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "apple_archive" in tables:
            for key, data in connection.execute("SELECT id, data FROM apple_archive"):
                counts["originals"] += 1
                try:
                    original = json.loads(legacy._open(data, key))
                except (InvalidTag, ValueError):
                    counts["decrypt_failures"] += 1
                    continue
                try:
                    parse_upload("apple", [original])
                except ValueError:
                    counts["refused"] += 1
        if "records" in tables:
            for key, data in connection.execute("SELECT id, data FROM records"):
                counts["records"] += 1
                try:
                    row = json.loads(legacy._open(data, key))
                except (InvalidTag, ValueError):
                    counts["decrypt_failures"] += 1
                    continue
                provider = row.pop("provider", None)
                counts[_entity(provider, row.get("kind"))] += 1
                try:
                    parse_upload(provider, [row])
                except ValueError:
                    counts["refused"] += 1
        if "apple_daily_totals" in tables:
            (counts["labels"],) = connection.execute(
                "SELECT count(*) FROM apple_daily_totals"
            ).fetchone()
    try:
        metadata = legacy.metadata()
        counts["conflicts"] = len(_conflict_ids(metadata))
        counts["conflict_floor"] = _conflict_floor(metadata)
        counts["last_upload"] = int(bool(metadata.get("last_upload")))
    except (InvalidTag, ValueError):
        counts["decrypt_failures"] += 1
    return dict(counts)


def _entity(provider: object, kind: object) -> str:
    if provider in ("apple", "strava") and kind in ("metric", "sleep", "workout"):
        return f"{provider}_{kind}"
    return "other_records"


# --------------------------------------------------------------------------- target side


def target_rows(connection: Any) -> int:
    """Rows in the Apple scope's tables (``maintenance.RESET_SCOPES['apple']``)."""
    from ..localdb.maintenance import remaining_rows

    return remaining_rows(connection, [STORE])


@dataclass
class _Replay:
    store: Any
    connection: Any
    received_at: datetime
    counts: Counter = field(default_factory=Counter)

    def batch(self, provider: str, records: list[dict]) -> None:
        """Write one ``backfill`` batch through the store's own statements and sealing."""
        from ..localdb import sync_store as pg

        if not records:
            return
        upload = pg.parse_upload(provider, records)
        upload.route = "backfill"
        for archive in upload.archives:
            self.store._seal(archive)
        connection = self.connection
        batch_id = connection.execute(
            pg._NEW_BATCH,
            {
                "provider": upload.provider_id,
                "route": "backfill",
                "received_at": self.received_at,
                "received": upload.received,
                "projected": upload.projected,
                "unprojected": upload.unprojected,
                "spooled": False,
            },
        ).fetchone()[0]
        archived = self.store._write_archive(connection, batch_id, upload)
        samples = self.store._write_samples(connection, batch_id, upload)
        sleep = self.store._write_sleep(connection, batch_id, upload)
        workouts, _, _ = self.store._write_workouts(connection, batch_id, upload)
        connection.execute(
            pg._FINISH_BATCH,
            {
                "batch": batch_id,
                "stored": archived if upload.archives else samples + sleep + workouts,
                "conflicts": 0,
                "samples": samples,
                "sleep": sleep,
                "workouts": workouts,
                "archive": archived,
                "labels": 0,
            },
        )
        # One transaction holds every batch. The store's temporary tables are created once and
        # emptied per batch (``sync_store._copy``); dropping them here would keep each dropped
        # relation's locks until commit and exhaust the lock table (SQLSTATE 53200, CONT-17).
        self.counts["batches"] += 1
        self.counts["samples_new"] += samples
        self.counts["sleep_new"] += sleep
        self.counts["workouts_new"] += workouts
        self.counts["archive_new"] += archived

    def empty_batch(self, *, route: str, received_at: datetime, result: dict | None = None) -> int:
        from ..localdb import sync_store as pg

        result = result or {"received": 0, "projected": 0, "unprojected": 0}
        batch_id = self.connection.execute(
            pg._NEW_BATCH,
            {
                "provider": pg.PROVIDERS["apple"],
                "route": route,
                "received_at": received_at,
                "spooled": False,
                **result,
            },
        ).fetchone()[0]
        self.counts["batches"] += 1
        return batch_id


def _chunks(items: Iterable[Any], size: int) -> Iterator[list[Any]]:
    chunk: list[Any] = []
    for item in items:
        chunk.append(item)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _derive_details(replay: _Replay) -> None:
    """Step 3: details from the archived workout originals, in archive order (2.3 rule)."""
    from ..localdb import sync_store as pg

    store, connection = replay.store, replay.connection
    archive_ids = [
        archive_id
        for (archive_id,) in connection.execute(
            "SELECT archive_id FROM health.apple_archive_record"
            " WHERE section = 'workouts' ORDER BY archive_id"
        )
    ]
    for archive_id in archive_ids:
        content_key, sealed = connection.execute(
            "SELECT content_key, payload_enc FROM health.apple_archive_record"
            " WHERE archive_id = %s",
            (archive_id,),
        ).fetchone()
        original = json.loads(store._open(sealed, content_key))["detail"]
        try:
            record = pg._clean(pg._export_workout(original))
            content_hash = pg._content_hash("apple", record)
        except (ValueError, OverflowError, TypeError, KeyError):
            replay.counts["details_summary_only"] += 1
            continue
        prepared = store._details.prepare(
            [(record["id"], content_hash, bytes(content_key), original)]
        )
        written = store._details.store(connection, prepared)
        replay.counts["details_written" if written else "details_summary_only"] += 1


def _write_labels(replay: _Replay, legacy: LegacyApple, batch_id: int) -> None:
    """Step 4: the legacy labels with their order (rank = sequence; see the module notes)."""
    from ..health_overview import KIND_FOR_NAME
    from ..localdb import sync_store as pg

    connection = replay.connection
    labels = legacy.labels()
    shift = 1 if any(sequence == 0 for sequence, _ in labels) else 0
    for sequence, legacy_id in labels:
        found = legacy.record(legacy_id)
        if found is None or found[0] != "apple" or found[1].get("name") not in KIND_FOR_NAME:
            replay.counts["labels_missing"] += 1
            continue
        key = pg.parse_upload("apple", [found[1]]).samples[0].key
        row = connection.execute(
            "SELECT sample_id, start_at, start_offset_min, end_at, end_offset_min"
            " FROM health.health_sample WHERE provider_id = 1 AND dedupe_key = %s",
            (key,),
        ).fetchone()
        if row is None:
            replay.counts["labels_missing"] += 1
            continue
        sample_id, start_at, start_offset, end_at, end_offset = row
        rank = sequence if sequence > 0 else sequence - shift
        day = pg._local_day(start_at, start_offset, end_at, end_offset)
        inserted = connection.execute(
            pg._INSERT_LABEL,
            (rank, sample_id, batch_id, day, KIND_FOR_NAME[found[1]["name"]]),
        ).rowcount
        replay.counts["labels_new"] += inserted


def _write_conflicts(
    replay: _Replay, legacy: LegacyApple, metadata: dict[str, str], batch_id: int
) -> None:
    """Step 5: the legacy conflicting Apple workout identities."""
    connection = replay.connection
    for legacy_id in _conflict_ids(metadata):
        found = legacy.record(legacy_id)
        if found is None or found[0] != "apple" or found[1].get("kind") != "workout":
            replay.counts["conflicts_missing"] += 1
            continue
        row = connection.execute(
            "SELECT workout_id FROM health.workout WHERE provider_id = 1 AND external_id = %s",
            (found[1]["id"].replace("\x00", ""),),
        ).fetchone()
        if row is None:
            replay.counts["conflicts_missing"] += 1
            continue
        replay.counts["conflicts_new"] += connection.execute(
            "INSERT INTO health.workout_conflict (workout_id, first_batch_id, last_batch_id)"
            " VALUES (%s, %s, %s) ON CONFLICT (workout_id) DO NOTHING",
            (row[0], batch_id, batch_id),
        ).rowcount


def _last_upload(metadata: dict[str, str]) -> tuple[datetime, dict[str, int]] | None:
    raw, result = metadata.get("last_upload"), metadata.get("last_upload_result")
    if not raw or not result:
        return None
    try:
        received_at = datetime.fromisoformat(raw)
        counts = json.loads(result)
    except ValueError:
        return None
    if received_at.utcoffset() is None or not isinstance(counts, dict):
        return None
    names = ("received", "projected", "unprojected")
    if not all(type(counts.get(n)) is int and 0 <= counts[n] < 2**31 for n in names):
        return None
    return received_at, {name: counts[name] for name in names}


def replay(
    home: Path,
    root_key: bytes,
    store: Any,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    progress: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, int]:
    """Replay the legacy store into an empty PostgreSQL ``SyncStore`` in one transaction.

    ``store`` is an :class:`api.localdb.sync_store.SyncStore` over the ``phi_app`` pool for the
    same ``store-key``. Raises :class:`LegacyAppleError` (``target_not_empty``, ``refused``,
    ``key_mismatch``, ``legacy_missing``); a storage error leaves as the pool's error and the
    transaction rolls back. Returns counts only.
    """
    from cryptography.exceptions import InvalidTag

    legacy = LegacyApple(home, root_key)
    legacy.check_key()
    try:
        return _replay(legacy, store, now=now, progress=progress)
    except InvalidTag:
        raise LegacyAppleError("decrypt_failures") from None


def _replay(
    legacy: LegacyApple,
    store: Any,
    *,
    now: Callable[[], datetime],
    progress: Callable[[dict[str, int]], None] | None,
) -> dict[str, int]:
    from ..localdb import sync_store as pg

    metadata = legacy.metadata()
    with store._pool.transaction(write=True, lock="sync") as connection:
        if target_rows(connection):
            raise LegacyAppleError("target_not_empty")
        work = _Replay(store, connection, now())

        def report() -> None:
            if progress is not None:
                progress(dict(work.counts))

        # 1. Originals in archive order.
        for chunk in _chunks(legacy.originals(), CHUNK):
            work.batch("apple", [json.loads(payload) for _, payload in chunk])
            work.counts["originals"] += len(chunk)
            report()
        # 2. Records in arrival order, one provider per batch.
        pending: list[dict] = []
        provider: str | None = None
        for _, _, record_provider, record in legacy.records():
            work.counts["records"] += 1
            if record_provider not in pg.PROVIDERS:
                raise LegacyAppleError("refused")
            if pending and (record_provider != provider or len(pending) >= CHUNK):
                _batch_or_refuse(work, provider, pending)
                report()
                pending = []
            provider = record_provider
            pending.append(record)
        if pending:
            _batch_or_refuse(work, provider, pending)
        # 3. Workout details.
        _derive_details(work)
        # 4 and 5. Labels and conflicts, on one backfill batch.
        fixup = work.empty_batch(route="backfill", received_at=work.received_at)
        _write_labels(work, legacy, fixup)
        _write_conflicts(work, legacy, metadata, fixup)
        work.counts["labels"] = len(legacy.labels())
        work.counts["conflicts"] = len(_conflict_ids(metadata))
        work.counts["conflict_floor"] = _conflict_floor(metadata)
        connection.execute(
            "UPDATE health.upload_batch SET stored = %s, labels_new = %s, conflicts = %s"
            " WHERE batch_id = %s",
            (
                work.counts["labels_new"] + work.counts["conflicts_new"],
                work.counts["labels_new"],
                work.counts["conflicts_new"],
                fixup,
            ),
        )
        # 6. The legacy last upload, newest of all batches.
        last = _last_upload(metadata)
        if last is not None:
            work.empty_batch(route="detail", received_at=last[0], result=last[1])
            work.counts["last_upload"] = 1
        report()
    return dict(work.counts)


def _batch_or_refuse(work: _Replay, provider: str | None, records: list[dict]) -> None:
    try:
        work.batch(provider or "", records)
    except ValueError:
        # parse_upload refused a legacy record (scan counts them as ``refused``).
        raise LegacyAppleError("refused") from None


# --------------------------------------------------------------------------- verification inputs


@dataclass
class AppleFigures:
    """Per-entity counts and the multiset of original digests (in memory only, 9.3)."""

    counts: dict[str, int]
    originals: Counter = field(repr=False)


def legacy_figures(home: Path, root_key: bytes) -> AppleFigures:
    legacy = LegacyApple(home, root_key)
    counts: Counter = Counter()
    originals: Counter = Counter()
    if legacy.present:
        for _, payload in legacy.originals():
            originals[hashlib.sha256(payload).digest()] += 1
            section = json.loads(payload).get("section")
            counts[f"section_{section}"] += 1
        for _, _, provider, record in legacy.records():
            counts[_entity(provider, record.get("kind"))] += 1
        counts["labels"] = len(legacy.labels())
        metadata = legacy.metadata()
        counts["conflicts"] = max(len(_conflict_ids(metadata)), _conflict_floor(metadata))
    counts["originals"] = sum(originals.values())
    return AppleFigures({k: v for k, v in counts.items() if v}, originals)


def target_figures(store: Any) -> AppleFigures:
    counts: Counter = Counter()
    originals: Counter = Counter()
    names = {1: "apple", 2: "strava"}
    with store._pool.transaction(snapshot=True) as connection:
        for table, kind in (
            ("health_sample", "metric"),
            ("sleep_segment", "sleep"),
            ("workout", "workout"),
        ):
            for provider_id, count in connection.execute(
                f"SELECT provider_id, count(*) FROM health.{table} GROUP BY provider_id"  # noqa: S608, RUF100
            ):
                counts[f"{names.get(provider_id, 'other')}_{kind}"] += count
        (counts["labels"],) = connection.execute(
            "SELECT count(*) FROM health.daily_total_label"
        ).fetchone()
        (counts["conflicts"],) = connection.execute(
            "SELECT count(*) FROM health.workout_conflict c JOIN health.workout w"
            " ON w.workout_id = c.workout_id WHERE w.provider_id = 1"
        ).fetchone()
        with connection.cursor(name="phi_legacy_originals") as cursor:
            cursor.itersize = 500
            cursor.execute(
                "SELECT section, content_key, payload_enc"
                " FROM health.apple_archive_record ORDER BY archive_id"
            )
            for section, content_key, sealed in cursor:
                originals[hashlib.sha256(store._open(sealed, content_key)).digest()] += 1
                counts[f"section_{section}"] += 1
    counts["originals"] = sum(originals.values())
    return AppleFigures({k: v for k, v in counts.items() if v}, originals)
