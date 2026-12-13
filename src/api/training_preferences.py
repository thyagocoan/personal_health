"""The owner's training settings: map mode, map zoom cap and own heart-rate zones.

They live in their own table and key in `profile.sqlite3` (ADR-017, H1), outside the owner
profile, so saving or clearing the profile can never reset an `off` or `ask` choice. Only a
missing row means "never set" (M2); a row that cannot be read raises
`UnreadableTrainingPreference` so callers fail closed and never fall back to the default.
"""

import json
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hmac import digest
from itertools import pairwise
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .owner_request import clean_text, owner_only, read_fields

# The one place the default lives (ADR-017, owner decision G1-2, reconfirmed as G1-12).
DEFAULT_MAP_MODE = "auto"
MAP_MODES = ("off", "ask", "auto")
DEFAULT_MAP_MAX_ZOOM = 15
MIN_MAP_ZOOM = 12
MAX_MAP_ZOOM = 17
MIN_ZONES = 2
MAX_ZONES = 7
MIN_ZONE_BPM = 1
MAX_ZONE_BPM = 400
MAX_NOTE_CHARACTERS = 200
FIELDS = ("map_mode", "map_max_zoom", "hr_zone_upper", "hr_zone_note")
ROUTE = "/v1/training/preferences"
UNAVAILABLE = "Local storage unavailable"

_KEY_PURPOSE = b"workout preference"
_ASSOCIATED_DATA = b"workout preference v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
# Four fields of bounded size: anything far larger was not written by this module.
_MAX_SEALED_BYTES = 4096
_TABLE = (
    "CREATE TABLE IF NOT EXISTS training_preference ("
    "slot INTEGER PRIMARY KEY CHECK (slot = 1), data BLOB NOT NULL)"
)


class UnreadableTrainingPreference(InvalidTag):
    """A saved preference row exists but cannot be read: failed tag, wrong length, invalid
    JSON, a value outside the rules, or a storage error.

    It is an InvalidTag, so an app with the usual handler answers 503 "Local storage
    unavailable". Callers must treat it as "no map": never as the default.
    """


class InvalidPreference(ValueError):
    """A preference that breaks the rules. The message is fixed and never echoes input."""


def _integer(value: object) -> bool:
    # bool is a subclass of int, and 15.0 is a float: both are refused.
    return type(value) is int


def validate(fields: object) -> dict:
    """Check a full replacement and return it normalised. Raises InvalidPreference."""
    if not isinstance(fields, dict) or set(fields) != set(FIELDS):
        raise InvalidPreference(
            "Send exactly map_mode, map_max_zoom, hr_zone_upper and hr_zone_note"
        )
    mode = fields["map_mode"]
    if type(mode) is not str or mode not in MAP_MODES:
        raise InvalidPreference("Choose a map mode: off, ask or auto")
    zoom = fields["map_max_zoom"]
    if not _integer(zoom) or not MIN_MAP_ZOOM <= zoom <= MAX_MAP_ZOOM:
        raise InvalidPreference(
            f"Choose a whole-number map zoom limit from {MIN_MAP_ZOOM} to {MAX_MAP_ZOOM}"
        )
    zones = fields["hr_zone_upper"]
    if zones is not None:
        if (
            type(zones) is not list
            or not MIN_ZONES <= len(zones) <= MAX_ZONES
            or not all(_integer(bpm) and MIN_ZONE_BPM <= bpm <= MAX_ZONE_BPM for bpm in zones)
            or any(lower >= upper for lower, upper in pairwise(zones))
        ):
            raise InvalidPreference(
                f"Enter {MIN_ZONES} to {MAX_ZONES} whole-number zone limits from "
                f"{MIN_ZONE_BPM} to {MAX_ZONE_BPM} beats per minute, each above the one before"
            )
        zones = list(zones)
    try:
        note = clean_text(fields["hr_zone_note"], MAX_NOTE_CHARACTERS, optional=True) or None
    except HTTPException:
        raise InvalidPreference(
            f"Keep the zone note to {MAX_NOTE_CHARACTERS} characters of plain text"
        ) from None
    if note is not None and zones is None:
        raise InvalidPreference("Add a zone note only together with zone limits")
    return {"map_mode": mode, "map_max_zoom": zoom, "hr_zone_upper": zones, "hr_zone_note": note}


def default_preference() -> dict:
    """The effective preference when none was ever saved."""
    return {
        "map_mode": DEFAULT_MAP_MODE,
        "map_max_zoom": DEFAULT_MAP_MAX_ZOOM,
        "hr_zone_upper": None,
        "hr_zone_note": None,
        "updated_at": None,
        "saved": False,
    }


