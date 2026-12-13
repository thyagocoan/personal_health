"""Contracts for the PostgreSQL companion stores (ADR-015, LOCAL_STORAGE.md 4.1, 4.2, 9.1 M1).

Two things live here:

* The storage errors every PostgreSQL code path raises instead of a ``psycopg.Error``. They carry
  the SQLSTATE and the constraint name only. The driver's message, detail, hint, statement and
  parameters can hold health values, so they are never copied, logged or chained: mapped errors
  are raised ``from None`` and :func:`map_error` reads nothing but ``sqlstate`` and
  ``diag.constraint_name``.
* The public methods of the three stores as :class:`typing.Protocol` classes. The SQLite stores
  and their PostgreSQL replacements must both satisfy them (section 4.2).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------- reason codes

#: The database cannot be reached yet (Docker or the container is still starting, the
#: connection dropped, or the server is shutting down).
STARTING = "starting"
#: The database is not migrated yet (no ``health`` schema or tables), migrations are pending,
#: or the schema has drifted from the migration files (``migrate.verify`` 2 or 3).
SCHEMA_BEHIND = "schema_behind"
#: ``key_check`` does not decrypt with the profile's ``store-key``.
KEY_MISMATCH = "key_mismatch"
#: A migrated database with no identity row, another ``data_class`` (``migrate.verify`` 4), or
#: a different instance than this process first saw.
WRONG_DATABASE = "wrong_database"

#: The allowlisted values of the additive ``storage`` field in a 503 body (section 1.4, I5).
#: A store that could not be opened at start-up (local_sync.UnavailableStore). It is not
#: retried until the dashboard restarts.
UNAVAILABLE = "unavailable"
UNAVAILABLE_REASONS = frozenset(
    {STARTING, SCHEMA_BEHIND, KEY_MISMATCH, WRONG_DATABASE, UNAVAILABLE}
)

UNAVAILABLE_DETAIL = "Local storage unavailable"
#: Seconds a client should wait before retrying after a 503.
RETRY_AFTER_SECONDS = 5

_SQLSTATE = re.compile(r"[0-9A-Z]{5}")
_CONSTRAINT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")

# SQLSTATEs that mean "the server is there but not usable right now".
_UNAVAILABLE_STATES = {
    "57P01": STARTING,  # admin_shutdown
    "57P02": STARTING,  # crash_shutdown
    "57P03": STARTING,  # cannot_connect_now (still starting up or in recovery)
    "53300": STARTING,  # too_many_connections
    "3D000": WRONG_DATABASE,  # invalid_catalog_name: the database does not exist
    "3F000": SCHEMA_BEHIND,  # invalid_schema_name
    "42P01": SCHEMA_BEHIND,  # undefined_table
    "42703": SCHEMA_BEHIND,  # undefined_column
    "42883": SCHEMA_BEHIND,  # undefined_function
}


# --------------------------------------------------------------------------- errors


class LocalStorageError(Exception):
    """Base class. Its text never includes a value from the database or the request."""

    status_code = 500
    summary = "Local storage error"

    def __init__(self, sqlstate: str | None = None, constraint: str | None = None):
        self.sqlstate = sqlstate if sqlstate and _SQLSTATE.fullmatch(sqlstate) else None
        self.constraint = constraint if constraint and _CONSTRAINT.fullmatch(constraint) else None
        super().__init__(self._text())

    def _text(self) -> str:
        parts = [f"SQLSTATE {self.sqlstate}" if self.sqlstate else None]
        if self.constraint:
            parts.append(f"constraint {self.constraint}")
        detail = ", ".join(part for part in parts if part)
        return f"{self.summary} ({detail})" if detail else self.summary

    def public_body(self) -> dict:
        """The HTTP body for this error: generic text and the SQLSTATE only (M1)."""
        body: dict[str, Any] = {"detail": self.summary}
        if self.sqlstate:
            body["sqlstate"] = self.sqlstate
        return body


class LocalStorageUnavailable(LocalStorageError):
    """Connection, pool-timeout or verification failure. Maps to the 503 of section 1.4."""

    status_code = 503
    summary = UNAVAILABLE_DETAIL

    def __init__(self, reason: str = STARTING, sqlstate: str | None = None):
        if reason not in UNAVAILABLE_REASONS:
            raise ValueError(f"unknown storage reason {reason!r}")
        self.reason = reason
        super().__init__(sqlstate)

    def _text(self) -> str:
        suffix = f", SQLSTATE {self.sqlstate}" if self.sqlstate else ""
        return f"{self.summary} ({self.reason}{suffix})"

    def public_body(self) -> dict:
        # The existing `detail` text is unchanged; `storage` is the additive field.
        return {"detail": self.summary, "storage": self.reason}

    def headers(self) -> dict[str, str]:
        """``Retry-After`` while the database is starting only (LOCAL_STORAGE.md 1.4). The other
        reasons need the owner to act, so a client is not told when to retry."""
        return {"Retry-After": str(RETRY_AFTER_SECONDS)} if self.reason == STARTING else {}


class StorageRejected(LocalStorageError):
    """The database refused the data: SQLSTATE class 22 (data exception) or 23 (integrity).

    Retrying the same input fails the same way, so the upload spool quarantines it (M2).
    """

    summary = "Local storage rejected the data"


class StorageFailure(LocalStorageError):
    """Any other database error (timeouts, serialization failures, defects). May succeed later."""

    summary = "Local storage error"


def map_error(error: BaseException) -> LocalStorageError:
    """Translate a ``psycopg.Error`` (or a pool error) into a storage error.

    Only ``sqlstate`` and ``diag.constraint_name`` are read. Raise the result ``from None`` so the
    original exception, whose text may hold values, is not chained into tracebacks or logs.
    """
    if isinstance(error, LocalStorageError):
        return error
    sqlstate = getattr(error, "sqlstate", None)
    sqlstate = sqlstate if isinstance(sqlstate, str) else None
    constraint = None
    diag = getattr(error, "diag", None)
    if diag is not None and sqlstate is not None:
        try:
            constraint = diag.constraint_name
        except Exception:  # noqa: BLE001 - a broken diag must not hide the mapped error
            constraint = None
    if sqlstate in _UNAVAILABLE_STATES:
        return LocalStorageUnavailable(_UNAVAILABLE_STATES[sqlstate], sqlstate)
    if sqlstate is None or sqlstate.startswith("08"):
        # No SQLSTATE: libpq failed to connect, the connection dropped, the pool timed out or
        # was closed. Class 08 is a connection exception reported by the server.
        if _is_instance(error, "OperationalError", "InterfaceError"):
            return LocalStorageUnavailable(STARTING, sqlstate)
        if _is_instance(error, "DataError"):
            # Refused by the driver before it reached the server, for example a NUL character
            # in text. The same input fails the same way every time.
            return StorageRejected(sqlstate)
        return StorageFailure(sqlstate)
    if sqlstate[:2] in {"22", "23"}:
        return StorageRejected(sqlstate, constraint)
    return StorageFailure(sqlstate, constraint)


def _is_instance(error: BaseException, *names: str) -> bool:
    try:
        import psycopg
    except ImportError:  # pragma: no cover - psycopg is a pinned dependency
        return False
    return isinstance(error, tuple(getattr(psycopg, name) for name in names))


# --------------------------------------------------------------------------- store protocols


@runtime_checkable
class SyncStoreContract(Protocol):
    def initialize(self, *, verify_key: bool = False) -> None: ...

    def save(self, provider: str, records: list[dict], *, daily_totals: bool = False) -> dict: ...

    def mark_daily_totals(self, records: list[dict], *, dry_run: bool = False) -> int: ...

    def export_details(self, section: str) -> Iterator[bytes]: ...

    def status(
        self,
        timezone: ZoneInfo | None = None,
        day: date | None = None,
        *,
        require_interval_consistency: bool = False,
        include_metric_trend: bool = False,
        now: datetime | None = None,
    ) -> dict: ...

    # HEALTH_PAGE_AND_CHAT.md 2.3 (HEALTH-01): one row per local day, first to last inclusive,
    # at most 400 days, otherwise ValueError. Keys: day, steps, active_energy_kcal,
    # exercise_minutes, distance_km, basal_energy_kcal, sleep_hours (None when not recorded),
    # workout_count (int).
    def daily_history(self, timezone: ZoneInfo, first: date, last: date) -> list[dict]: ...

    # HEALTH_RECORD_EXTENSIONS.md 4.4 and 9.3 (EXT-02; SQLite in EXT-05, PostgreSQL in EXT-06).
    # At most 366 days; ValueError for an unknown family or window.
    def metric_history(self, family: str, timezone: ZoneInfo, first: date, last: date) -> dict: ...

    # Names, unit labels and counts only (4.4 "Units diagnostics").
    def metric_units(self) -> dict: ...

    # A dry run unless `apply` is true; returns counts only (4.5).
    def backfill_derived_metrics(self, *, apply: bool = False) -> dict: ...


@runtime_checkable
class ClinicalStoreContract(Protocol):
    """Read on 11 December 2026 while the cross-check and egress methods were in flight."""

    def save_entry(self, fields: dict, content: bytes | None = None) -> dict: ...

    def find_document(self, fields: dict, content: bytes) -> dict | None: ...

    def capture_document(self, fields: dict, content: bytes) -> tuple[dict, bool]: ...

    def refresh_reviews(self, inspect: Callable[..., dict] | None = None) -> Counter: ...

    def status(self) -> dict: ...

    def review(self, identifier: str) -> dict | None: ...

    def update_document(
        self, identifier: str, category: str, document_date: str | None
    ) -> dict | None: ...

    def save_review(self, identifier: str, candidates: list[dict], result_date: str) -> int: ...

    def results(self) -> list[dict]: ...

    # Not in section 4.2's list, but GET /v1/clinical/panels calls it (STORAGE-07).
    def panels(self) -> dict: ...

    def record_crosscheck(
        self,
        identifier: str,
        record: dict,
        result_date: str | None,
        model_drafts: list[dict] | None = None,
    ) -> dict | None: ...

    def crosscheck_queue(self, *, force: bool = False) -> list[str]: ...

    def log_egress(self, fields: dict) -> str: ...

    def finish_egress(self, identifier: str, fields: dict) -> None: ...

    def egress(self) -> list[dict]: ...

    def add_followup(self, fields: dict) -> dict: ...

    def update_followup(
        self, identifier: str, status: str | None = None, *, override: object = ...
    ) -> dict | None: ...

    def delete_followup(self, identifier: str) -> bool | None: ...

    def document(self, identifier: str) -> tuple[dict, bytes] | None: ...

    def delete_entry(self, identifier: str, *, document: bool) -> bool: ...

    def save_reminder(self, fields: dict) -> dict: ...

    def delete_reminder(self) -> None: ...

    def calendar(self) -> str | None: ...

    # NUTRITION_AND_CALENDAR.md 6.4 (CAL-01): the entries `calendar` writes, as data, stamped
    # the same way: {"reminder": None | {"uid", "next_date", "interval_days", "sequence",
    # "timestamp"}, "tests": [{"uid", "exam_key", "start", "every", "unit", "anchor_day",
    # "source", "cancelled", "sequence", "timestamp"}], "dates": [{"exam_key", "date"}]}
    # (`personal_clinical.calendar_data`). PANEL_EXAM_PLANNING.md 6.2 and 7 (EXAMS-05): `tests`
    # follow the precedence of 3.2 (exam plan, owner interval on the newest request, printed
    # interval), and `dates` (additive) lists the typed dates not used up, by exam key.
    def calendar_events(self) -> dict: ...

    # PANEL_EXAM_PLANNING.md 6.1 and 6.2 (EXAMS-05). Plans by exam key, in key order, each
    # {"mode", "every", "unit", "interval_source", "target_date", "set_on", "evidence"}
    # (`personal_clinical.EXAM_PLAN_FIELDS`, unused fields None, dates as YYYY-MM-DD).
    def exam_plans(self) -> dict[str, dict]: ...

    # Validates (catalogue key, shape, limits, evidence keys, choice within the mention) and
    # upserts; `personal_clinical.ClinicalRecordRejected` (422, also a ValueError) otherwise,
    # with nothing written. Returns the saved plan in the `exam_plans` shape.
    def save_exam_plan(self, exam_key: str, plan: dict) -> dict: ...

    # False when there was no plan for the exam.
    def delete_exam_plan(self, exam_key: str) -> bool: ...


@runtime_checkable
class ProfileStoreContract(Protocol):
    def get(self) -> dict | None: ...

    def save(self, fields: dict) -> dict | None: ...

    # HEALTH_RECORD_EXTENSIONS.md 7.1 and 9.3 (EXT-02; SQLite in EXT-14, PostgreSQL in EXT-15).
    # [{"saved_at", "plan", "seeded"}], oldest first.
    def plan_revisions(self) -> list[dict]: ...


# --------------------------------------------------------------------------- extension stores
# HEALTH_RECORD_EXTENSIONS.md 3.3, 5.2 and 9.3 (EXT-02). SQLite classes in `api.medicines` and
# `api.journal` (EXT-10, EXT-12); PostgreSQL classes in `api.localdb.medicine_store` and
# `api.localdb.journal_store` (EXT-11, EXT-13).
#
# Shared rules for both protocols:
# * Identifiers (`medicine_id`, `dose_id`, `entry_id`) are 32 lowercase hexadecimal characters
#   (a UUID without hyphens), on both backends.
# * `fields` is the request body after the router's checks; the store validates it again and
#   raises ValueError (a 422 at the route) with a fixed message that never echoes the input.
# * A method that names an entry returns None (or False for a delete) when it does not exist.
# * `revision` is the revision the caller last read. A different stored revision raises
#   `RevisionConflict` (409) and changes nothing.
# * Payload shapes are those of the design sections named on each method.


class RevisionConflict(Exception):
    """The stored revision differs from the one the caller sent (HTTP 409).

    Its text is fixed and never includes an identifier, a value or either revision.
    """

    def __init__(self) -> None:
        super().__init__("The entry was changed elsewhere. Reload it and try again.")


@runtime_checkable
class MedicineStoreContract(Protocol):
    # 3.3 `GET /v1/medicines`: every entry with `dated` computed against `today`, sorted
    # current, starts later, stopped, no dates, then name. The router applies `include`.
    def list(self, today: date) -> list[dict]: ...

    def get(self, medicine_id: str) -> dict | None: ...

    # 201 body: the stored entry with `id` and `revision` 1.
    def create(self, fields: dict) -> dict: ...

    def replace(self, medicine_id: str, fields: dict, revision: int) -> dict | None: ...

    # Deletes the entry's doses too.
    def delete(self, medicine_id: str, revision: int) -> bool: ...

    # {"doses": [{"id", "taken_on", "time", "amount_text", "note"}], "next_before"}, newest
    # first; `before` is the previous page's `next_before` or None; `limit` 1 to 200.
    def doses(self, medicine_id: str, before: str | None, limit: int) -> dict | None: ...

    def add_dose(self, medicine_id: str, fields: dict) -> dict | None: ...

    def replace_dose(self, medicine_id: str, dose_id: str, fields: dict) -> dict | None: ...

    def delete_dose(self, medicine_id: str, dose_id: str) -> bool: ...

    # 3.3 lane payload: {"medicines": [...], "limited"}; window at most 3,660 days, otherwise
    # ValueError. No amount, schedule or notes.
    def lane(self, first: date, last: date) -> dict: ...

    # 3.6: the listed names for the server-side pre-send check, never sent anywhere.
    def terms(self) -> frozenset[str]: ...

    # 3.6: {"current": int, "any_current": bool}. Counts only, never names.
    def listed_summary(self, today: date) -> dict: ...


@runtime_checkable
class JournalStoreContract(Protocol):
    # 5.2: {"entries": [{"id", "revision", "entry_date", "time", "text", "tags", "updated_at"}],
    # "next_before"}, newest first; window at most 3,660 days, otherwise ValueError; `tag` is
    # matched case-folded; `limit` 1 to 100.
    def list(
        self, first: date, last: date, tag: str | None, before: str | None, limit: int
    ) -> dict: ...

    def create(self, fields: dict) -> dict: ...

    def replace(self, entry_id: str, fields: dict, revision: int) -> dict | None: ...

    def delete(self, entry_id: str, revision: int) -> bool: ...

    # [{"tag", "count"}]: the owner's own tags, shown as first typed.
    def tags(self) -> list[dict]: ...

    # 10 (EXT-25), the Health page inventory: {"entries": int, "newest_date": "YYYY-MM-DD" |
    # None}. A count and one date only, never text or tags.
    def summary(self) -> dict: ...


# --------------------------------------------------------------------------- planning store
# NUTRITION_AND_CALENDAR.md 3 (NUT-04). SQLite class `api.planning_store.PlanningStore`;
# PostgreSQL class in `api.localdb.planning_store` (NUT-05), with the same payloads.
#
# Rules for both backends:
# * Closed sets (allergens, intolerances, pattern, slot keys, states, review codes, nutrients)
#   are the constants of `api.planning_store`. Owner-typed text (slot labels, meal labels,
#   bound source labels, notes) is sealed on SQLite and `*_enc` on PostgreSQL (L7).
# * `fields` is re-validated by the store; a broken rule raises ValueError with a fixed message
#   that never echoes the input (422 at the route).
# * `revision` (profile, bound), `current_version` (targets) and `version` (plans) are what the
#   caller last read, 0 when it read nothing. A different stored value raises
#   `RevisionConflict` (409) and changes nothing.
# * `target_set` and `risk_acceptance` are insert-only: no method updates or deletes them.
# * `review` is the pure N-2 re-check (NUT-06): `review(profile, plans)` receives the profile
#   (None when there is none) and the draft and accepted plans of the current and future weeks,
#   and returns [{"plan_id", "version", "review_codes"}] for the failing ones. It runs inside
#   the write transaction: if it raises, nothing changes and the error propagates (503).


@runtime_checkable
class PlanningStoreContract(Protocol):
    # 3 `nutrition_profile`: the singleton with `revision` and `updated_at`, or None.
    def profile(self) -> dict | None: ...

    # Full replacement, then the N-2 re-check in the same transaction:
    # {"profile": {...}, "needs_review": [{"plan_id", "version", "review_codes"}]}.
    def save_profile(
        self, fields: dict, revision: int, review: Callable[..., list[dict]], today: date
    ) -> dict: ...

    # The N-2 re-check alone (a new food build or allergen map); returns the plans moved.
    def recheck_plans(self, review: Callable[..., list[dict]], today: date) -> list[dict]: ...

    # 3 `safety_bound`: the owner's clinician bounds, one per nutrient, in NUTRIENT order:
    # [{"nutrient", "low", "high", "source", "source_label", "note", "entered_at", "revision"}].
    def bounds(self) -> list[dict]: ...

    def set_bound(self, nutrient: str, fields: dict, revision: int) -> dict: ...

    def delete_bound(self, nutrient: str, revision: int) -> bool: ...

    # 3 `target_proposal` (N2). `state` reads `expired` once 7 days old and still open.
    def create_proposal(self, fields: dict) -> dict: ...

    def proposal(self, proposal_id: str) -> dict | None: ...

    # Newest first; `limit` 1 to 100.
    def proposals(self, limit: int) -> list[dict]: ...

    def reject_proposal(self, proposal_id: str) -> dict | None: ...

    # 3 `target_set`: the newest version, or None; history oldest first.
    def targets(self) -> dict | None: ...

    def target_history(self) -> list[dict]: ...

    # Appends version `current_version + 1`. A cited proposal must be open, and is marked
    # `accepted` in the same transaction.
    def add_targets(self, fields: dict, current_version: int) -> dict: ...

    # 3 `meal_plan` with `meals` and their item snapshots. Every version of every plan whose
    # week overlaps [first, last] (at most 400 days), by week, plan and version.
    def plans(self, first: date, last: date) -> list[dict]: ...

    # `version` None reads the newest version of the lineage.
    def plan(self, plan_id: str, version: int | None) -> dict | None: ...

    # Every version of one lineage, oldest first, or None.
    def plan_history(self, plan_id: str) -> list[dict] | None: ...

    # A new lineage at version 1, state `draft`.
    def create_plan(self, fields: dict) -> dict: ...

    # A new `draft` version from the newest one (5.4); a `needs_review` plan is edited this way.
    def revise_plan(self, plan_id: str, fields: dict, version: int) -> dict | None: ...

    # Only the newest version, and only a `draft`. Every other accepted or `needs_review`
    # version for the same week becomes `superseded`.
    def accept_plan(self, plan_id: str, version: int, clinician_confirmed: bool) -> dict | None: ...

    # How many plan versions made by `created_by` (`owner` or `ai`) were ever accepted (N-4).
    def acceptance_count(self, created_by: str) -> int: ...

    # 3 `calendar_entry` and 6.3: [{"uid", "kind", "state_sha256", "sequence", "stamped_at",
    # "cancel_until"}] by uid.
    def calendar_entries(self) -> list[dict]: ...

    # `rendered` is [{"uid", "kind", "state_sha256", "cancel_until"}]. A new uid starts at
    # sequence 0; a changed hash or `cancel_until` adds 1 and stamps now. Returns the stored
    # entries in input order. Uids not given are left alone.
    def stamp_calendar(self, rendered: list[dict]) -> list[dict]: ...

    # Deletes entries whose `cancel_until` is before `today`; returns how many.
    def prune_calendar(self, today: date) -> int: ...

    # 3 `risk_acceptance` (RA-1): insert-only.
    def accept_risk(self, text_version: str, text_sha256: str) -> dict: ...

    # The newest acceptance of `text_version`: {"text_version", "text_sha256", "accepted_at"}.
    def risk_acceptance(self, text_version: str) -> dict | None: ...


# --------------------------------------------------------------------------- Ask me (ADR-022)
# ASK_ME.md 4.4, 7.1-7.5 and 8.1 (ASKME-04). Ask me runs on PostgreSQL only (503
# `askme_requires_postgresql` on SQLite), so neither protocol is in STORE_CONTRACTS, which
# pairs every protocol with a SQLite store.


@runtime_checkable
class SourceLabelsContract(Protocol):
    """The Apple Health identifier source of 4.4 (`api.localdb.sync_store.SyncStore`).

    Kept apart from `SyncStoreContract` because the SQLite `api.sync_store.SyncStore` has no
    such method and Ask me never runs over it.
    """

    # Every device and source name recorded with Apple Health data, as stored. An empty set
    # means none is recorded; a store that cannot be read raises (a LocalStorageError), never
    # an empty set, so "none recorded" and "could not read" stay apart (M2).
    def source_labels(self) -> frozenset[str]: ...


@runtime_checkable
class AskMeStoreContract(Protocol):
    """`api.localdb.askme_store.AskMeStore`. Shapes, errors and rules are in that module.

    IDs are lowercase hyphenated UUID text; times are ISO text in UTC. Revisions are what the
    caller last read; a different stored one raises `RevisionConflict` and changes nothing.
    """

    # 8.1 list: {"conversations": [{id, title, own_data, created_at, updated_at, turn_count,
    # revision, readable}], "next_before"}, `updated_at DESC, conversation_id ASC`.
    def list_conversations(self, before: str | None, limit: int) -> dict: ...

    def create_conversation(self, *, preview_each_turn: bool | None = None) -> dict: ...

    # {"conversation": {...}, "turns": [...]} or None.
    def conversation(self, conversation_id: str) -> dict | None: ...

    # ASKME-13 M2: `consent_version` is the consent text version shown with this change; it is
    # sealed with the conversation while own data is on.
    def update_conversation(
        self,
        conversation_id: str,
        fields: dict,
        revision: int,
        *,
        consent_version: str | None = None,
    ) -> dict | None: ...

    # 7.5: the deletion ledger line is appended before the commit.
    def delete_conversation(self, conversation_id: str, revision: int) -> bool: ...

    def delete_all(self, *, vacuum: bool = True) -> int: ...

    # L3: a context manager; one turn in flight per conversation across processes.
    def turn_lock(self, conversation_id: str) -> Any: ...

    def begin_turn(
        self,
        conversation_id: str,
        turn: dict,
        *,
        pending: bool = True,
        share: dict | None = None,
        revision: int | None = None,
    ) -> dict | None: ...

    def finish_turn(
        self,
        conversation_id: str,
        turn_id: str,
        turn: dict,
        *,
        share_id: str | None = None,
        completion: dict | None = None,
    ) -> dict | None: ...

    def history(self, conversation_id: str, states: Any, limit: int) -> list[dict]: ...

    def recover_pending(self) -> int: ...

    def settings(self) -> dict: ...

    def save_settings(self, fields: dict, revision: int) -> dict: ...

    # M1, N5: {min_seconds, per_hour, alert_usd_per_hour, revision}.
    def velocity(self) -> dict: ...

    def save_velocity(self, fields: dict, revision: int) -> dict: ...

    # M2b, M2c: `notice` is "own_data_on" or "key_changed".
    def acknowledge(self, notice: str, at: object) -> str | None: ...

    # N4 rows; `consent_version` is required for consent_global_on and never hardcoded here.
    def log_consent(self, kind: str, *, consent_version: str | None = None) -> dict: ...

    def newest_global_consent(self) -> str | None: ...

    def own_data_on_notice(self) -> dict | None: ...

    # N3: a fresh read on every call; an unreadable row raises.
    def sharing_state(self) -> dict: ...

    def sharing_stopped(self) -> bool: ...

    # M2a: the latch and its share row in one transaction.
    def set_sharing(self, stopped: bool, *, revision: int | None = None) -> dict: ...

    def shares(self, days: int, timezone: ZoneInfo) -> dict: ...


STORE_CONTRACTS: dict[str, type] = {
    "sync": SyncStoreContract,
    "clinical": ClinicalStoreContract,
    "profile": ProfileStoreContract,
    "medicine": MedicineStoreContract,
    "journal": JournalStoreContract,
    "planning": PlanningStoreContract,
}
