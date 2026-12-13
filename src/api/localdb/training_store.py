"""Workout details and the training preference over PostgreSQL (STORAGE-10, migration ``0007``).

Design: docs/architecture/TRAINING_WORKOUTS.md 2.3, 2.7 and 3.3, ADR-017 (H1, M2, L6, L7, L8)
and ADR-015. The SQLite store (``api.sync_store``, ``api.training_preferences``) is the reference:
the payloads here are built with its constants and helpers so both backends answer alike.

:class:`WorkoutDetails` is used by :class:`api.localdb.sync_store.SyncStore`:

* ``ref`` is the public handle of a workout: the first 16 bytes of
  ``HMAC(pg archive identity key, b"workout ref" || provider || external_id)``, shown as 32
  lowercase hex characters (L6). It needs no database id, so it is computed before a write.
* ``summary_enc`` and ``detail_enc`` are ``nonce (12) || AES-256-GCM || tag (16)`` under the key
  ``pg workout detail v1``; the associated data is ``ref || b"summary"`` or ``ref || b"detail"``
  followed by the derivation version as 2 bytes, big-endian (L7). The detail is zlib-compressed
  JSON read back with the 4 MiB cap of ``api.sync_store.MAX_DETAIL_JSON_BYTES``.
* A sealed row that does not open is never fatal to a list or a status: the list marks that
  workout ``detail: "unavailable"`` and the unmapped-name count skips it. Only the detail of
  that one workout answers 503 (it raises :class:`~api.sync_store.UnreadableWorkoutDetail`).
* Nothing is ever ``pending`` here: every write path of this store runs against a database at
  head, so a workout is derived when it is saved; a workout without a detail row is
  ``summary_only``. :meth:`api.localdb.sync_store.SyncStore.backfill_workout_details` remains
  as the safety net for a new derivation version.

:class:`TrainingPreferenceStore` is the PostgreSQL ``health.workout_preference`` row with the
interface of :class:`api.training_preferences.TrainingPreferenceStore`. A missing row reads as
the default; a row that cannot be read, and any storage error while reading, raises
:class:`~api.training_preferences.UnreadableTrainingPreference` so callers fail closed and
never fall back to the default (M2).

Both keys come from ``config.derive_key`` with the purposes ``pg workout detail v1`` and
``pg workout preference v1`` (``config.KEY_PURPOSES``).
No exception text in this module includes a value.
"""

from __future__ import annotations

import json
import secrets
import threading
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import digest
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import sync_store as sqlite_store
from ..sync_store import (
    UnreadableWorkoutDetail,
    decode_workout_cursor,
    encode_workout_cursor,
)
from ..training_preferences import (
    InvalidPreference,
    UnreadableTrainingPreference,
    default_preference,
    validate,
)
from ..workout_detail import DERIVATION_VERSION, activity_for, derive
from .config import derive_key
from .contracts import LocalStorageError
from .import_refusals import Refused, refuse, step
from .projection import local_iso, number

DETAIL_PURPOSE = "pg workout detail v1"
PREFERENCE_PURPOSE = "pg workout preference v1"
REF_PREFIX = b"workout ref"
REF_BYTES = 16
NOTE_AAD = b"workout preference note v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
#: workout_detail_summary_check and workout_detail_payload_check (0007), mirrored (9.1 M2).
MAX_SUMMARY_ENC = 64 * 1024 + _NONCE_BYTES + _TAG_BYTES
MAX_DETAIL_ENC = 8 * 1024 * 1024 + _NONCE_BYTES + _TAG_BYTES
#: workout_preference_note_check: 200 characters of at most 4 bytes, sealed.
MAX_NOTE_ENC = 828
_APPLE = 1
_WORKOUT_PAGE = (1, 100)
_DETAIL_PARTS = ("series", "route", "splits", "segments", "laps", "events", "truncated", "dropped")


def _aad(ref: bytes, part: bytes, version: int) -> bytes:
    # The derivation version is bound in, so a row cannot be replayed under another (L7).
    return ref + part + version.to_bytes(2, "big")


@dataclass(slots=True)
class PreparedDetail:
    """One workout's sealed detail, derived and sealed before the write transaction."""

    external_id: str
    content_hash: bytes
    archive_key: bytes
    ref: bytes
    version: int
    summary_enc: bytes
    detail_enc: bytes
    completeness: list[int]


# --------------------------------------------------------------------------- SQL

