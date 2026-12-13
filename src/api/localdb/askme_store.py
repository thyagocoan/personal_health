"""Ask me storage over PostgreSQL (docs/architecture/ASK_ME.md 7.1-7.5, 2.2, 8.1; ADR-022).

:class:`AskMeStore` implements ``localdb.contracts.AskMeStoreContract`` over the tables of
migration ``0013_askme``: saved conversations and their turns, the one settings row, the share
log and its completions, and the persisted "Stop all sharing now" latch. The derived owner index
(``askme_chunk``, ``askme_index_state``) belongs to ``api.askme.owner_index``, not here.

Sealing (7.2). AES-256-GCM under the key purpose ``pg askme v1``; every sealed column is
``nonce (12) || ciphertext || tag (16)`` of compact UTF-8 JSON, with these associated data:

* ``askme_conversation.conversation_enc``: ``conversation_id (16 bytes) || b"askme conversation"
  || revision (4 bytes, big-endian)``. JSON ``{title, own_data, categories, include_age_sex,
  preview_each_turn}``, plus ``consent_version`` (the consent text version own data was turned
  on, or consented again, with; ASKME-13 M2) while own data is on. Rows sealed before that key
  existed have none and still open.
* ``askme_turn.turn_enc``: ``turn_id (16) || conversation_id (16) || ordinal (4 BE) ||
  b"askme turn" || seal_revision (2 BE)``. JSON ``{"v": 1, "share_id": <uuid or null>, "turn":
  {...}}``: the caller's turn object (question, state, answer sections, receipt, ...) and the
  share-log row written with it, so a crashed turn can be closed (7.3, 2.2).
* ``askme_setting.setting_enc``: ``b"askme setting" || revision (4 BE)`` (I2). JSON with
  ``never_send``, ``name_variants``, ``preview_default``, ``key_seen_at``, ``consent_seen_at``,
  ``velocity {min_seconds, per_hour, alert_usd_per_hour}`` (N5: the only home of the velocity
  bound), ``consent {version, at}`` (the text version of the newest global consent) and the two
  section revisions ``lists_revision`` and ``velocity_revision``. The row revision changes on
  every write and is the AAD; the section revisions are what callers send back, so pressing OK
  on a notice does not make the System page's velocity form stale.

I2: the associated data binds a row to its place and revision, but someone with database write
access can put back an older ciphertext together with its older revision; replay protection is
not claimed. A row that does not open fails closed: a conversation reads as ``readable: False``
(it can still be deleted), a turn likewise, and the settings or latch raise :class:`Unreadable`.

Rules:

* One transaction per public method. Reads use one ``REPEATABLE READ, READ ONLY`` snapshot;
  writes run ``READ COMMITTED`` and lock what they compare (``FOR UPDATE``), and the writes that
  count or replace whole sets (create, delete all, settings, consent) also take the ``askme``
  advisory transaction lock first.
* Revisions are what the caller last read. A different stored value raises
  :class:`~api.localdb.contracts.RevisionConflict` (409) and changes nothing.
* Deleting appends to the deletion ledger (``api.askme.ledger``, 7.5) **inside** the delete
  transaction, after the row is locked and checked and before the commit. A ledger failure
  raises :class:`~api.askme.ledger.LedgerError` and nothing is deleted. A commit that fails after
  the append leaves an extra ledger line, which can only delete more at a restore.
* L3: :meth:`AskMeStore.turn_lock` holds an in-process mark and a session-level advisory lock on
  one pooled connection for the whole turn. A pending turn whose lock nobody holds is shown as
  ``outcome_unknown`` and is closed by :meth:`AskMeStore.recover_pending`.
* ``sharing_state`` is read fresh on every call (N3); a missing or odd row raises
  :class:`SharingStateUnreadable`, and :meth:`AskMeStore.sharing_stopped` turns any failure into
  "stopped".
* Nothing here logs, and no exception text includes an identifier, a value or a revision.
  Database errors leave through the pool as :mod:`~api.localdb.contracts` errors carrying the
  SQLSTATE and constraint name only.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..askme.ledger import LedgerError
from .config import derive_key
from .contracts import RevisionConflict

KEY_PURPOSE = "pg askme v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_OVERHEAD = _NONCE_BYTES + _TAG_BYTES
# The octet_length checks of 0013, less the nonce and tag.
MAX_CONVERSATION_PLAINTEXT = 4124 - _OVERHEAD
MAX_TURN_PLAINTEXT = 131100 - _OVERHEAD
MAX_SETTING_PLAINTEXT = 16412 - _OVERHEAD

MAX_CONVERSATIONS = 2000
MAX_TURNS = 200
TITLE_CHARS = (1, 120)
FIRST_TITLE_CHARS = 60
DEFAULT_TITLE = "New conversation"
#: The four categories a conversation can use, in the banner's order (8.2, askme_ui.js).
CATEGORIES = ("blood_results", "activity_sleep", "medicines_notes", "profile_documents")
#: Turn states (askme_ui.js ``turnStates``). ``pending`` only while ``pending`` is true.
TURN_STATES = frozenset(
    {
        "answered",
        "partial",
        "insufficient",
        "refused",
        "rejected",
        "failed",
        "outcome_unknown",
        "pending",
    }
)
_TURN_RESERVED = frozenset({"turn_id", "ordinal", "created_at", "pending", "readable"})
QUESTION_CHARS = 2000
LIST_LIMIT = (1, 100)
NEVER_SEND = (200, 3, 60)  # at most 200 terms of 3 to 60 characters
NAME_VARIANTS = (10, 3, 100)  # at most 10 variants of 3 to 100 characters (H1.1)
VELOCITY_DEFAULTS = {"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "2.00"}
MIN_SECONDS = (1, 60)
PER_HOUR = (1, 600)
ALERT_USD = (Decimal("0.01"), Decimal("1000.00"))
SHARE_DAYS = (1, 90)
RECENT_SHARES = 50
#: The `recent` page cursor (HS-BATCH-4): opaque to the page; here the UTC microseconds of the
#: last row's `at` since the epoch and its share ID, the keyset of `ORDER BY at DESC, share_id`.
SHARE_CURSOR = re.compile(r"(0|[1-9][0-9]{0,16})\.([0-9a-f]{32})")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: ai_share_log field classes (0013), split as the two consent CHECKs split them (N4).
CONSENT_CLASSES = frozenset(
    {
        "consent_global_on",
        "consent_global_off",
        "consent_conversation_on",
        "consent_conversation_off",
        "sharing_stopped",
        "sharing_resumed",
    }
)
DATA_CLASSES = frozenset(
    {
        "lab_result",
        "apple_activity",
        "apple_sleep",
        "apple_heart",
        "apple_blood_pressure",
        "apple_body",
        "apple_workout",
        "medicine",
        "medicine_dose",
        "journal_text",
        "profile",
        "age_band",
        "age_sex",
        "document_text",
        "question_details",
        "history_with_own_data",
        "position",
        "value",
        "range",
        "timing",
        "verification",
    }
)
GLOBAL_CONSENT_KINDS = frozenset({"consent_global_on", "consent_global_off"})
COMPLETION_STATUSES = frozenset({"sent", "failed", "outcome_unknown", "provider_mismatch"})
CONSENT_VERSION = re.compile(r"askme_global_consent_v[1-9][0-9]{0,3}", re.ASCII)
_MODEL = re.compile(r"[a-z0-9][a-z0-9._/:~-]{0,99}", re.ASCII)
_POLICY = re.compile(r"[a-z0-9][a-z0-9_:-]{0,39}", re.ASCII)
_PROVIDER = re.compile(r"[a-z0-9][a-z0-9._/-]{0,59}", re.ASCII)
_USD = re.compile(r"(?:0|[1-9][0-9]{0,3})\.[0-9]{2}", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)
_CURSOR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z)\|(" + _UUID.pattern + ")",
    re.ASCII,
)
_CURSOR_TIME = "%Y-%m-%dT%H:%M:%S.%fZ"
_CONVERSATION_KEYS = frozenset(
    {"title", "own_data", "categories", "include_age_sex", "preview_each_turn"}
)


def _lock_key(name: str) -> int:
    # The derivation of api.localdb.pool's write locks, under names of this store's own.
    return int.from_bytes(sha256(name.encode("ascii")).digest()[:8], "big", signed=True)


#: ``pg_advisory_xact_lock`` key for the writes that count or replace whole sets.
WRITE_LOCK_KEY = _lock_key("phi.localdb.write.askme")


def turn_lock_key(conversation_id: UUID) -> int:
    """The session-level advisory lock key of one conversation's turn (L3)."""
    return _lock_key(f"phi.localdb.askme.turn.{conversation_id}")


