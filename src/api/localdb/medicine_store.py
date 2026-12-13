"""Medicines and supplements over PostgreSQL (HEALTH_RECORD_EXTENSIONS.md 3.2, 3.3, task EXT-11).

:class:`MedicineStore` implements ``localdb.contracts.MedicineStoreContract`` with the payloads of
:class:`api.medicines.MedicineStore`, the SQLite store. The validation, ``dated``, ``include``
and cursor rules are that module's own functions, so both backends answer alike:

* Identifiers are the API's 32 lowercase hexadecimal characters, stored as ``uuid``.
* ``health.medicine.entry_enc`` is ``nonce (12) || AES-256-GCM || tag (16)`` of the JSON
  ``{name, amount_text, schedule_text, notes}`` under the key purpose ``pg medicine v1``, with
  the associated data ``medicine_id (16 bytes) || b"entry" || revision (4 bytes, big-endian)``,
  so an old ciphertext cannot be replayed under a new revision.
* ``health.medicine_dose.dose_enc`` holds ``{time, amount_text, note}`` under the same key with
  ``dose_id (16 bytes) || b"dose"``; it is NULL when all three are empty (0009 header).
* Queryable plaintext (L7, EX19, accepted residual): ``kind``, ``form``, ``start_date``,
  ``stop_date``, ``revision``, ``created_at``, ``updated_at`` and each dose's ``medicine_id``,
  ``taken_on`` and ``created_at``. The name, amount, schedule, notes, dose time, dose amount
  and dose note are only inside the sealed values.
* Doses page newest first on ``(taken_on, time, id)`` with the cursor ``taken_on|HH:MM|id``. The
  time is sealed, so whole days are read through ``medicine_dose_time`` (``medicine_id,
  taken_on DESC, dose_id DESC``) until the page is full, and ordered in Python.

Deliberate differences from SQLite, none of which changes a payload:

* Dose counts, last dose dates and lane dates come from the plaintext columns, so ``list``,
  ``get`` and ``lane`` open a dose only where its sealed content is used (the doses page, the
  lane's boundary day when it is limited, ``replace_dose``). An unreadable dose therefore fails
  only the reads that need it (503), not the whole list.
* A dose whose sealed value would break ``medicine_dose_enc_check`` (a time, a 200-character
  amount and a 500-character note made only of four-byte characters) is refused with a fixed
  422 message instead of being stored.

Every public method is one transaction: reads use one ``REPEATABLE READ, READ ONLY`` snapshot;
writes lock the medicine row they compare (``FOR UPDATE``), which also serialises the
5,000-dose cap. Database errors leave through the pool as :mod:`~api.localdb.contracts` errors
carrying the SQLSTATE and constraint name only. No exception text here includes a value.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import medicines
from ..medicines import (
    DATED_ORDER,
    DOSE_PAGE,
    ENTRY_FIELDS,
    MAX_LANE_DAYS,
    InvalidMedicine,
    UnreadableMedicine,
    check_window,
    dated,
    validate_dose,
    validate_entry,
)
from .config import derive_key
from .contracts import RevisionConflict
from .import_refusals import Refused, refuse, step

KEY_PURPOSE = "pg medicine v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
#: medicine_entry_check and medicine_dose_enc_check (0009).
MAX_ENTRY_ENC = 12 * 1024 + _NONCE_BYTES + _TAG_BYTES
MAX_DOSE_ENC = 2800 + _NONCE_BYTES + _TAG_BYTES
_ENTRY_TEXT = ("name", "amount_text", "schedule_text", "notes")
_DOSE_TEXT = ("time", "amount_text", "note")
_DOSE_TOO_LONG = "Keep the dose amount and note shorter"

# --------------------------------------------------------------------------- SQL

_ENTRY_COLUMNS = """
SELECT m.medicine_id, m.revision, m.updated_at, m.start_date, m.stop_date, m.kind, m.form,
       m.entry_enc, d.dose_count, d.last_dose_on
FROM health.medicine m
CROSS JOIN LATERAL (
    SELECT count(*) AS dose_count, max(x.taken_on) AS last_dose_on
    FROM health.medicine_dose x WHERE x.medicine_id = m.medicine_id) d
