"""Refusal reason counts of the legacy imports (CUTOVER-FIX-1).

Every row an ``import_all`` refuses adds 1 to ``refused`` and 1 to a fixed reason key,
``refused_<table>_<reason>``; the keys reach ``ops.migration_step`` through the migration count
allowlists. The clinical store's checks run before any database work, so these tests build a
legacy store in a temporary directory with the SQLite store's own API, change its export, and
run the PostgreSQL store's row checks without a pool. Synthetic data only; no network.
"""

from __future__ import annotations

import ast
import copy
import re
from collections import Counter
from pathlib import Path

import pytest

from api import clinical_exams, panel_crosscheck
from api.localdb import clinical_store, import_refusals
from api.localdb.clinical_store import ClinicalStore
from api.personal_clinical import ClinicalStore as SqliteClinicalStore
from api.platform import legacy_import, legacy_verify

SRC = Path(__file__).resolve().parents[3] / "src" / "api"
STORE_KEY = bytes(range(21, 53))
CANARY = "synthetic_canary_cutover1"
HASH = "a" * 64
LAB = (
    "Laudo laboratorial\nData da coleta: 13/02/2025\n"
    "Ferritina 80 ng/mL  [30 a 400] *\n"
    "TSH: 2,5 mUI/L\n"
    "Glicose 92 mg/dL\n"
)
REQUEST = "Pedido de exames\nFerritina - a cada 6 meses\nHemograma completo\n"
COUNT_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: The store modules each migration scope's reasons come from.
STORE_FILES = {
    "clinical": ("localdb/clinical_store.py",),
    "profile": ("localdb/profile_store.py", "localdb/training_store.py"),
    "medicines": ("localdb/medicine_store.py",),
    "journal": ("localdb/journal_store.py",),
    "planning": ("localdb/planning_store.py",),
}


def pdf(label: str) -> bytes:
    return b"%PDF-1.4\nSynthetic private document bytes " + label.encode() + b"\n%%EOF"


def doc_fields(**changes) -> dict:
    fields = {
        "category": "lab",
        "title": "Synthetic report",
        "date": "2025-02-13",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
    }
    return {**fields, **changes}


def review_of(text: str) -> dict:
    return {**clinical_exams.classify_exam_text(text), "method": "text"}


@pytest.fixture
def legacy_export(tmp_path) -> dict:
    """A legacy clinical store with a reviewed lab report, a request, a checklist, sends, a
    reminder, calendar entries and exam plans; returns its export."""
    home = tmp_path / "legacy"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    store = SqliteClinicalStore(home)
    lab, _ = store.capture_document({**doc_fields(), "_review": review_of(LAB)}, pdf("lab"))
    offered = [row for row in store.review(lab["id"])["candidates"] if not row["approved"]]
    assert store.save_review(lab["id"], offered[:2], "2025-02-13") == 2
    store.save_entry({"date": "2026-01-05", "name": "Synthetic marker", "value": "4", "unit": "u"})
    request, _ = store.capture_document(
        {
            **doc_fields(category="request", title="Synthetic request"),
            "_review": review_of(REQUEST),
        },
        pdf("request"),
    )
    plan = {item["label"]: item for item in store.status()["followup"]}
    store.update_followup(
        plan["Ferritin"]["id"], "discuss", override={"every": 3, "unit": "months"}
    )
    store.add_followup({"label": "Synthetic question", "status": "discuss"})
    for _ in range(2):
        store.log_egress(
            {
                "document_id": lab["id"],
                "title": "Synthetic",
                "at": "2026-03-01T08:00:00Z",
                "model": "synthetic/model",
                "pages": [1],
                "page_count": 1,
                "provider": {"zdr": True},
                "page_sha256": [HASH],
            }
        )
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 90})
    store.save_exam_plan(
        "tsh",
        {"mode": "interval", "every": 1, "unit": "years", "interval_source": "owner",
         "set_on": "2026-03-01"},
    )  # fmt: skip
    store.save_exam_plan(
        "cortisol", {"mode": "date", "target_date": "2026-09-01", "set_on": "2026-03-01"}
    )
    store.calendar()
    export = store.export_all()
    assert len(export["documents"]) == 2 and request
    return export