# --------------------------------------------------------------------------- errors


class AskMeStoreError(Exception):
    """A refusal with a fixed ``code`` for the route and fixed text; never a value."""

    code = "askme_store"
    text = "Ask me storage refused the request."

    def __init__(self) -> None:
        super().__init__(self.text)


class TurnInProgress(AskMeStoreError):
    code = "turn_in_progress"
    text = "A question is already being answered in this conversation."


class TurnLimit(AskMeStoreError):
    code = "turn_limit"
    text = "This conversation has reached the turn limit."


class ConversationLimit(AskMeStoreError):
    code = "conversation_limit"
    text = "The conversation limit has been reached."


class SharingStopped(AskMeStoreError):
    """Sharing is stopped, or the latch could not be read (N3: that counts as stopped)."""

    code = "sharing_stopped"
    text = "Sharing is stopped on this PC."


class OwnDataOff(AskMeStoreError):
    """A share row was offered for a conversation whose own data is off."""

    code = "conversation_own_data_off"
    text = "This conversation does not use your health data."


class TurnNotPending(AskMeStoreError):
    """``finish_turn`` on a turn that is already final (or was closed as outcome unknown)."""

    code = "turn_not_pending"
    text = "This turn is no longer waiting for an answer."


class Unreadable(AskMeStoreError):
    """A sealed row did not open with this PC's key, or opened to an unexpected shape."""

    code = "unreadable"
    text = "Saved Ask me data could not be read on this PC."


class SharingStateUnreadable(Unreadable):
    code = "sharing_state_unreadable"
    text = "The sharing stop could not be read on this PC."


class InvalidAskMeInput(ValueError):
    """Input the store refuses (422). Its text is fixed per rule and never echoes the input."""

    code = "invalid"


def share_cursor(at: datetime, share_id: UUID) -> str:
    """The `next_before` token of a `recent` row (HS-BATCH-4)."""
    micros = (at.astimezone(UTC) - _EPOCH) // timedelta(microseconds=1)
    return f"{micros}.{share_id.hex}"


def parse_share_cursor(token: object) -> tuple[datetime, UUID]:
    """(at, share_id) of a `before` token, or :class:`InvalidAskMeInput` for anything that is
    not exactly a token this store gives (HS-BATCH-4)."""
    if not isinstance(token, str):
        raise _invalid("Send the cursor as given.")
    match = SHARE_CURSOR.fullmatch(token)
    if match is None:
        raise _invalid("Send the cursor as given.")
    try:
        at = _EPOCH + timedelta(microseconds=int(match[1]))
    except OverflowError:
        raise _invalid("Send the cursor as given.") from None
    if at.year > 9998:
        raise _invalid("Send the cursor as given.")
    return at, UUID(hex=match[2])


def _invalid(text: str) -> InvalidAskMeInput:
    return InvalidAskMeInput(text)


# --------------------------------------------------------------------------- small helpers


def _uuid(value: object) -> UUID | None:
    """A conversation or turn ID: a UUID, or its lowercase hyphenated text."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str) and _UUID.fullmatch(value):
        return UUID(value)
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _moment(value: object, text: str) -> datetime:
    if isinstance(value, str) and len(value) <= 40:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise _invalid(text) from None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise _invalid(text)
    return value.astimezone(UTC)


def _stored_moment(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise Unreadable
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise Unreadable from None
    if moment.tzinfo is None:
        raise Unreadable
    return moment.astimezone(UTC)


def _clean_text(value: object, low: int, high: int, text: str) -> str:
    """Trimmed text with no control or format characters, ``low`` to ``high`` characters."""
    if not isinstance(value, str):
        raise _invalid(text)
    value = " ".join(value.split())
    if not low <= len(value) <= high:
        raise _invalid(text)
    if any(unicodedata.category(char)[0] == "C" for char in value):
        raise _invalid(text)
    return value


def _terms(value: object, limits: tuple[int, int, int], text: str) -> list[str]:
    count, low, high = limits
    if not isinstance(value, list) or len(value) > count:
        raise _invalid(text)
    seen: set[str] = set()
    terms: list[str] = []
    for item in value:
        term = _clean_text(item, low, high, text)
        folded = term.casefold()
        if folded not in seen:
            seen.add(folded)
            terms.append(term)
    return terms


def _flag(value: object, text: str) -> bool:
    if type(value) is not bool:
        raise _invalid(text)
    return value


def _whole(value: object, low: int, high: int, text: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _invalid(text)
    return value


def _revision(value: object) -> int:
    if type(value) is not int or value < 0:
        raise _invalid("Send the revision you last read.")
    return value


def first_title(question: str) -> str:
    """The local first-turn title (7.3): the first 60 characters at a word boundary."""
    words = " ".join(
        "".join(" " if unicodedata.category(char)[0] == "C" else char for char in question).split()
    )
    if len(words) <= FIRST_TITLE_CHARS:
        return words or DEFAULT_TITLE
    cut = words[: FIRST_TITLE_CHARS + 1].rfind(" ")
    title = words[:cut] if cut > 0 else words[:FIRST_TITLE_CHARS]
    return title.rstrip() or DEFAULT_TITLE


def _encode(value: object, limit: int, text: str) -> bytes:
    try:
        plaintext = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError):
        raise _invalid(text) from None
    if len(plaintext) > limit:
        raise _invalid(text)
    return plaintext


def _money(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise _invalid("Send the cost as a decimal number of US dollars.")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise _invalid("Send the cost as a decimal number of US dollars.") from None
    if not amount.is_finite() or not Decimal(0) <= amount < Decimal(10000):
        raise _invalid("Send the cost as a decimal number of US dollars.")
    if amount.as_tuple().exponent < -6:  # numeric(10, 6)
        raise _invalid("Send the cost with at most six decimal places.")
    return amount


# --------------------------------------------------------------------------- SQL

_CONVERSATION = (
    "SELECT conversation_id, revision, created_at, updated_at, turn_count, conversation_enc"
    " FROM health.askme_conversation"
)
_LIST_FIRST = _CONVERSATION + " ORDER BY updated_at DESC, conversation_id ASC LIMIT %s"
_LIST_AFTER = (
    _CONVERSATION + " WHERE updated_at < %s OR (updated_at = %s AND conversation_id > %s)"
    " ORDER BY updated_at DESC, conversation_id ASC LIMIT %s"
)
_ONE = _CONVERSATION + " WHERE conversation_id = %s"
_LOCK_ONE = _ONE + " FOR UPDATE"
_COUNT = "SELECT count(*) FROM health.askme_conversation"
_INSERT_CONVERSATION = """
INSERT INTO health.askme_conversation
    (conversation_id, revision, created_at, updated_at, turn_count, conversation_enc)
VALUES (%s, 1, %s, %s, 0, %s)
"""
_UPDATE_CONVERSATION = """
UPDATE health.askme_conversation
SET revision = %s, updated_at = %s, turn_count = %s, conversation_enc = %s
WHERE conversation_id = %s
"""
_DELETE_ONE = "DELETE FROM health.askme_conversation WHERE conversation_id = %s"
_DELETE_ALL = "DELETE FROM health.askme_conversation"
_TURNS = (
    "SELECT turn_id, conversation_id, ordinal, created_at, pending, seal_revision, turn_enc"
    " FROM health.askme_turn"
)
_TURNS_OF = _TURNS + " WHERE conversation_id = %s ORDER BY ordinal"
_TURNS_NEWEST = _TURNS + " WHERE conversation_id = %s AND NOT pending ORDER BY ordinal DESC"
_LOCK_TURN = _TURNS + " WHERE turn_id = %s AND conversation_id = %s FOR UPDATE"
_PENDING = _TURNS + " WHERE pending ORDER BY conversation_id, ordinal FOR UPDATE"
_INSERT_TURN = """
INSERT INTO health.askme_turn
    (turn_id, conversation_id, ordinal, created_at, pending, seal_revision, turn_enc)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""