_SAVED = (
    "SELECT external_id, workout_id, content_hash FROM health.workout"
    " WHERE provider_id = 1 AND external_id = ANY(%s::text[])"
)
_ARCHIVE_IDS = (
    "SELECT content_key, archive_id FROM health.apple_archive_record"
    " WHERE content_key = ANY(%s::bytea[])"
)
_STORED_ROW = (
    "SELECT derivation_version, ref, summary_enc, detail_enc FROM health.workout_detail"
    " WHERE workout_id = %s"
)
_CURRENT_ROWS = (
    "SELECT workout_id, derivation_version, ref, summary_enc, detail_enc"
    " FROM health.workout_detail WHERE derivation_version >= %s"
)
_WRITE_DETAIL = """
INSERT INTO health.workout_detail
    (workout_id, archive_id, derivation_version, ref, summary_enc, detail_enc)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (workout_id) DO UPDATE
SET archive_id = excluded.archive_id, derivation_version = excluded.derivation_version,
    ref = excluded.ref, summary_enc = excluded.summary_enc, detail_enc = excluded.detail_enc
"""
_ALL_SUMMARIES = (
    "SELECT workout_id, derivation_version, ref, summary_enc FROM health.workout_detail"
)
_APPLE_WORKOUTS = """
SELECT w.workout_id, w.external_id, w.name, w.start_at, w.start_offset_min, w.end_at,
       w.end_offset_min, w.duration_seconds, src.label
FROM health.workout w
LEFT JOIN health.source src ON src.source_id = w.source_id
WHERE w.provider_id = 1
"""
_PAGE_SUMMARIES = (
    "SELECT workout_id, derivation_version, ref, summary_enc FROM health.workout_detail"
    " WHERE workout_id = ANY(%s::bigint[])"
)
_DETAIL_BY_REF = (
    "SELECT workout_id, derivation_version, summary_enc, detail_enc FROM health.workout_detail"
    " WHERE ref = %s"
)
_WORKOUT_IDS = "SELECT workout_id, external_id FROM health.workout WHERE provider_id = 1"
_ONE_WORKOUT = _APPLE_WORKOUTS + " AND w.workout_id = %s"
_CONFLICT = "SELECT EXISTS (SELECT 1 FROM health.workout_conflict WHERE workout_id = %s)"


