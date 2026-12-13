"""Nutrition planning records over PostgreSQL (NUTRITION_AND_CALENDAR.md 3, NUT-05, migration 0011).

The PostgreSQL twin of :class:`api.planning_store.PlanningStore` (NUT-04), the reference. It
implements ``localdb.contracts.PlanningStoreContract`` with the same payloads, byte for byte
once JSON-encoded, for the same inputs and clock: every write runs the SQLite module's own
validators (``validate_profile``, ``validate_bound``, ``validate_proposal``,
``validate_targets``, ``validate_plan`` and the calendar and revision helpers), so a change to
a rule there, such as the ``below_reporting_limit`` nutrient state, applies here too.

Storage (0011): typed columns, with owner-typed text sealed under the key purpose
``pg planning v1`` (L7): the meal slot labels, meal labels, bound source labels and notes, and
the AI proposal's values and citations. Each sealed value is ``nonce (12) || AES-256-GCM ||
tag (16)`` over its compact JSON, with associated data naming the table, the column and the
row (and its revision where it has one), so a copied ciphertext does not open elsewhere. A
value that does not open raises :class:`~api.planning_store.UnreadablePlanning` (503); reads
fail closed.

Numbers: bounds and targets accept an int or a float. They are stored as ``numeric`` from the
float's shortest representation, so the scale records which it was and a read returns the same
Python type and value (a float's sign of zero is not kept). Grams are ``numeric(4, 1)``.

Every public method is one transaction. Reads use one snapshot; writes take this store's
advisory lock first (``phi.localdb.write.planning``), which serialises them like SQLite's
``BEGIN IMMEDIATE``. ``psycopg`` errors leave through the pool as storage errors carrying the
SQLSTATE and constraint name only (``map_error``, 9.1 M1). No exception text here includes a
value.
"""

from __future__ import annotations

import copy
import json
import secrets
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.types.json import Json, Jsonb

from .. import planning_store as reference
from ..goal_planning import DAY_TYPES
from ..planning_store import (
    BOUND_NUTRIENTS,
    CREATED_BY,
    ITEM_NUTRIENTS,
    MAX_CALENDAR_ENTRIES,
    MAX_PLAN_WINDOW_DAYS,
    PROPOSAL_DAYS,
    PROPOSAL_PAGE,
    REVIEW_CODES,
    SLOT_KEYS,
    TARGET_NUTRIENTS,
    InvalidPlanning,
    UnreadablePlanning,
    validate_bound,
    validate_plan,
    validate_profile,
    validate_proposal,
    validate_targets,
)
from .config import derive_key
from .contracts import RevisionConflict
from .import_refusals import refuse
from .pool import LocalPool, _lock_key

PURPOSE = "pg planning v1"
WRITE_LOCK = _lock_key("phi.localdb.write.planning")
_NONCE_BYTES = 12
_TAG_BYTES = 16
_MAX_SEALED_BYTES = 128 * 1024


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat()


def _clock(value: time) -> str:
    return value.strftime("%H:%M")


def _to_numeric(value: float | None) -> int | Decimal | None:
    """An int stays an int; a float goes as its shortest text, so ``numeric`` keeps its scale."""
    if value is None:
        return None
    return value if type(value) is int else Decimal(repr(value))