_FINISH_TURN = (
    "UPDATE health.askme_turn SET pending = false, seal_revision = %s, turn_enc = %s"
    " WHERE turn_id = %s"
)
_CLOSE_UNREADABLE_TURN = "UPDATE health.askme_turn SET pending = false WHERE turn_id = %s"
_SETTING = "SELECT revision, setting_enc FROM health.askme_setting WHERE slot"
_LOCK_SETTING = _SETTING + " FOR UPDATE"
_INSERT_SETTING = (
    "INSERT INTO health.askme_setting (slot, revision, setting_enc) VALUES (true, %s, %s)"
)
_UPDATE_SETTING = "UPDATE health.askme_setting SET revision = %s, setting_enc = %s WHERE slot"
_SHARING = "SELECT stopped, changed_at, revision FROM health.sharing_state WHERE slot"
_LOCK_SHARING = _SHARING + " FOR UPDATE"
_UPDATE_SHARING = (
    "UPDATE health.sharing_state SET stopped = %s, changed_at = %s, revision = %s WHERE slot"
)
_INSERT_SHARE = """
INSERT INTO health.ai_share_log
    (share_id, at, feature, step, model, provider_policy, result_ids, field_classes, item_count,
     question_chars, turn)
VALUES (%s, %s, 'askme', %s, %s, %s, NULL, %s::text[], %s, %s, %s)
"""
_INSERT_COMPLETION = """
INSERT INTO health.ai_share_completion (share_id, at, status, attempts, providers, cost_usd)
VALUES (%s, %s, %s, %s, %s::text[], %s)
ON CONFLICT (share_id) DO NOTHING
"""
_SHARE_EXISTS = "SELECT 1 FROM health.ai_share_log WHERE share_id = %s AND feature = 'askme'"
_NEWEST_CONSENT = (
    "SELECT max(at) FROM health.ai_share_log"
    " WHERE feature = 'askme' AND step = 'consent' AND field_classes = ARRAY[%s]::text[]"
)
_SHARES_SINCE = (
    "SELECT at, field_classes FROM health.ai_share_log"
    " WHERE feature = 'askme' AND step = 'answer' AND at >= %s ORDER BY at"
)
_RECENT_SHARES = """
SELECT l.at, l.field_classes, l.item_count, c.status, c.attempts, c.providers, c.cost_usd,
       l.share_id
FROM health.ai_share_log l
LEFT JOIN health.ai_share_completion c USING (share_id)
WHERE l.feature = 'askme' AND l.step = 'answer'
ORDER BY l.at DESC, l.share_id
LIMIT %s
"""
# The page after a cursor: rows strictly after (at, share_id) in the same order.
_RECENT_SHARES_BEFORE = """
SELECT l.at, l.field_classes, l.item_count, c.status, c.attempts, c.providers, c.cost_usd,
       l.share_id
FROM health.ai_share_log l
LEFT JOIN health.ai_share_completion c USING (share_id)
WHERE l.feature = 'askme' AND l.step = 'answer'
  AND (l.at < %s OR (l.at = %s AND l.share_id > %s))
ORDER BY l.at DESC, l.share_id
LIMIT %s
"""
# A lock is in flight when any session holds or waits for it (bigint keys: objsubid 1).
_TURN_LOCK_HELD = """
SELECT EXISTS (
    SELECT 1 FROM pg_catalog.pg_locks
    WHERE locktype = 'advisory' AND objsubid = 1
      AND database = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
      AND classid = %s::oid AND objid = %s::oid
)
"""


def _lock_parts(key: int) -> tuple[int, int]:
    unsigned = key & 0xFFFF_FFFF_FFFF_FFFF
    return unsigned >> 32, unsigned & 0xFFFF_FFFF


# --------------------------------------------------------------------------- store