"""
_ALL_ENTRIES = _ENTRY_COLUMNS
_ONE_ENTRY = _ENTRY_COLUMNS + " WHERE m.medicine_id = %s"
_LOCK_ENTRY = (
    "SELECT revision, entry_enc FROM health.medicine WHERE medicine_id = %s FOR UPDATE"
)
_INSERT_ENTRY = """
INSERT INTO health.medicine
    (medicine_id, revision, created_at, updated_at, start_date, stop_date, kind, form, entry_enc)
VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s)
"""
_UPDATE_ENTRY = """
UPDATE health.medicine
SET revision = %s, updated_at = %s, start_date = %s, stop_date = %s, kind = %s, form = %s,
    entry_enc = %s
WHERE medicine_id = %s
"""
_DELETE_ENTRY = "DELETE FROM health.medicine WHERE medicine_id = %s"
_DOSE_COUNT = "SELECT count(*) FROM health.medicine_dose WHERE medicine_id = %s"
_INSERT_DOSE = """
INSERT INTO health.medicine_dose (dose_id, medicine_id, taken_on, created_at, dose_enc)
VALUES (%s, %s, %s, %s, %s)
"""
_LOCK_DOSE = (
    "SELECT dose_enc FROM health.medicine_dose WHERE dose_id = %s AND medicine_id = %s"
    " FOR UPDATE"
)
_UPDATE_DOSE = "UPDATE health.medicine_dose SET taken_on = %s, dose_enc = %s WHERE dose_id = %s"
_DELETE_DOSE = "DELETE FROM health.medicine_dose WHERE dose_id = %s AND medicine_id = %s"
# Newest days first, in the order of medicine_dose_time, so a LIMIT stops the index scan.
_DOSES_FROM = (
    "SELECT dose_id, taken_on, dose_enc FROM health.medicine_dose WHERE medicine_id = %s"
)
_DOSES_NEWEST = _DOSES_FROM + " ORDER BY taken_on DESC, dose_id DESC LIMIT %s"
_DOSES_BEFORE = _DOSES_FROM + " AND taken_on < %s ORDER BY taken_on DESC, dose_id DESC LIMIT %s"
_DOSES_ON = _DOSES_FROM + " AND taken_on = %s"
_LANE_DOSES = """
SELECT dose_id, medicine_id, taken_on, dose_enc FROM health.medicine_dose
WHERE medicine_id = ANY(%s::uuid[]) AND taken_on BETWEEN %s AND %s
"""


def _uuid(identifier: object) -> UUID | None:
    if not isinstance(identifier, str) or medicines._ID.fullmatch(identifier) is None:
        return None
    return UUID(hex=identifier)


def _instant(value: datetime) -> str:
    # Sessions run with timezone=UTC; normalise anyway so the text matches the SQLite store's
    # datetime.now(UTC).isoformat().
    return value.astimezone(UTC).isoformat()


def _day(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _date(value: str | None) -> date | None:
    return None if value is None else date.fromisoformat(value)


def _dose_key(dose: dict) -> tuple[str, str, str]:
    return (dose["taken_on"], dose["time"] or "", dose["id"])


def day_batches(
    newest: Callable[[int], list[tuple]],
    before: Callable[[date, int], list[tuple]],
    on: Callable[[date], list[tuple]],
    chunk: int,
    bound: date | None,
    day_of: Callable[[tuple], date] = lambda row: row[1],
) -> Iterator[list[tuple]]:
    """Rows in whole days, newest day first, ``chunk`` rows at a time.

    ``newest(n)`` and ``before(day, n)`` return at most ``n`` rows newest day first (all days,
    or days before ``day``); ``on(day)`` returns every row of one day. ``bound`` starts the walk
    before that day (None: from the newest). A batch never splits a day, so a caller that sorts
    each batch by a finer key sees rows in that key's order across batches.
    """
    while True:
        rows = newest(chunk) if bound is None else before(bound, chunk)
        if len(rows) < chunk:
            if rows:
                yield rows
            return
        last_day = day_of(rows[-1])
        yield [row for row in rows if day_of(row) > last_day] + on(last_day)
        bound = last_day


# --------------------------------------------------------------------------- store


class MedicineStore:
    """``health.medicine`` and ``health.medicine_dose`` with the SQLite store's payloads."""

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

    def _seal(self, record: dict, associated: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, associated)

    def _open(self, sealed: object, associated: bytes, keys: tuple[str, ...], limit: int) -> dict:
        if not isinstance(sealed, bytes | bytearray | memoryview):
            raise UnreadableMedicine
        value = bytes(sealed)
        if not _NONCE_BYTES + _TAG_BYTES < len(value) <= limit:
            raise UnreadableMedicine
        try:
            record = json.loads(
                self._cipher.decrypt(value[:_NONCE_BYTES], value[_NONCE_BYTES:], associated)
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadableMedicine from None
        if not isinstance(record, dict) or set(record) != set(keys):
            raise UnreadableMedicine
        return record

    @staticmethod
    def _entry_aad(medicine_id: UUID, revision: int) -> bytes:
        return medicine_id.bytes + b"entry" + revision.to_bytes(4, "big")

    @staticmethod
    def _dose_aad(dose_id: UUID) -> bytes:
        return dose_id.bytes + b"dose"

    def _seal_entry(self, medicine_id: UUID, revision: int, entry: dict) -> bytes:
        return self._seal(
            {field: entry[field] for field in _ENTRY_TEXT}, self._entry_aad(medicine_id, revision)
        )

    def _open_entry(self, medicine_id: UUID, revision: int, sealed: object) -> dict:
        record = self._open(
            sealed, self._entry_aad(medicine_id, revision), _ENTRY_TEXT, MAX_ENTRY_ENC
        )
        if not all(isinstance(record[field], str) for field in _ENTRY_TEXT):
            raise UnreadableMedicine
        return record

    def _seal_dose(self, dose_id: UUID, dose: dict) -> bytes | None:
        text = {field: dose[field] for field in _DOSE_TEXT}
        if text["time"] is None and not text["amount_text"] and not text["note"]:
            return None
        sealed = self._seal(text, self._dose_aad(dose_id))
        if len(sealed) > MAX_DOSE_ENC:
            raise InvalidMedicine(_DOSE_TOO_LONG)
        return sealed

    def _open_dose(self, dose_id: UUID, sealed: object) -> dict:
        if sealed is None:
            return {"time": None, "amount_text": "", "note": ""}
        record = self._open(sealed, self._dose_aad(dose_id), _DOSE_TEXT, MAX_DOSE_ENC)
        time = record["time"]
        if (
            (time is not None and not (isinstance(time, str) and medicines._TIME.fullmatch(time)))
            or not isinstance(record["amount_text"], str)
            or not isinstance(record["note"], str)
        ):
            raise UnreadableMedicine
        return record

    # ----------------------------------------------------------------- payloads

    def _payload(self, row: tuple, today: date) -> dict:
        (medicine_id, revision, updated_at, start_date, stop_date, kind, form, sealed, count,
         last_dose_on) = row
        text = self._open_entry(medicine_id, revision, sealed)
        entry = {
            "kind": kind,
            "name": text["name"],
            "form": form,
            "amount_text": text["amount_text"],
            "schedule_text": text["schedule_text"],
            "start_date": _day(start_date),
            "stop_date": _day(stop_date),
            "notes": text["notes"],
        }
        return {
            "id": medicine_id.hex,
            "revision": revision,
            **{field: entry[field] for field in ENTRY_FIELDS},
            "dated": dated(entry["start_date"], entry["stop_date"], today),
            "dose_count": count,
            "last_dose_on": _day(last_dose_on),
            "updated_at": _instant(updated_at),
        }

    @staticmethod
    def _sort_key(entry: dict) -> tuple:
        return (
            DATED_ORDER.index(entry["dated"]),
            entry["name"].casefold(),
            entry["name"],
            entry["id"],
        )

    def _dose(self, dose_id: UUID, taken_on: date, sealed: object) -> dict:
        text = self._open_dose(dose_id, sealed)
        return {
            "id": dose_id.hex,
            "taken_on": taken_on.isoformat(),
            "time": text["time"],
            "amount_text": text["amount_text"],
            "note": text["note"],
        }

    def _locked_entry(self, connection, medicine_id: UUID) -> int | None:
        """Lock a medicine row and return its revision, opening it as SQLite's ``_read_entry``
        does, so a damaged row fails closed. None when it does not exist."""
        row = connection.execute(_LOCK_ENTRY, (medicine_id,)).fetchone()
        if row is None:
            return None
        revision, sealed = row
        self._open_entry(medicine_id, revision, sealed)
        return revision

    # ----------------------------------------------------------------- contract

    def list(self, today: date) -> list[dict]:
        """Every entry, sorted current, starts later, stopped, no dates; then by name."""
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(_ALL_ENTRIES).fetchall()
        return sorted((self._payload(row, today) for row in rows), key=self._sort_key)

    def get(self, medicine_id: str) -> dict | None:
        key = _uuid(medicine_id)
        if key is None:
            return None
        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(_ONE_ENTRY, (key,)).fetchone()
        return None if row is None else self._payload(row, self._today())

    def create(self, fields: dict) -> dict:
        entry = validate_entry(fields, self._today())
        medicine_id = UUID(hex=secrets.token_hex(16))
        now = self._now()
        sealed = self._seal_entry(medicine_id, 1, entry)
        with self._pool.transaction(write=True) as connection:
            connection.execute(
                _INSERT_ENTRY,
                (
                    medicine_id, now, now, _date(entry["start_date"]), _date(entry["stop_date"]),
                    entry["kind"], entry["form"], sealed,
                ),
            )
            row = connection.execute(_ONE_ENTRY, (medicine_id,)).fetchone()
        return self._payload(row, self._today())

    def replace(self, medicine_id: str, fields: dict, revision: int) -> dict | None:
        entry = validate_entry(fields, self._today())
        key = _uuid(medicine_id)
        if key is None:
            return None
        with self._pool.transaction(write=True) as connection:
            stored = self._locked_entry(connection, key)
            if stored is None:
                return None
            if stored != revision:
                raise RevisionConflict
            connection.execute(
                _UPDATE_ENTRY,
                (
                    stored + 1, self._now(), _date(entry["start_date"]), _date(entry["stop_date"]),
                    entry["kind"], entry["form"], self._seal_entry(key, stored + 1, entry), key,
                ),
            )
            row = connection.execute(_ONE_ENTRY, (key,)).fetchone()
        return self._payload(row, self._today())

    def delete(self, medicine_id: str, revision: int) -> bool:
        """Delete an entry; its doses go with it (ON DELETE CASCADE). False when it is unknown."""
        key = _uuid(medicine_id)
        if key is None:
            return False
        with self._pool.transaction(write=True) as connection:
            stored = self._locked_entry(connection, key)
            if stored is None:
                return False
            if stored != revision:
                raise RevisionConflict
            connection.execute(_DELETE_ENTRY, (key,))
        return True

    def doses(self, medicine_id: str, before: str | None, limit: int) -> dict | None:
        """One page of doses, newest first: by date, then time (untimed last), then id."""
        if type(limit) is not int or not DOSE_PAGE[0] <= limit <= DOSE_PAGE[1]:
            raise InvalidMedicine(f"Use a page size from {DOSE_PAGE[0]} to {DOSE_PAGE[1]}")
        after = medicines._parse_cursor(before) if before is not None else None
        key = _uuid(medicine_id)
        if key is None:
            return None
        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(
                "SELECT revision, entry_enc FROM health.medicine WHERE medicine_id = %s", (key,)
            ).fetchone()
            if row is None:
                return None
            self._open_entry(key, *row)
            bound = None
            if after is not None:
                cursor_day = date.fromisoformat(after[0])
                bound = None if cursor_day == date.max else cursor_day + timedelta(days=1)
            found: list[dict] = []
            for batch in day_batches(
                lambda n: connection.execute(_DOSES_NEWEST, (key, n)).fetchall(),
                lambda day, n: connection.execute(_DOSES_BEFORE, (key, day, n)).fetchall(),
                lambda day: connection.execute(_DOSES_ON, (key, day)).fetchall(),
                limit + 1,
                bound,
            ):
                doses = [self._dose(*row) for row in batch]
                found.extend(
                    dose for dose in doses if after is None or _dose_key(dose) < after
                )
                if len(found) > limit:
                    break
        found.sort(key=_dose_key, reverse=True)
        page = found[:limit]
        return {
            "doses": page,
            "next_before": medicines._cursor(page[-1]) if len(found) > limit else None,
        }

    def add_dose(self, medicine_id: str, fields: dict) -> dict | None:
        dose = validate_dose(fields, self._today())
        key = _uuid(medicine_id)
        if key is None:
            return None
        dose_id = UUID(hex=secrets.token_hex(16))
        sealed = self._seal_dose(dose_id, dose)
        with self._pool.transaction(write=True) as connection:
            # The row lock serialises writers to this entry, so the cap below holds.
            if self._locked_entry(connection, key) is None:
                return None
            (count,) = connection.execute(_DOSE_COUNT, (key,)).fetchone()
            if count >= medicines.MAX_DOSES_PER_MEDICINE:
                raise InvalidMedicine(
                    f"An entry can hold at most {medicines.MAX_DOSES_PER_MEDICINE:,} logged doses"
                )
            connection.execute(
                _INSERT_DOSE, (dose_id, key, _date(dose["taken_on"]), self._now(), sealed)
            )
        return {"id": dose_id.hex, **{field: dose[field] for field in medicines.DOSE_FIELDS}}

    def replace_dose(self, medicine_id: str, dose_id: str, fields: dict) -> dict | None:
        dose = validate_dose(fields, self._today())
        key, dose_key = _uuid(medicine_id), _uuid(dose_id)
        if key is None or dose_key is None:
            return None
        sealed = self._seal_dose(dose_key, dose)
        with self._pool.transaction(write=True) as connection:
            row = connection.execute(_LOCK_DOSE, (dose_key, key)).fetchone()
            if row is None:
                return None
            # As SQLite: the stored dose must open before it is replaced.
            self._open_dose(dose_key, row[0])
            connection.execute(_UPDATE_DOSE, (_date(dose["taken_on"]), sealed, dose_key))
        return {"id": dose_key.hex, **{field: dose[field] for field in medicines.DOSE_FIELDS}}

    def delete_dose(self, medicine_id: str, dose_id: str) -> bool:
        key, dose_key = _uuid(medicine_id), _uuid(dose_id)
        if key is None or dose_key is None:
            return False
        with self._pool.transaction(write=True) as connection:
            deleted = connection.execute(_DELETE_DOSE, (dose_key, key)).rowcount
        return deleted == 1

    def lane(self, first: date, last: date) -> dict:
        """Entries overlapping the window and their dose dates inside it (3.3, 3.5).

        No amount, schedule or notes. At most ``MAX_LANE_DOSES`` doses in total: the newest by
        (date, time, id) are kept and ``limited`` is true, as with SQLite.
        """
        check_window(first, last, MAX_LANE_DAYS)
        low, high = first.isoformat(), last.isoformat()
        with self._pool.transaction(snapshot=True) as connection:
            entries = {
                row[0]: row
                for row in connection.execute(
                    "SELECT medicine_id, revision, start_date, stop_date, kind, form, entry_enc"
                    " FROM health.medicine"
                )
            }
            names = {
                medicine_id: self._open_entry(medicine_id, row[1], row[6])["name"]
                for medicine_id, row in entries.items()
            }
            rows = {
                medicine_id: row
                for medicine_id, row in entries.items()
                if (row[2] is None or row[2].isoformat() <= high)
                and (row[3] is None or row[3].isoformat() >= low)
            }
            inside = connection.execute(_LANE_DOSES, (list(rows), first, last)).fetchall()
            inside.sort(key=lambda dose: (dose[2], dose[0].hex), reverse=True)
            maximum = medicines.MAX_LANE_DOSES
            limited = len(inside) > maximum
            if limited:
                # Only the boundary day needs the sealed times to order its doses exactly.
                boundary = inside[maximum - 1][2]
                times = {
                    dose[0]: self._open_dose(dose[0], dose[3])["time"] or ""
                    for dose in inside
                    if dose[2] == boundary
                }
                inside.sort(
                    key=lambda dose: (dose[2], times.get(dose[0], ""), dose[0].hex), reverse=True
                )
        kept: dict[UUID, list[tuple]] = {medicine_id: [] for medicine_id in rows}
        for dose in inside[: medicines.MAX_LANE_DOSES]:
            kept[dose[1]].append(dose)
        medicines_out = [
            {
                "id": medicine_id.hex,
                "name": names[medicine_id],
                "kind": row[4],
                "form": row[5],
                "start_date": _day(row[2]),
                "stop_date": _day(row[3]),
                "doses": [
                    {"taken_on": dose[2].isoformat()}
                    for dose in sorted(kept[medicine_id], key=lambda dose: dose[2])
                ],
            }
            for medicine_id, row in rows.items()
        ]
        medicines_out.sort(
            key=lambda item: (
                item["start_date"] is None,
                item["start_date"] or "",
                item["name"].casefold(),
                item["name"],
                item["id"],
            )
        )
        return {"medicines": medicines_out, "limited": limited}

    def _names(self) -> list[tuple[UUID, date | None, date | None, str]]:
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT medicine_id, revision, start_date, stop_date, entry_enc FROM health.medicine"
            ).fetchall()
        return [
            (medicine_id, start, stop, self._open_entry(medicine_id, revision, sealed)["name"])
            for medicine_id, revision, start, stop, sealed in rows
        ]

    def terms(self) -> frozenset[str]:
        """Every listed name, as typed, for the server-side pre-send check only (3.6)."""
        return frozenset(name for *_, name in self._names())

    def listed_summary(self, today: date) -> dict:
        """{"current", "any_current"}: counts only, never names (3.6, for nutrition).

        Entries with no dates count as current, as with SQLite. Every entry is opened first, so
        a damaged row fails closed here too.
        """
        current = sum(
            dated(_day(start), _day(stop), today) in {"current", "no_dates"}
            for _, start, stop, _ in self._names()
        )
        return {"current": current, "any_current": current > 0}

    # ----------------------------------------------------------------- the move from SQLite

    def import_all(self, export: dict, *, dry_run: bool = False) -> dict[str, int]:
        """Write the SQLite store's ``export_all()`` into empty tables (CONTAINER_PLATFORM 9.1).

        Kept as they were: entry and dose identifiers, revisions, ``created_at`` and
        ``updated_at``, every field. Each row is checked with the store's own rules (dates
        against today, as a save would), written, re-sealed under this store's key, and read
        back; a read that differs refuses the import. With ``dry_run`` that happens in a
        transaction that is rolled back and only the counts are returned. Otherwise raises
        ``ValueError("records_refused")`` or ``ValueError("target_not_empty")``. Counts only;
        no exception text holds a value.
        """
        import psycopg

        prepared, counts = self._import_rows(export)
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

    def _import_rows(self, export: dict) -> tuple[dict, dict[str, int]]:
        entries, doses = export.get("medicine"), export.get("medicine_dose")
        if not isinstance(entries, list) or not isinstance(doses, list):
            raise ValueError("export_invalid")  # noqa: TRY004 - a code the caller reports
        counts = {"medicine": 0, "medicine_dose": 0, "refused": 0}
        prepared: dict = {"medicine": [], "medicine_dose": []}
        today = self._today()
        refusals = (ValueError, TypeError, KeyError, AttributeError)
        entry_ids: set[UUID] = set()
        for row in entries:
            try:
                with step("id_invalid", refusals):
                    key = _uuid(row["id"])
                    if key is None:
                        raise ValueError("off contract")
                if key in entry_ids:
                    raise Refused("id_duplicate")
                with step("record_invalid", refusals):
                    record = row["record"]
                    if not isinstance(record, dict) or set(record) != _IMPORTED_ENTRY_KEYS:
                        raise ValueError("off contract")
                    entry = {field: record[field] for field in ENTRY_FIELDS}
                    revision = record["revision"]
                with step("entry_invalid", refusals):
                    if (
                        validate_entry(entry, today) != entry
                        or type(revision) is not int
                        or (revision < 1)
                    ):
                        raise ValueError("off contract")
                with step("time_invalid", refusals):
                    created = _moment(record["created_at"])
                    updated = _moment(record["updated_at"])
                with step("sealed_too_large", refusals):
                    sealed = self._seal_entry(key, revision, entry)
                    if len(sealed) > MAX_ENTRY_ENC:
                        raise ValueError("off contract")
            except Refused as refused:
                refuse(counts, "medicine", refused.reason)
                continue
            except refusals:
                refuse(counts, "medicine", "row_invalid")
                continue
            entry_ids.add(key)
            prepared["medicine"].append(
                {
                    "row": (
                        key, revision, created, updated, _date(entry["start_date"]),
                        _date(entry["stop_date"]), entry["kind"], entry["form"], sealed,
                    ),
                    "expected": record,
                }
            )  # fmt: skip
        known = {item["row"][0]: 0 for item in prepared["medicine"]}
        dose_ids: set[UUID] = set()
        for row in doses:
            try:
                with step("id_invalid", refusals):
                    key = _uuid(row["id"])
                    if key is None:
                        raise ValueError("off contract")
                if key in dose_ids:
                    raise Refused("id_duplicate")
                # A dose of a refused (or unknown) entry goes with it.
                with step("medicine_refused", refusals):
                    owner = _uuid(row["medicine_id"])
                    if owner not in known:
                        raise ValueError("off contract")
                with step("record_invalid", refusals):
                    record = row["record"]
                    if not isinstance(record, dict) or set(record) != _IMPORTED_DOSE_KEYS:
                        raise ValueError("off contract")
                    dose = {field: record[field] for field in medicines.DOSE_FIELDS}
                with step("dose_invalid", refusals):
                    if validate_dose(dose, today) != dose:
                        raise ValueError("off contract")
                if known[owner] >= medicines.MAX_DOSES_PER_MEDICINE:
                    raise Refused("dose_limit")
                with step("time_invalid", refusals):
                    created = _moment(record["created_at"])
                with step("seal_invalid", refusals):
                    sealed = self._seal_dose(key, dose)
            except Refused as refused:
                refuse(counts, "dose", refused.reason)
                continue
            except refusals:
                refuse(counts, "dose", "row_invalid")
                continue
            known[owner] += 1
            dose_ids.add(key)
            prepared["medicine_dose"].append(
                {
                    "row": (key, owner, _date(dose["taken_on"]), created, sealed),
                    "expected": {"medicine_id": owner, **record},
                }
            )
        counts["medicine"] = len(prepared["medicine"])
        counts["medicine_dose"] = len(prepared["medicine_dose"])
        return prepared, counts

    def _write_import(self, connection, prepared: dict) -> bool:
        """Insert the prepared rows and say whether they read back as stored in SQLite."""
        with connection.cursor() as cursor:
            if prepared["medicine"]:
                cursor.executemany(_IMPORT_ENTRY, [item["row"] for item in prepared["medicine"]])
            if prepared["medicine_dose"]:
                cursor.executemany(
                    _INSERT_DOSE, [item["row"] for item in prepared["medicine_dose"]]
                )
        entries = {}
        try:
            for (
                key,
                revision,
                created,
                updated,
                start,
                stop,
                kind,
                form,
                sealed,
            ) in connection.execute(_IMPORTED_ENTRIES):
                text = self._open_entry(key, revision, sealed)
                entries[key] = {
                    "kind": kind,
                    "name": text["name"],
                    "form": form,
                    "amount_text": text["amount_text"],
                    "schedule_text": text["schedule_text"],
                    "start_date": _day(start),
                    "stop_date": _day(stop),
                    "notes": text["notes"],
                    "revision": revision,
                    "created_at": _instant(created),
                    "updated_at": _instant(updated),
                }
            doses = {}
            for key, owner, taken_on, created, sealed in connection.execute(_IMPORTED_DOSES):
                text = self._open_dose(key, sealed)
                doses[key] = {
                    "medicine_id": owner,
                    "taken_on": taken_on.isoformat(),
                    **text,
                    "created_at": _instant(created),
                }
        except UnreadableMedicine:
            return False
        return entries == {
            item["row"][0]: item["expected"] for item in prepared["medicine"]
        } and doses == {item["row"][0]: item["expected"] for item in prepared["medicine_dose"]}


