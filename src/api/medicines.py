"""Medicines and supplements the owner enters (HEALTH_RECORD_EXTENSIONS.md 3, task EXT-10).

A record only. Every text is kept as typed: nothing is parsed, matched to a catalogue, checked,
suggested or worked out, and dose dates are only ever entered by the owner. The SQLite store
seals each entry and each dose with AES-256-GCM under its own key purpose; only the row
identifiers are readable in ``medicines.sqlite3``.

Also here:

* ``MedicineTerms``: the in-memory snapshot of listed names for the server-side research
  pre-send check (3.6). Research code receives it as a zero-argument callable and imports
  nothing from this module. It returns None while the snapshot is not loaded, and a write whose
  snapshot replacement fails marks it unloaded rather than leaving it stale (L3).
* ``create_medicines_router``: the owner-only page, assets, print page and ``/v1/medicines``
  routes (3.3). The print page is a fixed file that renders no data on the server (L6).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
import unicodedata
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path
from time import monotonic

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .localdb.contracts import RevisionConflict
from .owner_request import calendar_date, media_type, owner_only, read_body

LOGGER = logging.getLogger(__name__)

ROUTE = "/v1/medicines"
UNAVAILABLE = "Local storage unavailable"
CONFLICT_BODY = {"detail": "Changed elsewhere", "code": "revision_conflict"}
FILE_NAME = "medicines.sqlite3"

KINDS = ("medicine", "supplement")
FORMS = (
    "tablet",
    "capsule",
    "liquid",
    "injection",
    "topical",
    "patch",
    "inhaler",
    "drops",
    "powder",
    "other",
)
ENTRY_FIELDS = (
    "kind",
    "name",
    "form",
    "amount_text",
    "schedule_text",
    "start_date",
    "stop_date",
    "notes",
)
DOSE_FIELDS = ("taken_on", "time", "amount_text", "note")
# The order of `dated` groups in the list (3.3).
DATED_ORDER = ("current", "starts_later", "stopped", "no_dates")
INCLUDE = ("all", "current", "current_and_stopped_12m")

MAX_NAME = 120
MAX_TEXT = 200
MAX_NOTES = 2000
MAX_DOSE_NOTE = 500
MAX_DOSES_PER_MEDICINE = 5000
MAX_ENTRY_BODY = 8 * 1024
MAX_DOSE_BODY = 4 * 1024
DOSE_PAGE = (1, 200)
DEFAULT_DOSE_PAGE = 50
MAX_LANE_DAYS = 3660
MAX_LANE_DOSES = 2000
START_AHEAD_DAYS = 366
DOSE_AHEAD_DAYS = 1
EARLIEST = date(1900, 1, 1)

_KEY_PURPOSE = b"personal medicine v1"
_ENTRY_AAD = b"medicine v1"
_DOSE_AAD = b"medicine dose v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
# Far above the largest valid entry (2,520 characters of text, up to 4 bytes each, as JSON).
_MAX_SEALED_BYTES = 64 * 1024
_ID = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_REVISION = re.compile(r"[1-9][0-9]{0,9}")
_CURSOR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})\|((?:[01][0-9]|2[0-3]):[0-5][0-9])?\|([0-9a-f]{32})"
)
# Bidirectional overrides and isolates, and the line and paragraph separators, can disguise
# text; they are refused like control characters.
_REFUSED_CODE_POINTS = frozenset(
    [*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x2028, 0x2029, 0xFEFF]
)
_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS medicine ("
        "id TEXT PRIMARY KEY CHECK (length(id) = 32), data BLOB NOT NULL)"
    ),
    (
        "CREATE TABLE IF NOT EXISTS medicine_dose ("
        "id TEXT PRIMARY KEY CHECK (length(id) = 32), "
        "medicine_id TEXT NOT NULL REFERENCES medicine(id) ON DELETE CASCADE, "
        "data BLOB NOT NULL)"
    ),
    "CREATE INDEX IF NOT EXISTS medicine_dose_medicine ON medicine_dose (medicine_id)",
)


class InvalidMedicine(ValueError):
    """Fields that break the rules (422). The message is fixed and never echoes input."""


class UnreadableMedicine(InvalidTag):
    """A sealed medicine or dose row that cannot be read. The list fails closed (503)."""


# --------------------------------------------------------------------------- validation


def clean_text(
    value: object,
    maximum: int,
    message: str,
    *,
    required: bool = False,
    multiline: bool = False,
    error: type[ValueError] = InvalidMedicine,
) -> str:
    """NFC, trimmed, at most `maximum` characters, no control characters.

    Line breaks are kept only in `multiline` fields (notes), as LF. None is an empty optional
    text. Raises `error` with `message`, which never includes the value. Shared with the
    journal (EXT-12).
    """
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise error(message)
    text = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if (required and not text) or len(text) > maximum:
        raise error(message)
    for character in text:
        if character == "\n" and multiline:
            continue
        if (
            unicodedata.category(character) in {"Cc", "Cs", "Co"}
            or ord(character) in _REFUSED_CODE_POINTS
        ):
            raise error(message)
    return text


def _iso_date(value: object, message: str) -> date:
    try:
        return date.fromisoformat(calendar_date(value, allow_future=True))
    except HTTPException:
        raise InvalidMedicine(message) from None


def _optional_date(value: object, latest: date, message: str) -> str | None:
    if value is None:
        return None
    parsed = _iso_date(value, message)
    if parsed > latest:
        raise InvalidMedicine(message)
    return parsed.isoformat()


def _fields(fields: object, allowed: tuple[str, ...]) -> dict:
    if not isinstance(fields, dict) or not set(fields) <= set(allowed):
        raise InvalidMedicine("Send only the fields of a medicine entry or a dose")
    return fields


def validate_entry(fields: object, today: date) -> dict:
    """Check an entry (create or full replacement) and return it normalised."""
    fields = _fields(fields, ENTRY_FIELDS)
    kind = fields.get("kind")
    if type(kind) is not str or kind not in KINDS:
        raise InvalidMedicine("Choose a kind: medicine or supplement")
    form = fields.get("form")
    if type(form) is not str or form not in FORMS:
        raise InvalidMedicine("Choose a form from the list")
    latest = today + timedelta(days=START_AHEAD_DAYS)
    dates = (
        "Use dates from 1 Jan 1900 to one year after today, "
        "with the stop date on or after the start date"
    )
    start = _optional_date(fields.get("start_date"), latest, dates)
    stop = _optional_date(fields.get("stop_date"), latest, dates)
    if start is not None and stop is not None and stop < start:
        raise InvalidMedicine(dates)
    return {
        "kind": kind,
        "name": clean_text(
            fields.get("name"),
            MAX_NAME,
            f"Enter a name of 1 to {MAX_NAME} characters of plain text",
            required=True,
        ),
        "form": form,
        "amount_text": clean_text(
            fields.get("amount_text"),
            MAX_TEXT,
            f"Keep the amount to {MAX_TEXT} characters of plain text",
        ),
        "schedule_text": clean_text(
            fields.get("schedule_text"),
            MAX_TEXT,
            f"Keep the schedule to {MAX_TEXT} characters of plain text",
        ),
        "start_date": start,
        "stop_date": stop,
        "notes": clean_text(
            fields.get("notes"),
            MAX_NOTES,
            f"Keep the notes to {MAX_NOTES:,} characters of plain text",
            multiline=True,
        ),
    }


def validate_dose(fields: object, today: date) -> dict:
    """Check a dose (create or full replacement) and return it normalised."""
    fields = _fields(fields, DOSE_FIELDS)
    message = "Enter the date the dose was taken, no later than tomorrow"
    if fields.get("taken_on") is None:
        raise InvalidMedicine(message)
    taken_on = _optional_date(fields["taken_on"], today + timedelta(days=DOSE_AHEAD_DAYS), message)
    time = fields.get("time")
    if time is not None and (type(time) is not str or not _TIME.fullmatch(time)):
        raise InvalidMedicine("Enter a time as hours and minutes, or leave it empty")
    return {
        "taken_on": taken_on,
        "time": time,
        "amount_text": clean_text(
            fields.get("amount_text"),
            MAX_TEXT,
            f"Keep the dose amount to {MAX_TEXT} characters of plain text",
        ),
        "note": clean_text(
            fields.get("note"),
            MAX_DOSE_NOTE,
            f"Keep the dose note to {MAX_DOSE_NOTE} characters of plain text",
            multiline=True,
        ),
    }


def dated(start_date: str | None, stop_date: str | None, today: date) -> str:
    """A date comparison with the server's local date, never a judgement (3.3)."""
    day = today.isoformat()
    if start_date is not None and start_date > day:
        return "starts_later"
    if stop_date is not None and stop_date < day:
        return "stopped"
    if start_date is None and stop_date is None:
        return "no_dates"
    return "current"