def checked(tmp_path, export: dict) -> Counter:
    """The PostgreSQL store's row checks (the dry run of ``import_all`` without a pool)."""
    home = tmp_path / "pg-home"
    home.mkdir(exist_ok=True)
    store = ClinicalStore(None, home=home, root_key=STORE_KEY)
    return store._import_rows(copy.deepcopy(export))[1]


def reasons(counts) -> dict[str, int]:
    return {key: value for key, value in counts.items() if key.startswith("refused_") and value}


def linked(export: dict) -> list[dict]:
    lab = export["documents"][0]["id"]
    found = [row for row in export["results"] if row["fields"].get("document_id") == lab]
    assert len(found) == 2
    return found


# --------------------------------------------------------------------------- registry


def test_every_reason_key_is_a_count_key_and_reaches_the_allowlists():
    for store, tables in import_refusals.REASONS.items():
        names = import_refusals.count_keys(store)
        dropped = import_refusals.DROPPED.get(store, {})
        expected = sum(len(r) for r in (*tables.values(), *dropped.values()))
        expected += len(import_refusals.DROPPED_TOTALS.get(store, ()))
        assert len(names) == len(set(names)) == expected, store
        assert all(COUNT_KEY.fullmatch(name) for name in names), store
        assert set(names) <= set(legacy_import.MIGRATION_COUNT_KEYS[f"migration:{store}"])
        assert set(legacy_import._record_importer(store).count_keys) >= set(names)
    for store in ("apple", "secrets"):
        assert not [
            key
            for key in legacy_import.MIGRATION_COUNT_KEYS[f"migration:{store}"]
            if key.startswith((import_refusals.PREFIX, import_refusals.DROPPED_PREFIX))
        ]
    # The phase C refusal of a whole store (its checks raised a code instead of counting).
    for code in legacy_import.IMPORT_CODES:
        name = import_refusals.key("store", code)
        assert name in legacy_import.MIGRATION_COUNT_KEYS["migration:clinical"]


def _literal_reasons(path: Path) -> tuple[set[str], set[tuple[str, str]]]:
    """Reasons named by ``step(...)`` and ``Refused(...)``, and ``refuse(c, table, reason)``
    pairs with literal arguments, in one module."""
    named: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        literal = [arg.value if isinstance(arg, ast.Constant) else None for arg in node.args]
        if node.func.id in ("step", "Refused") and literal and isinstance(literal[0], str):
            named.add(literal[0])
        if node.func.id == "refuse" and len(literal) == 3 and isinstance(literal[2], str):
            pairs.add((literal[1], literal[2]))
    return named, pairs


@pytest.mark.parametrize("store", sorted(STORE_FILES))
def test_every_reason_a_store_names_is_registered(store):
    tables = import_refusals.REASONS[store]
    registered = {reason for reasons in tables.values() for reason in reasons}
    for relative in STORE_FILES[store]:
        named, pairs = _literal_reasons(SRC / relative)
        assert named <= registered, (relative, named - registered)
        for table, reason in pairs:
            if table is None:  # planning: the table is the section being read
                sections = legacy_import.RECORD_SECTIONS[store]
                assert all(reason in tables[section] for section in sections), reason
            else:
                assert reason in tables[table], (table, reason)


def test_refuse_counts_the_total_and_the_reason():
    counts = {"refused": 2}
    import_refusals.refuse(counts, "document", "content_duplicate")
    import_refusals.refuse(counts, "document", "content_duplicate")
    assert counts == {"refused": 4, "refused_document_content_duplicate": 2}


# --------------------------------------------------------------------------- clinical reasons


def test_a_clean_export_counts_no_reason(tmp_path, legacy_export):
    found = checked(tmp_path, legacy_export)
    assert found["refused"] == 0 and reasons(found) == {}
    assert found["clinical_document"] == 2 and found["lab_result"] == 3
    assert found["followup_item"] == 2 and found["egress_log"] == 2
    assert found["calendar_event"] >= 1 and found["exam_plan"] == 2 and found["reminder"] == 1