class WorkoutDetails:
    """Derive, seal, store and read workout details for the PostgreSQL ``SyncStore``."""

    def __init__(self, root_key: bytes, ref_key: bytes):
        self._cipher = AESGCM(derive_key(root_key, DETAIL_PURPOSE))
        self._ref_key = ref_key
        self._cache_lock = threading.Lock()
        self._unmapped_cache: dict[tuple, bool] = {}

    # ----------------------------------------------------------------- keys and sealing

    def ref(self, provider: str, external_id: str) -> bytes:
        message = REF_PREFIX + provider.encode("ascii") + external_id.encode("utf-8")
        return digest(self._ref_key, message, "sha256")[:REF_BYTES]

    def _seal(self, value: bytes, associated: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, value, associated)

    def _open(self, value: bytes, associated: bytes) -> bytes:
        value = bytes(value)
        if len(value) < _NONCE_BYTES + _TAG_BYTES:
            raise UnreadableWorkoutDetail
        try:
            return self._cipher.decrypt(value[:_NONCE_BYTES], value[_NONCE_BYTES:], associated)
        except InvalidTag:
            raise UnreadableWorkoutDetail from None

    def seal(self, original: object, ref: bytes, *, quiet: bool = True):
        """Derive and seal one original: ``(version, summary_enc, detail_enc, completeness)``.

        None when the original has no detail (``summary_only``) or the sealed values would
        break a CHECK of ``0007``. With ``quiet``, as on upload, a failing derivation is None
        too: the original is archived either way. The backfill passes ``quiet=False``.
        """
        try:
            derived = derive(original)
        except Exception:  # the display derivation must never fail an upload
            if not quiet:
                raise
            return None
        if derived is None:
            return None
        detail = derived.detail
        route = detail["route"]
        heart = detail["series"].get("heart_rate")
        completeness = sqlite_store._completeness(detail)
        summary = {
            "summary": {
                k: v for k, v in derived.summary.items() if k not in sqlite_store._RECORD_TEXT
            },
            "has_route": route is not None,
            "route_points": route["point_count"] if route else 0,
            "has_heart_rate_series": bool(heart and heart["points"]),
            "unmapped_name": derived.unmapped_name,
            "completeness": completeness,
        }
        version = derived.version
        try:
            summary_enc = self._seal(
                sqlite_store._encoded(summary), _aad(ref, b"summary", version)
            )
            detail_enc = self._seal(
                zlib.compress(sqlite_store._encoded(detail)), _aad(ref, b"detail", version)
            )
        except (TypeError, ValueError):
            if not quiet:
                raise
            return None
        if (
            not 1 <= version <= 32767
            or len(summary_enc) > MAX_SUMMARY_ENC
            or len(detail_enc) > MAX_DETAIL_ENC
        ):
            if not quiet:
                raise ValueError("The derived workout detail is too large to store.")
            return None
        return version, summary_enc, detail_enc, completeness

    def summary(self, ref: bytes, version: int, sealed: bytes) -> dict:
        """Open a sealed summary. Raises UnreadableWorkoutDetail."""
        try:
            summary = json.loads(self._open(sealed, _aad(bytes(ref), b"summary", version)))
        except ValueError:
            raise UnreadableWorkoutDetail from None
        if (
            not isinstance(summary, dict)
            or not isinstance(summary.get("summary"), dict)
            or not isinstance(summary.get("completeness"), list)
        ):
            raise UnreadableWorkoutDetail
        return summary

    def detail(self, ref: bytes, version: int, sealed: bytes) -> dict:
        """Open a sealed detail with the decompression cap (L7). Raises UnreadableWorkoutDetail."""
        try:
            opened = self._open(sealed, _aad(bytes(ref), b"detail", version))
            detail = json.loads(sqlite_store._inflate(opened))
        except ValueError:
            raise UnreadableWorkoutDetail from None
        if not isinstance(detail, dict) or not sqlite_store._DETAIL_KEYS <= set(detail):
            raise UnreadableWorkoutDetail
        return detail

    # ----------------------------------------------------------------- writes

    def prepare(self, workouts: Iterable[tuple[str, bytes, bytes, object]]) -> list[PreparedDetail]:
        """Derive and seal ``(external_id, content_hash, archive_key, original)`` for Apple."""
        prepared = []
        for external_id, content_hash, archive_key, original in workouts:
            ref = self.ref("apple", external_id)
            sealed = self.seal(original, ref)
            if sealed is not None:
                prepared.append(
                    PreparedDetail(external_id, content_hash, archive_key, ref, *sealed)
                )
        return prepared

    def store(self, connection, prepared: list[PreparedDetail]) -> int:
        """Write prepared details whose workout is saved with the same content (2.3 rule).

        A resend whose summary differs is a conflict and its detail is never used. Returns how
        many rows were written.
        """
        if not prepared:
            return 0
        saved = {
            external_id: (workout_id, bytes(content_hash))
            for external_id, workout_id, content_hash in connection.execute(
                _SAVED, (sorted({item.external_id for item in prepared}),)
            )
        }
        archives = {
            bytes(key): archive_id
            for key, archive_id in connection.execute(
                _ARCHIVE_IDS, (sorted({item.archive_key for item in prepared}),)
            )
        }
        written = 0
        for item in prepared:
            found = saved.get(item.external_id)
            archive_id = archives.get(item.archive_key)
            if found is None or found[1] != item.content_hash or archive_id is None:
                continue
            written += self.keep_better(connection, found[0], archive_id, item)
        return written

    def stored_rank(
        self, connection, workout_id: int, *, verify_detail: bool = False
    ) -> tuple[list[int], int] | None:
        """(completeness, version) of the stored row; None when there is none or it does not open.

        The summary is always opened. With ``verify_detail``, as in the backfill, the detail is
        opened too, so a row whose detail is damaged counts as missing and is re-derived.
        """
        existing = connection.execute(_STORED_ROW, (workout_id,)).fetchone()
        if existing is None:
            return None
        version, ref, summary, detail = existing
        if version < DERIVATION_VERSION:
            # A row from an older derivation is never ranked against a current one: its
            # completeness was counted under older rules. It always loses, as in SQLite.
            return None
        try:
            stored = self.summary(ref, version, summary)
            if verify_detail:
                self.detail(ref, version, detail)
        except InvalidTag:
            return None
        return stored["completeness"], version

    def keep_better(
        self, connection, workout_id: int, archive_id: int, item, *, verify_detail: bool = False
    ) -> bool:
        """Write unless the stored row is as complete and as new (2.3 rule).

        The most complete original wins; on a tie the earliest stays, unless the stored row
        comes from an older derivation. A stored row that does not open is replaced. Returns
        whether the row was written.
        """
        stored = self.stored_rank(connection, workout_id, verify_detail=verify_detail)
        if stored is not None and (item.completeness, item.version) <= stored:
            return False
        self.write(connection, workout_id, archive_id, item)
        return True

    def complete_ids(self, connection, version: int) -> set[int]:
        """Workouts whose stored row is current, opens in full and is complete on every count.

        No other original can beat such a row, so the backfill skips it without deriving.
        """
        complete = set()
        for workout_id, stored_version, ref, summary, detail in connection.execute(
            _CURRENT_ROWS, (version,)
        ):
            try:
                ranks = self.summary(ref, stored_version, summary)["completeness"]
                self.detail(ref, stored_version, detail)
            except InvalidTag:
                continue
            if ranks and all(rank == 1 for rank in ranks):
                complete.add(workout_id)
        return complete

    @staticmethod
    def write(connection, workout_id: int, archive_id: int, item) -> None:
        connection.execute(
            _WRITE_DETAIL,
            (workout_id, archive_id, item.version, item.ref, item.summary_enc, item.detail_enc),
        )

    # ----------------------------------------------------------------- reads

    def unmapped_count(self, connection) -> int:
        """Derived workouts whose activity name is outside the icon table.

        A summary is opened once per sealing: its nonce identifies it. A summary that does not
        open is not counted, so one damaged row never breaks the status.
        """
        with self._cache_lock:
            known = dict(self._unmapped_cache)
        current = {}
        for workout_id, version, ref, sealed in connection.execute(_ALL_SUMMARIES):
            token = (workout_id, version, bytes(sealed[:_NONCE_BYTES]))
            if token not in known:
                try:
                    known[token] = self.summary(ref, version, sealed).get("unmapped_name") is True
                except InvalidTag:
                    known[token] = False
            current[token] = known[token]
        with self._cache_lock:
            self._unmapped_cache = current
        return sum(current.values())

    def list_workouts(
        self, connection, cursor: str | None, limit: int, timezone: ZoneInfo | None
    ) -> dict:
        """Apple workouts newest first, without route data; as ``api.sync_store`` (3.1)."""
        if type(limit) is not int or not _WORKOUT_PAGE[0] <= limit <= _WORKOUT_PAGE[1]:
            raise ValueError("The page size must be between 1 and 100.")
        after = decode_workout_cursor(cursor) if cursor is not None else None
        zone = timezone or ZoneInfo("UTC")
        entries = []
        for row in connection.execute(_APPLE_WORKOUTS):
            entries.append((row[3], self.ref("apple", row[1]).hex(), row))
        entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        total = len(entries)
        if after is not None:
            entries = [entry for entry in entries if (entry[0], entry[1]) < after]
        page = entries[:limit]
        stored = {
            row[0]: row[1:]
            for row in connection.execute(_PAGE_SUMMARIES, ([entry[2][0] for entry in page],))
        }
        unmapped = self.unmapped_count(connection)
        workouts = []
        for _, ref, row in page:
            found = stored.get(row[0])
            summary, state = None, "summary_only"
            if found is not None:
                version, stored_ref, sealed = found
                try:
                    summary, state = self.summary(stored_ref, version, sealed), "ready"
                except InvalidTag:
                    state = "unavailable"
            workouts.append(_list_item(ref, row, summary, state, zone))
        more = len(entries) > limit
        return {
            "total": total,
            "next_cursor": encode_workout_cursor(page[-1][0], page[-1][1]) if more else None,
            "unmapped_names": unmapped,
            "workouts": workouts,
        }

    def _locate(self, connection, wanted: bytes) -> tuple[int, tuple | None] | None:
        """(workout id, sealed row or None) for a ref, or None when no Apple workout has it."""
        found = connection.execute(_DETAIL_BY_REF, (wanted,)).fetchone()
        if found is not None:
            return found[0], found
        # Without a derived row, find the workout by its ref; no value is decrypted.
        workout_id = next(
            (
                identifier
                for identifier, external_id in connection.execute(_WORKOUT_IDS)
                if self.ref("apple", external_id) == wanted
            ),
            None,
        )
        return None if workout_id is None else (workout_id, None)

    def workout_exists(self, connection, ref: object) -> bool:
        """Whether a ref names a saved Apple workout; no sealed row is opened."""
        if not isinstance(ref, str) or not sqlite_store._WORKOUT_REF.fullmatch(ref):
            return False
        located = self._locate(connection, bytes.fromhex(ref))
        return (
            located is not None
            and connection.execute(_ONE_WORKOUT, (located[0],)).fetchone() is not None
        )

    def workout_detail(self, connection, ref: object, timezone: ZoneInfo | None) -> dict | None:
        """One workout's summary and detail, or None for a malformed or unknown ref.

        Raises UnreadableWorkoutDetail when this workout's sealed row does not open.
        """
        if not isinstance(ref, str) or not sqlite_store._WORKOUT_REF.fullmatch(ref):
            return None
        zone = timezone or ZoneInfo("UTC")
        wanted = bytes.fromhex(ref)
        located = self._locate(connection, wanted)
        if located is None:
            return None
        workout_id, found = located
        row = connection.execute(_ONE_WORKOUT, (workout_id,)).fetchone()
        if row is None:
            return None
        (conflict,) = connection.execute(_CONFLICT, (workout_id,)).fetchone()
        _, _, name, start_at, start_offset, end_at, end_offset, duration, source = row
        start = local_iso(start_at, start_offset)
        result = {
            "ref": ref,
            "activity": activity_for(name),
            "name": name,
            "location": None,
            "start": start,
            "end": local_iso(end_at, end_offset),
            "local_date": start_at.astimezone(zone).date().isoformat(),
            "duration_seconds": number(duration),
            "elapsed_seconds": None,
            "source": source,
            "detail": "summary_only",
            "derivation_version": None,
            "summary": None,
            "series": None,
            "route": None,
            "splits": [],
            "segments": [],
            "laps": [],
            "events": [],
            "truncated": [],
            "dropped": {},
            "provenance": {"format": None, "conflict": bool(conflict)},
        }
        if found is None:
            return result
        _, version, sealed_summary, sealed_detail = found
        stored = self.summary(wanted, version, sealed_summary)["summary"]
        detail = self.detail(wanted, version, sealed_detail)
        text = detail["text"] if isinstance(detail["text"], dict) else {}
        labels = detail["unit_labels"] if isinstance(detail["unit_labels"], dict) else {}
        summary = {k: v for k, v in stored.items() if k not in sqlite_store._IDENTITY_FIELDS}
        # Free text and unconverted unit labels come back from the detail for the owner (L8).
        for field_name, label in labels.items():
            if isinstance(summary.get(field_name), dict):
                summary[field_name] = {**summary[field_name], "unit": label}
        summary["stroke_style"] = text.get("stroke_style")
        summary["salinity"] = text.get("salinity")
        result.update(
            {
                "activity": stored.get("activity"),
                "location": stored.get("location"),
                "elapsed_seconds": stored.get("elapsed_seconds"),
                "detail": "ready",
                "derivation_version": version,
                "summary": summary,
                **{name: detail[name] for name in _DETAIL_PARTS},
                "provenance": {"format": sqlite_store._DETAIL_FORMAT, "conflict": bool(conflict)},
            }
        )
        return result