class AskMeStore:
    """The Ask me tables of ``phi_local`` (0013) for the dashboard."""

    def __init__(
        self,
        pool,
        *,
        root_key: bytes,
        ledger=None,
        clock: Callable[[], datetime] | None = None,
    ):
        """``ledger`` is an ``api.askme.ledger.AskMeLedger`` (``record_delete``,
        ``record_delete_all``). Without one, every delete is refused with ``LedgerError``."""
        self._pool = pool
        self._cipher = AESGCM(derive_key(root_key, KEY_PURPOSE))
        self._ledger = ledger
        self._now = clock or (lambda: datetime.now(UTC))
        self._flight_lock = threading.Lock()
        self._in_flight: set[UUID] = set()

    # ----------------------------------------------------------------- sealing

    def _seal(self, plaintext: bytes, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, plaintext, aad)

    def _open(self, sealed: object, aad: bytes, limit: int) -> Any:
        if not isinstance(sealed, bytes | bytearray | memoryview):
            raise Unreadable
        value = bytes(sealed)
        if not _OVERHEAD < len(value) <= limit + _OVERHEAD:
            raise Unreadable
        try:
            return json.loads(self._cipher.decrypt(value[:_NONCE_BYTES], value[_NONCE_BYTES:], aad))
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise Unreadable from None

    @staticmethod
    def _conversation_aad(conversation_id: UUID, revision: int) -> bytes:
        return conversation_id.bytes + b"askme conversation" + revision.to_bytes(4, "big")

    @staticmethod
    def _turn_aad(turn_id: UUID, conversation_id: UUID, ordinal: int, seal_revision: int) -> bytes:
        return (
            turn_id.bytes
            + conversation_id.bytes
            + ordinal.to_bytes(4, "big")
            + b"askme turn"
            + seal_revision.to_bytes(2, "big")
        )

    @staticmethod
    def _setting_aad(revision: int) -> bytes:
        return b"askme setting" + revision.to_bytes(4, "big")

    def _seal_conversation(self, conversation_id: UUID, revision: int, body: dict) -> bytes:
        plaintext = _encode(
            body, MAX_CONVERSATION_PLAINTEXT, "The conversation settings are too long."
        )
        return self._seal(plaintext, self._conversation_aad(conversation_id, revision))

    def _open_conversation(self, conversation_id: UUID, revision: int, sealed: object) -> dict:
        body = self._open(
            sealed, self._conversation_aad(conversation_id, revision), MAX_CONVERSATION_PLAINTEXT
        )
        if (
            not isinstance(body, dict)
            or set(body) - {"consent_version"} != _CONVERSATION_KEYS
            or (
                "consent_version" in body
                and (
                    not isinstance(body["consent_version"], str)
                    or not CONSENT_VERSION.fullmatch(body["consent_version"])
                )
            )
            or not isinstance(body["title"], str)
            or not isinstance(body["categories"], list)
            or not set(body["categories"]) <= set(CATEGORIES)
            or not all(
                type(body[key]) is bool
                for key in ("own_data", "include_age_sex", "preview_each_turn")
            )
        ):
            raise Unreadable
        return body

    def _seal_turn(
        self,
        turn_id: UUID,
        conversation_id: UUID,
        ordinal: int,
        seal_revision: int,
        share_id: UUID | None,
        turn: dict,
    ) -> bytes:
        body = {"v": 1, "share_id": None if share_id is None else str(share_id), "turn": turn}
        plaintext = _encode(body, MAX_TURN_PLAINTEXT, "The turn is too large to save.")
        return self._seal(
            plaintext, self._turn_aad(turn_id, conversation_id, ordinal, seal_revision)
        )

    def _open_turn(
        self,
        turn_id: UUID,
        conversation_id: UUID,
        ordinal: int,
        seal_revision: int,
        sealed: object,
    ) -> tuple[UUID | None, dict]:
        body = self._open(
            sealed,
            self._turn_aad(turn_id, conversation_id, ordinal, seal_revision),
            MAX_TURN_PLAINTEXT,
        )
        if not isinstance(body, dict) or set(body) != {"v", "share_id", "turn"} or body["v"] != 1:
            raise Unreadable
        share_id = body["share_id"]
        if share_id is not None and _uuid(share_id) is None:
            raise Unreadable
        turn = body["turn"]
        if (
            not isinstance(turn, dict)
            or not isinstance(turn.get("question"), str)
            or turn.get("state") not in TURN_STATES
        ):
            raise Unreadable
        return (None if share_id is None else UUID(share_id)), turn

    # ----------------------------------------------------------------- settings row

    @staticmethod
    def _default_settings() -> dict:
        return {
            "never_send": [],
            "name_variants": [],
            "preview_default": True,
            "key_seen_at": None,
            "consent_seen_at": None,
            "velocity": dict(VELOCITY_DEFAULTS),
            "consent": None,
            "lists_revision": 0,
            "velocity_revision": 0,
        }

    def _open_settings(self, row: tuple | None) -> tuple[int, dict]:
        """(row revision or 0, settings). Raises :class:`Unreadable` for a row that fails."""
        if row is None:
            return 0, self._default_settings()
        revision, sealed = row
        body = self._open(sealed, self._setting_aad(revision), MAX_SETTING_PLAINTEXT)
        defaults = self._default_settings()
        if not isinstance(body, dict) or set(body) != set(defaults):
            raise Unreadable
        try:
            _terms(body["never_send"], NEVER_SEND, "")
            _terms(body["name_variants"], NAME_VARIANTS, "")
            _flag(body["preview_default"], "")
            _velocity(body["velocity"])
            for key in ("lists_revision", "velocity_revision"):
                _revision(body[key])
        except InvalidAskMeInput:
            raise Unreadable from None
        _stored_moment(body["key_seen_at"])
        _stored_moment(body["consent_seen_at"])
        consent = body["consent"]
        if consent is not None and (
            not isinstance(consent, dict)
            or set(consent) != {"version", "at"}
            or not isinstance(consent["version"], str)
            or not CONSENT_VERSION.fullmatch(consent["version"])
            or _stored_moment(consent["at"]) is None
        ):
            raise Unreadable
        return revision, body

    def _write_settings(self, connection, revision: int, body: dict) -> None:
        """Insert or replace the settings row at ``revision + 1`` (the row is locked)."""
        plaintext = _encode(body, MAX_SETTING_PLAINTEXT, "The lists are too long to save.")
        sealed = self._seal(plaintext, self._setting_aad(revision + 1))
        if revision == 0:
            connection.execute(_INSERT_SETTING, (revision + 1, sealed))
        else:
            connection.execute(_UPDATE_SETTING, (revision + 1, sealed))

    @contextmanager
    def _settings_for_update(self) -> Iterator[tuple[Any, int, dict]]:
        with self._pool.transaction(write=True) as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK_KEY,))
            revision, body = self._open_settings(connection.execute(_LOCK_SETTING).fetchone())
            yield connection, revision, body

    # ----------------------------------------------------------------- payloads

    @staticmethod
    def _conversation_payload(row: tuple, body: dict | None) -> dict:
        conversation_id, revision, created_at, updated_at, turn_count, _ = row
        payload: dict[str, Any] = {"id": str(conversation_id), "revision": revision}
        if body is not None:
            payload.update(
                title=body["title"],
                own_data=body["own_data"],
                categories=[code for code in CATEGORIES if code in body["categories"]],
                include_age_sex=body["include_age_sex"],
                preview_each_turn=body["preview_each_turn"],
                consent_version=body.get("consent_version"),
            )
        payload.update(
            created_at=_iso(created_at),
            updated_at=_iso(updated_at),
            turn_count=turn_count,
            readable=body is not None,
        )
        return payload

    def _read_conversation(self, row: tuple) -> dict | None:
        try:
            return self._open_conversation(row[0], row[1], row[5])
        except Unreadable:
            return None

    def _turn_payload(self, row: tuple, held: bool) -> dict:
        turn_id, conversation_id, ordinal, created_at, pending, seal_revision, sealed = row
        head = {
            "turn_id": str(turn_id),
            "ordinal": ordinal,
            "created_at": _iso(created_at),
            "pending": pending,
        }
        try:
            _, turn = self._open_turn(turn_id, conversation_id, ordinal, seal_revision, sealed)
        except Unreadable:
            return {**head, "readable": False}
        payload = {**turn, **head, "readable": True}
        if pending and not held:
            # 2.2: nobody holds this conversation's turn lock, so the turn is not in flight.
            payload["state"] = "outcome_unknown"
        return payload

    def _lock_held(self, connection, conversation_id: UUID) -> bool:
        with self._flight_lock:
            if conversation_id in self._in_flight:
                return True
        classid, objid = _lock_parts(turn_lock_key(conversation_id))
        return bool(connection.execute(_TURN_LOCK_HELD, (classid, objid)).fetchone()[0])

    # ----------------------------------------------------------------- conversations

    def list_conversations(self, before: str | None, limit: int) -> dict:
        """Newest first (``updated_at DESC, conversation_id ASC``), ``limit`` 1 to 100.

        ``{"conversations": [{id, title, own_data, created_at, updated_at, turn_count, revision,
        readable}], "next_before"}``. An unreadable row has ``title`` None, ``own_data`` False
        and ``readable`` False. ``before`` is the previous page's ``next_before``.
        """
        if type(limit) is not int or not LIST_LIMIT[0] <= limit <= LIST_LIMIT[1]:
            raise _invalid("Use a page size from 1 to 100.")
        after = None
        if before is not None:
            match = _CURSOR.fullmatch(before) if isinstance(before, str) else None
            if match is None:
                raise _invalid("The page cursor is not valid.")
            try:
                moment = datetime.strptime(match[1], _CURSOR_TIME).replace(tzinfo=UTC)
            except ValueError:
                raise _invalid("The page cursor is not valid.") from None
            after = (moment, UUID(match[2]))
        with self._pool.transaction(snapshot=True) as connection:
            if after is None:
                rows = connection.execute(_LIST_FIRST, (limit + 1,)).fetchall()
            else:
                rows = connection.execute(
                    _LIST_AFTER, (after[0], after[0], after[1], limit + 1)
                ).fetchall()
        items = []
        for row in rows[:limit]:
            body = self._read_conversation(row)
            items.append(
                {
                    "id": str(row[0]),
                    "title": None if body is None else body["title"],
                    "own_data": False if body is None else body["own_data"],
                    "created_at": _iso(row[2]),
                    "updated_at": _iso(row[3]),
                    "turn_count": row[4],
                    "revision": row[1],
                    "readable": body is not None,
                }
            )
        next_before = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_before = f"{last[3].astimezone(UTC).strftime(_CURSOR_TIME)}|{last[0]}"
        return {"conversations": items, "next_before": next_before}

    def create_conversation(self, *, preview_each_turn: bool | None = None) -> dict:
        """A new conversation with the 8.1 defaults: own data off, all four categories, age and
        sex off (R10), preview from ``preview_default`` unless given. Raises
        :class:`ConversationLimit` at 2,000. An unreadable settings row gives preview on."""
        if preview_each_turn is not None:
            _flag(preview_each_turn, "Send preview_each_turn as true or false.")
        conversation_id = UUID(bytes=secrets.token_bytes(16), version=4)
        with self._pool.transaction(write=True) as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK_KEY,))
            if connection.execute(_COUNT).fetchone()[0] >= MAX_CONVERSATIONS:
                raise ConversationLimit
            if preview_each_turn is None:
                try:
                    _, settings = self._open_settings(connection.execute(_SETTING).fetchone())
                    preview_each_turn = settings["preview_default"]
                except Unreadable:
                    preview_each_turn = True
            body = {
                "title": DEFAULT_TITLE,
                "own_data": False,
                "categories": list(CATEGORIES),
                "include_age_sex": False,
                "preview_each_turn": preview_each_turn,
            }
            # Stamped after the lock, so a conversation is never older than a delete-all line.
            now = self._now()
            connection.execute(
                _INSERT_CONVERSATION,
                (conversation_id, now, now, self._seal_conversation(conversation_id, 1, body)),
            )
        return self._conversation_payload((conversation_id, 1, now, now, 0, None), body)

    def conversation(self, conversation_id: str) -> dict | None:
        """``{"conversation": {...}, "turns": [...]}`` or None.

        The conversation has ``readable`` False and no turns when its row does not open. Each
        turn is the saved turn object plus ``turn_id``, ``ordinal``, ``created_at``, ``pending``
        and ``readable`` (an unreadable turn has only those). A pending turn whose turn lock
        nobody holds reads as ``state: "outcome_unknown"`` (2.2); ``recover_pending`` makes that
        permanent and closes its share row.
        """
        key = _uuid(conversation_id)
        if key is None:
            return None
        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(_ONE, (key,)).fetchone()
            if row is None:
                return None
            body = self._read_conversation(row)
            if body is None:
                return {"conversation": self._conversation_payload(row, None), "turns": []}
            rows = connection.execute(_TURNS_OF, (key,)).fetchall()
            held = any(r[4] for r in rows) and self._lock_held(connection, key)
        return {
            "conversation": self._conversation_payload(row, body),
            "turns": [self._turn_payload(r, held) for r in rows],
        }

    def update_conversation(
        self,
        conversation_id: str,
        fields: dict,
        revision: int,
        *,
        consent_version: str | None = None,
    ) -> dict | None:
        """PATCH (8.1): any of ``title`` (1-120 characters), ``own_data``, ``categories`` (a
        subset of the four), ``include_age_sex``, ``preview_each_turn``. Returns the
        conversation or None.

        Turning ``own_data`` on re-reads ``sharing_state`` in the same transaction and raises
        :class:`SharingStopped` when it is stopped or unreadable (N3). A change of ``own_data``
        writes the ``consent_conversation_on`` or ``_off`` share row with the N4 values (M2b)
        in the same transaction. The global switch and the consent flag are the route's checks.

        ``consent_version`` (``askme_global_consent_v<n>``, the version the page showed) is the
        route's record of a consent given with this change: while own data is on after the
        change it is sealed in the conversation as ``consent_version`` (M2), and a new version
        on a conversation whose own data stays on writes a ``consent_conversation_on`` row too.
        Turning own data off drops the stored version.
        """
        changes = _conversation_fields(fields)
        if consent_version is not None and (
            not isinstance(consent_version, str) or not CONSENT_VERSION.fullmatch(consent_version)
        ):
            raise _invalid("Send the consent version that was shown.")
        wanted = _revision(revision)
        key = _uuid(conversation_id)
        if key is None:
            return None
        with self._pool.transaction(write=True) as connection:
            row = connection.execute(_LOCK_ONE, (key,)).fetchone()
            if row is None:
                return None
            if row[1] != wanted:
                raise RevisionConflict
            body = self._open_conversation(key, row[1], row[5])
            updated = {**body, **changes}
            if not updated["own_data"]:
                updated.pop("consent_version", None)
            elif consent_version is not None:
                updated["consent_version"] = consent_version
            if updated == body:
                return self._conversation_payload(row, body)
            turning = updated["own_data"] != body["own_data"]
            consented_again = (
                not turning
                and updated["own_data"]
                and updated.get("consent_version") != body.get("consent_version")
            )
            now = self._now()
            if (turning or consented_again) and updated["own_data"]:
                self._require_sharing(connection)
            if consented_again:
                self._insert_consent(connection, "consent_conversation_on", now)
            if turning:
                self._insert_consent(
                    connection,
                    "consent_conversation_on"
                    if updated["own_data"]
                    else "consent_conversation_off",
                    now,
                )
            stored = row[1] + 1
            connection.execute(
                _UPDATE_CONVERSATION,
                (stored, now, row[4], self._seal_conversation(key, stored, updated), key),
            )
        return self._conversation_payload((key, stored, row[2], now, row[4], None), updated)

    def delete_conversation(self, conversation_id: str, revision: int) -> bool:
        """Delete one conversation and its turns (7.5). False when there is none.

        The ledger line is appended after the row is locked and its revision checked, and
        before the commit; a ledger failure raises ``LedgerError`` and nothing is deleted. An
        unreadable conversation can be deleted. The share log is kept (AM-D4).
        """
        wanted = _revision(revision)
        key = _uuid(conversation_id)
        if key is None:
            return False
        ledger = self._require_ledger()
        with self._pool.transaction(write=True) as connection:
            row = connection.execute(_LOCK_ONE, (key,)).fetchone()
            if row is None:
                return False
            if row[1] != wanted:
                raise RevisionConflict
            ledger.record_delete(key)
            connection.execute(_DELETE_ONE, (key,))
        return True

    def delete_all(self, *, vacuum: bool = True) -> int:
        """Delete every conversation in one transaction, after one ``ALL`` ledger line (7.5).

        Returns how many conversations were deleted. Then, best effort and outside the
        transaction, ``VACUUM`` the two tables (M6, ``GRANT MAINTAIN``); a failure there is
        ignored. A ledger failure raises ``LedgerError`` and nothing is deleted.
        """
        ledger = self._require_ledger()
        with self._pool.transaction(write=True) as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK_KEY,))
            ledger.record_delete_all()
            deleted = connection.execute(_DELETE_ALL).rowcount
        if vacuum:
            with suppress(Exception), self._pool.connection() as connection:
                connection.execute("VACUUM health.askme_turn, health.askme_conversation")
        return deleted

    def _require_ledger(self):
        if self._ledger is None:
            raise LedgerError("ledger_unavailable")
        return self._ledger

    # ----------------------------------------------------------------- turns

    @contextmanager
    def turn_lock(self, conversation_id: str) -> Iterator[UUID]:
        """L3: one turn in flight per conversation, in this process and across processes.

        Holds an in-process mark and a session-level advisory lock on one pooled connection
        until the block ends, then releases both. Raises :class:`TurnInProgress` at once when
        either is taken, and ``InvalidAskMeInput`` for a malformed ID. Yields the UUID.
        """
        key = _uuid(conversation_id)
        if key is None:
            raise _invalid("The conversation ID is not valid.")
        with self._flight_lock:
            if key in self._in_flight:
                raise TurnInProgress
            self._in_flight.add(key)
        try:
            with self._pool.connection() as connection:
                lock = turn_lock_key(key)
                if not connection.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()[0]:
                    raise TurnInProgress
                try:
                    yield key
                finally:
                    try:
                        connection.execute("SELECT pg_advisory_unlock(%s)", (lock,))
                    except Exception:
                        # Never hand a connection that may still hold the lock back to the
                        # pool: closing it ends the session, which releases the lock.
                        with suppress(Exception):
                            connection.close()
                        raise
        finally:
            with self._flight_lock:
                self._in_flight.discard(key)

    def begin_turn(
        self,
        conversation_id: str,
        turn: dict,
        *,
        pending: bool = True,
        share: dict | None = None,
        revision: int | None = None,
    ) -> dict | None:
        """Save a new turn (7.3, 2.2 step 8). Returns None when the conversation is gone.

        * ``pending=True`` (before the send): ``turn["state"]`` must be ``"pending"``, and the
          caller must hold :meth:`turn_lock`. ``share`` (own data on) is the ``ai_share_log``
          row ``{model, provider_policy, field_classes, item_count, question_chars}``; it is
          written in the same transaction, after a fresh ``sharing_state`` read
          (:class:`SharingStopped` when stopped or unreadable) and only for a conversation whose
          own data is on (:class:`OwnDataOff`). Its ``turn`` column is the new ordinal.
        * ``pending=False``: a refused turn with nothing sent, saved final; no ``share``.

        ``turn`` is the turn object to seal (``question``, ``state``, ...); the keys
        ``turn_id``, ``ordinal``, ``created_at``, ``pending`` and ``readable`` are the store's.
        ``revision``, when given, must equal the conversation's (RevisionConflict). The first
        turn gives a conversation still titled "New conversation" its local title.

        Returns ``{"turn_id", "ordinal", "created_at", "share_id" (or None), "conversation"}``.
        Raises :class:`TurnLimit` at 200 turns and :class:`Unreadable` for an unreadable
        conversation.
        """
        _flag(pending, "Send pending as true or false.")
        content = _turn_content(turn, pending)
        if share is not None and not pending:
            raise _invalid("A share row is written only before a send.")
        wanted = None if revision is None else _revision(revision)
        key = _uuid(conversation_id)
        if key is None:
            return None
        if pending:
            self._require_turn_lock(key)
        share_fields = None if share is None else _share_fields(share)
        turn_id = UUID(bytes=secrets.token_bytes(16), version=4)
        share_id = None if share is None else UUID(bytes=secrets.token_bytes(16), version=4)
        seal_revision = 1 if pending else 2
        with self._pool.transaction(write=True) as connection:
            row = connection.execute(_LOCK_ONE, (key,)).fetchone()
            if row is None:
                return None
            if wanted is not None and row[1] != wanted:
                raise RevisionConflict
            body = self._open_conversation(key, row[1], row[5])
            if row[4] >= MAX_TURNS:
                raise TurnLimit
            ordinal = row[4] + 1
            now = self._now()
            if share_fields is not None:
                if not body["own_data"]:
                    raise OwnDataOff
                self._require_sharing(connection)
                connection.execute(
                    _INSERT_SHARE,
                    (
                        share_id,
                        now,
                        "answer",
                        share_fields["model"],
                        share_fields["provider_policy"],
                        share_fields["field_classes"],
                        share_fields["item_count"],
                        share_fields["question_chars"],
                        ordinal,
                    ),
                )
            connection.execute(
                _INSERT_TURN,
                (
                    turn_id,
                    key,
                    ordinal,
                    now,
                    pending,
                    seal_revision,
                    self._seal_turn(turn_id, key, ordinal, seal_revision, share_id, content),
                ),
            )
            stored = row[1]
            if ordinal == 1 and body["title"] == DEFAULT_TITLE:
                retitled = {**body, "title": first_title(content["question"])}
                if retitled != body:
                    body, stored = retitled, row[1] + 1
            connection.execute(
                _UPDATE_CONVERSATION,
                (
                    stored,
                    now,
                    ordinal,
                    row[5] if stored == row[1] else self._seal_conversation(key, stored, body),
                    key,
                ),
            )
        return {
            "turn_id": str(turn_id),
            "ordinal": ordinal,
            "created_at": _iso(now),
            "share_id": None if share_id is None else str(share_id),
            "conversation": self._conversation_payload(
                (key, stored, row[2], now, ordinal, None), body
            ),
        }

    def finish_turn(
        self,
        conversation_id: str,
        turn_id: str,
        turn: dict,
        *,
        share_id: str | None = None,
        completion: dict | None = None,
    ) -> dict | None:
        """Save the final turn (7.3, 2.2 step 11) and, with ``share_id``, its completion.

        ``completion`` is ``{status, attempts, providers, cost_usd}`` and is required exactly
        when ``share_id`` (from :meth:`begin_turn`) is given; it must match the share row
        sealed with the turn. The caller must hold :meth:`turn_lock`. The completion is
        written even when the conversation was deleted meanwhile (then None is returned), so
        the share log is always closed. Raises :class:`TurnNotPending` when the turn is
        already final. Returns the saved turn payload.
        """
        content = _turn_content(turn, False)
        key, turn_key = _uuid(conversation_id), _uuid(turn_id)
        if key is None or turn_key is None:
            raise _invalid("The conversation or turn ID is not valid.")
        share_key = None
        if share_id is not None:
            share_key = _uuid(share_id)
            if share_key is None:
                raise _invalid("The share ID is not valid.")
        if (share_key is None) != (completion is None):
            raise _invalid("Send a completion exactly when the turn has a share row.")
        finished = None if completion is None else _completion_fields(completion)
        self._require_turn_lock(key)
        with self._pool.transaction(write=True) as connection:
            now = self._now()
            if share_key is not None:
                if connection.execute(_SHARE_EXISTS, (share_key,)).fetchone() is None:
                    raise _invalid("The share ID is not valid.")
                self._insert_completion(connection, share_key, now, finished)
            row = connection.execute(_LOCK_TURN, (turn_key, key)).fetchone()
            if row is None:
                return None
            _, _, ordinal, created_at, pending, seal_revision, sealed = row
            if not pending:
                raise TurnNotPending
            sealed_share, _ = self._open_turn(turn_key, key, ordinal, seal_revision, sealed)
            if sealed_share != share_key:
                raise _invalid("The share ID does not belong to this turn.")
            connection.execute(
                _FINISH_TURN,
                (2, self._seal_turn(turn_key, key, ordinal, 2, share_key, content), turn_key),
            )
        return {
            **content,
            "turn_id": str(turn_key),
            "ordinal": ordinal,
            "created_at": _iso(created_at),
            "pending": False,
            "readable": True,
        }

    def history(self, conversation_id: str, states: Iterable[str], limit: int) -> list[dict]:
        """The newest ``limit`` (1 to 200) final turns whose state is in ``states``, oldest
        first, for the earlier-turns part of a request (4.1). Unreadable turns are skipped."""
        wanted = frozenset(states)
        if not wanted <= TURN_STATES - {"pending"}:
            raise _invalid("Use known final turn states.")
        _whole(limit, 1, MAX_TURNS, "Use a history size from 1 to 200.")
        key = _uuid(conversation_id)
        if key is None:
            return []
        found: list[dict] = []
        with self._pool.transaction(snapshot=True) as connection:
            for row in connection.execute(_TURNS_NEWEST, (key,)):
                payload = self._turn_payload(row, True)
                if payload["readable"] and payload["state"] in wanted:
                    found.append(payload)
                    if len(found) == limit:
                        break
        found.reverse()
        return found

    def recover_pending(self) -> int:
        """Close every pending turn that is not in flight (2.2; start-up and before reads).

        A turn is in flight while its conversation's turn lock is held here or by another
        session; the lock is tried for the length of this transaction only. A closed turn gets
        ``state: "outcome_unknown"``, ``pending`` false and seal revision 2, and its share row
        gets an ``outcome_unknown`` completion (attempts 0: the number is not known, no
        providers, no cost) unless it has one. An unreadable pending turn is marked not pending
        only; its sealed text is left as it is. Returns how many turns were closed.
        """
        closed = 0
        with self._pool.transaction(write=True) as connection:
            rows = connection.execute(_PENDING).fetchall()
            free: dict[UUID, bool] = {}
            for row in rows:
                turn_id, key, ordinal, _, _, seal_revision, sealed = row
                if key not in free:
                    with self._flight_lock:
                        local = key in self._in_flight
                    free[key] = not local and bool(
                        connection.execute(
                            "SELECT pg_try_advisory_xact_lock(%s)", (turn_lock_key(key),)
                        ).fetchone()[0]
                    )
                if not free[key]:
                    continue
                now = self._now()
                try:
                    share_id, turn = self._open_turn(turn_id, key, ordinal, seal_revision, sealed)
                except Unreadable:
                    connection.execute(_CLOSE_UNREADABLE_TURN, (turn_id,))
                    closed += 1
                    continue
                if share_id is not None:
                    self._insert_completion(
                        connection,
                        share_id,
                        now,
                        {
                            "status": "outcome_unknown",
                            "attempts": 0,
                            "providers": [],
                            "cost_usd": None,
                        },
                    )
                turn = {**turn, "state": "outcome_unknown"}
                connection.execute(
                    _FINISH_TURN,
                    (2, self._seal_turn(turn_id, key, ordinal, 2, share_id, turn), turn_id),
                )
                closed += 1
        return closed

    def _require_turn_lock(self, key: UUID) -> None:
        with self._flight_lock:
            if key not in self._in_flight:
                raise RuntimeError("the turn lock is not held")

    @staticmethod
    def _insert_completion(connection, share_id: UUID, now: datetime, fields: dict) -> None:
        connection.execute(
            _INSERT_COMPLETION,
            (
                share_id,
                now,
                fields["status"],
                fields["attempts"],
                fields["providers"],
                fields["cost_usd"],
            ),
        )

    # ----------------------------------------------------------------- settings

    def settings(self) -> dict:
        """``{"revision", "never_send", "name_variants", "preview_default", "key_seen_at",
        "consent_seen_at", "consent"}``. ``revision`` is the lists' revision (0 before the
        first save); times are ISO text or None; ``consent`` is ``{"version", "at"}`` of the
        newest global consent or None. Raises :class:`Unreadable` for a row that fails."""
        with self._pool.transaction(snapshot=True) as connection:
            _, body = self._open_settings(connection.execute(_SETTING).fetchone())
        return _settings_payload(body)

    def save_settings(self, fields: dict, revision: int) -> dict:
        """PUT ``/v1/askme/settings``: any of ``never_send`` (at most 200 terms of 3-60
        characters), ``name_variants`` (at most 10 of 3-100, H1.1) and ``preview_default``.
        Lists are trimmed, inner spaces collapsed and case-folded duplicates dropped.
        ``revision`` is the lists' revision last read (RevisionConflict otherwise)."""
        changes = _settings_fields(fields)
        wanted = _revision(revision)
        with self._settings_for_update() as (connection, row_revision, body):
            if body["lists_revision"] != wanted:
                raise RevisionConflict
            body = {**body, **changes, "lists_revision": wanted + 1}
            self._write_settings(connection, row_revision, body)
        return _settings_payload(body)

    def velocity(self) -> dict:
        """M1 (N5: stored only here): ``{"min_seconds", "per_hour", "alert_usd_per_hour",
        "revision"}``, the defaults 5, 60 and "2.00" with revision 0 before the first save.
        Raises :class:`Unreadable` for a row that fails."""
        with self._pool.transaction(snapshot=True) as connection:
            _, body = self._open_settings(connection.execute(_SETTING).fetchone())
        return {**body["velocity"], "revision": body["velocity_revision"]}

    def save_velocity(self, fields: dict, revision: int) -> dict:
        """PUT ``/v1/askme/velocity``: ``{min_seconds 1..60, per_hour 1..600,
        alert_usd_per_hour "x.xx" 0.01..1000}``, all three. A stale ``revision`` raises
        RevisionConflict. Returns the ``velocity`` payload."""
        if not isinstance(fields, Mapping) or set(fields) != set(VELOCITY_DEFAULTS):
            raise _invalid("Send min_seconds, per_hour and alert_usd_per_hour.")
        values = _velocity(dict(fields))
        wanted = _revision(revision)
        with self._settings_for_update() as (connection, row_revision, body):
            if body["velocity_revision"] != wanted:
                raise RevisionConflict
            body = {**body, "velocity": values, "velocity_revision": wanted + 1}
            self._write_settings(connection, row_revision, body)
        return {**values, "revision": wanted + 1}

    def acknowledge(self, notice: str, at: object) -> str | None:
        """POST ``/v1/askme/acknowledge`` (M2b, M2c): store ``consent_seen_at``
        (``own_data_on``) or ``key_seen_at`` (``key_changed``).

        ``at`` is the time the page showed (ISO text with an offset, or an aware datetime).
        It is capped at now, and for ``own_data_on`` at the newest ``consent_global_on`` time,
        so an acknowledgement never covers a later event; an earlier value than the stored one
        changes nothing. Returns the stored time as ISO text (or None when there is nothing to
        acknowledge yet).
        """
        if notice not in ("own_data_on", "key_changed"):
            raise _invalid("Use own_data_on or key_changed.")
        moment = min(_moment(at, "Send the time that was shown."), self._now().astimezone(UTC))
        field_name = "consent_seen_at" if notice == "own_data_on" else "key_seen_at"
        with self._settings_for_update() as (connection, row_revision, body):
            if notice == "own_data_on":
                newest = connection.execute(_NEWEST_CONSENT, ("consent_global_on",)).fetchone()[0]
                if newest is None:
                    return body[field_name]
                moment = min(moment, newest.astimezone(UTC))
            stored = _stored_moment(body[field_name])
            if stored is not None and stored >= moment:
                return _iso(stored)
            body = {**body, field_name: _iso(moment)}
            self._write_settings(connection, row_revision, body)
        return _iso(moment)

    # ----------------------------------------------------------------- consent and the latch

    def log_consent(self, kind: str, *, consent_version: str | None = None) -> dict:
        """Write a global consent row with the N4 values (M2b, 8.1 ``PUT /v1/askme/switches``).

        ``kind`` is ``consent_global_on`` or ``consent_global_off``. ``on`` needs
        ``consent_version`` (``askme_global_consent_v<n>``, the version the page showed, not a
        constant here), which is sealed in the settings row with the time in the same
        transaction; ``off`` takes none. Conversation rows are written by
        :meth:`update_conversation`, sharing rows by :meth:`set_sharing`. Returns
        ``{"share_id", "at"}``. Raises :class:`Unreadable` when ``on`` meets an unreadable
        settings row (nothing is written).
        """
        if kind not in GLOBAL_CONSENT_KINDS:
            raise _invalid("Use consent_global_on or consent_global_off.")
        if kind == "consent_global_on":
            if not isinstance(consent_version, str) or not CONSENT_VERSION.fullmatch(
                consent_version
            ):
                raise _invalid("Send the consent version that was shown.")
        elif consent_version is not None:
            raise _invalid("A consent version goes only with consent_global_on.")
        if kind == "consent_global_off":
            # Turning off never depends on the settings row being readable.
            with self._pool.transaction(write=True) as connection:
                now = self._now()
                share_id = self._insert_consent(connection, kind, now)
            return {"share_id": str(share_id), "at": _iso(now)}
        with self._settings_for_update() as (connection, row_revision, body):
            now = self._now()
            share_id = self._insert_consent(connection, kind, now)
            body = {**body, "consent": {"version": consent_version, "at": _iso(now)}}
            self._write_settings(connection, row_revision, body)
        return {"share_id": str(share_id), "at": _iso(now)}

    def newest_global_consent(self) -> str | None:
        """The newest ``consent_global_on`` time (ISO), or None."""
        with self._pool.transaction(snapshot=True) as connection:
            newest = connection.execute(_NEWEST_CONSENT, ("consent_global_on",)).fetchone()[0]
        return None if newest is None else _iso(newest)

    def own_data_on_notice(self) -> dict | None:
        """M2b: ``{"at"}`` of the newest ``consent_global_on`` when it is later than
        ``consent_seen_at``, else None. An unreadable settings row shows the notice."""
        with self._pool.transaction(snapshot=True) as connection:
            return self._notice(connection)

    def _notice(self, connection) -> dict | None:
        newest = connection.execute(_NEWEST_CONSENT, ("consent_global_on",)).fetchone()[0]
        if newest is None:
            return None
        try:
            _, body = self._open_settings(connection.execute(_SETTING).fetchone())
            seen = _stored_moment(body["consent_seen_at"])
        except Unreadable:
            seen = None
        if seen is not None and seen >= newest.astimezone(UTC):
            return None
        return {"at": _iso(newest)}

    def sharing_state(self) -> dict:
        """N3: a fresh read of ``health.sharing_state`` on every call:
        ``{"stopped", "changed_at", "revision"}``. A missing or odd row raises
        :class:`SharingStateUnreadable`; database errors leave as storage errors. Callers
        treat either as stopped (or use :meth:`sharing_stopped`)."""
        with self._pool.transaction(snapshot=True) as connection:
            row = connection.execute(_SHARING).fetchone()
        return _sharing_payload(row)

    def sharing_stopped(self) -> bool:
        """True when sharing is stopped or the latch cannot be read for any reason (N3)."""
        try:
            return self.sharing_state()["stopped"]
        except Exception:  # noqa: BLE001 - fail closed: any failure means stopped
            return True

    def set_sharing(self, stopped: bool, *, revision: int | None = None) -> dict:
        """M2a: write the latch and its ``sharing_stopped`` / ``sharing_resumed`` share row
        (N4 values) in one transaction. ``revision``, when given, must be the one last read
        (RevisionConflict); the stop route may omit it so a stop always lands. Setting the
        value it already has writes nothing. Returns the new ``sharing_state``."""
        _flag(stopped, "Send stopped as true or false.")
        wanted = None if revision is None else _revision(revision)
        with self._pool.transaction(write=True) as connection:
            row = connection.execute(_LOCK_SHARING).fetchone()
            current = _sharing_payload(row)
            if wanted is not None and current["revision"] != wanted:
                raise RevisionConflict
            if current["stopped"] == stopped:
                return current
            now = self._now()
            connection.execute(_UPDATE_SHARING, (stopped, now, current["revision"] + 1))
            self._insert_consent(
                connection, "sharing_stopped" if stopped else "sharing_resumed", now
            )
        return {"stopped": stopped, "changed_at": _iso(now), "revision": current["revision"] + 1}

    def _require_sharing(self, connection) -> None:
        try:
            state = _sharing_payload(connection.execute(_SHARING).fetchone())
        except SharingStateUnreadable:
            raise SharingStopped from None
        if state["stopped"]:
            raise SharingStopped

    @staticmethod
    def _insert_consent(connection, kind: str, now: datetime) -> UUID:
        share_id = UUID(bytes=secrets.token_bytes(16), version=4)
        connection.execute(
            _INSERT_SHARE, (share_id, now, "consent", "none", "none", [kind], 0, 0, None)
        )
        return share_id

    # ----------------------------------------------------------------- share log (read)

    def shares(self, days: int, timezone: ZoneInfo, *, before: str | None = None) -> dict:
        """GET ``/v1/askme/shares`` (4.3, 8.1): categories and counts only, never values.

        ``{"days": [{"date", "questions", "categories": {class: questions}}] (every local day
        of the window, oldest first), "recent": [{"at", "categories", "item_count", "status",
        "attempts", "providers", "cost_usd"}] (50 own-data questions, newest first: the newest,
        or with ``before`` the next older ones; ``status``, ``attempts`` and ``providers`` are
        None and ``cost_usd`` None while a question has no completion; ``cost_usd`` is decimal
        text), "next_before": token | None (the cursor of the next older page; None when no
        older row exists), "own_data_on_notice": {"at"} | None}``.

        ``before`` is a ``next_before`` token (HS-BATCH-4): keyset paging on ``(at DESC,
        share_id)``, so rows with the same ``at`` are neither skipped nor repeated. A token
        that is not one this store gives is :class:`InvalidAskMeInput`.
        """
        _whole(days, SHARE_DAYS[0], SHARE_DAYS[1], "Use from 1 to 90 days.")
        if not isinstance(timezone, ZoneInfo):
            raise _invalid("Use a time zone.")
        cursor = None if before is None else parse_share_cursor(before)
        today = self._now().astimezone(timezone).date()
        first = today - timedelta(days=days - 1)
        start = datetime.combine(first, datetime.min.time(), timezone).astimezone(UTC)
        with self._pool.transaction(snapshot=True) as connection:
            window = connection.execute(_SHARES_SINCE, (start,)).fetchall()
            if cursor is None:
                recent = connection.execute(_RECENT_SHARES, (RECENT_SHARES + 1,)).fetchall()
            else:
                at, share = cursor
                recent = connection.execute(
                    _RECENT_SHARES_BEFORE, (at, at, share, RECENT_SHARES + 1)
                ).fetchall()
            notice = self._notice(connection)
        more = len(recent) > RECENT_SHARES
        recent = recent[:RECENT_SHARES]
        last = recent[-1] if recent else None
        buckets: dict[date, dict] = {
            first + timedelta(days=offset): {"questions": 0, "categories": {}}
            for offset in range(days)
        }
        for at, classes in window:
            bucket = buckets.get(at.astimezone(timezone).date())
            if bucket is None:
                continue
            bucket["questions"] += 1
            for name in sorted(set(classes)):
                bucket["categories"][name] = bucket["categories"].get(name, 0) + 1
        return {
            "days": [
                {
                    "date": day.isoformat(),
                    "questions": bucket["questions"],
                    "categories": dict(sorted(bucket["categories"].items())),
                }
                for day, bucket in buckets.items()
            ],
            "recent": [
                {
                    "at": _iso(at),
                    "categories": list(classes),
                    "item_count": item_count,
                    "status": status,
                    "attempts": attempts,
                    "providers": None if providers is None else list(providers),
                    "cost_usd": None if cost is None else format(cost, "f"),
                }
                for at, classes, item_count, status, attempts, providers, cost, _id in recent
            ],
            "next_before": share_cursor(last[0], last[7]) if more and last else None,
            "own_data_on_notice": notice,
        }