def _stored(stored: object) -> dict:
    """Check a decrypted record against the same rules as a PUT."""
    if not isinstance(stored, dict) or set(stored) != {*FIELDS, "updated_at"}:
        raise InvalidPreference("Stored preference is off contract")
    updated_at = stored["updated_at"]
    if type(updated_at) is not str:
        raise InvalidPreference("Stored preference is off contract")
    try:
        datetime.fromisoformat(updated_at)
    except ValueError:
        raise InvalidPreference("Stored preference is off contract") from None
    preference = validate({field: stored[field] for field in FIELDS})
    if preference != {field: stored[field] for field in FIELDS}:
        raise InvalidPreference("Stored preference is off contract")
    return {**preference, "updated_at": updated_at, "saved": True}


class TrainingPreferenceStore:
    """One encrypted row in `profile.sqlite3`, never read or written by ProfileStore."""

    def __init__(self, home: Path):
        self._path = home / "profile.sqlite3"
        self._cipher = AESGCM(digest((home / "store-key").read_bytes(), _KEY_PURPOSE, "sha256"))
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute(_TABLE)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def get(self) -> dict:
        """Return the effective preference with `saved`.

        A missing row is the default with `saved: False`. Raises UnreadableTrainingPreference
        for any row that cannot be read; it never falls back to the default.
        """
        try:
            with closing(self._connect()) as connection:
                row = connection.execute(
                    "SELECT data FROM training_preference WHERE slot = 1"
                ).fetchone()
        except sqlite3.Error:
            raise UnreadableTrainingPreference from None
        if row is None:
            return default_preference()
        data = row[0]
        if (
            type(data) is not bytes
            or not _NONCE_BYTES + _TAG_BYTES < len(data) <= _MAX_SEALED_BYTES
        ):
            raise UnreadableTrainingPreference
        try:
            plaintext = self._cipher.decrypt(
                data[:_NONCE_BYTES], data[_NONCE_BYTES:], _ASSOCIATED_DATA
            )
            return _stored(json.loads(plaintext.decode("utf-8")))
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadableTrainingPreference from None

    def map_mode(self) -> str:
        """The effective map mode. Raises UnreadableTrainingPreference; callers fail closed."""
        return self.get()["map_mode"]

    def save(self, fields: dict) -> dict:
        """Replace the preference with a full, valid set of fields and return it read back.

        It needs no read of the old row, so it also replaces a row that cannot be read.
        Raises InvalidPreference for fields that break the rules.
        """
        preference = validate(fields)
        record = {**preference, "updated_at": datetime.now(UTC).isoformat()}
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        sealed = nonce + self._cipher.encrypt(nonce, plaintext, _ASSOCIATED_DATA)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            # A profile file replaced while the dashboard runs loses the table; recreate it.
            connection.execute(_TABLE)
            connection.execute(
                "INSERT INTO training_preference VALUES (1, ?) ON CONFLICT(slot) DO UPDATE "
                "SET data = excluded.data",
                (sealed,),
            )
        return self.get()

    def export_all(self) -> dict[str, list]:
        """The stored row, for the one-off move to PostgreSQL (CONTAINER_PLATFORM.md 9.1).

        ``training_preference``: none (never saved) or one ``{"fields"}`` with the four fields
        and ``updated_at``. Raises UnreadableTrainingPreference for a row that cannot be read.
        """
        preference = self.get()
        if not preference["saved"]:
            return {"training_preference": []}
        fields = {field: preference[field] for field in (*FIELDS, "updated_at")}
        return {"training_preference": [{"fields": fields}]}


def create_preferences_router(store: TrainingPreferenceStore) -> APIRouter:
    """Owner-only `GET` and `PUT /v1/training/preferences`, mounted by the training routes."""
    router = APIRouter(prefix=ROUTE, dependencies=[Depends(owner_only)])

    @router.get("")
    async def get_preferences():
        try:
            return await run_in_threadpool(store.get)
        except UnreadableTrainingPreference:
            raise HTTPException(503, UNAVAILABLE) from None

    @router.put("")
    async def save_preferences(request: Request):
        fields = await read_fields(request, set(FIELDS))
        try:
            return await run_in_threadpool(store.save, fields)
        except InvalidPreference as error:
            raise HTTPException(422, str(error)) from None
        except (UnreadableTrainingPreference, sqlite3.Error):
            raise HTTPException(503, UNAVAILABLE) from None

    return router