def year_before(today: date) -> date:
    """The same calendar day one year earlier; 29 February becomes 28 February."""
    try:
        return today.replace(year=today.year - 1)
    except ValueError:
        return today.replace(year=today.year - 1, day=28)


def included(entries: list[dict], include: str, today: date) -> list[dict]:
    """Apply `include` to a sorted list (3.3, 3.6).

    `current` keeps everything not stopped: current, starts later and no dates, as the print
    view lists them. `current_and_stopped_12m` adds entries stopped on or after the same day
    one year before `today`.
    """
    if include == "all":
        return entries
    earliest = year_before(today).isoformat()
    return [
        entry
        for entry in entries
        if entry["dated"] != "stopped"
        or (include == "current_and_stopped_12m" and entry["stop_date"] >= earliest)
    ]


def check_window(first: date, last: date, maximum: int) -> None:
    if not isinstance(first, date) or not isinstance(last, date) or last < first:
        raise ValueError("Use a first date on or before the last date")
    if (last - first).days + 1 > maximum:
        raise ValueError(f"Use a window of at most {maximum:,} days")


def _dose_key(dose: dict) -> tuple[str, str, str]:
    return (dose["taken_on"], dose["time"] or "", dose["id"])


def _cursor(dose: dict) -> str:
    return f"{dose['taken_on']}|{dose['time'] or ''}|{dose['id']}"


