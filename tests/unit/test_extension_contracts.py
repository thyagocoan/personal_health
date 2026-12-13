"""Store protocols for the health record extensions (EXT-02, HEALTH_RECORD_EXTENSIONS.md 9.3)."""

import importlib
import importlib.util
import inspect
from datetime import date

import pytest

from api.localdb.contracts import (
    STORE_CONTRACTS,
    ClinicalStoreContract,
    JournalStoreContract,
    MedicineStoreContract,
    PlanningStoreContract,
    ProfileStoreContract,
    RevisionConflict,
    SyncStoreContract,
)

# The pinned parameter names of every method this task adds. Implementations on both backends
# must use the same names, kinds and default-ness.
ADDED = {
    SyncStoreContract: {
        "daily_history": ["timezone", "first", "last"],
        "metric_history": ["family", "timezone", "first", "last"],
        "metric_units": [],
        "backfill_derived_metrics": ["apply"],
    },
    ProfileStoreContract: {"plan_revisions": []},
    MedicineStoreContract: {
        "list": ["today"],
        "get": ["medicine_id"],
        "create": ["fields"],
        "replace": ["medicine_id", "fields", "revision"],
        "delete": ["medicine_id", "revision"],
        "doses": ["medicine_id", "before", "limit"],
        "add_dose": ["medicine_id", "fields"],
        "replace_dose": ["medicine_id", "dose_id", "fields"],
        "delete_dose": ["medicine_id", "dose_id"],
        "lane": ["first", "last"],
        "terms": [],
        "listed_summary": ["today"],
    },
    JournalStoreContract: {
        "list": ["first", "last", "tag", "before", "limit"],
        "create": ["fields"],
        "replace": ["entry_id", "fields", "revision"],
        "delete": ["entry_id", "revision"],
        "tags": [],
        # HEALTH_RECORD_EXTENSIONS.md 10 (EXT-25): the Health page inventory's count and date.
        "summary": [],
    },
}

# Where the SQLite classes will live (EXT-10, EXT-12, built by another task).
SQLITE_CLASSES = {
    "medicine": ("api.medicines", "MedicineStore"),
    "journal": ("api.journal", "JournalStore"),
    "planning": ("api.planning_store", "PlanningStore"),
}

# NUTRITION_AND_CALENDAR.md 3 (NUT-04): the planning protocol's methods and parameter names.
PLANNING = {
    "profile": [],
    "save_profile": ["fields", "revision", "review", "today"],
    "recheck_plans": ["review", "today"],
    "bounds": [],
    "set_bound": ["nutrient", "fields", "revision"],
    "delete_bound": ["nutrient", "revision"],
    "create_proposal": ["fields"],
    "proposal": ["proposal_id"],
    "proposals": ["limit"],
    "reject_proposal": ["proposal_id"],
    "targets": [],
    "target_history": [],
    "add_targets": ["fields", "current_version"],
    "plans": ["first", "last"],
    "plan": ["plan_id", "version"],
    "plan_history": ["plan_id"],
    "create_plan": ["fields"],
    "revise_plan": ["plan_id", "fields", "version"],
    "accept_plan": ["plan_id", "version", "clinician_confirmed"],
    "acceptance_count": ["created_by"],
    "calendar_entries": [],
    "stamp_calendar": ["rendered"],
    "prune_calendar": ["today"],
    "accept_risk": ["text_version", "text_sha256"],
    "risk_acceptance": ["text_version"],
}


def members(contract) -> set[str]:
    return {
        name
        for name, member in vars(contract).items()
        if not name.startswith("_") and callable(member)
    }


def parameters(function) -> list[str]:
    return [name for name in inspect.signature(function).parameters if name != "self"]


def test_store_contracts_name_every_store_once():
    assert STORE_CONTRACTS == {
        "sync": SyncStoreContract,
        "clinical": ClinicalStoreContract,
        "profile": ProfileStoreContract,
        "medicine": MedicineStoreContract,
        "journal": JournalStoreContract,
        "planning": PlanningStoreContract,
    }


def test_planning_protocol_has_exactly_the_pinned_methods():
    assert members(PlanningStoreContract) == set(PLANNING)
    for name, wanted in PLANNING.items():
        assert parameters(getattr(PlanningStoreContract, name)) == wanted, name
        for parameter in inspect.signature(getattr(PlanningStoreContract, name)).parameters.values():
            assert parameter.default is inspect.Parameter.empty, f"{name}.{parameter.name}"


def test_planning_protocol_is_runtime_checkable():
    assert isinstance(_implementation(PlanningStoreContract), PlanningStoreContract)
    for name in members(PlanningStoreContract):
        assert not isinstance(
            _implementation(PlanningStoreContract, leave_out=name), PlanningStoreContract
        ), name


@pytest.mark.parametrize("contract", list(ADDED), ids=lambda contract: contract.__name__)
def test_added_methods_have_the_pinned_parameters(contract):
    for name, wanted in ADDED[contract].items():
        assert name in members(contract), name
        assert parameters(getattr(contract, name)) == wanted, name