def test_a_duplicate_content_document_takes_its_results_with_it(tmp_path, legacy_export):
    """The cut-over case: two legacy documents with the same bytes. The second is refused as
    ``content_duplicate`` and every result linked to it as ``document_refused``."""
    export = copy.deepcopy(legacy_export)
    copy_of_lab = copy.deepcopy(export["documents"][0])
    copy_of_lab["id"] = "d" * 32
    copy_of_lab["fields"]["title"] = CANARY
    export["documents"].append(copy_of_lab)
    for number, row in enumerate(linked(export)):
        export["results"].append(
            {"id": f"{number:032x}", "fields": {**row["fields"], "document_id": "d" * 32}}
        )
    found = checked(tmp_path, export)
    assert reasons(found) == {
        "refused_document_content_duplicate": 1,
        "refused_result_document_refused": 2,
    }
    assert found["refused"] == 3
    assert found["clinical_document"] == 2 and found["lab_result"] == 3
    assert CANARY not in repr(dict(found))


def test_duplicate_results_count_identity_and_match_reasons(tmp_path, legacy_export):
    export = copy.deepcopy(legacy_export)
    first, second = linked(export)
    # The same result twice under another id: lab_result_identity.
    export["results"].append({"id": "e" * 32, "fields": copy.deepcopy(first["fields"])})
    # Another date, the same content key on the same report: lab_result_document_match.
    export["results"].append({"id": "f" * 32, "fields": {**second["fields"], "date": "2025-03-01"}})
    found = checked(tmp_path, export)
    assert reasons(found) == {
        "refused_result_identity_duplicate": 1,
        "refused_result_match_duplicate": 1,
    }
    assert found["refused"] == 2 and found["lab_result"] == 3


def test_each_document_check_names_its_step(tmp_path, legacy_export):
    export = copy.deepcopy(legacy_export)
    template = export["documents"][0]

    def variant(label: str, **changes) -> dict:
        row = copy.deepcopy(template)
        row["id"], row["content"] = f"{len(export['documents']):032x}", pdf(label)
        row.update(changes)
        export["documents"].append(row)
        return row

    variant("id", id="not-a-document-id")
    variant("fields", fields=["not", "a", "mapping"])
    variant("row")["fields"]["category"] = "not-a-category"
    variant("review")["fields"]["_review"] = {"kind": 5}
    variant("crosscheck")["fields"]["_crosscheck"] = {"items": []}
    # CUTOVER-FIX-2: drafts that are not a list no longer refuse their document (this test
    # pinned ``refused_document_drafts_invalid`` before); they are left out and counted.
    variant("drafts")["fields"]["_model_drafts"] = "not-a-list"
    found = checked(tmp_path, export)
    assert reasons(found) == {
        "refused_document_id_invalid": 1,
        "refused_document_fields_invalid": 1,
        "refused_document_document_row_invalid": 1,
        "refused_document_review_invalid": 1,
        "refused_document_crosscheck_invalid": 1,
    }
    assert found["refused"] == 5 and found["clinical_document"] == 3
    assert found["drafts_dropped"] == 1 and found["dropped_draft_list_invalid"] == 1


def test_result_checks_name_their_step(tmp_path, legacy_export):
    export = copy.deepcopy(legacy_export)
    first = linked(export)[0]
    export["results"] += [
        {"id": "x", "fields": copy.deepcopy(first["fields"])},
        {"id": "1" * 32, "fields": {**first["fields"], "date": "not-a-date"}},
        {"id": "2" * 32, "fields": {**first["fields"], "document_id": "3" * 32}},
    ]
    found = checked(tmp_path, export)
    assert reasons(found) == {
        "refused_result_id_invalid": 1,
        "refused_result_fields_invalid": 1,
        "refused_result_document_refused": 1,
    }