def _parse_cursor(before: str) -> tuple[str, str, str]:
    found = _CURSOR.fullmatch(before) if isinstance(before, str) else None
    if found is None:
        raise InvalidMedicine("Use the next_before value of the previous page")
    day, time, identifier = found.groups()
    _iso_date(day, "Use the next_before value of the previous page")
    return (day, time or "", identifier)


# --------------------------------------------------------------------------- store


class MedicineStore:
    """Entries and doses in ``medicines.sqlite3``, each sealed under its own identifier.

    Implements ``localdb.contracts.MedicineStoreContract``. Volumes are tens of entries and a
    few thousand doses, so reads decrypt every row (design 3.2).
    """

    def __init__(self, home: Path, *, today: Callable[[], date] = date.today):
        self._path = Path(home) / FILE_NAME
        self._today = today
        root = (Path(home) / "store-key").read_bytes()
        self._cipher = AESGCM(digest(root, _KEY_PURPOSE, "sha256"))
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self._path, timeout=5)) as connection:
            connection.execute("PRAGMA journal_mode=WAL").fetchone()
            with connection:
                for statement in _SCHEMA:
                    connection.execute(statement)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=5)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    # ----- sealing

    def _seal(self, record: dict, associated: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, associated)

    def _open(self, data: object, associated: bytes, keys: frozenset[str]) -> dict:
        if type(data) is not bytes or not _NONCE_BYTES + _TAG_BYTES < len(data) <= (
            _MAX_SEALED_BYTES
        ):
            raise UnreadableMedicine
        try:
            record = json.loads(
                self._cipher.decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], associated)
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadableMedicine from None
        if not isinstance(record, dict) or set(record) != keys:
            raise UnreadableMedicine
        return record

    @staticmethod
    def _entry_aad(medicine_id: str) -> bytes:
        return _ENTRY_AAD + medicine_id.encode("ascii")

    @staticmethod
    def _dose_aad(medicine_id: str, dose_id: str) -> bytes:
        return _DOSE_AAD + medicine_id.encode("ascii") + dose_id.encode("ascii")

    _ENTRY_KEYS = frozenset({*ENTRY_FIELDS, "revision", "created_at", "updated_at"})
    _DOSE_KEYS = frozenset({*DOSE_FIELDS, "created_at"})

    def _read_entry(self, connection, medicine_id: str) -> dict | None:
        row = connection.execute(
            "SELECT data FROM medicine WHERE id = ?", (medicine_id,)
        ).fetchone()
        if row is None:
            return None
        return self._entry(medicine_id, row[0])

    def _entry(self, medicine_id: str, data: object) -> dict:
        record = self._open(data, self._entry_aad(medicine_id), self._ENTRY_KEYS)
        revision = record["revision"]
        if type(revision) is not int or revision < 1 or not isinstance(record["name"], str):
            raise UnreadableMedicine
        return record

    def _all_entries(self, connection) -> dict[str, dict]:
        return {
            identifier: self._entry(identifier, data)
            for identifier, data in connection.execute("SELECT id, data FROM medicine")
        }

    def _doses_of(self, connection, medicine_id: str | None = None) -> list[dict]:
        if medicine_id is None:
            rows = connection.execute("SELECT id, medicine_id, data FROM medicine_dose")
        else:
            rows = connection.execute(
                "SELECT id, medicine_id, data FROM medicine_dose WHERE medicine_id = ?",
                (medicine_id,),
            )
        doses = []
        for identifier, owner, data in rows:
            record = self._open(data, self._dose_aad(owner, identifier), self._DOSE_KEYS)
            if not isinstance(record["taken_on"], str):
                raise UnreadableMedicine
            doses.append({"id": identifier, "medicine_id": owner, **record})
        return doses

    @staticmethod
    def _payload(medicine_id: str, record: dict, doses: list[dict], today: date) -> dict:
        return {
            "id": medicine_id,
            "revision": record["revision"],
            **{field: record[field] for field in ENTRY_FIELDS},
            "dated": dated(record["start_date"], record["stop_date"], today),
            "dose_count": len(doses),
            "last_dose_on": max((dose["taken_on"] for dose in doses), default=None),
            "updated_at": record["updated_at"],
        }

    @staticmethod
    def _dose_payload(dose: dict) -> dict:
        return {"id": dose["id"], **{field: dose[field] for field in DOSE_FIELDS}}

    @staticmethod
    def _sort_key(entry: dict) -> tuple:
        return (
            DATED_ORDER.index(entry["dated"]),
            entry["name"].casefold(),
            entry["name"],
            entry["id"],
        )

    # ----- contract

    def list(self, today: date) -> list[dict]:
        """Every entry, sorted current, starts later, stopped, no dates; then by name."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all_entries(connection)
            doses = self._doses_of(connection)
        by_medicine: dict[str, list[dict]] = {}
        for dose in doses:
            by_medicine.setdefault(dose["medicine_id"], []).append(dose)
        payload = [
            self._payload(identifier, record, by_medicine.get(identifier, []), today)
            for identifier, record in entries.items()
        ]
        return sorted(payload, key=self._sort_key)

    def get(self, medicine_id: str) -> dict | None:
        if not _ID.fullmatch(medicine_id or ""):
            return None
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            record = self._read_entry(connection, medicine_id)
            if record is None:
                return None
            doses = self._doses_of(connection, medicine_id)
        return self._payload(medicine_id, record, doses, self._today())

    def create(self, fields: dict) -> dict:
        entry = validate_entry(fields, self._today())
        medicine_id = secrets.token_hex(16)
        now = datetime.now(UTC).isoformat()
        record = {**entry, "revision": 1, "created_at": now, "updated_at": now}
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO medicine VALUES (?, ?)",
                (medicine_id, self._seal(record, self._entry_aad(medicine_id))),
            )
        return self._payload(medicine_id, record, [], self._today())

    def replace(self, medicine_id: str, fields: dict, revision: int) -> dict | None:
        entry = validate_entry(fields, self._today())
        if not _ID.fullmatch(medicine_id or ""):
            return None
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read_entry(connection, medicine_id)
            if stored is None:
                return None
            if stored["revision"] != revision:
                raise RevisionConflict
            record = {
                **entry,
                "revision": stored["revision"] + 1,
                "created_at": stored["created_at"],
                "updated_at": datetime.now(UTC).isoformat(),
            }
            connection.execute(
                "UPDATE medicine SET data = ? WHERE id = ?",
                (self._seal(record, self._entry_aad(medicine_id)), medicine_id),
            )
            doses = self._doses_of(connection, medicine_id)
        return self._payload(medicine_id, record, doses, self._today())

    def delete(self, medicine_id: str, revision: int) -> bool:
        """Delete an entry and its doses. False when it does not exist."""
        if not _ID.fullmatch(medicine_id or ""):
            return False
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read_entry(connection, medicine_id)
            if stored is None:
                return False
            if stored["revision"] != revision:
                raise RevisionConflict
            connection.execute("DELETE FROM medicine WHERE id = ?", (medicine_id,))
        return True

    def doses(self, medicine_id: str, before: str | None, limit: int) -> dict | None:
        """One page of doses, newest first: by date, then time (untimed last), then id."""
        if type(limit) is not int or not DOSE_PAGE[0] <= limit <= DOSE_PAGE[1]:
            raise InvalidMedicine(f"Use a page size from {DOSE_PAGE[0]} to {DOSE_PAGE[1]}")
        after = _parse_cursor(before) if before is not None else None
        if not _ID.fullmatch(medicine_id or ""):
            return None
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            if self._read_entry(connection, medicine_id) is None:
                return None
            doses = self._doses_of(connection, medicine_id)
        doses.sort(key=_dose_key, reverse=True)
        if after is not None:
            doses = [dose for dose in doses if _dose_key(dose) < after]
        page = doses[:limit]
        return {
            "doses": [self._dose_payload(dose) for dose in page],
            "next_before": _cursor(page[-1]) if len(doses) > limit else None,
        }

    def add_dose(self, medicine_id: str, fields: dict) -> dict | None:
        dose = validate_dose(fields, self._today())
        if not _ID.fullmatch(medicine_id or ""):
            return None
        dose_id = secrets.token_hex(16)
        record = {**dose, "created_at": datetime.now(UTC).isoformat()}
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._read_entry(connection, medicine_id) is None:
                return None
            (count,) = connection.execute(
                "SELECT count(*) FROM medicine_dose WHERE medicine_id = ?", (medicine_id,)
            ).fetchone()
            if count >= MAX_DOSES_PER_MEDICINE:
                raise InvalidMedicine(
                    f"An entry can hold at most {MAX_DOSES_PER_MEDICINE:,} logged doses"
                )
            connection.execute(
                "INSERT INTO medicine_dose VALUES (?, ?, ?)",
                (dose_id, medicine_id, self._seal(record, self._dose_aad(medicine_id, dose_id))),
            )
        return self._dose_payload({"id": dose_id, **record})

    def replace_dose(self, medicine_id: str, dose_id: str, fields: dict) -> dict | None:
        dose = validate_dose(fields, self._today())
        if not (_ID.fullmatch(medicine_id or "") and _ID.fullmatch(dose_id or "")):
            return None
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT data FROM medicine_dose WHERE id = ? AND medicine_id = ?",
                (dose_id, medicine_id),
            ).fetchone()
            if row is None:
                return None
            stored = self._open(row[0], self._dose_aad(medicine_id, dose_id), self._DOSE_KEYS)
            record = {**dose, "created_at": stored["created_at"]}
            connection.execute(
                "UPDATE medicine_dose SET data = ? WHERE id = ?",
                (self._seal(record, self._dose_aad(medicine_id, dose_id)), dose_id),
            )
        return self._dose_payload({"id": dose_id, **record})

    def delete_dose(self, medicine_id: str, dose_id: str) -> bool:
        if not (_ID.fullmatch(medicine_id or "") and _ID.fullmatch(dose_id or "")):
            return False
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            deleted = connection.execute(
                "DELETE FROM medicine_dose WHERE id = ? AND medicine_id = ?",
                (dose_id, medicine_id),
            ).rowcount
        return deleted == 1

    def lane(self, first: date, last: date) -> dict:
        """Entries overlapping the window and their dose dates inside it (3.3, 3.5).

        No amount, schedule or notes. An entry without a start date overlaps when it has no
        stop date or stops on or after `first`; the lane lists it as "Start date not set". At
        most 2,000 doses in total: the newest are kept and ``limited`` is true.
        """
        check_window(first, last, MAX_LANE_DAYS)
        low, high = first.isoformat(), last.isoformat()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all_entries(connection)
            doses = self._doses_of(connection)
        rows = {
            identifier: record
            for identifier, record in entries.items()
            if (record["start_date"] is None or record["start_date"] <= high)
            and (record["stop_date"] is None or record["stop_date"] >= low)
        }
        inside = sorted(
            (
                dose
                for dose in doses
                if dose["medicine_id"] in rows and low <= dose["taken_on"] <= high
            ),
            key=_dose_key,
            reverse=True,
        )
        limited = len(inside) > MAX_LANE_DOSES
        by_medicine: dict[str, list[dict]] = {identifier: [] for identifier in rows}
        for dose in inside[:MAX_LANE_DOSES]:
            by_medicine[dose["medicine_id"]].append(dose)
        medicines = [
            {
                "id": identifier,
                "name": record["name"],
                "kind": record["kind"],
                "form": record["form"],
                "start_date": record["start_date"],
                "stop_date": record["stop_date"],
                "doses": [
                    {"taken_on": dose["taken_on"]}
                    for dose in sorted(by_medicine[identifier], key=_dose_key)
                ],
            }
            for identifier, record in rows.items()
        ]
        medicines.sort(
            key=lambda item: (
                item["start_date"] is None,
                item["start_date"] or "",
                item["name"].casefold(),
                item["name"],
                item["id"],
            )
        )
        return {"medicines": medicines, "limited": limited}

    def terms(self) -> frozenset[str]:
        """Every listed name, as typed, for the server-side pre-send check only (3.6)."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            return frozenset(record["name"] for record in self._all_entries(connection).values())

    def listed_summary(self, today: date) -> dict:
        """{"current", "any_current"}: counts only, never names (3.6, for nutrition).

        Entries with no dates entered count as current: the owner did not say they stopped,
        and the stricter reading shows nutrition's notice and confirmation.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = self._all_entries(connection)
        current = sum(
            dated(record["start_date"], record["stop_date"], today) in {"current", "no_dates"}
            for record in entries.values()
        )
        return {"current": current, "any_current": current > 0}

    def export_all(self) -> dict[str, list]:
        """Every stored row, for the one-off move to PostgreSQL (CONTAINER_PLATFORM.md 9.1).

        ``medicine``: ``{"id", "record"}`` (the entry fields, ``revision``, ``created_at`` and
        ``updated_at``); ``medicine_dose``: ``{"id", "medicine_id", "record"}`` (the dose fields
        and ``created_at``). Both in insertion order. Raises UnreadableMedicine for a row that
        does not open.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            entries = [
                {"id": identifier, "record": self._entry(identifier, data)}
                for identifier, data in connection.execute(
                    "SELECT id, data FROM medicine ORDER BY rowid"
                )
            ]
            doses = []
            for identifier, owner, data in connection.execute(
                "SELECT id, medicine_id, data FROM medicine_dose ORDER BY rowid"
            ):
                record = self._open(data, self._dose_aad(owner, identifier), self._DOSE_KEYS)
                doses.append({"id": identifier, "medicine_id": owner, "record": record})
        return {"medicine": entries, "medicine_dose": doses}


