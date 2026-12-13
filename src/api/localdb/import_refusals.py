"""Why a store's ``import_all`` refused a legacy row, as fixed reason codes (CUTOVER-FIX-1).

Every refused row adds 1 to ``refused``, as before, and 1 to ``refused_<table>_<reason>``, a
key from :data:`REASONS`. The codes name the check that failed; never a value and never an
exception's text. The keys follow ``ops.count_key`` (``^[a-z][a-z0-9_]{0,63}$``), so the
migration step log carries them (``legacy_import.MIGRATION_COUNT_KEYS``, seeded by ``init``).

A row left out while its record is imported (CUTOVER-FIX-2: a document's AI drafts that break
a ``model_draft`` rule) adds 1 to ``dropped_<table>_<reason>`` (:data:`DROPPED`) and to its
total in :data:`DROPPED_TOTALS`, never to ``refused``.

:func:`step` names the check a block of code makes: a refusal raised inside it (one of the
exception classes the caller passes, the same ones the import already counted as refusals)
becomes :class:`Refused` with that reason. Anything else propagates as before. This module
imports nothing heavy: ``legacy_import`` reads it to build the count-key allowlists.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, MutableMapping

PREFIX = "refused_"
#: Rows left out without refusing their record (CUTOVER-FIX-2: a document's invalid AI drafts).
DROPPED_PREFIX = "dropped_"

#: Reasons per store and table. Each store's ``import_all`` counts only these.
REASONS: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    # ``row_invalid``: a refusal outside every named check (a fallback; none is expected).
    # ``*_rehearsal`` / ``rehearsal``: the rolled-back write of a dry run failed
    # (``write_failed``) or did not read back as the SQLite store reads (``readback_mismatch``).
    "clinical": {
        "document": (
            "id_invalid", "fields_invalid", "document_row_invalid", "review_invalid",
            "crosscheck_invalid", "drafts_invalid", "content_duplicate", "row_invalid",
        ),
        "result": (
            "id_invalid", "fields_invalid", "document_refused", "identity_duplicate",
            "match_duplicate", "row_invalid",
        ),
        "followup": (
            "id_invalid", "fields_invalid", "status_invalid", "text_invalid", "exam_key_invalid",
            "override_invalid", "document_invalid", "document_exam_duplicate", "row_invalid",
        ),
        "egress": (
            "id_invalid", "fields_invalid", "document_invalid", "pages_invalid",
            "provider_invalid", "title_invalid", "at_invalid", "model_invalid",
            "page_hashes_invalid", "completion_invalid", "row_invalid",
        ),
        "reminder": (
            "fields_invalid", "interval_invalid", "uid_invalid", "timestamp_invalid",
            "next_date_invalid", "sequence_invalid", "extra_row", "row_invalid",
        ),
        "calendar": ("uid_duplicate", "state_invalid", "event_invalid", "row_invalid"),
        "exam_plan": ("fields_invalid", "plan_invalid", "row_invalid"),
    },
    "profile": {
        "profile": (
            "fields_invalid", "dob_invalid", "measurement_time_invalid", "plan_invalid",
            "row_invalid",
        ),
        "revision": (
            "record_invalid", "plan_invalid", "time_invalid", "profile_missing", "row_invalid",
        ),
        "profile_rehearsal": ("write_failed", "readback_mismatch"),
        "preference": (
            "fields_invalid", "value_invalid", "time_invalid", "note_too_large", "row_invalid",
        ),
        "preference_rehearsal": ("write_failed", "readback_mismatch"),
    },
    "medicines": {
        "medicine": (
            "id_invalid", "id_duplicate", "record_invalid", "entry_invalid", "time_invalid",
            "sealed_too_large", "row_invalid",
        ),
        "dose": (
            "id_invalid", "id_duplicate", "medicine_refused", "record_invalid", "dose_invalid",
            "dose_limit", "time_invalid", "seal_invalid", "row_invalid",
        ),
        "rehearsal": ("write_failed", "readback_mismatch"),
    },
    "journal": {
        "entry": (
            "id_invalid", "id_duplicate", "record_invalid", "entry_invalid", "time_invalid",
            "sealed_too_large", "row_invalid",
        ),
        "rehearsal": ("write_failed", "readback_mismatch"),
    },
    "planning": {
        **{
            section: ("invalid", "duplicate")
            for section in (
                "nutrition_profile", "safety_bound", "target_proposal", "target_set",
                "meal_plan", "calendar_entry", "risk_acceptance",
            )
        },
        "nutrition_profile": ("invalid", "duplicate", "extra_row"),
        "rehearsal": ("write_failed", "readback_mismatch"),
    },
}  # fmt: skip


#: Reasons per store and table for rows left out while their record is imported. The clinical
#: ``draft`` codes are ``clinical_store.DRAFT_DROP_REASONS`` (a test keeps the two equal).
DROPPED: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    "clinical": {
        "draft": (
            "list_invalid", "type_invalid", "unknown_key", "source_invalid", "outcome_invalid",
            "exam_key_invalid", "mapping_invalid", "outcome_shape_invalid", "name_invalid",
            "name_too_long", "value_invalid", "value_too_long", "unit_invalid", "unit_too_long",
            "reference_invalid", "reference_too_long", "printed_name_invalid",
            "printed_name_too_long", "printed_section_invalid", "printed_section_too_long",
            "printed_pair_invalid", "page_invalid", "flag_invalid", "match_key_duplicate",
            "invalid",
        ),
    },
}  # fmt: skip
#: Totals of the rows left out or converted, per store.
DROPPED_TOTALS: Mapping[str, tuple[str, ...]] = {"clinical": ("drafts_dropped", "drafts_converted")}


def key(table: str, reason: str) -> str:
    """The count key of one reason: ``refused_<table>_<reason>``."""
    return f"{PREFIX}{table}_{reason}"


def dropped_key(table: str, reason: str) -> str:
    """The count key of one row left out: ``dropped_<table>_<reason>``."""
    return f"{DROPPED_PREFIX}{table}_{reason}"


def count_keys(store: str) -> tuple[str, ...]:
    """Every reason key of ``store`` (empty for a store without record imports), the left-out
    rows' keys and totals included."""
    return (
        *(
            key(table, reason)
            for table, reasons in REASONS.get(store, {}).items()
            for reason in reasons
        ),
        *(
            dropped_key(table, reason)
            for table, reasons in DROPPED.get(store, {}).items()
            for reason in reasons
        ),
        *DROPPED_TOTALS.get(store, ()),
    )


def refuse(counts: MutableMapping[str, int], table: str, reason: str) -> None:
    """Count one refused row: ``refused`` and its reason key."""
    counts["refused"] = counts.get("refused", 0) + 1
    name = key(table, reason)
    counts[name] = counts.get(name, 0) + 1


class Refused(Exception):
    """A refused row with the fixed reason of the check that refused it (never a value)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@contextlib.contextmanager
def step(reason: str, refusals: tuple[type[BaseException], ...]) -> Iterator[None]:
    """Turn a refusal raised by the block into :class:`Refused` naming ``reason``."""
    try:
        yield
    except refusals:
        raise Refused(reason) from None