def test_followup_egress_reminder_calendar_and_plan_reasons(tmp_path, legacy_export):
    export = copy.deepcopy(legacy_export)
    request = next(row for row in export["followup"] if row["origin"] == "request")
    owner = next(row for row in export["followup"] if row["origin"] == "owner")
    export["followup"] += [
        {**copy.deepcopy(request), "id": "4" * 32},  # one row per document and exam
        {**copy.deepcopy(request), "fields": {"status": "discuss", "override": {"every": 0}}},
        {**copy.deepcopy(request), "exam_key": None},
        {**copy.deepcopy(owner), "id": "5" * 32, "fields": {"status": "nope", "label": "x"}},
        {**copy.deepcopy(owner), "id": "6" * 32, "fields": {"status": "discuss", "label": ""}},
        {**copy.deepcopy(owner), "id": "bad"},
        {**copy.deepcopy(owner), "fields": "not-a-mapping"},
    ]
    send = export["egress"][0]
    for number, change in enumerate(
        (
            {"pages": []},
            {"page_sha256": [HASH.upper()]},
            {"at": "yesterday"},
            {"provider": "zdr"},
            {"document_id": None},
            {"title": CANARY * 20},
            {"model": ""},
        )
    ):
        export["egress"].append(
            {"id": f"{0xE0 + number:032x}", "fields": {**send["fields"], **change}}
        )
    export["egress"].append({"id": "no", "fields": send["fields"]})
    export["reminder"].append(copy.deepcopy(export["reminder"][0]))
    event = export["calendar_events"][0]
    export["calendar_events"] += [
        copy.deepcopy(event),  # the same exam: the same uid
        {**copy.deepcopy(event), "exam_key": "synthetic_a", "state": {"sequence": 0}},
        {
            **copy.deepcopy(event),
            "exam_key": "synthetic_b",
            "state": {**event["state"], "event": {**event["state"]["event"], "every": 0}},
        },
    ]
    export["exam_plan"] += [
        {"id": "p1", "fields": {"mode": "none", "set_on": "2026-03-01"}},
        {"id": "p2", "exam_key": "ferritin", "fields": {"mode": "nope"}},
    ]
    found = checked(tmp_path, export)
    assert reasons(found) == {
        "refused_followup_document_exam_duplicate": 1,
        "refused_followup_override_invalid": 1,
        "refused_followup_exam_key_invalid": 1,
        "refused_followup_status_invalid": 1,
        "refused_followup_text_invalid": 1,
        "refused_followup_id_invalid": 1,
        "refused_followup_fields_invalid": 1,
        "refused_egress_pages_invalid": 1,
        "refused_egress_page_hashes_invalid": 1,
        "refused_egress_at_invalid": 1,
        "refused_egress_provider_invalid": 1,
        "refused_egress_document_invalid": 1,
        "refused_egress_title_invalid": 1,
        "refused_egress_model_invalid": 1,
        "refused_egress_id_invalid": 1,
        "refused_reminder_extra_row": 1,
        "refused_calendar_uid_duplicate": 1,
        "refused_calendar_state_invalid": 1,
        "refused_calendar_event_invalid": 1,
        "refused_exam_plan_fields_invalid": 1,
        "refused_exam_plan_plan_invalid": 1,
    }
    assert found["refused"] == sum(reasons(found).values())
    assert CANARY not in repr(dict(found))


def test_reminder_field_checks_name_their_step(tmp_path, legacy_export):
    for change, reason in (
        ({"interval_days": 0}, "interval_invalid"),
        ({"uid": "x"}, "uid_invalid"),
        ({"timestamp": "yesterday"}, "timestamp_invalid"),
        ({"next_date": "soon"}, "next_date_invalid"),
        ({"sequence": -1}, "sequence_invalid"),
        ({"extra": 1}, "fields_invalid"),
    ):
        export = copy.deepcopy(legacy_export)
        export["reminder"][0]["fields"].update(change)
        assert reasons(checked(tmp_path, export)) == {f"refused_reminder_{reason}": 1}, change


# --------------------------------------------------------------------------- the step log


def test_reasons_reach_the_step_log_and_stay_within_the_document_limits():
    allowed = legacy_import.MIGRATION_COUNT_KEYS["migration:clinical"]
    every = {name: 2**53 - 1 for name in allowed}
    every["refused_document_content_duplicate"] = 2**53 - 1
    log = legacy_import.MemoryStepLog()
    log.record("clinical", "c", "failed", every)
    stored = log.rows[("clinical", "c")]["counts"]
    assert len(stored) <= legacy_import.STEP_MAX_KEYS
    plain = {name for name in allowed if not name.startswith(("refused_", "dropped_"))}
    assert plain <= set(stored)  # only reasons give way, and only when room runs out
    # The dry run case: every count the clinical store reports, and its reasons, are kept.
    log.record(
        "clinical",
        "c",
        "failed",
        {"documents": 13, "clinical_document": 12, "refused": 55, CANARY: 1,
         "refused_document_content_duplicate": 1, "refused_result_document_refused": 54},
    )  # fmt: skip
    assert log.rows[("clinical", "c")]["counts"] == {
        "documents": 13,
        "clinical_document": 12,
        "refused": 55,
        "refused_document_content_duplicate": 1,
        "refused_result_document_refused": 54,
    }