# --------------------------------------------------------------------------- terms snapshot


class MedicineTerms:
    """The listed names held in memory for the research pre-send check (3.6, L3).

    Call it to read the snapshot: a frozenset of names, or None while it is not loaded. Research
    code receives this callable and nothing else. ``reload`` replaces the snapshot from the
    store; if that fails for any reason, the snapshot is marked unloaded (questions get 503
    ``medicine_list_unavailable``) instead of being left stale.

    SEC-FIX-1 L-2: after a reload has failed, a call retries it itself, at most once every
    ``RETRY_SECONDS`` after the last attempt finished, so Ask AI and the chat recover from a
    database that was not ready at start-up without a visit to the medicines page. Before the
    first reload (start-up has not loaded it yet) and while any reload is running, a call
    only reads. A call can therefore read the store, so call it from a worker thread, never on
    the event loop. Each reload takes a ticket; a result is applied only if no later-started
    reload has already applied its own, so a slow retry cannot overwrite a newer snapshot.
    """

    RETRY_SECONDS = 30.0

    def __init__(self, store, *, clock: Callable[[], float] = monotonic) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._terms: frozenset[str] | None = None
        self._issued = 0  # tickets handed out
        self._applied = 0  # the ticket of the result now held
        self._running = 0
        self._finished: float | None = None  # when the last attempt ended

    def __call__(self) -> frozenset[str] | None:
        with self._lock:
            terms = self._terms
            due = (
                terms is None
                and self._running == 0
                and self._finished is not None
                and self._clock() - self._finished >= self.RETRY_SECONDS
            )
        if not due:
            return terms
        self.reload()
        with self._lock:
            return self._terms

    @property
    def loaded(self) -> bool:
        """Whether a snapshot is held. Never reads the store (safe on the event loop)."""
        with self._lock:
            return self._terms is not None

    def mark_unloaded(self) -> None:
        with self._lock:
            self._terms = None

    def reload(self) -> bool:
        """Replace the snapshot. Returns False, with the snapshot unloaded, on any failure."""
        with self._lock:
            self._issued += 1
            ticket = self._issued
            self._running += 1
        terms: frozenset[str] | None = None
        try:
            terms = self._store.terms()
            if not isinstance(terms, frozenset) or not all(isinstance(t, str) for t in terms):
                raise TypeError("terms() returned an unexpected type")
        except Exception as error:  # noqa: BLE001 - any failure must fail closed (L3)
            terms = None
            LOGGER.warning("Medicine terms snapshot unloaded (%s)", type(error).__name__)
        finally:
            with self._lock:
                self._running -= 1
                self._finished = self._clock()
                if terms is None:
                    # A failure always unloads, whatever its ticket: fail closed.
                    self._terms = None
                    self._applied = max(self._applied, ticket)
                elif ticket > self._applied:
                    self._terms = terms
                    self._applied = ticket
        return terms is not None


