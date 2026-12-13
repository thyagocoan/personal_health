"""The notes and symptoms journal over PostgreSQL (HEALTH_RECORD_EXTENSIONS.md 5.1, 5.2, EXT-13).

:class:`JournalStore` implements ``localdb.contracts.JournalStoreContract`` with the payloads of
:class:`api.journal.JournalStore`, the SQLite store, using that module's validation, tag folding
and cursor rules:

* Identifiers are the API's 32 lowercase hexadecimal characters, stored as ``uuid``.
* ``health.journal_entry.entry_enc`` is ``nonce (12) || AES-256-GCM || tag (16)`` of the JSON
  ``{time, text, tags}`` under the key purpose ``pg journal v1``, with the associated data
  ``entry_id (16 bytes) || b"journal" || revision (4 bytes, big-endian)``.
* Queryable plaintext: ``entry_date`` only, with ``revision``, ``created_at`` and ``updated_at``.
  The time, text and tags are only inside ``entry_enc`` (5.1).
* ``list`` pages newest first on ``(entry_date, time, id)`` with the cursor
  ``entry_date|HH:MM|id``. The time is sealed and tags match after decryption, so whole days are
  read through ``journal_entry_date`` (``entry_date DESC, entry_id``) until the page is full.

Deliberate differences from SQLite, which never change a payload: ``list`` opens only the
entries of the days it reads, so a damaged entry outside them does not fail the page, and
``summary`` counts in SQL without opening any entry, so a damaged entry is still counted where
SQLite (whose dates are sealed) fails closed. ``tags`` opens every entry and fails closed, as
SQLite does.

Every public method is one transaction: reads use one ``REPEATABLE READ, READ ONLY`` snapshot;
writes lock the row they compare (``FOR UPDATE``). Database errors leave through the pool as
:mod:`~api.localdb.contracts` errors carrying the SQLSTATE and constraint name only. Nothing here
logs or puts a value in an exception.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import journal
from ..journal import (
    MAX_WINDOW_DAYS,
    PAGE,
    InvalidJournalEntry,
    UnreadableJournalEntry,
    fold_tag,
    validate,
)
from ..medicines import check_window
from .config import derive_key
from .contracts import RevisionConflict
from .import_refusals import Refused, refuse, step
from .medicine_store import day_batches

KEY_PURPOSE = "pg journal v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
#: journal_entry_enc_check (0009).
MAX_ENTRY_ENC = 17 * 1024 + _NONCE_BYTES + _TAG_BYTES
_SEALED = ("time", "text", "tags")
#: Rows read per query while a tag filter is applied; without one, a page plus one.
_TAG_CHUNK = 200

_COLUMNS = "SELECT entry_id, entry_date, revision, updated_at, entry_enc FROM health.journal_entry"
# Newest days first, in the order of journal_entry_date, so a LIMIT stops the index scan.
_NEWEST = _COLUMNS + " WHERE entry_date >= %s ORDER BY entry_date DESC, entry_id LIMIT %s"
_BEFORE = (
    _COLUMNS + " WHERE entry_date >= %s AND entry_date < %s ORDER BY entry_date DESC, entry_id"
    " LIMIT %s"
)
_ON = _COLUMNS + " WHERE entry_date = %s"
_LOCK = "SELECT revision, entry_enc FROM health.journal_entry WHERE entry_id = %s FOR UPDATE"
_INSERT = """
INSERT INTO health.journal_entry
    (entry_id, entry_date, revision, created_at, updated_at, entry_enc)