# --------------------------------------------------------------------------- AI drafts (FIX-2)


def model_draft(**changes) -> dict:
    draft = {
        "exam_key": "tsh",
        "name": "TSH",
        "printed_name": "TSH",
        "value": "2,5",
        "unit": "mUI/L",
        "source_page": 1,
        "source": "model",
        "outcome": "model_only",
    }
    draft.update(changes)
    return {key: value for key, value in draft.items() if value is not ...}


def unrecognised_draft(**changes) -> dict:
    shape = {"exam_key": None, "name": "Synthetic name", "outcome": "unrecognised"}
    return model_draft(**{**shape, "name_mapping": "none", **changes})


def test_draft_reasons_match_the_registry():
    assert clinical_store.DRAFT_DROP_REASONS == import_refusals.DROPPED["clinical"]["draft"]
    keys = import_refusals.count_keys("clinical")
    for reason in clinical_store.DRAFT_DROP_REASONS:
        assert import_refusals.dropped_key("draft", reason) in keys
    assert {"drafts_dropped", "drafts_converted"} <= set(keys)
    assert {"drafts_dropped", "drafts_converted"} <= set(legacy_verify.KNOWN_DIFFERENCES)


@pytest.mark.parametrize(
    ("draft", "reason"),
    [
        ("not a draft", "type_invalid"),
        ({1: "x"}, "type_invalid"),
        (model_draft(extra="x"), "unknown_key"),
        (model_draft(source="local"), "source_invalid"),
        (model_draft(outcome="agree"), "outcome_invalid"),
        (model_draft(outcome=["model_only"]), "outcome_invalid"),
        (model_draft(exam_key=""), "exam_key_invalid"),
        (model_draft(exam_key=7), "exam_key_invalid"),
        (unrecognised_draft(name_mapping="mapped"), "mapping_invalid"),
        (unrecognised_draft(name_mapping=..., source=...), "outcome_shape_invalid"),
        (model_draft(outcome="unrecognised"), "outcome_shape_invalid"),
        (model_draft(exam_key=None), "outcome_shape_invalid"),
        (model_draft(name=""), "name_invalid"),
        (model_draft(name="n" * 161), "name_too_long"),
        (model_draft(value=None), "value_invalid"),
        (model_draft(value=""), "value_invalid"),
        (model_draft(value=2.5), "value_invalid"),
        (model_draft(value="9" * 81), "value_too_long"),
        (model_draft(reference_range=5), "reference_invalid"),
        (model_draft(reference_range="r" * 121), "reference_too_long"),
        (model_draft(printed_name=""), "printed_name_invalid"),
        (model_draft(printed_name="p" * 161), "printed_name_too_long"),
        (model_draft(printed_section=["x"]), "printed_section_invalid"),
        (model_draft(printed_section="s" * 301), "printed_section_too_long"),
        (model_draft(unit=None), "unit_invalid"),
        (model_draft(unit="u" * 61), "unit_too_long"),
        (model_draft(printed_name=..., printed_section="Bioquímica"), "printed_pair_invalid"),
        (model_draft(source_page=0), "page_invalid"),
        (model_draft(source_page=True), "page_invalid"),
        (model_draft(source_page=...), "page_invalid"),
        (model_draft(printed_flag="HIGH-HIGH"), "flag_invalid"),
        (model_draft(printed_flag=1), "flag_invalid"),
    ],
)
def test_each_draft_check_names_its_reason(draft, reason):
    kept = model_draft(name="Kept")
    imported = clinical_store._import_drafts([kept, draft])
    assert dict(imported.dropped) == {reason: 1}
    assert imported.kept == [kept] and len(imported.rows) == 1
    assert reason in clinical_store.DRAFT_DROP_REASONS


def test_a_draft_list_that_is_not_a_list_is_dropped_whole():
    imported = clinical_store._import_drafts({"name": "TSH"})
    assert dict(imported.dropped) == {"list_invalid": 1} and imported.rows == []