def _moment(value: object) -> datetime:
    """A stored ``datetime.now(UTC).isoformat()`` text, refused unless it reads back the same."""
    if type(value) is not str:
        raise ValueError("off contract")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or _instant(moment) != value:
        raise ValueError("off contract")
    return moment


# The move from SQLite (import_all): maintenance.RESET_SCOPES["medicines"].
_IMPORT_TARGET_ROWS = (
    "SELECT EXISTS (SELECT 1 FROM health.medicine) OR EXISTS (SELECT 1 FROM health.medicine_dose)"
)
_IMPORT_ENTRY = """
INSERT INTO health.medicine
    (medicine_id, revision, created_at, updated_at, start_date, stop_date, kind, form, entry_enc)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_IMPORTED_ENTRIES = (
    "SELECT medicine_id, revision, created_at, updated_at, start_date, stop_date, kind, form,"
    " entry_enc FROM health.medicine"
)
_IMPORTED_DOSES = (
    "SELECT dose_id, medicine_id, taken_on, created_at, dose_enc FROM health.medicine_dose"
)
_IMPORTED_ENTRY_KEYS = frozenset({*ENTRY_FIELDS, "revision", "created_at", "updated_at"})
_IMPORTED_DOSE_KEYS = frozenset({*medicines.DOSE_FIELDS, "created_at"})


__all__ = ["KEY_PURPOSE", "MedicineStore", "day_batches"]