def test_new_protocols_have_exactly_the_section_9_3_methods():
    assert members(MedicineStoreContract) == set(ADDED[MedicineStoreContract])
    assert members(JournalStoreContract) == set(ADDED[JournalStoreContract])


def test_existing_methods_are_unchanged():
    assert members(SyncStoreContract) - set(ADDED[SyncStoreContract]) == {
        "initialize",
        "save",
        "mark_daily_totals",
        "export_details",
        "status",
    }
    assert members(ProfileStoreContract) == {"get", "save", "plan_revisions"}


def test_keyword_only_apply_defaults_to_a_dry_run():
    parameter = inspect.signature(SyncStoreContract.backfill_derived_metrics).parameters["apply"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False


def test_revision_parameters_have_no_default():
    for contract in (MedicineStoreContract, JournalStoreContract):
        for name in ("replace", "delete"):
            parameter = inspect.signature(getattr(contract, name)).parameters["revision"]
            assert parameter.default is inspect.Parameter.empty


def _implementation(contract, *, leave_out: str | None = None):
    """A synthetic class with every method of `contract`, optionally one fewer."""
    namespace = {
        name: (lambda self, *args, **kwargs: None)
        for name in members(contract)
        if name != leave_out
    }
    return type("Synthetic" + contract.__name__, (), namespace)()


@pytest.mark.parametrize(
    "contract", [MedicineStoreContract, JournalStoreContract], ids=lambda item: item.__name__
)
def test_protocols_are_runtime_checkable(contract):
    assert isinstance(_implementation(contract), contract)
    for name in members(contract):
        assert not isinstance(_implementation(contract, leave_out=name), contract), name


def test_a_medicine_store_is_not_a_journal_store():
    assert not isinstance(_implementation(JournalStoreContract), MedicineStoreContract)


def test_revision_conflict_text_is_fixed():
    error = RevisionConflict()
    assert str(error) == "The entry was changed elsewhere. Reload it and try again."
    assert not isinstance(error, ValueError)


def test_a_synthetic_store_can_follow_the_documented_shapes():
    class Medicines:
        def __init__(self):
            self.entries = {}

        def list(self, today):
            return list(self.entries.values())

        def get(self, medicine_id):
            return self.entries.get(medicine_id)

        def create(self, fields):
            entry = {**fields, "id": "0" * 32, "revision": 1}
            self.entries[entry["id"]] = entry
            return entry

        def replace(self, medicine_id, fields, revision):
            entry = self.entries.get(medicine_id)
            if entry is None:
                return None
            if entry["revision"] != revision:
                raise RevisionConflict
            entry.update(fields, revision=revision + 1)
            return entry

        def delete(self, medicine_id, revision):
            return self.entries.pop(medicine_id, None) is not None

        def doses(self, medicine_id, before, limit):
            return {"doses": [], "next_before": None}

        def add_dose(self, medicine_id, fields):
            return None

        def replace_dose(self, medicine_id, dose_id, fields):
            return None

        def delete_dose(self, medicine_id, dose_id):
            return False

        def lane(self, first, last):
            return {"medicines": [], "limited": False}

        def terms(self):
            return frozenset()

        def listed_summary(self, today):
            return {"current": 0, "any_current": False}

    store = Medicines()
    assert isinstance(store, MedicineStoreContract)
    entry = store.create({"kind": "medicine", "name": "Example medicine A", "form": "tablet"})
    assert store.replace(entry["id"], {"form": "capsule"}, 1)["revision"] == 2
    with pytest.raises(RevisionConflict):
        store.replace(entry["id"], {"form": "liquid"}, 1)
    assert store.replace("f" * 32, {}, 1) is None
    assert store.listed_summary(date(2026, 12, 11)) == {"current": 0, "any_current": False}


@pytest.mark.parametrize("store", sorted(SQLITE_CLASSES))
def test_sqlite_extension_stores_match_the_contract_once_built(store):
    """Skipped until EXT-10 and EXT-12 add the SQLite classes; then their signatures must
    match: same names and kinds, same default-ness, and any extra parameter optional."""
    module_name, class_name = SQLITE_CLASSES[store]
    if importlib.util.find_spec(module_name) is None:
        pytest.skip(f"{module_name} is not built yet")
    implementation = getattr(importlib.import_module(module_name), class_name, None)
    if implementation is None:
        pytest.skip(f"{module_name}.{class_name} is not built yet")
    contract = STORE_CONTRACTS[store]
    for name in members(contract):
        assert hasattr(implementation, name), f"{class_name}.{name} is missing"
        wanted = inspect.signature(getattr(contract, name)).parameters
        actual = inspect.signature(getattr(implementation, name)).parameters
        for parameter in wanted.values():
            assert parameter.name in actual, f"{name}: no parameter {parameter.name}"
            other = actual[parameter.name]
            assert other.kind == parameter.kind, f"{name}.{parameter.name}: kind differs"
            assert (other.default is inspect.Parameter.empty) == (
                parameter.default is inspect.Parameter.empty
            ), f"{name}.{parameter.name}: default differs"
        for extra in set(actual) - set(wanted):
            assert actual[extra].default is not inspect.Parameter.empty, (
                f"{name}.{extra} is not in the contract and has no default"
            )