# --------------------------------------------------------------------------- input rules


def _conversation_fields(fields: object) -> dict:
    allowed = {"title", "own_data", "categories", "include_age_sex", "preview_each_turn"}
    if not isinstance(fields, Mapping) or not fields or not set(fields) <= allowed:
        raise _invalid(
            "Send only title, own_data, categories, include_age_sex or preview_each_turn."
        )
    changes: dict[str, Any] = {}
    if "title" in fields:
        changes["title"] = _clean_text(
            fields["title"], *TITLE_CHARS, "Use a title of 1 to 120 characters."
        )
    for name in ("own_data", "include_age_sex", "preview_each_turn"):
        if name in fields:
            changes[name] = _flag(fields[name], f"Send {name} as true or false.")
    if "categories" in fields:
        value = fields["categories"]
        if (
            not isinstance(value, list)
            or not all(isinstance(code, str) for code in value)
            or len(set(value)) != len(value)
            or not set(value) <= set(CATEGORIES)
        ):
            raise _invalid("Use categories from the four Ask me categories, each once.")
        changes["categories"] = [code for code in CATEGORIES if code in value]
    return changes


def _turn_content(turn: object, pending: bool) -> dict:
    if not isinstance(turn, Mapping) or set(turn) & _TURN_RESERVED:
        raise _invalid("Send the turn as an object without the store's own keys.")
    question = turn.get("question")
    if not isinstance(question, str) or len(question) > QUESTION_CHARS:
        raise _invalid("The turn needs its question.")
    state = turn.get("state")
    if state not in TURN_STATES or (state == "pending") != pending:
        raise _invalid("The turn state does not match the save.")
    content = dict(turn)
    _encode(content, MAX_TURN_PLAINTEXT, "The turn is too large to save.")
    return content