# --------------------------------------------------------------------------- routes


class _Conflict(Exception):
    """A revision conflict inside a route; answered with the fixed 409 body."""


def _storage_unavailable() -> HTTPException:
    return HTTPException(503, UNAVAILABLE)


async def _run(function, *args):
    """Run a store call; map rule, conflict and SQLite storage errors to fixed answers.

    PostgreSQL errors (``LocalStorageError``) pass through to the app's own handlers, which
    add the ``storage`` reason.
    """
    try:
        return await run_in_threadpool(function, *args)
    except RevisionConflict:
        raise _Conflict from None
    except (UnreadableMedicine, InvalidTag, sqlite3.Error):
        raise _storage_unavailable() from None
    except InvalidMedicine as error:
        raise HTTPException(422, str(error)) from None


def _conflict_response() -> JSONResponse:
    return JSONResponse(CONFLICT_BODY, status_code=409)


async def read_json(request: Request, limit: int) -> object:
    if media_type(request) != "application/json":
        raise HTTPException(415, "Use an application/json request")
    raw = await read_body(request, limit)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(422, "Send a JSON object") from None


def revision_param(value: object) -> int:
    if type(value) is int and 1 <= value < 10**10:
        return value
    if isinstance(value, str) and _REVISION.fullmatch(value):
        return int(value)
    raise HTTPException(422, "Send the revision you last read")


