"""The owner's notes and symptoms journal (HEALTH_RECORD_EXTENSIONS.md 5, task EXT-12).

Entries are written and read on the Timeline page. The SQLite store seals each entry, with its
date, under its own identifier in ``journal.sqlite3``. Nothing here is sent anywhere: no code
under ``api.research``, ``openrouter_client``, ``panel_crosscheck`` or the research daily job
imports this module (5.3), and nothing logs a body, text, tag or date.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .localdb.contracts import RevisionConflict
from .medicines import (
    CONFLICT_BODY,
    UNAVAILABLE,
    check_window,
    clean_text,
    query_date,
    read_json,
    revision_param,
)
from .owner_request import calendar_date, owner_only

ROUTE = "/v1/journal"
FILE_NAME = "journal.sqlite3"
FIELDS = ("entry_date", "time", "text", "tags")
MAX_TEXT = 4000
MAX_TAGS = 8
MAX_TAG = 32
MAX_BODY = 20 * 1024
PAGE = (1, 100)
DEFAULT_PAGE = 50
MAX_WINDOW_DAYS = 3660
DATE_AHEAD_DAYS = 1

_KEY_PURPOSE = b"personal journal v1"
_AAD = b"journal v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_MAX_SEALED_BYTES = 64 * 1024
_KEYS = frozenset({*FIELDS, "revision", "created_at", "updated_at"})
_ID = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_CURSOR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})\|((?:[01][0-9]|2[0-3]):[0-5][0-9])?\|([0-9a-f]{32})"
)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS journal_entry ("
    "id TEXT PRIMARY KEY CHECK (length(id) = 32), data BLOB NOT NULL)"
)
_TAG_MESSAGE = f"Use up to {MAX_TAGS} tags of 1 to {MAX_TAG} letters, digits, spaces or hyphens"


class InvalidJournalEntry(ValueError):
    """Fields that break the rules (422). The message is fixed and never echoes input."""


class UnreadableJournalEntry(InvalidTag):
    """A sealed entry that cannot be read. The list fails closed (503)."""


def fold_tag(tag: str) -> str:
    """The matching form of a tag: case-folded. Tags are shown as first typed."""
    return tag.casefold()


def _tag(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidJournalEntry(_TAG_MESSAGE)
    tag = re.sub(" +", " ", unicodedata.normalize("NFC", value).strip())
    if not 1 <= len(tag) <= MAX_TAG or not all(
        character in {" ", "-"} or unicodedata.category(character)[0] in {"L", "N", "M"}
        for character in tag
    ):
        raise InvalidJournalEntry(_TAG_MESSAGE)
    return tag


def _tags(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_TAGS:
        raise InvalidJournalEntry(_TAG_MESSAGE)
    tags: list[str] = []
    seen: set[str] = set()
    for item in value:
        tag = _tag(item)
        # A repeat of a tag in another case is dropped; the first spelling stays.
        if fold_tag(tag) not in seen:
            seen.add(fold_tag(tag))
            tags.append(tag)
    return tags


def validate(fields: object, today: date) -> dict:
    """Check an entry (create or full replacement) and return it normalised."""
    if not isinstance(fields, dict) or not set(fields) <= set(FIELDS):
        raise InvalidJournalEntry("Send only the date, time, text and tags of a note")
    message = "Enter the note's date, no later than tomorrow"
    try:
        entry_date = date.fromisoformat(calendar_date(fields.get("entry_date"), allow_future=True))
    except HTTPException:
        raise InvalidJournalEntry(message) from None
    if entry_date > today + timedelta(days=DATE_AHEAD_DAYS):
        raise InvalidJournalEntry(message)
    time = fields.get("time")
    if time is not None and (type(time) is not str or not _TIME.fullmatch(time)):
        raise InvalidJournalEntry("Enter a time as hours and minutes, or leave it empty")
    return {
        "entry_date": entry_date.isoformat(),
        "time": time,
        "text": clean_text(
            fields.get("text"),
            MAX_TEXT,
            f"Write a note of 1 to {MAX_TEXT:,} characters of plain text",
            required=True,
            multiline=True,
            error=InvalidJournalEntry,
        ),
        "tags": _tags(fields.get("tags")),
    }


def _key(entry: dict) -> tuple[str, str, str]:
    return (entry["entry_date"], entry["time"] or "", entry["id"])


def _cursor(entry: dict) -> str:
    return f"{entry['entry_date']}|{entry['time'] or ''}|{entry['id']}"


def _parse_cursor(before: str) -> tuple[str, str, str]:
    found = _CURSOR.fullmatch(before) if isinstance(before, str) else None
    message = "Use the next_before value of the previous page"
    if found is None:
        raise InvalidJournalEntry(message)
    day, time, identifier = found.groups()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise InvalidJournalEntry(message) from None
    return (day, time or "", identifier)


class JournalStore:
    """Entries in ``journal.sqlite3``. Implements ``localdb.contracts.JournalStoreContract``.

    At a few entries a day a year is under 2,000 rows, so reads decrypt every row (5.1).
    """

    def __init__(
        self,
        home: Path,
        *,
        today: Callable[[], date] = date.today,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._path = Path(home) / FILE_NAME
        self._today = today
        # Windows clocks can repeat a time for writes milliseconds apart; tests step this.
        self._now = now
        root = (Path(home) / "store-key").read_bytes()
        self._cipher = AESGCM(digest(root, _KEY_PURPOSE, "sha256"))
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self._path, timeout=5)) as connection:
            connection.execute("PRAGMA journal_mode=WAL").fetchone()
            with connection:
                connection.execute(_SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _seal(self, entry_id: str, record: dict) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, _AAD + entry_id.encode("ascii"))

    def _open(self, entry_id: str, data: object) -> dict:
        if type(data) is not bytes or not _NONCE_BYTES + _TAG_BYTES < len(data) <= (
            _MAX_SEALED_BYTES
        ):
            raise UnreadableJournalEntry
        try:
            record = json.loads(
                self._cipher.decrypt(
                    data[:_NONCE_BYTES], data[_NONCE_BYTES:], _AAD + entry_id.encode("ascii")
                )
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadableJournalEntry from None
        if (
            not isinstance(record, dict)
            or set(record) != _KEYS
            or type(record["revision"]) is not int
            or record["revision"] < 1
            or not isinstance(record["entry_date"], str)
            or not isinstance(record["tags"], list)
        ):
            raise UnreadableJournalEntry
        return {"id": entry_id, **record}

    def _all(self, connection) -> list[dict]:
        return [
            self._open(identifier, data)
            for identifier, data in connection.execute("SELECT id, data FROM journal_entry")
        ]

    def _read(self, connection, entry_id: str) -> dict | None:
        row = connection.execute(
            "SELECT data FROM journal_entry WHERE id = ?", (entry_id,)
        ).fetchone()
        return None if row is None else self._open(entry_id, row[0])

    @staticmethod
    def _payload(entry: dict) -> dict:
        return {
            "id": entry["id"],
            "revision": entry["revision"],
            "entry_date": entry["entry_date"],
            "time": entry["time"],
            "text": entry["text"],
            "tags": list(entry["tags"]),
            "updated_at": entry["updated_at"],
        }

    # ----- contract

    def list(
        self, first: date, last: date, tag: str | None, before: str | None, limit: int
    ) -> dict:
        """One page of entries in the window, newest first: by date, then time (untimed last).

        `tag` matches case-folded. Raises ValueError for a window over 3,660 days, a bad
        cursor or a page size outside 1 to 100.
        """
        check_window(first, last, MAX_WINDOW_DAYS)
        if type(limit) is not int or not PAGE[0] <= limit <= PAGE[1]:
            raise InvalidJournalEntry(f"Use a page size from {PAGE[0]} to {PAGE[1]}")
        after = _parse_cursor(before) if before is not None else None
        wanted = fold_tag(_tag(tag)) if tag is not None else None
        low, high = first.isoformat(), last.isoformat()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all(connection)
        entries = [
            entry
            for entry in entries
            if low <= entry["entry_date"] <= high
            and (wanted is None or wanted in {fold_tag(item) for item in entry["tags"]})
            and (after is None or _key(entry) < after)
        ]
        entries.sort(key=_key, reverse=True)
        page = entries[:limit]
        return {
            "entries": [self._payload(entry) for entry in page],
            "next_before": _cursor(page[-1]) if len(entries) > limit else None,
        }

    def create(self, fields: dict) -> dict:
        entry = validate(fields, self._today())
        entry_id = secrets.token_hex(16)
        now = self._now().isoformat()
        record = {**entry, "revision": 1, "created_at": now, "updated_at": now}
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO journal_entry VALUES (?, ?)", (entry_id, self._seal(entry_id, record))
            )
        return self._payload({"id": entry_id, **record})

    def replace(self, entry_id: str, fields: dict, revision: int) -> dict | None:
        entry = validate(fields, self._today())
        if not _ID.fullmatch(entry_id or ""):
            return None
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read(connection, entry_id)
            if stored is None:
                return None
            if stored["revision"] != revision:
                raise RevisionConflict
            record = {
                **entry,
                "revision": stored["revision"] + 1,
                "created_at": stored["created_at"],
                "updated_at": self._now().isoformat(),
            }
            connection.execute(
                "UPDATE journal_entry SET data = ? WHERE id = ?",
                (self._seal(entry_id, record), entry_id),
            )
        return self._payload({"id": entry_id, **record})

    def delete(self, entry_id: str, revision: int) -> bool:
        if not _ID.fullmatch(entry_id or ""):
            return False
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read(connection, entry_id)
            if stored is None:
                return False
            if stored["revision"] != revision:
                raise RevisionConflict
            connection.execute("DELETE FROM journal_entry WHERE id = ?", (entry_id,))
        return True

    def tags(self) -> list[dict]:
        """The owner's tags with entry counts, most used first.

        Each tag is shown as first typed: the spelling in the earliest created entry.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all(connection)
        entries.sort(key=lambda entry: (entry["created_at"], entry["id"]))
        found: dict[str, dict] = {}
        for entry in entries:
            for tag in entry["tags"]:
                item = found.setdefault(fold_tag(tag), {"tag": tag, "count": 0})
                item["count"] += 1
        return sorted(found.values(), key=lambda item: (-item["count"], fold_tag(item["tag"])))

    def summary(self) -> dict:
        """{"entries", "newest_date"}: a count and one date, never text or tags (EXT-25).

        For the Health page inventory. The date is sealed here, so every entry is opened and
        a damaged one fails closed, as `list` and `tags` do.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all(connection)
        return {
            "entries": len(entries),
            "newest_date": max((entry["entry_date"] for entry in entries), default=None),
        }

    def export_all(self) -> dict[str, list]:
        """Every stored row, for the one-off move to PostgreSQL (CONTAINER_PLATFORM.md 9.1).

        ``journal_entry``: ``{"id", "record"}`` (the note fields, ``revision``, ``created_at``
        and ``updated_at``) in insertion order. Raises UnreadableJournalEntry for a row that does
        not open.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            rows = connection.execute("SELECT id, data FROM journal_entry ORDER BY rowid")
            entries = [self._open(identifier, data) for identifier, data in rows]
        return {
            "journal_entry": [
                {
                    "id": entry["id"],
                    "record": {key: value for key, value in entry.items() if key != "id"},
                }
                for entry in entries
            ]
        }