def test_valid_drafts_make_the_rows_a_cross_check_save_makes():
    drafts = [model_draft(), unrecognised_draft(reference_range="0,4 a 4,0", printed_flag="H")]
    imported = clinical_store._import_drafts(copy.deepcopy(drafts))
    assert imported.rows == clinical_store._draft_rows(drafts)
    assert imported.kept == drafts and not imported.changed


def test_the_first_of_two_drafts_with_one_match_key_stays():
    first = model_draft(printed_name="TSH (first)")
    imported = clinical_store._import_drafts([first, model_draft(), model_draft(name="Other")])
    assert dict(imported.dropped) == {"match_key_duplicate": 1}
    assert imported.kept == [first, model_draft(name="Other")]
    # Ordinals are renumbered over the drafts kept, so model_draft_pkey holds.
    assert [row[0] for row in imported.rows] == [0, 1]


@pytest.mark.parametrize(
    ("older", "current"),
    [
        (model_draft(outcome=...), model_draft()),
        (model_draft(source=...), model_draft()),
        (model_draft(unit=...), model_draft(unit="")),
        (unrecognised_draft(exam_key=...), unrecognised_draft()),
        (model_draft(printed_flag=""), model_draft()),
        (model_draft(reference_range="", printed_section=""), model_draft()),
        (model_draft(printed_flag=None, name_mapping=None), model_draft()),
        (model_draft(printed_name=None), model_draft(printed_name=...)),
    ],
)
def test_an_older_draft_shape_is_converted_without_changing_a_value(older, current):
    imported = clinical_store._import_drafts([older])
    assert imported.converted == 1 and not imported.dropped
    assert imported.kept == [current]
    assert imported.rows == clinical_store._draft_rows([current])


def test_an_unrecognised_draft_without_its_mapping_gets_it_and_keeps_its_content():
    """CUTOVER-FIX-3: SQLite reads and approves an unrecognised model draft as unmapped
    (``panel_crosscheck.name_unmapped``) whether or not it holds the marker, so the marker is
    added and nothing the draft holds changes."""
    older = unrecognised_draft(name_mapping=..., reference_range="0,4 a 4,0")
    assert panel_crosscheck.name_unmapped(older)
    imported = clinical_store._import_drafts([copy.deepcopy(older)])
    assert imported.converted == 1 and not imported.dropped
    (kept,) = imported.kept
    assert kept == {**older, "name_mapping": "none"}
    (row,) = imported.rows
    (current,) = clinical_store._draft_rows([unrecognised_draft(reference_range="0,4 a 4,0")])
    assert row == current
    # The same value, unit and content key as the stored draft.
    assert (row[5], row[6], row[-1]) == (
        older["value"],
        older["unit"],
        clinical_store._match_key(older),
    )


def test_no_conversion_guesses_an_outcome_or_a_mapping():
    # Without an exam key no outcome can be told. Without source "model" SQLite does not read
    # an unrecognised draft as unmapped (it maps its name), so the marker would change a read.
    imported = clinical_store._import_drafts(
        [model_draft(outcome=..., exam_key=None), unrecognised_draft(name_mapping=..., source=...)]
    )
    assert dict(imported.dropped) == {"outcome_invalid": 1, "outcome_shape_invalid": 1}
    assert imported.converted == 0


def test_a_document_with_failing_drafts_keeps_its_results_and_valid_drafts(tmp_path, legacy_export):
    """The cut-over case: one document's drafts fail; before CUTOVER-FIX-2 the document was
    refused (``drafts_invalid``) and every result reviewed from it went with it."""
    export = copy.deepcopy(legacy_export)
    lab = export["documents"][0]
    lab["fields"]["_model_drafts"] = [
        model_draft(),
        model_draft(name="Older", outcome=..., printed_flag=""),
        model_draft(name="Long", value="9" * 81),
        model_draft(),
        "not a draft",
    ]
    found = checked(tmp_path, export)
    assert found["refused"] == 0 and reasons(found) == {}
    assert found["clinical_document"] == 2 and found["lab_result"] == 3
    assert found["model_draft"] == 2
    assert found["drafts_dropped"] == 3 and found["drafts_converted"] == 1
    assert {k: v for k, v in found.items() if k.startswith("dropped_")} == {
        "dropped_draft_value_too_long": 1,
        "dropped_draft_match_key_duplicate": 1,
        "dropped_draft_type_invalid": 1,
    }