def _share_fields(share: object) -> dict:
    keys = {"model", "provider_policy", "field_classes", "item_count", "question_chars"}
    if not isinstance(share, Mapping) or set(share) != keys:
        raise _invalid(
            "Send model, provider_policy, field_classes, item_count and "
            "question_chars for the share row."
        )
    model, policy, classes = share["model"], share["provider_policy"], share["field_classes"]
    if not isinstance(model, str) or not _MODEL.fullmatch(model) or model == "none":
        raise _invalid("Send the model ID.")
    if not isinstance(policy, str) or not _POLICY.fullmatch(policy) or policy == "none":
        raise _invalid("Send the provider policy.")
    if (
        not isinstance(classes, list)
        or not all(isinstance(name, str) for name in classes)
        or len(set(classes)) != len(classes)
        or not set(classes) <= DATA_CLASSES
    ):
        raise _invalid("Use data classes from the share log list, each once.")
    return {
        "model": model,
        "provider_policy": policy,
        "field_classes": sorted(classes),
        "item_count": _whole(share["item_count"], 0, 1000, "Use an item count from 0 to 1000."),
        "question_chars": _whole(
            share["question_chars"], 0, QUESTION_CHARS, "Use a question length from 0 to 2000."
        ),
    }


def _completion_fields(completion: object) -> dict:
    keys = {"status", "attempts", "providers", "cost_usd"}
    if not isinstance(completion, Mapping) or set(completion) != keys:
        raise _invalid("Send status, attempts, providers and cost_usd for the completion.")
    if completion["status"] not in COMPLETION_STATUSES:
        raise _invalid("Use a known completion status.")
    providers = completion["providers"]
    if (
        not isinstance(providers, list)
        or len(providers) > 3
        or not all(isinstance(slug, str) and _PROVIDER.fullmatch(slug) for slug in providers)
    ):
        raise _invalid("Send up to three provider slugs.")
    return {
        "status": completion["status"],
        "attempts": _whole(completion["attempts"], 0, 3, "Use from 0 to 3 attempts."),
        "providers": list(providers),
        "cost_usd": _money(completion["cost_usd"]),
    }