VALUES (%s, %s, 1, %s, %s, %s)
"""
_UPDATE = """
UPDATE health.journal_entry
SET entry_date = %s, revision = %s, updated_at = %s, entry_enc = %s
WHERE entry_id = %s
"""
_DELETE = "DELETE FROM health.journal_entry WHERE entry_id = %s"
_ALL = "SELECT entry_id, revision, created_at, entry_enc FROM health.journal_entry"
_SUMMARY = "SELECT count(*), max(entry_date) FROM health.journal_entry"


def _uuid(identifier: object) -> UUID | None:
    if not isinstance(identifier, str) or journal._ID.fullmatch(identifier) is None:
        return None
    return UUID(hex=identifier)


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class JournalStore:
    """``health.journal_entry`` with the SQLite store's payloads."""

    def __init__(
        self,
        pool,
        *,
        root_key: bytes,
        today: Callable[[], date] = date.today,
        clock: Callable[[], datetime] | None = None,
    ):
        self._pool = pool
        self._cipher = AESGCM(derive_key(root_key, KEY_PURPOSE))
        self._today = today
        self._now = clock or (lambda: datetime.now(UTC))

    # ----------------------------------------------------------------- sealing

    @staticmethod
    def _aad(entry_id: UUID, revision: int) -> bytes:
        return entry_id.bytes + b"journal" + revision.to_bytes(4, "big")

    def _seal(self, entry_id: UUID, revision: int, entry: dict) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(
            {field: entry[field] for field in _SEALED}, ensure_ascii=False, separators=(",", ":")
        ).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, self._aad(entry_id, revision))

    def _open(self, entry_id: UUID, revision: int, sealed: object) -> dict:
        if not isinstance(sealed, bytes | bytearray | memoryview):
            raise UnreadableJournalEntry
        value = bytes(sealed)
        if not _NONCE_BYTES + _TAG_BYTES < len(value) <= MAX_ENTRY_ENC:
            raise UnreadableJournalEntry
        try:
            record = json.loads(
                self._cipher.decrypt(
                    value[:_NONCE_BYTES], value[_NONCE_BYTES:], self._aad(entry_id, revision)
                )
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadableJournalEntry from None
        time = record.get("time") if isinstance(record, dict) else None
        if (
            not isinstance(record, dict)
            or set(record) != set(_SEALED)
            or (time is not None and not (isinstance(time, str) and journal._TIME.fullmatch(time)))
            or not isinstance(record["text"], str)
            or not isinstance(record["tags"], list)
            or not all(isinstance(tag, str) for tag in record["tags"])
        ):
            raise UnreadableJournalEntry
        return record

    def _entry(self, row: tuple) -> dict:
        entry_id, entry_date, revision, updated_at, sealed = row
        record = self._open(entry_id, revision, sealed)
        return {
            "id": entry_id.hex,
            "revision": revision,
            "entry_date": entry_date.isoformat(),
            "time": record["time"],
            "text": record["text"],
            "tags": list(record["tags"]),
            "updated_at": _instant(updated_at),
        }

    def _locked(self, connection, entry_id: UUID) -> int | None:
        """Lock an entry and return its revision, opening it as SQLite's ``_read`` does."""
        row = connection.execute(_LOCK, (entry_id,)).fetchone()
        if row is None:
            return None
        self._open(entry_id, *row)
        return row[0]

    # ----------------------------------------------------------------- contract

    def list(
        self, first: date, last: date, tag: str | None, before: str | None, limit: int
    ) -> dict:
        """One page of entries in the window, newest first: by date, then time (untimed last).

        ``tag`` matches case-folded. Raises ValueError for a window over 3,660 days, a bad
        cursor or a page size outside 1 to 100, with the SQLite store's messages.
        """
        check_window(first, last, MAX_WINDOW_DAYS)
        if type(limit) is not int or not PAGE[0] <= limit <= PAGE[1]:
            raise InvalidJournalEntry(f"Use a page size from {PAGE[0]} to {PAGE[1]}")
        after = journal._parse_cursor(before) if before is not None else None
        wanted = fold_tag(journal._tag(tag)) if tag is not None else None
        top = last
        if after is not None:
            top = min(top, date.fromisoformat(after[0]))
        found: list[dict] = []
        if top >= first:
            bound = None if top == date.max else top + timedelta(days=1)
            with self._pool.transaction(snapshot=True) as connection:
                for batch in day_batches(
                    lambda n: connection.execute(_NEWEST, (first, n)).fetchall(),
                    lambda day, n: connection.execute(_BEFORE, (first, day, n)).fetchall(),
                    lambda day: connection.execute(_ON, (day,)).fetchall(),
                    limit + 1 if wanted is None else max(limit + 1, _TAG_CHUNK),
                    bound,
                ):
                    for entry in map(self._entry, batch):
                        if wanted is not None and wanted not in {
                            fold_tag(item) for item in entry["tags"]
                        }:
                            continue
                        if after is not None and journal._key(entry) >= after:
                            continue
                        found.append(entry)
                    if len(found) > limit:
                        break
        found.sort(key=journal._key, reverse=True)
        page = found[:limit]
        return {
            "entries": page,
            "next_before": journal._cursor(page[-1]) if len(found) > limit else None,
        }

    def create(self, fields: dict) -> dict:
        entry = validate(fields, self._today())
        entry_id = UUID(hex=secrets.token_hex(16))
        now = self._now()
        sealed = self._seal(entry_id, 1, entry)
        with self._pool.transaction(write=True) as connection:
            connection.execute(
                _INSERT, (entry_id, date.fromisoformat(entry["entry_date"]), now, now, sealed)
            )
        return self._payload(entry_id, 1, entry, now)

    def replace(self, entry_id: str, fields: dict, revision: int) -> dict | None:
        entry = validate(fields, self._today())
        key = _uuid(entry_id)
        if key is None:
            return None
        with self._pool.transaction(write=True) as connection:
            stored = self._locked(connection, key)
            if stored is None:
                return None
            if stored != revision:
                raise RevisionConflict
            now = self._now()
            connection.execute(
                _UPDATE,
                (
                    date.fromisoformat(entry["entry_date"]), stored + 1, now,
                    self._seal(key, stored + 1, entry), key,
                ),
            )
        return self._payload(key, stored + 1, entry, now)

    def delete(self, entry_id: str, revision: int) -> bool:
        key = _uuid(entry_id)
        if key is None:
            return False
        with self._pool.transaction(write=True) as connection:
            stored = self._locked(connection, key)
            if stored is None:
                return False
            if stored != revision:
                raise RevisionConflict
            connection.execute(_DELETE, (key,))
        return True

    def tags(self) -> list[dict]:
        """The owner's tags with entry counts, most used first.

        Each tag is shown as first typed: the spelling in the earliest created entry.
        """
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(_ALL).fetchall()
        entries = [
            (_instant(created_at), entry_id.hex, self._open(entry_id, revision, sealed)["tags"])
            for entry_id, revision, created_at, sealed in rows
        ]
        # The SQLite store sorts its ISO text; the same text sorts the same way here.
        entries.sort(key=lambda entry: (entry[0], entry[1]))
        found: dict[str, dict] = {}
        for _, _, tags in entries:
            for tag in tags:
                item = found.setdefault(fold_tag(tag), {"tag": tag, "count": 0})
                item["count"] += 1
        return sorted(found.values(), key=lambda item: (-item["count"], fold_tag(item["tag"])))

    def summary(self) -> dict:
        """{"entries", "newest_date"}: a count and one date, never text or tags (EXT-25).

        Counted in SQL from the clear ``entry_date``; no entry is opened (see the module notes).
        """
        with self._pool.transaction(snapshot=True) as connection:
            count, newest = connection.execute(_SUMMARY).fetchone()
        return {"entries": count, "newest_date": None if newest is None else newest.isoformat()}

    @staticmethod
    def _payload(entry_id: UUID, revision: int, entry: dict, updated_at: datetime) -> dict:
        return {
            "id": entry_id.hex,
            "revision": revision,
            "entry_date": entry["entry_date"],
            "time": entry["time"],
            "text": entry["text"],
            "tags": list(entry["tags"]),
            "updated_at": _instant(updated_at),
        }

    # ----------------------------------------------------------------- the move from SQLite

    def import_all(self, export: dict, *, dry_run: bool = False) -> dict[str, int]:
        """Write the SQLite store's ``export_all()`` into an empty table (CONTAINER_PLATFORM 9.1).

        Kept as they were: identifiers, revisions, ``created_at``, ``updated_at``, the date,
        time, text and tags. Each note is checked with the store's own rules (its date against
        today, as a save would), written, re-sealed under this store's key and read back; a read
        that differs refuses the import. With ``dry_run`` that happens in a transaction that is
        rolled back and only the counts are returned. Otherwise raises
        ``ValueError("records_refused")`` or ``ValueError("target_not_empty")``. Counts only; no
        exception text holds a value.
        """
        import psycopg

        rows = export.get("journal_entry")
        if not isinstance(rows, list):
            raise ValueError("export_invalid")  # noqa: TRY004 - a code the caller reports
        counts = {"journal_entry": 0, "refused": 0}
        prepared: list[dict] = []
        seen: set[UUID] = set()
        today = self._today()
        refusals = (ValueError, TypeError, KeyError, AttributeError)
        for row in rows:
            try:
                with step("id_invalid", refusals):
                    key = _uuid(row["id"])
                    if key is None:
                        raise ValueError("off contract")
                if key in seen:
                    raise Refused("id_duplicate")
                with step("record_invalid", refusals):
                    record = row["record"]
                    if not isinstance(record, dict) or set(record) != _IMPORTED_KEYS:
                        raise ValueError("off contract")
                    entry = {field: record[field] for field in journal.FIELDS}
                    revision = record["revision"]
                with step("entry_invalid", refusals):
                    if validate(entry, today) != entry or type(revision) is not int or revision < 1:
                        raise ValueError("off contract")
                with step("time_invalid", refusals):
                    created = _moment(record["created_at"])
                    updated = _moment(record["updated_at"])
                with step("sealed_too_large", refusals):
                    sealed = self._seal(key, revision, entry)
                    if len(sealed) > MAX_ENTRY_ENC:
                        raise ValueError("off contract")
            except Refused as refused:
                refuse(counts, "entry", refused.reason)
                continue
            except refusals:
                refuse(counts, "entry", "row_invalid")
                continue
            seen.add(key)
            prepared.append(
                {
                    "row": (
                        key, date.fromisoformat(entry["entry_date"]), revision, created, updated,
                        sealed,
                    ),
                    "expected": record,
                }
            )  # fmt: skip
        counts["journal_entry"] = len(prepared)
        if dry_run:
            if not counts["refused"]:
                with self._pool.transaction(write=True) as connection:
                    if not connection.execute(_IMPORT_TARGET_ROWS).fetchone()[0]:
                        try:
                            with connection.transaction(force_rollback=True):
                                accepted = self._write_import(connection, prepared)
                        except psycopg.Error:
                            refuse(counts, "rehearsal", "write_failed")
                        else:
                            if not accepted:
                                refuse(counts, "rehearsal", "readback_mismatch")
            return counts
        if counts["refused"]:
            raise ValueError("records_refused")
        with self._pool.transaction(write=True) as connection:
            if connection.execute(_IMPORT_TARGET_ROWS).fetchone()[0]:
                raise ValueError("target_not_empty")
            if not self._write_import(connection, prepared):
                raise ValueError("records_refused")
        return counts

    def _write_import(self, connection, prepared: list[dict]) -> bool:
        """Insert the prepared notes and say whether they read back as stored in SQLite."""
        if prepared:
            with connection.cursor() as cursor:
                cursor.executemany(_IMPORT_ENTRY, [item["row"] for item in prepared])
        read = {}
        try:
            for key, entry_date, revision, created, updated, sealed in connection.execute(
                _IMPORTED_ENTRIES
            ):
                record = self._open(key, revision, sealed)
                read[key] = {
                    "entry_date": entry_date.isoformat(),
                    "time": record["time"],
                    "text": record["text"],
                    "tags": record["tags"],
                    "revision": revision,
                    "created_at": _instant(created),
                    "updated_at": _instant(updated),
                }
        except UnreadableJournalEntry:
            return False
        return read == {item["row"][0]: item["expected"] for item in prepared}


def _moment(value: object) -> datetime:
    """A stored ``datetime.now(UTC).isoformat()`` text, refused unless it reads back the same."""
    if type(value) is not str:
        raise ValueError("off contract")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or _instant(moment) != value:
        raise ValueError("off contract")
    return moment


# The move from SQLite (import_all): maintenance.RESET_SCOPES["journal"].
_IMPORT_TARGET_ROWS = "SELECT EXISTS (SELECT 1 FROM health.journal_entry)"
_IMPORT_ENTRY = """
INSERT INTO health.journal_entry
    (entry_id, entry_date, revision, created_at, updated_at, entry_enc)
VALUES (%s, %s, %s, %s, %s, %s)
"""
_IMPORTED_ENTRIES = (
    "SELECT entry_id, entry_date, revision, created_at, updated_at, entry_enc"
    " FROM health.journal_entry"
)
_IMPORTED_KEYS = frozenset({*journal.FIELDS, "revision", "created_at", "updated_at"})


__all__ = ["KEY_PURPOSE", "JournalStore"]