# --------------------------------------------------------------------------- routes


async def _run(function, *args):
    try:
        return await run_in_threadpool(function, *args)
    except (UnreadableJournalEntry, InvalidTag, sqlite3.Error):
        raise HTTPException(503, UNAVAILABLE) from None
    except ValueError as error:
        # InvalidJournalEntry, and check_window's fixed window message.
        raise HTTPException(422, str(error)) from None


def _known(entry_id: str) -> None:
    if not _ID.fullmatch(entry_id):
        raise HTTPException(404, "Not found")


def _fields(body: object) -> dict:
    if not isinstance(body, dict) or not set(body) <= set(FIELDS):
        raise HTTPException(422, "Send only the date, time, text and tags of a note")
    return body


def create_journal_router(store) -> APIRouter:
    """Owner-only ``/v1/journal`` routes (5.2). `store` follows ``JournalStoreContract``."""
    router = APIRouter(prefix=ROUTE, dependencies=[Depends(owner_only)])

    @router.get("")
    async def list_entries(request: Request):
        first, last = query_date(request, "first"), query_date(request, "last")
        raw_limit = request.query_params.get("limit", str(DEFAULT_PAGE))
        if not (raw_limit.isascii() and raw_limit.isdecimal() and len(raw_limit) <= 3):
            raise HTTPException(422, f"Use a page size from {PAGE[0]} to {PAGE[1]}")
        tag = request.query_params.get("tag") or None
        before = request.query_params.get("before") or None
        return await _run(store.list, first, last, tag, before, int(raw_limit))

    @router.get("/tags")
    async def list_tags():
        return {"tags": await _run(store.tags)}

    @router.post("", status_code=201)
    async def create_entry(request: Request):
        return await _run(store.create, _fields(await read_json(request, MAX_BODY)))

    @router.put("/{entry_id}")
    async def replace_entry(entry_id: str, request: Request):
        _known(entry_id)
        body = await read_json(request, MAX_BODY)
        if not isinstance(body, dict) or "revision" not in body:
            raise HTTPException(422, "Send the note's fields and the revision you last read")
        revision = revision_param(body.pop("revision"))
        try:
            replaced = await _run(store.replace, entry_id, _fields(body), revision)
        except RevisionConflict:
            return JSONResponse(CONFLICT_BODY, status_code=409)
        if replaced is None:
            raise HTTPException(404, "Not found")
        return replaced

    @router.delete("/{entry_id}", status_code=204)
    async def delete_entry(entry_id: str, request: Request):
        _known(entry_id)
        revision = revision_param(request.query_params.get("revision"))
        try:
            deleted = await _run(store.delete, entry_id, revision)
        except RevisionConflict:
            return JSONResponse(CONFLICT_BODY, status_code=409)
        if not deleted:
            raise HTTPException(404, "Not found")
        return Response(status_code=204)

    return router