def _list_item(ref: str, row: tuple, stored: dict | None, state: str, zone: ZoneInfo) -> dict:
    _, _, name, start_at, start_offset, end_at, end_offset, duration, source = row
    summary = stored["summary"] if stored else {}
    return {
        "ref": ref,
        "activity": summary.get("activity") or activity_for(name),
        "name": name,
        "location": summary.get("location"),
        "start": local_iso(start_at, start_offset),
        "end": local_iso(end_at, end_offset),
        "local_date": start_at.astimezone(zone).date().isoformat(),
        "duration_seconds": number(duration),
        "source": source,
        "distance": summary.get("distance"),
        "active_energy": summary.get("active_energy"),
        "avg_heart_rate": summary.get("avg_heart_rate"),
        # Unknown until the detail is prepared, or while it cannot be read.
        "has_route": stored["has_route"] if stored else None,
        "has_heart_rate_series": stored["has_heart_rate_series"] if stored else None,
        "detail": state,
    }


# --------------------------------------------------------------------------- preference

_READ_PREFERENCE = (
    "SELECT map_mode, map_max_zoom, hr_zone_upper, hr_zone_note_enc, updated_at"
    " FROM health.workout_preference WHERE singleton"
)
_SAVE_PREFERENCE = """
INSERT INTO health.workout_preference
    (singleton, map_mode, map_max_zoom, hr_zone_upper, hr_zone_note_enc, updated_at)
VALUES (true, %s, %s, %s::smallint[], %s, %s)
ON CONFLICT (singleton) DO UPDATE
SET map_mode = excluded.map_mode, map_max_zoom = excluded.map_max_zoom,
    hr_zone_upper = excluded.hr_zone_upper, hr_zone_note_enc = excluded.hr_zone_note_enc,
    updated_at = excluded.updated_at
"""
# The move from SQLite (import_all): the preference imports only into an empty table.
_PREFERENCE_TARGET_ROWS = "SELECT EXISTS (SELECT 1 FROM health.workout_preference)"
#: What the preference import counts as a refused row.
_PREFERENCE_REFUSALS = (ValueError, TypeError, KeyError, AttributeError)