def _from_numeric(value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if value.as_tuple().exponent >= 0 else float(value)


def _plan_uuid(plan_id: str) -> uuid.UUID:
    return uuid.UUID(hex=plan_id)


# --------------------------------------------------------------------------- SQL

_PROFILE = (
    "SELECT revision, updated_at, allergens, intolerances, pattern, excluded_food_refs,"
    " excluded_groups, meal_schedule_labels_enc, training_gap_before_min,"
    " training_gap_after_min, clinician_flag, sex_for_reference, goal, calendar_privacy"
    " FROM health.nutrition_profile"
)
_PROFILE_REVISION = "SELECT revision FROM health.nutrition_profile"
_SLOTS = "SELECT day_type, slot, start_local FROM health.nutrition_meal_slot ORDER BY start_local"
_WRITE_PROFILE = """
INSERT INTO health.nutrition_profile
    (revision, updated_at, allergens, intolerances, pattern, excluded_food_refs, excluded_groups,
     meal_schedule_labels_enc, training_gap_before_min, training_gap_after_min, clinician_flag,
     sex_for_reference, goal, calendar_privacy)
VALUES (%s, %s, %s::text[], %s::text[], %s, %s::text[], %s::text[], %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (singleton) DO UPDATE SET
    revision = excluded.revision, updated_at = excluded.updated_at,
    allergens = excluded.allergens, intolerances = excluded.intolerances,
    pattern = excluded.pattern, excluded_food_refs = excluded.excluded_food_refs,
    excluded_groups = excluded.excluded_groups,
    meal_schedule_labels_enc = excluded.meal_schedule_labels_enc,
    training_gap_before_min = excluded.training_gap_before_min,
    training_gap_after_min = excluded.training_gap_after_min,
    clinician_flag = excluded.clinician_flag, sex_for_reference = excluded.sex_for_reference,
    goal = excluded.goal, calendar_privacy = excluded.calendar_privacy
"""
_CLEAR_SLOTS = "DELETE FROM health.nutrition_meal_slot"
_WRITE_SLOT = (
    "INSERT INTO health.nutrition_meal_slot (day_type, slot, start_local) VALUES (%s, %s, %s)"
)

_BOUND_COLUMNS = (
    "SELECT nutrient, low, high, source, source_label_enc, note_enc, entered_at, revision"
    " FROM health.safety_bound"
)
_BOUNDS = _BOUND_COLUMNS
_BOUND_REVISION = "SELECT revision FROM health.safety_bound WHERE nutrient = %s"
_WRITE_BOUND = """
INSERT INTO health.safety_bound
    (nutrient, revision, entered_at, low, high, source, source_label_enc, note_enc)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (nutrient) DO UPDATE SET
    revision = excluded.revision, entered_at = excluded.entered_at, low = excluded.low,
    high = excluded.high, source = excluded.source, source_label_enc = excluded.source_label_enc,
    note_enc = excluded.note_enc
"""
_DELETE_BOUND = "DELETE FROM health.safety_bound WHERE nutrient = %s"

_PROPOSAL_COLUMNS = (
    "SELECT proposal_id, created_at, model, prompt_version, share_id, content_enc, state,"
    " rejection_codes FROM health.target_proposal"
)
_PROPOSAL = _PROPOSAL_COLUMNS + " WHERE proposal_id = %s"
_PROPOSALS = _PROPOSAL_COLUMNS + " ORDER BY created_at DESC, proposal_id DESC LIMIT %s"
_WRITE_PROPOSAL = """
INSERT INTO health.target_proposal
    (proposal_id, created_at, model, prompt_version, share_id, content_enc, state,
     rejection_codes)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::text[])
"""
_PROPOSAL_STATE = "UPDATE health.target_proposal SET state = %s WHERE proposal_id = %s"

_TARGET_COLUMNS = (
    "SELECT version, accepted_at, origin, proposal_id, energy_kcal, protein_g, carb_g, fat_g,"
    " fibre_g, limits, clinician_confirmed, note_enc FROM health.target_set"
)
_TARGET_NEWEST = _TARGET_COLUMNS + " ORDER BY version DESC LIMIT 1"
_TARGET_HISTORY = _TARGET_COLUMNS + " ORDER BY version"
_TARGET_MAX = "SELECT coalesce(max(version), 0) FROM health.target_set"
_WRITE_TARGET = """
INSERT INTO health.target_set
    (version, accepted_at, origin, proposal_id, energy_kcal, protein_g, carb_g, fat_g, fibre_g,
     limits, clinician_confirmed, note_enc)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s, %s)
"""

_PLAN_COLUMNS = (
    "SELECT plan_id, version, week_start, target_version, food_build, created_by, model,"
    " prompt_version, share_id, solver, state, review_codes, created_at, accepted_at,"
    " clinician_confirmed FROM health.meal_plan"
)
_PLAN_ORDER = " ORDER BY week_start, plan_id, version"
_PLANS_IN_WINDOW = _PLAN_COLUMNS + " WHERE week_start BETWEEN %s AND %s" + _PLAN_ORDER
_PLANS_OPEN = (
    _PLAN_COLUMNS + " WHERE state IN ('draft', 'accepted') AND week_start >= %s" + _PLAN_ORDER
)
_LINEAGE = _PLAN_COLUMNS + " WHERE plan_id = %s ORDER BY version"
_MEALS = (
    "SELECT plan_id, version, day, slot, label_enc, start_local, timing_basis"
    " FROM health.meal_plan_meal WHERE plan_id = ANY(%s)"
)
_ITEMS = (
    "SELECT plan_id, version, day, slot, food_ref, food_name, grams, nutrients"
    " FROM health.meal_plan_item WHERE plan_id = ANY(%s) ORDER BY position"
)
_WRITE_PLAN = """
INSERT INTO health.meal_plan
    (plan_id, version, week_start, target_version, food_build, created_by, model,
     prompt_version, share_id, solver, state, review_codes, created_at, accepted_at,
     clinician_confirmed)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s, %s, %s)
"""
_WRITE_MEAL = """
INSERT INTO health.meal_plan_meal
    (plan_id, version, day, slot, label_enc, start_local, timing_basis)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""
_WRITE_ITEM = """
INSERT INTO health.meal_plan_item
    (plan_id, version, day, slot, position, food_ref, food_name, grams, nutrients)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_PLAN_REVIEW = (
    "UPDATE health.meal_plan SET state = 'needs_review', review_codes = %s::text[]"
    " WHERE plan_id = %s AND version = %s"
)
# One accepted plan per week: older versions of the lineage, and accepted or needs_review
# versions of other lineages for the same week, are superseded first (meal_plan_one_accepted_week).
_SUPERSEDE = """
UPDATE health.meal_plan SET state = 'superseded'
WHERE NOT (plan_id = %(plan)s AND version = %(version)s)
  AND ((plan_id = %(plan)s AND state <> 'superseded')
       OR (week_start = %(week)s AND state IN ('accepted', 'needs_review')))
"""
_ACCEPT = (
    "UPDATE health.meal_plan SET state = 'accepted', accepted_at = %s, clinician_confirmed = %s"
    " WHERE plan_id = %s AND version = %s"
)
_ACCEPTANCES = (
    "SELECT count(*) FROM health.meal_plan WHERE accepted_at IS NOT NULL AND created_by = %s"
)

_CALENDAR_COLUMNS = (
    "SELECT uid, kind, state_sha256, cancel_until, sequence, stamped_at FROM health.calendar_entry"
)
_CALENDAR = _CALENDAR_COLUMNS + " ORDER BY uid"
_CALENDAR_SOME = _CALENDAR_COLUMNS + " WHERE uid = ANY(%s::text[])"
_WRITE_CALENDAR = """
INSERT INTO health.calendar_entry (uid, kind, state_sha256, cancel_until, sequence, stamped_at)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (uid) DO UPDATE SET
    kind = excluded.kind, state_sha256 = excluded.state_sha256,
    cancel_until = excluded.cancel_until, sequence = excluded.sequence,
    stamped_at = excluded.stamped_at
"""
_PRUNE_CALENDAR = "DELETE FROM health.calendar_entry WHERE cancel_until < %s"

_WRITE_RISK = (
    "INSERT INTO health.risk_acceptance (accepted_at, text_version, text_sha256)"
    " VALUES (%s, %s, %s)"
)
_RISK = (
    "SELECT text_version, text_sha256, accepted_at FROM health.risk_acceptance"
    " WHERE text_version = %s ORDER BY acceptance_id DESC LIMIT 1"
)


class PlanningStore:
    """Implements ``localdb.contracts.PlanningStoreContract`` over the 0011 tables.

    `root_key` is ``store-key``; `now` is injectable for proposal expiry and stamps, as on the
    SQLite store, so both stores answer alike under one clock.
    """

    def __init__(
        self,
        pool: LocalPool,
        root_key: bytes,
        *,
        now: Callable[[], datetime] | None = None,
    ):
        self._pool = pool
        self._now = now or (lambda: datetime.now(UTC))
        self._cipher = AESGCM(derive_key(root_key, PURPOSE))

    # ----------------------------------------------------------------- transactions

    def _read(self):
        return self._pool.transaction(snapshot=True)

    @contextmanager
    def _write(self) -> Iterator[psycopg.Connection]:
        with self._pool.transaction(write=True) as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK,))
            yield connection

    def _moment(self) -> tuple[datetime, str]:
        moment = self._now().astimezone(UTC)
        return moment, moment.isoformat()

    # ----------------------------------------------------------------- sealing

    @staticmethod
    def _aad(table: str, column: str, key: str) -> bytes:
        return (
            b"pg planning " + f"{table}.{column}".encode("ascii") + b" v1\x00" + key.encode("ascii")
        )

    def _seal(self, value: object, table: str, column: str, key: str) -> bytes | None:
        if value is None:
            return None
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = _compact(value).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, self._aad(table, column, key))

    def _open(self, data: object, table: str, column: str, key: str) -> object:
        if data is None:
            return None
        data = bytes(data)
        if not _NONCE_BYTES + _TAG_BYTES < len(data) <= _MAX_SEALED_BYTES:
            raise UnreadablePlanning
        try:
            return json.loads(
                self._cipher.decrypt(
                    data[:_NONCE_BYTES], data[_NONCE_BYTES:], self._aad(table, column, key)
                )
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadablePlanning from None

    def _open_text(self, data: object, table: str, column: str, key: str) -> str | None:
        value = self._open(data, table, column, key)
        if value is not None and type(value) is not str:
            raise UnreadablePlanning
        return value

    # ----------------------------------------------------------------- nutrition profile

    def _read_profile(self, connection: psycopg.Connection) -> dict | None:
        row = connection.execute(_PROFILE).fetchone()
        if row is None:
            return None
        (
            revision, updated_at, allergens, intolerances, pattern, food_refs, groups,
            labels_enc, gap_before, gap_after, clinician_flag, sex, goal, privacy,
        ) = row
        schedule: dict[str, list[dict]] = {day_type: [] for day_type in DAY_TYPES}
        for day_type, slot, start in connection.execute(_SLOTS):
            schedule[day_type].append({"slot": slot, "time": _clock(start)})
        labels = self._open(
            labels_enc, "nutrition_profile", "meal_schedule_labels_enc", f"1:{revision}"
        )
        if labels is None:
            labels = {}
        elif not isinstance(labels, dict):
            raise UnreadablePlanning
        return {
            "allergens": list(allergens),
            "intolerances": list(intolerances),
            "pattern": pattern,
            "excluded_food_refs": list(food_refs),
            "excluded_groups": list(groups),
            "meal_schedule": schedule,
            "meal_schedule_labels": labels,
            "training_gap_before_min": gap_before,
            "training_gap_after_min": gap_after,
            "clinician_flag": clinician_flag,
            "sex_for_reference": sex,
            "goal": goal,
            "calendar_privacy": privacy,
            "revision": revision,
            "updated_at": _iso(updated_at),
        }

    def profile(self) -> dict | None:
        with self._read() as connection:
            return self._read_profile(connection)

    def save_profile(
        self, fields: dict, revision: int, review: Callable[..., list[dict]], today: date
    ) -> dict:
        """Replace the profile and re-check open plans in one transaction (N-2).

        If `review` raises, the profile and every plan stay as they were.
        """
        profile = validate_profile(fields)
        revision = reference._revision(revision)
        with self._write() as connection:
            stored = connection.execute(_PROFILE_REVISION).fetchone()
            if (stored[0] if stored else 0) != revision:
                raise RevisionConflict
            moment, stamp = self._moment()
            record = {**profile, "revision": revision + 1, "updated_at": stamp}
            labels = profile["meal_schedule_labels"] or None
            connection.execute(
                _WRITE_PROFILE,
                (
                    revision + 1,
                    moment,
                    profile["allergens"],
                    profile["intolerances"],
                    profile["pattern"],
                    profile["excluded_food_refs"],
                    profile["excluded_groups"],
                    self._seal(
                        labels,
                        "nutrition_profile",
                        "meal_schedule_labels_enc",
                        f"1:{revision + 1}",
                    ),
                    profile["training_gap_before_min"],
                    profile["training_gap_after_min"],
                    profile["clinician_flag"],
                    profile["sex_for_reference"],
                    profile["goal"],
                    profile["calendar_privacy"],
                ),
            )
            connection.execute(_CLEAR_SLOTS)
            slots = [
                (day_type, slot["slot"], time.fromisoformat(slot["time"]))
                for day_type, day in profile["meal_schedule"].items()
                for slot in day
            ]
            if slots:
                with connection.cursor() as cursor:
                    cursor.executemany(_WRITE_SLOT, slots)
            moved = self._recheck(connection, record, review, today)
        return {"profile": record, "needs_review": moved}

    def recheck_plans(self, review: Callable[..., list[dict]], today: date) -> list[dict]:
        with self._write() as connection:
            return self._recheck(connection, self._read_profile(connection), review, today)

    def _recheck(self, connection, profile, review, today: date) -> list[dict]:
        if not isinstance(today, date):
            raise InvalidPlanning("Use a valid date")
        earliest = today - timedelta(days=6)
        # The SQLite store compares ISO texts; the final filter does the same for exact parity.
        candidates = self._plans(
            connection, _PLANS_OPEN, (date(earliest.year, earliest.month, earliest.day),)
        )
        open_plans = [plan for plan in candidates if plan["week_start"] >= earliest.isoformat()]
        by_key = {(plan["plan_id"], plan["version"]): plan for plan in open_plans}
        results = review(copy.deepcopy(profile), copy.deepcopy(open_plans))
        if not isinstance(results, list):
            raise InvalidPlanning("The plan re-check returned an unexpected result")
        moved = []
        for result in results:
            if not isinstance(result, dict) or set(result) != {
                "plan_id",
                "version",
                "review_codes",
            }:
                raise InvalidPlanning("The plan re-check returned an unexpected result")
            plan = by_key.get((result["plan_id"], result["version"]))
            codes = reference._codes(
                result["review_codes"], REVIEW_CODES, "The plan re-check used an unknown code"
            )
            if plan is None or not codes or plan["state"] == "needs_review":
                raise InvalidPlanning("The plan re-check returned an unexpected result")
            plan.update(state="needs_review", review_codes=codes)
            connection.execute(
                _PLAN_REVIEW, (codes, _plan_uuid(plan["plan_id"]), plan["version"])
            )
            moved.append(
                {"plan_id": plan["plan_id"], "version": plan["version"], "review_codes": codes}
            )
        return sorted(moved, key=lambda item: (item["plan_id"], item["version"]))

    # ----------------------------------------------------------------- clinician bounds

    def _bound_payload(self, row: tuple) -> dict:
        nutrient, low, high, source, label_enc, note_enc, entered_at, revision = row
        key = f"{nutrient}:{revision}"
        return {
            "nutrient": nutrient,
            "low": _from_numeric(low),
            "high": _from_numeric(high),
            "source": source,
            "source_label": self._open_text(label_enc, "safety_bound", "source_label_enc", key),
            "note": self._open_text(note_enc, "safety_bound", "note_enc", key),
            "entered_at": _iso(entered_at),
            "revision": revision,
        }

    def bounds(self) -> list[dict]:
        with self._read() as connection:
            rows = connection.execute(_BOUNDS).fetchall()
        bounds = [self._bound_payload(row) for row in rows]
        return sorted(bounds, key=lambda bound: BOUND_NUTRIENTS.index(bound["nutrient"]))

    def set_bound(self, nutrient: str, fields: dict, revision: int) -> dict:
        bound = validate_bound(nutrient, fields)
        revision = reference._revision(revision)
        name = bound["nutrient"]
        with self._write() as connection:
            stored = connection.execute(_BOUND_REVISION, (name,)).fetchone()
            if (stored[0] if stored else 0) != revision:
                raise RevisionConflict
            moment, stamp = self._moment()
            record = {**bound, "entered_at": stamp, "revision": revision + 1}
            key = f"{name}:{revision + 1}"
            connection.execute(
                _WRITE_BOUND,
                (
                    name,
                    revision + 1,
                    moment,
                    _to_numeric(bound["low"]),
                    _to_numeric(bound["high"]),
                    bound["source"],
                    self._seal(bound["source_label"], "safety_bound", "source_label_enc", key),
                    self._seal(bound["note"], "safety_bound", "note_enc", key),
                ),
            )
        return record

    def delete_bound(self, nutrient: str, revision: int) -> bool:
        if type(nutrient) is not str or nutrient not in BOUND_NUTRIENTS:
            return False
        revision = reference._revision(revision)
        with self._write() as connection:
            stored = connection.execute(_BOUND_REVISION, (nutrient,)).fetchone()
            if stored is None:
                return False
            if stored[0] != revision:
                raise RevisionConflict
            connection.execute(_DELETE_BOUND, (nutrient,))
        return True

    # ----------------------------------------------------------------- target proposals (N2)

    def _proposal_payload(self, row: tuple) -> dict:
        proposal_id, created_at, model, prompt_version, share_id, content_enc, state, codes = row
        identifier = proposal_id.hex
        content = self._open(content_enc, "target_proposal", "content_enc", identifier)
        if not isinstance(content, dict) or set(content) != {"values", "citations"}:
            raise UnreadablePlanning
        if state == "proposed" and self._now() >= created_at + timedelta(days=PROPOSAL_DAYS):
            state = "expired"
        return {
            "proposal_id": identifier,
            "created_at": _iso(created_at),
            "model": model,
            "prompt_version": prompt_version,
            "share_id": share_id,
            "values": content["values"],
            "citations": content["citations"],
            "state": state,
            "rejection_codes": list(codes),
        }

    def _read_proposal(self, connection, proposal_id: str) -> dict | None:
        if type(proposal_id) is not str or not reference._ID.fullmatch(proposal_id):
            return None
        row = connection.execute(_PROPOSAL, (_plan_uuid(proposal_id),)).fetchone()
        return None if row is None else self._proposal_payload(row)

    def create_proposal(self, fields: dict) -> dict:
        proposal = validate_proposal(fields)
        identifier = secrets.token_hex(16)
        moment, _ = self._moment()
        row = (
            _plan_uuid(identifier),
            moment,
            proposal["model"],
            proposal["prompt_version"],
            proposal["share_id"],
            self._seal(
                {"values": proposal["values"], "citations": proposal["citations"]},
                "target_proposal",
                "content_enc",
                identifier,
            ),
            proposal["state"],
            proposal["rejection_codes"],
        )
        with self._write() as connection:
            connection.execute(_WRITE_PROPOSAL, row)
        return self._proposal_payload(row)

    def proposal(self, proposal_id: str) -> dict | None:
        with self._read() as connection:
            return self._read_proposal(connection, proposal_id)

    def proposals(self, limit: int) -> list[dict]:
        if type(limit) is not int or not PROPOSAL_PAGE[0] <= limit <= PROPOSAL_PAGE[1]:
            raise InvalidPlanning(
                f"Use a page size from {PROPOSAL_PAGE[0]} to {PROPOSAL_PAGE[1]}"
            )
        with self._read() as connection:
            rows = connection.execute(_PROPOSALS, (limit,)).fetchall()
        return [self._proposal_payload(row) for row in rows]

    def reject_proposal(self, proposal_id: str) -> dict | None:
        with self._write() as connection:
            proposal = self._read_proposal(connection, proposal_id)
            if proposal is None:
                return None
            if proposal["state"] != "proposed":
                raise InvalidPlanning("Only an open proposal can be rejected")
            proposal["state"] = "rejected"
            connection.execute(_PROPOSAL_STATE, ("rejected", _plan_uuid(proposal_id)))
        return proposal

    # ----------------------------------------------------------------- target sets

    def _target_payload(self, row: tuple) -> dict:
        version, accepted_at, origin, proposal_id, *values, limits, confirmed, note_enc = row
        return {
            "version": version,
            "accepted_at": _iso(accepted_at),
            "origin": origin,
            "proposal_id": None if proposal_id is None else proposal_id.hex,
            **{
                nutrient: _from_numeric(value)
                for nutrient, value in zip(TARGET_NUTRIENTS, values, strict=True)
            },
            "limits": list(limits),
            "clinician_confirmed": confirmed,
            "note": self._open_text(note_enc, "target_set", "note_enc", str(version)),
        }

    def targets(self) -> dict | None:
        with self._read() as connection:
            row = connection.execute(_TARGET_NEWEST).fetchone()
        return None if row is None else self._target_payload(row)

    def target_history(self) -> list[dict]:
        with self._read() as connection:
            rows = connection.execute(_TARGET_HISTORY).fetchall()
        return [self._target_payload(row) for row in rows]

    def add_targets(self, fields: dict, current_version: int) -> dict:
        targets = validate_targets(fields)
        current_version = reference._revision(current_version)
        with self._write() as connection:
            (newest,) = connection.execute(_TARGET_MAX).fetchone()
            if newest != current_version:
                raise RevisionConflict
            if targets["proposal_id"] is not None:
                proposal = self._read_proposal(connection, targets["proposal_id"])
                if proposal is None or proposal["state"] != "proposed":
                    raise InvalidPlanning("This proposal can no longer be accepted")
                connection.execute(
                    _PROPOSAL_STATE, ("accepted", _plan_uuid(targets["proposal_id"]))
                )
            version = newest + 1
            moment, stamp = self._moment()
            connection.execute(
                _WRITE_TARGET,
                (
                    version,
                    moment,
                    targets["origin"],
                    None
                    if targets["proposal_id"] is None
                    else _plan_uuid(targets["proposal_id"]),
                    *(_to_numeric(targets[nutrient]) for nutrient in TARGET_NUTRIENTS),
                    targets["limits"],
                    targets["clinician_confirmed"],
                    self._seal(targets["note"], "target_set", "note_enc", str(version)),
                ),
            )
        return {"version": version, "accepted_at": stamp, **targets}

    # ----------------------------------------------------------------- meal plans

    @staticmethod
    def _meal_key(plan_id: str, version: int, day: str, slot: str) -> str:
        return f"{plan_id}:{version}:{day}:{slot}"

    def _plans(self, connection, query: str, params: tuple) -> list[dict]:
        """Plan payloads, with their meals and item snapshots, in the query's order."""
        rows = connection.execute(query, params).fetchall()
        if not rows:
            return []
        lineages = sorted({row[0] for row in rows})
        wanted = {(row[0], row[1]) for row in rows}
        items: dict[tuple, list[dict]] = {}
        for plan_id, version, day, slot, food_ref, name, grams, nutrients in connection.execute(
            _ITEMS, (lineages,)
        ):
            if (plan_id, version) not in wanted:
                continue
            items.setdefault((plan_id, version, day, slot), []).append(
                {
                    "food_ref": food_ref,
                    "food_name": name,
                    "grams": float(grams),
                    "nutrients": {
                        nutrient: {
                            "amount": nutrients[nutrient]["amount"],
                            "state": nutrients[nutrient]["state"],
                        }
                        for nutrient in ITEM_NUTRIENTS
                    },
                }
            )
        meals: dict[tuple, list[tuple]] = {}
        for plan_id, version, day, slot, label_enc, start, basis in connection.execute(
            _MEALS, (lineages,)
        ):
            if (plan_id, version) not in wanted:
                continue
            label = self._open_text(
                label_enc,
                "meal_plan_meal",
                "label_enc",
                self._meal_key(plan_id.hex, version, day.isoformat(), slot),
            )
            meals.setdefault((plan_id, version), []).append(
                (
                    (day, start, SLOT_KEYS.index(slot)),
                    {
                        "day": day.isoformat(),
                        "slot": slot,
                        "label": label,
                        "start_local": _clock(start),
                        "timing_basis": basis,
                        "items": items.get((plan_id, version, day, slot), []),
                    },
                )
            )
        plans = []
        for (
            plan_id, version, week_start, target_version, food_build, created_by, model,
            prompt_version, share_id, solver, state, review_codes, created_at, accepted_at,
            confirmed,
        ) in rows:
            ordered = sorted(meals.get((plan_id, version), []), key=lambda pair: pair[0])
            plans.append(
                {
                    "plan_id": plan_id.hex,
                    "version": version,
                    "week_start": week_start.isoformat(),
                    "target_version": target_version,
                    "food_build": food_build,
                    "created_by": created_by,
                    "model": model,
                    "prompt_version": prompt_version,
                    "share_id": share_id,
                    "solver": solver,
                    "meals": [meal for _, meal in ordered],
                    "state": state,
                    "review_codes": list(review_codes),
                    "created_at": _iso(created_at),
                    "accepted_at": _iso(accepted_at),
                    "clinician_confirmed": confirmed,
                }
            )
        return plans

    def _lineage(self, connection, plan_id: str) -> list[dict]:
        if type(plan_id) is not str or not reference._ID.fullmatch(plan_id):
            return []
        return self._plans(connection, _LINEAGE, (_plan_uuid(plan_id),))

    def _insert_plan(self, connection, plan: dict, moment: datetime) -> None:
        identifier = _plan_uuid(plan["plan_id"])
        version = plan["version"]
        solver = plan["solver"]
        connection.execute(
            _WRITE_PLAN,
            (
                identifier,
                version,
                date.fromisoformat(plan["week_start"]),
                plan["target_version"],
                plan["food_build"],
                plan["created_by"],
                plan["model"],
                plan["prompt_version"],
                plan["share_id"],
                None if solver is None else Json(solver, dumps=_compact),
                plan["state"],
                plan["review_codes"],
                moment,
                None,
                None,
            ),
        )
        meals, items = [], []
        for meal in plan["meals"]:
            day = date.fromisoformat(meal["day"])
            key = self._meal_key(plan["plan_id"], version, meal["day"], meal["slot"])
            meals.append(
                (
                    identifier,
                    version,
                    day,
                    meal["slot"],
                    self._seal(meal["label"], "meal_plan_meal", "label_enc", key),
                    time.fromisoformat(meal["start_local"]),
                    meal["timing_basis"],
                )
            )
            for position, item in enumerate(meal["items"]):
                items.append(
                    (
                        identifier,
                        version,
                        day,
                        meal["slot"],
                        position,
                        item["food_ref"],
                        item["food_name"],
                        Decimal(repr(item["grams"])),
                        Jsonb(item["nutrients"]),
                    )
                )
        with connection.cursor() as cursor:
            if meals:
                cursor.executemany(_WRITE_MEAL, meals)
            if items:
                cursor.executemany(_WRITE_ITEM, items)

    def _new_version(self, plan_id: str, version: int, plan: dict, stamp: str) -> dict:
        return {
            "plan_id": plan_id,
            "version": version,
            **plan,
            "state": "draft",
            "review_codes": [],
            "created_at": stamp,
            "accepted_at": None,
            "clinician_confirmed": None,
        }

    def plans(self, first: date, last: date) -> list[dict]:
        if not isinstance(first, date) or not isinstance(last, date) or last < first:
            raise InvalidPlanning("Use a first date on or before the last date")
        if (last - first).days + 1 > MAX_PLAN_WINDOW_DAYS:
            raise InvalidPlanning(f"Use a window of at most {MAX_PLAN_WINDOW_DAYS} days")
        with self._read() as connection:
            return self._plans(connection, _PLANS_IN_WINDOW, (first - timedelta(days=6), last))

    def plan(self, plan_id: str, version: int | None) -> dict | None:
        with self._read() as connection:
            lineage = self._lineage(connection, plan_id)
        if not lineage:
            return None
        if version is None:
            return lineage[-1]
        return next((plan for plan in lineage if plan["version"] == version), None)

    def plan_history(self, plan_id: str) -> list[dict] | None:
        with self._read() as connection:
            return self._lineage(connection, plan_id) or None

    def create_plan(self, fields: dict) -> dict:
        checked = validate_plan(fields)
        moment, stamp = self._moment()
        plan = self._new_version(secrets.token_hex(16), 1, checked, stamp)
        with self._write() as connection:
            self._insert_plan(connection, plan, moment)
        return plan

    def revise_plan(self, plan_id: str, fields: dict, version: int) -> dict | None:
        version = reference._revision(version)
        with self._write() as connection:
            lineage = self._lineage(connection, plan_id)
            if not lineage:
                return None
            newest = lineage[-1]
            if newest["version"] != version:
                raise RevisionConflict
            checked = validate_plan(fields, date.fromisoformat(newest["week_start"]))
            moment, stamp = self._moment()
            revised = self._new_version(plan_id, version + 1, checked, stamp)
            self._insert_plan(connection, revised, moment)
        return revised

    def accept_plan(self, plan_id: str, version: int, clinician_confirmed: bool) -> dict | None:
        version = reference._revision(version)
        if type(clinician_confirmed) is not bool:
            raise InvalidPlanning("Send the clinician confirmation as true or false")
        with self._write() as connection:
            lineage = self._lineage(connection, plan_id)
            if not lineage:
                return None
            plan = lineage[-1]
            if plan["version"] != version:
                raise RevisionConflict
            if plan["state"] == "needs_review":
                raise InvalidPlanning("Edit the plan before accepting it")
            if plan["state"] != "draft":
                raise InvalidPlanning("Only a draft plan can be accepted")
            identifier = _plan_uuid(plan_id)
            connection.execute(
                _SUPERSEDE,
                {
                    "plan": identifier,
                    "version": version,
                    "week": date.fromisoformat(plan["week_start"]),
                },
            )
            moment, stamp = self._moment()
            connection.execute(_ACCEPT, (moment, clinician_confirmed, identifier, version))
            plan.update(state="accepted", accepted_at=stamp, clinician_confirmed=clinician_confirmed)
        return plan

    def acceptance_count(self, created_by: str) -> int:
        reference._choice(created_by, CREATED_BY, "Say whether the owner or the AI made the plan")
        with self._read() as connection:
            return connection.execute(_ACCEPTANCES, (created_by,)).fetchone()[0]

    # ----------------------------------------------------------------- calendar entry states

    @staticmethod
    def _calendar_payload(row: tuple) -> dict:
        uid, kind, state_sha256, cancel_until, sequence, stamped_at = row
        return {
            "uid": uid,
            "kind": kind,
            "state_sha256": state_sha256,
            "cancel_until": None if cancel_until is None else cancel_until.isoformat(),
            "sequence": sequence,
            "stamped_at": _iso(stamped_at),
        }

    def calendar_entries(self) -> list[dict]:
        with self._read() as connection:
            return [self._calendar_payload(row) for row in connection.execute(_CALENDAR)]

    def stamp_calendar(self, rendered: list[dict]) -> list[dict]:
        message = f"Send at most {MAX_CALENDAR_ENTRIES:,} calendar entries, each uid once"
        if not isinstance(rendered, list) or len(rendered) > MAX_CALENDAR_ENTRIES:
            raise InvalidPlanning(message)
        rows = [reference._calendar_row(row) for row in rendered]
        if len({row["uid"] for row in rows}) != len(rows):
            raise InvalidPlanning(message)
        moment, stamp = self._moment()
        result, writes = [], []
        with self._write() as connection:
            stored_rows = connection.execute(
                _CALENDAR_SOME, ([row["uid"] for row in rows],)
            ).fetchall()
            stored_by_uid = {row[0]: self._calendar_payload(row) for row in stored_rows}
            for row in rows:
                stored = stored_by_uid.get(row["uid"])
                if stored is not None and stored["kind"] != row["kind"]:
                    raise InvalidPlanning("A calendar uid keeps its kind")
                if stored is not None and (
                    stored["state_sha256"],
                    stored["cancel_until"],
                ) == (row["state_sha256"], row["cancel_until"]):
                    result.append(stored)
                    continue
                entry = {
                    **row,
                    "sequence": 0 if stored is None else stored["sequence"] + 1,
                    "stamped_at": stamp,
                }
                cancel = row["cancel_until"]
                writes.append(
                    (
                        row["uid"],
                        row["kind"],
                        row["state_sha256"],
                        None if cancel is None else date.fromisoformat(cancel),
                        entry["sequence"],
                        moment,
                    )
                )
                result.append(entry)
            if writes:
                with connection.cursor() as cursor:
                    cursor.executemany(_WRITE_CALENDAR, writes)
        return [
            {
                key: entry[key]
                for key in ("uid", "kind", "state_sha256", "sequence", "stamped_at", "cancel_until")
            }
            for entry in result
        ]

    def prune_calendar(self, today: date) -> int:
        if not isinstance(today, date):
            raise InvalidPlanning("Use a valid date")
        with self._write() as connection:
            return connection.execute(
                _PRUNE_CALENDAR, (date(today.year, today.month, today.day),)
            ).rowcount

    # ----------------------------------------------------------------- risk acceptance (RA-1)

    def accept_risk(self, text_version: str, text_sha256: str) -> dict:
        moment, stamp = self._moment()
        record = {
            "text_version": reference._token(
                text_version, reference._TEXT_VERSION, "Use the text version shown"
            ),
            "text_sha256": reference._token(
                text_sha256, reference._SHA256, "Use the SHA-256 of the text shown"
            ),
            "accepted_at": stamp,
        }
        if record["text_version"] is None or record["text_sha256"] is None:
            raise InvalidPlanning("Use the text version and SHA-256 of the text shown")
        with self._write() as connection:
            connection.execute(
                _WRITE_RISK, (moment, record["text_version"], record["text_sha256"])
            )
        return record

    def risk_acceptance(self, text_version: str) -> dict | None:
        if type(text_version) is not str or not reference._TEXT_VERSION.fullmatch(text_version):
            return None
        with self._read() as connection:
            row = connection.execute(_RISK, (text_version,)).fetchone()
        if row is None:
            return None
        return {"text_version": row[0], "text_sha256": row[1], "accepted_at": _iso(row[2])}

    # ----------------------------------------------------------------- the move from SQLite

    def import_all(self, export: dict, *, dry_run: bool = False) -> dict[str, int]:
        """Write the SQLite store's ``export_all()`` into empty tables (CONTAINER_PLATFORM 9.1).

        Kept as they were: the profile and bound revisions and stamps, proposal identifiers,
        stamps and stored states, target versions, plan identifiers, versions, states, review
        codes and stamps, calendar sequences and stamps, and each risk acceptance in its order.
        Each record is checked with the store's own validators, written (owner text re-sealed
        under this store's key) and read back; a read that differs from the SQLite store's
        refuses the import. With ``dry_run`` that happens in a transaction that is rolled back
        and only the counts are returned. Otherwise raises ``ValueError("records_refused")`` or
        ``ValueError("target_not_empty")``. Counts only; no exception text holds a value.
        """
        prepared, counts = self._import_rows(export)
        if dry_run:
            if not counts["refused"]:
                with self._write() as connection:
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
        with self._write() as connection:
            if connection.execute(_IMPORT_TARGET_ROWS).fetchone()[0]:
                raise ValueError("target_not_empty")
            if not self._write_import(connection, prepared):
                raise ValueError("records_refused")
        return counts

    def _import_rows(self, export: dict) -> tuple[dict[str, list], dict[str, int]]:
        checks = {
            "nutrition_profile": self._imported_profile,
            "safety_bound": self._imported_bound,
            "target_proposal": self._imported_proposal,
            "target_set": self._imported_target,
            "meal_plan": self._imported_plan,
            "calendar_entry": self._imported_calendar,
            "risk_acceptance": self._imported_risk,
        }
        counts = dict.fromkeys(_IMPORT_TABLES, 0)
        counts["refused"] = 0
        prepared: dict[str, list] = {section: [] for section in checks}
        seen: dict[str, set] = {section: set() for section in checks}
        for section, check in checks.items():
            rows = export.get(section)
            if not isinstance(rows, list):
                raise ValueError("export_invalid")  # noqa: TRY004 - a code the caller reports
            for row in rows:
                try:
                    item = check(row)
                except (InvalidPlanning, ValueError, TypeError, KeyError, AttributeError):
                    refuse(counts, section, "invalid")
                    continue
                try:
                    duplicate = item["key"] in seen[section]
                except (ValueError, TypeError, KeyError, AttributeError):
                    refuse(counts, section, "invalid")
                    continue
                if duplicate:
                    refuse(counts, section, "duplicate")
                    continue
                seen[section].add(item["key"])
                prepared[section].append(item)
                for table, number in item["counts"].items():
                    counts[table] += number
        if len(prepared["nutrition_profile"]) > 1:
            refuse(counts, "nutrition_profile", "extra_row")
        return prepared, counts

    @staticmethod
    def _imported_record(row: object, keys: set[str]) -> dict:
        record = row["record"]
        if not isinstance(record, dict) or set(record) != keys:
            raise ValueError("off contract")
        return record

    def _imported_profile(self, row: dict) -> dict:
        record = self._imported_record(row, {*reference.PROFILE_FIELDS, "revision", "updated_at"})
        fields = {field: record[field] for field in reference.PROFILE_FIELDS}
        revision = record["revision"]
        if validate_profile(fields) != fields or type(revision) is not int or revision < 1:
            raise ValueError("off contract")
        slots = sum(len(day) for day in fields["meal_schedule"].values())
        return {
            "key": 1,
            "record": record,
            "moment": _imported_moment(record["updated_at"]),
            "counts": {"nutrition_profile": 1, "nutrition_meal_slot": slots},
        }

    def _imported_bound(self, row: dict) -> dict:
        record = self._imported_record(
            row,
            {"nutrient", "low", "high", "source", "source_label", "note", "entered_at",
             "revision"},
        )  # fmt: skip
        nutrient = row["nutrient"]
        bound = validate_bound(nutrient, {field: record[field] for field in reference.BOUND_FIELDS})
        revision = record["revision"]
        if (
            any(bound[field] != record[field] for field in bound)
            or type(revision) is not int
            or revision < 1
        ):
            raise ValueError("off contract")
        return {
            "key": nutrient,
            "record": record,
            "moment": _imported_moment(record["entered_at"]),
            "counts": {"safety_bound": 1},
        }

    def _imported_proposal(self, row: dict) -> dict:
        identifier = row["id"]
        if type(identifier) is not str or not reference._ID.fullmatch(identifier):
            raise ValueError("off contract")
        record = self._imported_record(row, {"created_at", *reference.PROPOSAL_FIELDS})
        fields = {field: record[field] for field in reference.PROPOSAL_FIELDS}
        state = fields["state"]
        if state not in reference.PROPOSAL_STATES or state == "expired":
            raise ValueError("off contract")
        # A proposal is created proposed or invalid; accepting or rejecting changes the state.
        probe = {**fields, "state": "proposed" if state in {"accepted", "rejected"} else state}
        if validate_proposal(probe) != probe:
            raise ValueError("off contract")
        return {
            "key": identifier,
            "record": record,
            "moment": _imported_moment(record["created_at"]),
            "counts": {"target_proposal": 1},
        }

    def _imported_target(self, row: dict) -> dict:
        version = row["version"]
        if type(version) is not int or version < 1:
            raise ValueError("off contract")
        record = self._imported_record(row, {"accepted_at", *reference.TARGET_FIELDS})
        fields = {field: record[field] for field in reference.TARGET_FIELDS}
        if validate_targets(fields) != fields:
            raise ValueError("off contract")
        return {
            "key": version,
            "record": record,
            "moment": _imported_moment(record["accepted_at"]),
            "counts": {"target_set": 1},
        }

    def _imported_plan(self, row: dict) -> dict:
        plan_id, version = row["plan_id"], row["version"]
        if type(plan_id) is not str or not reference._ID.fullmatch(plan_id):
            raise ValueError("off contract")
        if type(version) is not int or version < 1:
            raise ValueError("off contract")
        record = self._imported_record(
            row,
            {*reference.PLAN_FIELDS, "state", "review_codes", "created_at", "accepted_at",
             "clinician_confirmed"},
        )  # fmt: skip
        fields = {field: record[field] for field in reference.PLAN_FIELDS}
        codes = record["review_codes"]
        confirmed = record["clinician_confirmed"]
        if (
            validate_plan(fields) != fields
            or record["state"] not in reference.PLAN_STATES
            or reference._codes(codes, REVIEW_CODES, "off contract") != codes
            or (confirmed is not None and type(confirmed) is not bool)
        ):
            raise ValueError("off contract")
        accepted = record["accepted_at"]
        meals = fields["meals"]
        return {
            "key": (plan_id, version),
            "record": record,
            "moment": _imported_moment(record["created_at"]),
            "accepted": None if accepted is None else _imported_moment(accepted),
            "counts": {
                "meal_plan": 1,
                "meal_plan_meal": len(meals),
                "meal_plan_item": sum(len(meal["items"]) for meal in meals),
            },
        }

    def _imported_calendar(self, row: dict) -> dict:
        uid = row["uid"]
        record = self._imported_record(
            row, {"kind", "state_sha256", "cancel_until", "sequence", "stamped_at"}
        )
        fields = {
            "uid": uid,
            **{key: record[key] for key in ("kind", "state_sha256", "cancel_until")},
        }
        sequence = record["sequence"]
        if reference._calendar_row(fields) != fields or type(sequence) is not int or sequence < 0:
            raise ValueError("off contract")
        return {
            "key": uid,
            "record": record,
            "moment": _imported_moment(record["stamped_at"]),
            "counts": {"calendar_entry": 1},
        }

    def _imported_risk(self, row: dict) -> dict:
        identifier = row["id"]
        if type(identifier) is not int or identifier < 1:
            raise ValueError("off contract")
        record = self._imported_record(row, {"text_version", "text_sha256", "accepted_at"})
        version = reference._token(record["text_version"], reference._TEXT_VERSION, "off contract")
        sha256 = reference._token(record["text_sha256"], reference._SHA256, "off contract")
        if version is None or sha256 is None:
            raise ValueError("off contract")
        return {
            "key": identifier,
            "record": record,
            "moment": _imported_moment(record["accepted_at"]),
            "counts": {"risk_acceptance": 1},
        }

    def _write_import(self, connection: psycopg.Connection, prepared: dict[str, list]) -> bool:
        """Insert the prepared rows in key order and say whether every read equals SQLite's."""
        for item in prepared["nutrition_profile"]:
            record, revision = item["record"], item["record"]["revision"]
            labels = record["meal_schedule_labels"] or None
            connection.execute(
                _WRITE_PROFILE,
                (
                    revision,
                    item["moment"],
                    record["allergens"],
                    record["intolerances"],
                    record["pattern"],
                    record["excluded_food_refs"],
                    record["excluded_groups"],
                    self._seal(
                        labels, "nutrition_profile", "meal_schedule_labels_enc", f"1:{revision}"
                    ),
                    record["training_gap_before_min"],
                    record["training_gap_after_min"],
                    record["clinician_flag"],
                    record["sex_for_reference"],
                    record["goal"],
                    record["calendar_privacy"],
                ),
            )
            slots = [
                (day_type, slot["slot"], time.fromisoformat(slot["time"]))
                for day_type, day in record["meal_schedule"].items()
                for slot in day
            ]
            if slots:
                with connection.cursor() as cursor:
                    cursor.executemany(_WRITE_SLOT, slots)
        for item in prepared["safety_bound"]:
            record = item["record"]
            key = f"{record['nutrient']}:{record['revision']}"
            connection.execute(
                _WRITE_BOUND,
                (
                    record["nutrient"],
                    record["revision"],
                    item["moment"],
                    _to_numeric(record["low"]),
                    _to_numeric(record["high"]),
                    record["source"],
                    self._seal(record["source_label"], "safety_bound", "source_label_enc", key),
                    self._seal(record["note"], "safety_bound", "note_enc", key),
                ),
            )
        for item in prepared["target_proposal"]:
            record, identifier = item["record"], item["key"]
            connection.execute(
                _WRITE_PROPOSAL,
                (
                    _plan_uuid(identifier),
                    item["moment"],
                    record["model"],
                    record["prompt_version"],
                    record["share_id"],
                    self._seal(
                        {"values": record["values"], "citations": record["citations"]},
                        "target_proposal",
                        "content_enc",
                        identifier,
                    ),
                    record["state"],
                    record["rejection_codes"],
                ),
            )
        for item in sorted(prepared["target_set"], key=lambda item: item["key"]):
            record, version = item["record"], item["key"]
            proposal = record["proposal_id"]
            connection.execute(
                _WRITE_TARGET,
                (
                    version,
                    item["moment"],
                    record["origin"],
                    None if proposal is None else _plan_uuid(proposal),
                    *(_to_numeric(record[nutrient]) for nutrient in TARGET_NUTRIENTS),
                    record["limits"],
                    record["clinician_confirmed"],
                    self._seal(record["note"], "target_set", "note_enc", str(version)),
                ),
            )
        for item in prepared["meal_plan"]:
            plan_id, version = item["key"]
            plan = {"plan_id": plan_id, "version": version, **item["record"]}
            # Written as a draft, then given its stored state in one update, so the state checks
            # (meal_plan_acceptance_check, meal_plan_review_state_check) see the final row.
            self._insert_plan(connection, {**plan, "state": "draft", "review_codes": []},
                              item["moment"])  # fmt: skip
            connection.execute(
                _IMPORT_PLAN_STATE,
                (
                    plan["state"],
                    plan["review_codes"],
                    item["accepted"],
                    plan["clinician_confirmed"],
                    _plan_uuid(plan_id),
                    version,
                ),
            )
        calendar = [
            (
                item["key"],
                item["record"]["kind"],
                item["record"]["state_sha256"],
                None
                if item["record"]["cancel_until"] is None
                else date.fromisoformat(item["record"]["cancel_until"]),
                item["record"]["sequence"],
                item["moment"],
            )
            for item in prepared["calendar_entry"]
        ]
        if calendar:
            with connection.cursor() as cursor:
                cursor.executemany(_WRITE_CALENDAR, calendar)
        for item in sorted(prepared["risk_acceptance"], key=lambda item: item["key"]):
            record = item["record"]
            connection.execute(
                _WRITE_RISK, (item["moment"], record["text_version"], record["text_sha256"])
            )
        try:
            return self._import_reads(connection) == self._import_expected(prepared)
        except UnreadablePlanning:
            return False

    def _import_reads(self, connection: psycopg.Connection) -> dict:
        return {
            "nutrition_profile": self._read_profile(connection),
            "safety_bound": {
                row[0]: self._bound_payload(row) for row in connection.execute(_BOUNDS)
            },
            "target_proposal": {
                row[0].hex: self._proposal_payload(row)
                for row in connection.execute(_PROPOSAL_COLUMNS)
            },
            "target_set": [
                self._target_payload(row) for row in connection.execute(_TARGET_HISTORY)
            ],
            "meal_plan": {
                (plan["plan_id"], plan["version"]): plan
                for plan in self._plans(connection, _PLAN_COLUMNS + _PLAN_ORDER, ())
            },
            "calendar_entry": {
                row[0]: self._calendar_payload(row) for row in connection.execute(_CALENDAR)
            },
            "risk_acceptance": [
                {"text_version": version, "text_sha256": sha256, "accepted_at": _iso(moment)}
                for version, sha256, moment in connection.execute(_IMPORTED_RISKS)
            ],
        }

    def _import_expected(self, prepared: dict[str, list]) -> dict:
        """What the SQLite store reads for the same rows, under this store's clock."""
        proposals = {}
        for item in prepared["target_proposal"]:
            record = item["record"]
            state = record["state"]
            if state == "proposed" and self._now() >= item["moment"] + timedelta(
                days=PROPOSAL_DAYS
            ):
                state = "expired"
            proposals[item["key"]] = {"proposal_id": item["key"], **record, "state": state}
        profiles = prepared["nutrition_profile"]
        return {
            "nutrition_profile": profiles[0]["record"] if profiles else None,
            "safety_bound": {item["key"]: item["record"] for item in prepared["safety_bound"]},
            "target_proposal": proposals,
            "target_set": [
                {"version": item["key"], **item["record"]}
                for item in sorted(prepared["target_set"], key=lambda item: item["key"])
            ],
            "meal_plan": {
                item["key"]: {
                    "plan_id": item["key"][0],
                    "version": item["key"][1],
                    **item["record"],
                }
                for item in prepared["meal_plan"]
            },
            "calendar_entry": {
                item["key"]: {"uid": item["key"], **item["record"]}
                for item in prepared["calendar_entry"]
            },
            "risk_acceptance": [
                item["record"]
                for item in sorted(prepared["risk_acceptance"], key=lambda item: item["key"])
            ],
        }


def _imported_moment(value: object) -> datetime:
    """A stored ``datetime.now(UTC).isoformat()`` text, refused unless it reads back the same."""
    if type(value) is not str:
        raise ValueError("off contract")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or _iso(moment) != value:
        raise ValueError("off contract")
    return moment


# The move from SQLite (import_all): maintenance.RESET_SCOPES["planning"].
_IMPORT_TABLES = (
    "nutrition_profile",
    "nutrition_meal_slot",
    "safety_bound",
    "target_proposal",
    "target_set",
    "meal_plan",
    "meal_plan_meal",
    "meal_plan_item",
    "calendar_entry",
    "risk_acceptance",
)
_IMPORT_TARGET_ROWS = (
    "SELECT EXISTS (SELECT 1 FROM health.nutrition_profile)"
    " OR EXISTS (SELECT 1 FROM health.nutrition_meal_slot)"
    " OR EXISTS (SELECT 1 FROM health.safety_bound)"
    " OR EXISTS (SELECT 1 FROM health.target_proposal)"
    " OR EXISTS (SELECT 1 FROM health.target_set)"
    " OR EXISTS (SELECT 1 FROM health.meal_plan)"
    " OR EXISTS (SELECT 1 FROM health.meal_plan_meal)"
    " OR EXISTS (SELECT 1 FROM health.meal_plan_item)"
    " OR EXISTS (SELECT 1 FROM health.calendar_entry)"
    " OR EXISTS (SELECT 1 FROM health.risk_acceptance)"
)
_IMPORT_PLAN_STATE = (
    "UPDATE health.meal_plan SET state = %s, review_codes = %s::text[], accepted_at = %s,"
    " clinician_confirmed = %s WHERE plan_id = %s AND version = %s"
)
_IMPORTED_RISKS = (
    "SELECT text_version, text_sha256, accepted_at FROM health.risk_acceptance"
    " ORDER BY acceptance_id"
)