def query_date(request: Request, name: str) -> date:
    try:
        return date.fromisoformat(calendar_date(request.query_params.get(name), allow_future=True))
    except HTTPException:
        raise HTTPException(422, "Use valid first and last dates") from None


def create_medicines_router(
    store,
    terms: MedicineTerms,
    *,
    today: Callable[[], date] = date.today,
    directory: Path | None = None,
) -> APIRouter:
    """The owner-only medicines page, assets, print page and API (3.3).

    `store` follows ``MedicineStoreContract`` (SQLite or PostgreSQL). After every committed
    write the terms snapshot is replaced in the same request, or marked unloaded if that fails
    (L3). The caller loads it once at start-up with ``terms.reload()``.
    """
    pages = directory or Path(__file__).resolve().parent
    router = APIRouter(dependencies=[Depends(owner_only)])

    # ----- page and assets. Fixed files: nothing is rendered on the server (L6).

    @router.get("/medicines")
    async def medicines_page():
        return FileResponse(pages / "medicines_ui.html", media_type="text/html")

    @router.get("/medicines.js")
    async def medicines_script():
        return FileResponse(pages / "medicines_ui.js", media_type="text/javascript")

    @router.get("/medicines.css")
    async def medicines_style():
        return FileResponse(pages / "medicines_ui.css", media_type="text/css")

    @router.get("/medicines/print")
    async def medicines_print():
        # The same bytes whatever the data: the page reads /v1/medicines itself (L6, EX18).
        return FileResponse(pages / "medicines_print.html", media_type="text/html")

    # ----- API

    def refresh_terms() -> None:
        terms.reload()

    async def write(function, *args):
        try:
            result = await _run(function, *args)
        except _Conflict:
            return None, _conflict_response()
        # The write is committed; replace the snapshot now, or mark it unloaded (L3).
        await run_in_threadpool(refresh_terms)
        return result, None

    @router.get(ROUTE)
    async def list_medicines(include: str = "all"):
        if include not in INCLUDE:
            raise HTTPException(422, "Use include=all, current or current_and_stopped_12m")
        day = today()
        entries = await _run(store.list, day)
        if not terms.loaded:
            # Storage answers again: retry the snapshot that an earlier failure unloaded.
            await run_in_threadpool(refresh_terms)
        return {
            "schema_version": 1,
            "today": day.isoformat(),
            "medicines": included(entries, include, day),
        }

    @router.post(ROUTE, status_code=201)
    async def create_medicine(request: Request):
        fields = await read_json(request, MAX_ENTRY_BODY)
        created, refused = await write(store.create, _entry_fields(fields))
        return refused or created

    @router.get(ROUTE + "/lane")
    async def medicine_lane(request: Request):
        first, last = query_date(request, "first"), query_date(request, "last")
        try:
            check_window(first, last, MAX_LANE_DAYS)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return await _run(store.lane, first, last)

    @router.put(ROUTE + "/{medicine_id}")
    async def replace_medicine(medicine_id: str, request: Request):
        _known(medicine_id)
        body = await read_json(request, MAX_ENTRY_BODY)
        if not isinstance(body, dict) or "revision" not in body:
            raise HTTPException(422, "Send the entry's fields and the revision you last read")
        revision = revision_param(body.pop("revision"))
        replaced, refused = await write(store.replace, medicine_id, _entry_fields(body), revision)
        if refused is not None:
            return refused
        if replaced is None:
            raise HTTPException(404, "Not found")
        return replaced

    @router.delete(ROUTE + "/{medicine_id}", status_code=204)
    async def delete_medicine(medicine_id: str, request: Request):
        _known(medicine_id)
        revision = revision_param(request.query_params.get("revision"))
        deleted, refused = await write(store.delete, medicine_id, revision)
        if refused is not None:
            return refused
        if not deleted:
            raise HTTPException(404, "Not found")
        return Response(status_code=204)

    @router.get(ROUTE + "/{medicine_id}/doses")
    async def list_doses(medicine_id: str, request: Request):
        _known(medicine_id)
        raw_limit = request.query_params.get("limit", str(DEFAULT_DOSE_PAGE))
        if not (raw_limit.isascii() and raw_limit.isdecimal() and len(raw_limit) <= 3):
            raise HTTPException(422, f"Use a page size from {DOSE_PAGE[0]} to {DOSE_PAGE[1]}")
        before = request.query_params.get("before") or None
        page = await _run(store.doses, medicine_id, before, int(raw_limit))
        if page is None:
            raise HTTPException(404, "Not found")
        return page

    @router.post(ROUTE + "/{medicine_id}/doses", status_code=201)
    async def add_dose(medicine_id: str, request: Request):
        _known(medicine_id)
        fields = await read_json(request, MAX_DOSE_BODY)
        added, _ = await write(store.add_dose, medicine_id, _dose_fields(fields))
        if added is None:
            raise HTTPException(404, "Not found")
        return added

    @router.put(ROUTE + "/{medicine_id}/doses/{dose_id}")
    async def replace_dose(medicine_id: str, dose_id: str, request: Request):
        _known(medicine_id, dose_id)
        fields = await read_json(request, MAX_DOSE_BODY)
        replaced, _ = await write(store.replace_dose, medicine_id, dose_id, _dose_fields(fields))
        if replaced is None:
            raise HTTPException(404, "Not found")
        return replaced

    @router.delete(ROUTE + "/{medicine_id}/doses/{dose_id}", status_code=204)
    async def delete_dose(medicine_id: str, dose_id: str):
        _known(medicine_id, dose_id)
        deleted, _ = await write(store.delete_dose, medicine_id, dose_id)
        if not deleted:
            raise HTTPException(404, "Not found")
        return Response(status_code=204)

    return router


def _known(*identifiers: str) -> None:
    """An identifier that cannot exist is an unknown entry (404), never a 422 echo."""
    if not all(_ID.fullmatch(identifier) for identifier in identifiers):
        raise HTTPException(404, "Not found")


def _entry_fields(fields: object) -> dict:
    if not isinstance(fields, dict) or not set(fields) <= set(ENTRY_FIELDS):
        raise HTTPException(422, "Send only the fields of a medicine entry")
    return fields


def _dose_fields(fields: object) -> dict:
    if not isinstance(fields, dict) or not set(fields) <= set(DOSE_FIELDS):
        raise HTTPException(422, "Send only the fields of a dose")
    return fields