class TrainingPreferenceStore:
    """``health.workout_preference`` with the interface of the SQLite preference store.

    Its own table and key (H1): saving or clearing the owner profile never touches it.
    """

    def __init__(self, pool, *, root_key: bytes, clock: Callable[[], datetime] | None = None):
        self._pool = pool
        self._cipher = AESGCM(derive_key(root_key, PREFERENCE_PURPOSE))
        self._now = clock or (lambda: datetime.now(UTC))

    def get(self) -> dict:
        """The effective preference with ``saved``. A missing row is the default.

        Raises UnreadableTrainingPreference for a row that cannot be read and for any storage
        error; it never falls back to the default.
        """
        try:
            with self._pool.transaction() as connection:
                row = connection.execute(_READ_PREFERENCE).fetchone()
        except LocalStorageError:
            raise UnreadableTrainingPreference from None
        if row is None:
            return default_preference()
        mode, zoom, zones, sealed_note, updated_at = row
        try:
            note = self._open_note(sealed_note)
            stored = {
                "map_mode": mode,
                "map_max_zoom": zoom,
                "hr_zone_upper": list(zones) if zones is not None else None,
                "hr_zone_note": note,
            }
            if not isinstance(updated_at, datetime) or updated_at.tzinfo is None:
                raise InvalidPreference("Stored preference is off contract")
            preference = validate(stored)
            if preference != stored:
                raise InvalidPreference("Stored preference is off contract")
        except (InvalidPreference, InvalidTag, UnicodeDecodeError, TypeError, ValueError):
            raise UnreadableTrainingPreference from None
        return {**preference, "updated_at": updated_at.astimezone(UTC).isoformat(), "saved": True}

    def map_mode(self) -> str:
        """The effective map mode. Raises UnreadableTrainingPreference; callers fail closed."""
        return self.get()["map_mode"]

    def save(self, fields: dict) -> dict:
        """Replace the preference with a full, valid set of fields and return it read back.

        Needs no read of the old row, so it also replaces a row that cannot be read. Raises
        InvalidPreference for fields that break the rules (checked before any write, M2).
        """
        preference = validate(fields)
        note = preference["hr_zone_note"]
        sealed = None
        if note is not None:
            nonce = secrets.token_bytes(_NONCE_BYTES)
            sealed = nonce + self._cipher.encrypt(nonce, note.encode("utf-8"), NOTE_AAD)
            if len(sealed) > MAX_NOTE_ENC:
                raise InvalidPreference("Keep the zone note to 200 characters of plain text")
        with self._pool.transaction(write=True) as connection:
            connection.execute(
                _SAVE_PREFERENCE,
                (
                    preference["map_mode"],
                    preference["map_max_zoom"],
                    preference["hr_zone_upper"],
                    sealed,
                    self._now(),
                ),
            )
        return self.get()

    def _open_note(self, sealed: object) -> str | None:
        if sealed is None:
            return None
        value = bytes(sealed)
        if len(value) <= _NONCE_BYTES + _TAG_BYTES:
            raise InvalidTag
        return self._cipher.decrypt(value[:_NONCE_BYTES], value[_NONCE_BYTES:], NOTE_AAD).decode(
            "utf-8"
        )

    # ----------------------------------------------------------------- the move from SQLite

    def import_all(self, export: dict, *, dry_run: bool = False, connection=None) -> dict[str, int]:
        """Write the SQLite preference's ``export_all()`` into an empty table (CONTAINER_PLATFORM
        9.1): the four fields and ``updated_at`` exactly as stored.

        The row is checked with the same rules as a save, written and read back; a read that
        differs refuses it. With ``dry_run`` that happens in a transaction that is rolled back
        and only the counts are returned. Otherwise raises ``ValueError("records_refused")`` or
        ``ValueError("target_not_empty")``. ``connection`` writes inside the caller's
        transaction (the profile imports in the same one). Counts only, never values.
        """
        import psycopg

        rows = export.get("training_preference")
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("export_invalid")
        counts = {"workout_preference": 0, "refused": 0}
        prepared = None
        if rows:
            try:
                prepared = self._imported_preference(rows[0])
                counts["workout_preference"] = 1
            except Refused as refused:
                refuse(counts, "preference", refused.reason)
            except _PREFERENCE_REFUSALS:
                refuse(counts, "preference", "row_invalid")
        if dry_run:
            if prepared is not None:
                with self._pool.transaction(write=True) as own:
                    if not own.execute(_PREFERENCE_TARGET_ROWS).fetchone()[0]:
                        try:
                            with own.transaction(force_rollback=True):
                                accepted = self._write_imported(own, prepared)
                        except psycopg.Error:
                            refuse(counts, "preference_rehearsal", "write_failed")
                        else:
                            if not accepted:
                                refuse(counts, "preference_rehearsal", "readback_mismatch")
            return counts
        if counts["refused"]:
            raise ValueError("records_refused")
        if connection is not None:
            self._apply_imported(connection, prepared)
        else:
            with self._pool.transaction(write=True) as own:
                self._apply_imported(own, prepared)
        return counts

    def _imported_preference(self, row: object) -> dict:
        from ..training_preferences import FIELDS

        with step("fields_invalid", _PREFERENCE_REFUSALS):
            fields = row["fields"]
            if not isinstance(fields, dict) or set(fields) != {*FIELDS, "updated_at"}:
                raise ValueError("off contract")
        with step("value_invalid", _PREFERENCE_REFUSALS):
            stored = {field: fields[field] for field in FIELDS}
            preference = validate(stored)
            if preference != stored:
                raise ValueError("off contract")
        with step("time_invalid", _PREFERENCE_REFUSALS):
            stamp = fields["updated_at"]
            if type(stamp) is not str:
                raise ValueError("off contract")
            moment = datetime.fromisoformat(stamp)
            if moment.tzinfo is None or moment.astimezone(UTC).isoformat() != stamp:
                raise ValueError("off contract")
        note = preference["hr_zone_note"]
        sealed = None
        if note is not None:
            with step("note_too_large", _PREFERENCE_REFUSALS):
                nonce = secrets.token_bytes(_NONCE_BYTES)
                sealed = nonce + self._cipher.encrypt(nonce, note.encode("utf-8"), NOTE_AAD)
                if len(sealed) > MAX_NOTE_ENC:
                    raise ValueError("off contract")
        expected = {**preference, "updated_at": stamp}
        row = (
            preference["map_mode"],
            preference["map_max_zoom"],
            preference["hr_zone_upper"],
            sealed,
            moment,
        )
        return {"row": row, "expected": expected}

    def _apply_imported(self, connection, prepared: dict | None) -> None:
        if connection.execute(_PREFERENCE_TARGET_ROWS).fetchone()[0]:
            raise ValueError("target_not_empty")
        if prepared is not None and not self._write_imported(connection, prepared):
            raise ValueError("records_refused")

    def _write_imported(self, connection, prepared: dict) -> bool:
        connection.execute(_SAVE_PREFERENCE, prepared["row"])
        mode, zoom, zones, sealed_note, updated_at = connection.execute(_READ_PREFERENCE).fetchone()
        try:
            note = self._open_note(sealed_note)
        except (InvalidTag, UnicodeDecodeError):
            return False
        read = {
            "map_mode": mode,
            "map_max_zoom": zoom,
            "hr_zone_upper": list(zones) if zones is not None else None,
            "hr_zone_note": note,
            "updated_at": updated_at.astimezone(UTC).isoformat(),
        }
        return read == prepared["expected"]


__all__ = [
    "DETAIL_PURPOSE",
    "PREFERENCE_PURPOSE",
    "PreparedDetail",
    "TrainingPreferenceStore",
    "WorkoutDetails",
]