def _settings_fields(fields: object) -> dict:
    allowed = {"never_send", "name_variants", "preview_default"}
    if not isinstance(fields, Mapping) or not fields or not set(fields) <= allowed:
        raise _invalid("Send only never_send, name_variants or preview_default.")
    changes: dict[str, Any] = {}
    if "never_send" in fields:
        changes["never_send"] = _terms(
            fields["never_send"], NEVER_SEND, "Use at most 200 words of 3 to 60 characters."
        )
    if "name_variants" in fields:
        changes["name_variants"] = _terms(
            fields["name_variants"],
            NAME_VARIANTS,
            "Use at most 10 names of 3 to 100 characters.",
        )
    if "preview_default" in fields:
        changes["preview_default"] = _flag(
            fields["preview_default"], "Send preview_default as true or false."
        )
    return changes


def _velocity(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != set(VELOCITY_DEFAULTS):
        raise _invalid("Send min_seconds, per_hour and alert_usd_per_hour.")
    alert = value["alert_usd_per_hour"]
    if not isinstance(alert, str) or not _USD.fullmatch(alert):
        raise _invalid('Send alert_usd_per_hour as dollars and cents, such as "2.00".')
    if not ALERT_USD[0] <= Decimal(alert) <= ALERT_USD[1]:
        raise _invalid("Use an hourly alert from 0.01 to 1000.00 US dollars.")
    return {
        "min_seconds": _whole(
            value["min_seconds"], *MIN_SECONDS, "Use from 1 to 60 seconds between questions."
        ),
        "per_hour": _whole(value["per_hour"], *PER_HOUR, "Use from 1 to 600 questions an hour."),
        "alert_usd_per_hour": alert,
    }


def _settings_payload(body: dict) -> dict:
    return {
        "revision": body["lists_revision"],
        "never_send": list(body["never_send"]),
        "name_variants": list(body["name_variants"]),
        "preview_default": body["preview_default"],
        "key_seen_at": body["key_seen_at"],
        "consent_seen_at": body["consent_seen_at"],
        "consent": None if body["consent"] is None else dict(body["consent"]),
    }


def _sharing_payload(row: tuple | None) -> dict:
    if row is None:
        raise SharingStateUnreadable
    stopped, changed_at, revision = row
    if (
        type(stopped) is not bool
        or not isinstance(changed_at, datetime)
        or not (type(revision) is int and revision >= 1)
    ):
        raise SharingStateUnreadable
    return {"stopped": stopped, "changed_at": _iso(changed_at), "revision": revision}


__all__ = [
    "CATEGORIES",
    "KEY_PURPOSE",
    "AskMeStore",
    "AskMeStoreError",
    "ConversationLimit",
    "InvalidAskMeInput",
    "OwnDataOff",
    "SharingStateUnreadable",
    "SharingStopped",
    "TurnInProgress",
    "TurnLimit",
    "TurnNotPending",
    "Unreadable",
    "first_title",
    "turn_lock_key",
]
