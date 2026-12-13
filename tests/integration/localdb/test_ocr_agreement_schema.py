"""Health migration 0014_ocr_agreement and its store mapping (OCR-AGREE-06).

Criteria: docs/architecture/OCR_AGREEMENT.md revision 3, 5.1 (DDL), 3.5, 10.2 C5, 12, 13, 14
and section 15 row OCR-AGREE-06; ADR-024.

* The file is the next contiguous, transactional, LF-only migration after 0013. It only alters
  the four tables it names, adds nullable columns with no default (no rewrite, no backfill),
  names every constraint and grants nothing; its statements run again without error.
* Every 0014 constraint, and the three 0004 CHECKs it replaces under the same names, is tripped
  by a failing insert; valid rows of each new shape insert.
* On a database at 0013 holding clinical rows, 0014 changes no row and no table file, touches
  no other table's constraints, keeps every grant (``egress_log`` stays SELECT and INSERT only
  for ``phi_app``), and the old rows read back through the store without any new key.
* The store writes and reads the rule, the counts, both readings' printed range and flag, the
  ``scan-strict`` mark on results and the page hashes; it mirrors each CHECK with a 422 before
  writing; a value-unit record round-trips exactly as the SQLite store keeps it; ``import_all``
  carries the new fields; agreed results are listable by ``agreement = 'scan-strict'``.
* A backup made by ``localdb.maintenance`` carries the new columns and the restore drill brings
  them back with the key check passing.

All data here is synthetic. Everything except the file checks needs ``pytest --postgres``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from datetime import date

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from api import clinical_exams, ocr_agreement, panel_crosscheck
from api.localdb import clinical_store as store_module
from api.localdb import maintenance, migrate
from api.localdb.clinical_store import ClinicalRecordRejected, ClinicalStore
from api.personal_clinical import ClinicalStore as SqliteClinicalStore
from api.personal_clinical import _encoded

from . import test_clinical_store as clinical
from . import test_exam_plan_schema as exam_plan

# Fixtures shared with the clinical store and 0012 schema tests, used by name.
schema_dir = clinical.schema_dir
clinical_template = clinical.clinical_template
pg = clinical.pg
store = clinical.store
pair = clinical.pair
clock = clinical.clock
env_file = clinical.env_file
no_network_and_no_real_configuration = clinical.no_network_and_no_real_configuration
template = exam_plan.template
db = exam_plan.db
empty_db = exam_plan.empty_db
LAB, STORE_KEY, doc_fields, pdf, review_of = (
    clinical.LAB,
    clinical.STORE_KEY,
    clinical.doc_fields,
    clinical.pdf,
    clinical.review_of,
)
BACKUP_KEY, MIGRATIONS, T0 = exam_plan.BACKUP_KEY, exam_plan.MIGRATIONS, exam_plan.T0
apply, initialise, new_db = exam_plan.apply, exam_plan.initialise, exam_plan.new_db

postgres = pytest.mark.postgres
FILE = MIGRATIONS / "0014_ocr_agreement.sql"
TABLES = ("document_crosscheck", "crosscheck_item", "lab_result", "egress_log")
NEW_COLUMNS = {
    "document_crosscheck": ("agreement_rule", "range_mismatch_count", "flag_mismatch_count"),
    "crosscheck_item": ("local_reference", "model_reference", "local_flag", "model_flag"),
    "lab_result": ("agreement",),
    "egress_log": ("page_sha256",),
}
NEW_CONSTRAINTS = {
    "document_crosscheck_agreement_rule_check",
    "document_crosscheck_rule_counts_check",
    "crosscheck_item_local_reference_check",
    "crosscheck_item_model_reference_check",
    "crosscheck_item_local_flag_check",
    "crosscheck_item_model_flag_check",
    "crosscheck_item_reading_extra_check",
    "lab_result_agreement_check",
    "lab_result_agreement_verification_check",
    "egress_log_page_sha256_check",
}
REPLACED_CONSTRAINTS = {
    "document_crosscheck_counts_check",
    "crosscheck_item_outcome_check",
    "crosscheck_item_outcome_shape_check",
}
DOCUMENT = uuid.UUID(int=0x0014_0001)
HASH = hashlib.sha256(b"synthetic page image 1").hexdigest()
HASH2 = hashlib.sha256(b"synthetic page image 2").hexdigest()
CHECK = "23514"
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def code_lines(path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


# --------------------------------------------------------------------------- file (Docker-free)


def test_0014_is_the_next_contiguous_transactional_file():
    loaded = migrate.load_migrations(MIGRATIONS)
    labels = [m.label for m in loaded]
    assert labels[12:14] == ["0013_askme", "0014_ocr_agreement"]
    migration = loaded[13]
    assert migration.version == 14 and migration.transactional
    assert migration.checksum == migrate.checksum(FILE.read_bytes())
    assert b"\r\n" not in FILE.read_bytes()


def test_0014_only_alters_its_four_tables_with_nullable_columns_and_named_checks():
    text = code_lines(FILE)
    statements = [part.strip() for part in text.split(";") if part.strip()]
    assert all(re.match(r"ALTER TABLE health\.(\w+)\s", s) for s in statements), statements
    assert {re.match(r"ALTER TABLE health\.(\w+)", s).group(1) for s in statements} == set(TABLES)
    assert not re.search(
        r"\b(?:CREATE|UPDATE|DELETE|INSERT|TRUNCATE|GRANT|REVOKE|COMMENT|DEFAULT|"
        r"DROP\s+(?:TABLE|COLUMN|INDEX))\b",
        text,
        re.IGNORECASE,
    )
    # Nullable: NOT NULL appears only as IS NOT NULL inside a CHECK.
    assert all(re.search(r"\bIS\s+$", text[: m.start()]) for m in re.finditer(r"NOT NULL", text))
    added = re.findall(r"ADD COLUMN IF NOT EXISTS (\w+)", text)
    assert sorted(added) == sorted(c for columns in NEW_COLUMNS.values() for c in columns)
    assert len(re.findall(r"\bADD COLUMN\b", text)) == len(added)
    dropped = re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", text)
    assert set(dropped) == REPLACED_CONSTRAINTS | {
        "document_crosscheck_rule_counts_check",
        "crosscheck_item_reading_extra_check",
        "lab_result_agreement_verification_check",
    }
    named = set(re.findall(r"CONSTRAINT (\w+)\s+CHECK", text))
    assert named == NEW_CONSTRAINTS | REPLACED_CONSTRAINTS
    for match in re.finditer(r"\bCHECK\b", text):
        assert re.search(r"CONSTRAINT\s+\w+\s*$", text[: match.start()]), text[
            max(0, match.start() - 80) : match.end()
        ]


def test_the_checks_match_the_rule_module_and_the_store():
    text = code_lines(FILE)
    listed = re.search(r"crosscheck_item_outcome_check\s+CHECK \(outcome IN \(([^)]*)\)", text)
    outcomes = set(re.findall(r"'(\w+)'", listed.group(1)))
    assert outcomes == {*ocr_agreement.STRICT_OUTCOMES, "unrecognised"}
    assert outcomes == {*store_module.ITEM_OUTCOMES, "unrecognised"}
    assert set(store_module.STRICT_ONLY_OUTCOMES) == {"range_mismatch", "flag_mismatch"}
    assert set(panel_crosscheck.OUTCOMES) <= store_module.ITEM_OUTCOMES
    assert store_module.MAX_READING_REFERENCE == ocr_agreement.MAX_RANGE_CHARS == 240
    assert store_module.MAX_READING_FLAG == ocr_agreement.MAX_FLAG_CHARS
    assert store_module.MAX_READING_FLAG == clinical_exams.MAX_PRINTED_FLAG == 8
    for column in ("local_reference", "model_reference"):
        assert f"char_length({column}) BETWEEN 1 AND 240" in text
    for column in ("local_flag", "model_flag"):
        assert f"char_length({column}) BETWEEN 1 AND 8" in text
    assert store_module.SCAN_STRICT == ocr_agreement.RULE == "scan-strict"
    assert "CHECK (agreement_rule IN ('value-unit', 'scan-strict'))" in text
    pattern = re.search(r"array_to_string\(page_sha256, ','\) ~ '([^']+)'", text).group(1)
    assert re.fullmatch(pattern, f"{HASH},{HASH2}") and re.fullmatch(pattern, HASH)
    assert not re.fullmatch(pattern, HASH.upper()) and not re.fullmatch(pattern, HASH[:-1])


# --------------------------------------------------------------------------- rows


def insert(conn, table: str, row: dict) -> None:
    columns = list(row)
    conn.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier("health", table),
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() * len(columns)),
        ),
        [row[c] for c in columns],
    )


def document_row(document=DOCUMENT) -> dict:
    return {
        "document_id": document,
        "byte_size": 64,
        "category": "lab",
        "title": "Synthetic scanned report",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
        "content_key": hashlib.sha256(document.bytes).digest(),
    }


def crosscheck_row(**changes) -> dict:
    row = {
        "document_id": DOCUMENT,
        "checked_at": T0,
        "pages_total": 2,
        "imported": 0,
        "pending": 0,
        "model_pending": 0,
        "agree_count": 0,
        "value_mismatch_count": 0,
        "unit_mismatch_count": 0,
        "local_only_count": 0,
        "model_only_count": 0,
        "unrecognised_count": 0,
        "not_covered_count": 0,
        "pages_sent": [1, 2],
        "model": "synthetic/model",
        "model_requested": "synthetic/model",
        "date_status": "missing",
        "provider_policy": Jsonb({"zdr": True}),
    }
    row.update(changes)
    return row


def item_row(**changes) -> dict:
    row = {
        "document_id": DOCUMENT,
        "ordinal": 0,
        "page": 1,
        "outcome": "agree",
        "exam_key": "ferritin",
        "name": "Ferritin",
        "local_value": "222",
        "local_unit": "ng/mL",
        "model_value": "222",
        "model_unit": "ng/mL",
        "match_key": "k",
    }
    row.update(changes)
    return row


def result_row(**changes) -> dict:
    row = {
        "result_id": uuid.uuid4(),
        "result_date": date(2011, 2, 13),
        "name": "Ferritin",
        "exam_key": "ferritin",
        "value_text": "222",
        "unit": "ng/mL",
        "document_id": DOCUMENT,
        "source_page": 1,
        "match_key": f"k-{uuid.uuid4()}",
        "verification": "machine-checked",
    }
    row.update(changes)
    return row


def egress_row(**changes) -> dict:
    row = {
        "egress_id": uuid.uuid4(),
        "started_at": T0,
        "document_id": DOCUMENT,
        "page_count": 2,
        "pages": [1, 2],
        "document_title": "Synthetic scanned report",
        "model": "synthetic/model",
        "provider_policy": Jsonb({"zdr": True}),
    }
    row.update(changes)
    return row


UNRECOGNISED = {
    "outcome": "unrecognised",
    "exam_key": None,
    "name": "Synthetic marker",
    "local_value": None,
    "local_unit": None,
    "match_key": None,
    "printed_name": "Marcador sintetico",
}
STRICT = {"agreement_rule": "scan-strict", "range_mismatch_count": 1, "flag_mismatch_count": 2}

# (id, table, row changes, constraint the failing insert names)
CASES = [
    (
        "rule-unknown",
        "document_crosscheck",
        {"agreement_rule": "loose"},
        "document_crosscheck_agreement_rule_check",
    ),
    (
        "rule-empty",
        "document_crosscheck",
        {"agreement_rule": ""},
        "document_crosscheck_agreement_rule_check",
    ),
    (
        "range-count-negative",
        "document_crosscheck",
        {**STRICT, "range_mismatch_count": -1},
        "document_crosscheck_counts_check",
    ),
    (
        "flag-count-negative",
        "document_crosscheck",
        {**STRICT, "flag_mismatch_count": -1},
        "document_crosscheck_counts_check",
    ),
    (
        "strict-without-counts",
        "document_crosscheck",
        {"agreement_rule": "scan-strict"},
        "document_crosscheck_rule_counts_check",
    ),
    (
        "one-count-only",
        "document_crosscheck",
        {"range_mismatch_count": 0},
        "document_crosscheck_rule_counts_check",
    ),
    (
        "strict-one-count-only",
        "document_crosscheck",
        {**STRICT, "flag_mismatch_count": None},
        "document_crosscheck_rule_counts_check",
    ),
    (
        "value-unit-range-count",
        "document_crosscheck",
        {"agreement_rule": "value-unit", "range_mismatch_count": 1, "flag_mismatch_count": 0},
        "document_crosscheck_rule_counts_check",
    ),
    (
        "no-rule-flag-count",
        "document_crosscheck",
        {"range_mismatch_count": 0, "flag_mismatch_count": 2},
        "document_crosscheck_rule_counts_check",
    ),
    (
        "outcome-unknown",
        "crosscheck_item",
        {"outcome": "close_enough"},
        "crosscheck_item_outcome_check",
    ),
    (
        "range-mismatch-one-reading",
        "crosscheck_item",
        {"outcome": "range_mismatch", "model_value": None, "model_unit": None},
        "crosscheck_item_outcome_shape_check",
    ),
    (
        "flag-mismatch-one-reading",
        "crosscheck_item",
        {"outcome": "flag_mismatch", "local_value": None, "local_unit": None, "match_key": None},
        "crosscheck_item_outcome_shape_check",
    ),
    (
        "local-reference-empty",
        "crosscheck_item",
        {"local_reference": ""},
        "crosscheck_item_local_reference_check",
    ),
    (
        "local-reference-long",
        "crosscheck_item",
        {"local_reference": "r" * 241},
        "crosscheck_item_local_reference_check",
    ),
    (
        "model-reference-empty",
        "crosscheck_item",
        {"model_reference": ""},
        "crosscheck_item_model_reference_check",
    ),
    (
        "model-reference-long",
        "crosscheck_item",
        {"model_reference": "r" * 241},
        "crosscheck_item_model_reference_check",
    ),
    ("local-flag-empty", "crosscheck_item", {"local_flag": ""}, "crosscheck_item_local_flag_check"),
    (
        "local-flag-long",
        "crosscheck_item",
        {"local_flag": "H" * 9},
        "crosscheck_item_local_flag_check",
    ),
    ("model-flag-empty", "crosscheck_item", {"model_flag": ""}, "crosscheck_item_model_flag_check"),
    (
        "model-flag-long",
        "crosscheck_item",
        {"model_flag": "↑" * 9},
        "crosscheck_item_model_flag_check",
    ),
    (
        "flag-without-model-reading",
        "crosscheck_item",
        {"outcome": "local_only", "model_value": None, "model_unit": None, "model_flag": "H"},
        "crosscheck_item_reading_extra_check",
    ),
    (
        "range-without-model-reading",
        "crosscheck_item",
        {
            "outcome": "local_only",
            "model_value": None,
            "model_unit": None,
            "model_reference": "70 a 99",
        },
        "crosscheck_item_reading_extra_check",
    ),
    (
        "range-without-local-reading",
        "crosscheck_item",
        {**UNRECOGNISED, "local_reference": "70 a 99"},
        "crosscheck_item_reading_extra_check",
    ),
    (
        "flag-without-local-reading",
        "crosscheck_item",
        {**UNRECOGNISED, "local_flag": "L"},
        "crosscheck_item_reading_extra_check",
    ),
    ("agreement-unknown", "lab_result", {"agreement": "value-unit"}, "lab_result_agreement_check"),
    ("agreement-empty", "lab_result", {"agreement": ""}, "lab_result_agreement_check"),
    (
        "agreement-on-owner-approval",
        "lab_result",
        {"agreement": "scan-strict", "verification": "owner"},
        "lab_result_agreement_verification_check",
    ),
    (
        "agreement-on-typed-result",
        "lab_result",
        {
            "agreement": "scan-strict",
            "verification": "owner",
            "document_id": None,
            "source_page": None,
            "match_key": None,
            "exam_key": None,
        },
        "lab_result_agreement_verification_check",
    ),
    (
        "hashes-fewer-than-pages",
        "egress_log",
        {"page_sha256": [HASH]},
        "egress_log_page_sha256_check",
    ),
    (
        "hashes-more-than-pages",
        "egress_log",
        {"page_sha256": [HASH, HASH2, HASH]},
        "egress_log_page_sha256_check",
    ),
    ("hashes-empty", "egress_log", {"page_sha256": []}, "egress_log_page_sha256_check"),
    (
        "hash-upper-case",
        "egress_log",
        {"page_sha256": [HASH, HASH2.upper()]},
        "egress_log_page_sha256_check",
    ),
    (
        "hash-short",
        "egress_log",
        {"page_sha256": [HASH, HASH2[:-1]]},
        "egress_log_page_sha256_check",
    ),
    (
        "hash-long",
        "egress_log",
        {"page_sha256": [HASH, HASH2 + "0"]},
        "egress_log_page_sha256_check",
    ),
    (
        "hash-with-comma",
        "egress_log",
        {"page_sha256": [f"{HASH},{HASH2}", HASH2]},
        "egress_log_page_sha256_check",
    ),
    ("hash-null", "egress_log", {"page_sha256": [HASH, None]}, "egress_log_page_sha256_check"),
    (
        "hashes-two-dimensional",
        "egress_log",
        {"page_sha256": [[HASH], [HASH2]]},
        "egress_log_page_sha256_check",
    ),
    (
        "hashes-from-zero",
        "egress_log",
        {"page_sha256": f"[0:1]={{{HASH},{HASH2}}}"},
        "egress_log_page_sha256_check",
    ),
]
BUILDERS = {
    "document_crosscheck": crosscheck_row,
    "crosscheck_item": item_row,
    "lab_result": result_row,
    "egress_log": egress_row,
}
VALID = [
    ("crosscheck-before-0014", "document_crosscheck", {}),
    (
        "crosscheck-value-unit",
        "document_crosscheck",
        {"agreement_rule": "value-unit", "range_mismatch_count": 0, "flag_mismatch_count": 0},
    ),
    ("crosscheck-value-unit-no-counts", "document_crosscheck", {"agreement_rule": "value-unit"}),
    ("crosscheck-strict", "document_crosscheck", STRICT),
    (
        "item-range-mismatch",
        "crosscheck_item",
        {"outcome": "range_mismatch", "local_reference": "70-99", "model_reference": "70 a 99"},
    ),
    (
        "item-flag-mismatch",
        "crosscheck_item",
        {"outcome": "flag_mismatch", "local_flag": None, "model_flag": "↑"},
    ),
    (
        "item-agree-full",
        "crosscheck_item",
        {
            "local_reference": "r" * 240,
            "model_reference": "(22 a 444)",
            "local_flag": "H" * 8,
            "model_flag": "H",
        },
    ),
    ("item-unrecognised", "crosscheck_item", {**UNRECOGNISED}),
    ("result-strict", "lab_result", {"agreement": "scan-strict"}),
    ("result-owner", "lab_result", {"verification": "owner"}),
    ("egress-before-0014", "egress_log", {}),
    ("egress-hashes", "egress_log", {"page_sha256": [HASH, HASH2]}),
]


def seed_document(conn) -> None:
    """The document and a crosscheck record the item cases hang off."""
    insert(conn, "clinical_document", document_row())
    insert(conn, "document_crosscheck", crosscheck_row())


@pytest.fixture(scope="module")
def app_conn(postgres_server, postgres_roles, template):
    database = new_db(postgres_server, postgres_roles, template)
    try:
        with database.connect(postgres_roles.app) as conn:
            seed_document(conn)
        conn = database.connect(postgres_roles.app, autocommit=False)
        try:
            yield conn
        finally:
            conn.close()
    finally:
        postgres_server.drop_database(database.name)


@pytest.fixture
def tx(app_conn):
    try:
        yield app_conn
    finally:
        app_conn.rollback()


def write(conn, table: str, changes: dict) -> None:
    row = BUILDERS[table](**changes)
    if table == "document_crosscheck":
        # One record per document: a fresh document for each.
        other = uuid.uuid4()
        insert(conn, "clinical_document", document_row(other))
        row["document_id"] = other
    if table == "egress_log" and isinstance(row.get("page_sha256"), str):
        columns = [c for c in row if c != "page_sha256"]
        conn.execute(
            sql.SQL(
                "INSERT INTO health.egress_log ({}, page_sha256) VALUES ({}, %s::text[])"
            ).format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() * len(columns)),
            ),
            [*(row[c] for c in columns), row["page_sha256"]],
        )
        return
    if table == "crosscheck_item":
        row["ordinal"] = conn.execute(
            "SELECT coalesce(max(ordinal) + 1, 0) FROM health.crosscheck_item"
        ).fetchone()[0]
    insert(conn, table, row)


@postgres
@pytest.mark.parametrize(
    ("table", "changes"), [case[1:] for case in VALID], ids=[case[0] for case in VALID]
)
def test_valid_rows_of_each_new_shape_insert(tx, table, changes):
    write(tx, table, changes)


@postgres
@pytest.mark.parametrize(
    ("table", "changes", "constraint"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_each_0014_constraint_rejects_a_failing_insert(tx, table, changes, constraint):
    with pytest.raises(psycopg.Error) as caught, tx.transaction():
        write(tx, table, changes)
    assert (caught.value.sqlstate, caught.value.diag.constraint_name) == (CHECK, constraint)


@postgres
def test_every_0014_constraint_has_a_case_and_exists(app_conn):
    covered = {case[3] for case in CASES}
    assert covered == NEW_CONSTRAINTS | REPLACED_CONSTRAINTS
    present = {
        row[0]
        for row in app_conn.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = ANY(%s::regclass[])",
            ([f"health.{table}" for table in TABLES],),
        )
    }
    app_conn.rollback()
    assert covered <= present


@postgres
def test_phi_app_can_write_hashes_with_a_send_but_never_change_them(tx):
    send = egress_row(page_sha256=[HASH, HASH2])
    insert(tx, "egress_log", send)
    for statement in (
        "UPDATE health.egress_log SET page_sha256 = NULL",
        "UPDATE health.egress_log SET page_sha256[1] = page_sha256[2]",
        "DELETE FROM health.egress_log",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), tx.transaction():
            tx.execute(statement)
    assert tx.execute(
        "SELECT page_sha256 FROM health.egress_log WHERE egress_id = %s", (send["egress_id"],)
    ).fetchone()[0] == [HASH, HASH2]


# --------------------------------------------------------------------------- upgrade from 0013


def catalogue(conn) -> dict:
    """Constraints, columns, table files and grants of every health table."""
    return {
        "constraints": conn.execute(
            "SELECT r.relname, c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c"
            " JOIN pg_class r ON r.oid = c.conrelid JOIN pg_namespace n ON n.oid = r.relnamespace"
            " WHERE n.nspname = 'health' ORDER BY 1, 2"
        ).fetchall(),
        "columns": conn.execute(
            "SELECT table_name, column_name, data_type, is_nullable, column_default"
            " FROM information_schema.columns WHERE table_schema = 'health'"
            " ORDER BY 1, ordinal_position"
        ).fetchall(),
        "files": conn.execute(
            "SELECT c.relname, pg_relation_filenode(c.oid) FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health' AND c.relkind IN ('r', 'i')"
            " ORDER BY 1"
        ).fetchall(),
        "grants": conn.execute(
            "SELECT c.relname, c.relacl::text FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health'"
            " AND c.relkind IN ('r', 'v', 'S') ORDER BY 1"
        ).fetchall(),
    }


def old_rows(conn) -> dict:
    """Every row of the four tables, on the columns they had before 0014."""
    found = {}
    for table in TABLES:
        columns = [
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'health'"
                " AND table_name = %s AND column_name <> ALL(%s) ORDER BY ordinal_position",
                (table, list(NEW_COLUMNS[table])),
            )
        ]
        listed = sql.SQL(", ").join(map(sql.Identifier, columns))
        found[table] = conn.execute(
            sql.SQL("SELECT {} FROM {} ORDER BY {}").format(
                listed, sql.Identifier("health", table), listed
            )
        ).fetchall()
    return found


def seed_before_0014(conn) -> None:
    """A lab report checked under ADR-014, its machine-checked result, a typed result and a
    send, written as phi_app at 0013."""
    insert(conn, "clinical_document", document_row())
    insert(
        conn,
        "document_review",
        {
            "document_id": DOCUMENT,
            "extractor_version": 6,
            "extraction": "review",
            "detected_kind": "lab",
        },
    )
    insert(
        conn,
        "review_candidate",
        {
            "document_id": DOCUMENT,
            "ordinal": 0,
            "exam_key": "ferritin",
            "name": "Ferritin",
            "value_text": "222",
            "unit": "ng/mL",
            "reference_range": "22 a 444",
            "source_page": 1,
            "match_key": "k-ferritin",
        },
    )
    insert(
        conn,
        "document_crosscheck",
        crosscheck_row(
            date_status="agreed",
            date_local=date(2011, 2, 13),
            date_used=date(2011, 2, 13),
            date_model=["13/02/2011"],
            agree_count=1,
            local_only_count=1,
            imported=1,
        ),
    )
    insert(conn, "crosscheck_item", item_row(match_key="k-ferritin", saved=True))
    insert(
        conn,
        "crosscheck_item",
        item_row(
            ordinal=1,
            outcome="local_only",
            exam_key="tsh",
            name="TSH",
            local_value="3,3",
            local_unit="mUI/L",
            model_value=None,
            model_unit=None,
            match_key="k-tsh",
        ),
    )
    insert(conn, "lab_result", result_row(match_key="k-ferritin", reference_range="22 a 444"))
    insert(
        conn,
        "lab_result",
        result_row(
            name="Synthetic marker",
            exam_key=None,
            value_text="4,2",
            unit="mg/L",
            document_id=None,
            source_page=None,
            match_key=None,
            verification="owner",
        ),
    )
    insert(conn, "egress_log", egress_row())


@postgres
def test_0014_on_a_0013_database_changes_no_row_file_grant_or_other_constraint(
    empty_db, postgres_roles
):
    with empty_db.connect(postgres_roles.migrator) as conn:
        apply(conn, initialize=initialise(), target=13)
    with empty_db.connect(postgres_roles.app) as conn:
        seed_before_0014(conn)
    with empty_db.connect(postgres_roles.migrator) as conn:
        before, rows = catalogue(conn), old_rows(conn)
        assert "applied 0014_ocr_agreement" in apply(conn, target=14)
        after = catalogue(conn)
        assert old_rows(conn) == rows
        # No table or index file is rewritten, and every grant is kept.
        assert after["files"] == before["files"]
        assert after["grants"] == before["grants"]
        # Only the 0014 constraints are new, and only the three replaced ones changed.
        old = {(t, name): d for t, name, d in before["constraints"]}
        new = {(t, name): d for t, name, d in after["constraints"]}
        assert {name for _, name in new.keys() - old.keys()} == NEW_CONSTRAINTS
        assert not old.keys() - new.keys()
        assert {name for key in old if old[key] != new[key] for name in key[1:]} == (
            REPLACED_CONSTRAINTS
        )
        # Only the 0014 columns are new: nullable, with no default, and nothing is backfilled.
        added = set(after["columns"]) - set(before["columns"])
        assert {(t, c) for t, c, *_ in added} == {
            (t, c) for t, columns in NEW_COLUMNS.items() for c in columns
        }
        assert all(nullable == "YES" and default is None for *_, nullable, default in added)
        for table, columns in NEW_COLUMNS.items():
            counted = sql.SQL(", ").join(
                sql.SQL("count({})").format(sql.Identifier(c)) for c in columns
            )
            assert set(
                conn.execute(
                    sql.SQL("SELECT {} FROM {}").format(counted, sql.Identifier("health", table))
                ).fetchone()
            ) == {0}, table
        # The statements run again without error or change.
        conn.execute(FILE.read_text("utf-8"))
        assert catalogue(conn) == after and old_rows(conn) == rows
        assert migrate.status(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
        # The reads the store runs, on this connection: no new key on an old record.
        reader = ClinicalStore.__new__(ClinicalStore)
        entry = reader._documents(conn)[DOCUMENT.hex]
        results = ClinicalStore._results(conn)
    record = entry["_crosscheck"]
    assert "agreement_rule" not in record
    # The 0004 counts only. Changed deliberately (OCR-AGREE-07): panel_crosscheck.OUTCOMES now
    # also lists the two scan-strict outcomes, which a record from before 0014 does not have.
    assert set(record["counts"]) == {
        *panel_crosscheck.OUTCOMES[:5],
        "unrecognised",
        "not_covered",
    }
    assert set(panel_crosscheck.OUTCOMES[5:]) == {"range_mismatch", "flag_mismatch"}
    assert [item["local"] for item in record["items"]] == [
        {"unit": "ng/mL", "value": "222"},
        {"unit": "mUI/L", "value": "3,3"},
    ]
    assert record["items"][0]["model"] == {"unit": "ng/mL", "value": "222"}
    assert not any("agreement" in result for result in results)
    with empty_db.connect(postgres_roles.app) as conn:
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK


# --------------------------------------------------------------------------- the store


def reading(value, unit, reference=None, flag=None) -> dict:
    return {"value": value, "unit": unit, "reference": reference, "flag": flag}


def item(exam_key, name, outcome, local, model, page=1) -> dict:
    return {
        "exam_key": exam_key,
        "name": name,
        "page": page,
        "outcome": outcome,
        "local": local,
        "model": model,
        "duplicate": False,
        "date_mismatch": False,
        "saved": False,
    }


def strict_record(**changes) -> dict:
    """A scan-strict record over the LAB candidates (Ferritin 222 ng/mL [22 a 444] *, TSH 3,3,
    Glucose 88), as OCR-AGREE-07 is to build it: every reading names its range and flag."""
    record = {
        "at": "2026-03-01T08:00:00Z",
        "model": "anthropic/claude-opus-5.5-20260921",
        "model_requested": "anthropic/claude-opus-5.5",
        "provider": {"zdr": True},
        "pages_sent": [1],
        "pages_total": 1,
        "agreement_rule": "scan-strict",
        "items": [
            item(
                "ferritin",
                "Ferritin",
                "agree",
                reading("222", "ng/mL", "22 a 444", "*"),
                reading("222", "ng/mL", "22 a 444", "*"),
            ),
            item(
                "tsh",
                "TSH",
                "flag_mismatch",
                reading("3,3", "mUI/L"),
                reading("3,3", "mUI/L", None, "↑"),
            ),
            item(
                "glucose",
                "Glucose",
                "range_mismatch",
                reading("88", "mg/dL"),
                reading("88", "mg/dL", "70 a 99", None),
            ),
            item("zinc", "Zinc", "model_only", None, reading("111,0", "µg/dL", "55 a 155")),
        ],
        "unrecognised": [],
        "date": {
            "status": "agreed",
            "local": "2011-02-13",
            "model": ["13/02/2011"],
            "used": "2011-02-13",
        },
    }
    record["items"][3]["printed_name"] = "Zinco"
    record.update(changes)
    return record


def canonical(value):
    return json.loads(_encoded(value))


def ocr_review() -> dict:
    """The LAB review as Windows OCR read it: a scan-strict record may only be saved over a
    stored review read by OCR (OCR-AGREE-12-FIX, review L1). Windows rows stay offered."""
    return review_of(LAB, method="ocr", ocr_engine="windows")


def lab_document(store, review: dict | None = None) -> str:
    review = ocr_review() if review is None else review
    summary, _ = store.capture_document({**doc_fields(), "_review": review}, pdf("ocr"))
    return summary["id"]


@postgres
def test_a_scan_strict_record_saves_marked_results_and_reads_back_every_field(store, pg):
    document = lab_document(store)
    stored = store.record_crosscheck(document, strict_record(), "2011-02-13")
    assert stored["imported"] == 1 and stored["agreement_rule"] == "scan-strict"
    assert stored["counts"] == {
        "agree": 1,
        "value_mismatch": 0,
        "unit_mismatch": 0,
        "local_only": 0,
        "model_only": 1,
        "range_mismatch": 1,
        "flag_mismatch": 1,
        "unrecognised": 0,
        "not_covered": 0,
    }
    # The record reads back exactly as stored, in the SQLite store's canonical form.
    assert store.review(document)["crosscheck"] == canonical(stored)
    (saved,) = [r for r in store.results() if r.get("document_id") == document]
    assert (saved["name"], saved["value"], saved["agreement"], saved["verification"]) == (
        "Ferritin",
        "222",
        "scan-strict",
        "machine-checked",
    )
    assert saved["printed_flag"] == "*" and saved["reference_range"] == "22 a 444"
    assert pg.query(
        "SELECT agreement_rule, range_mismatch_count, flag_mismatch_count"
        " FROM health.document_crosscheck"
    ) == [("scan-strict", 1, 1)]
    assert pg.query(
        "SELECT outcome, local_reference, local_flag, model_reference, model_flag"
        " FROM health.crosscheck_item ORDER BY ordinal"
    ) == [
        ("agree", "22 a 444", "*", "22 a 444", "*"),
        ("flag_mismatch", None, None, None, "↑"),
        ("range_mismatch", None, None, "70 a 99", None),
        ("model_only", None, None, "55 a 155", None),
    ]
    # Section 12: every value saved this way, by document.
    assert pg.query(
        "SELECT document_id, name FROM health.lab_result WHERE agreement = 'scan-strict'"
        " ORDER BY document_id, created_at"
    ) == [(uuid.UUID(hex=document), "Ferritin")]
    # Section 14: the records to delete before older code runs.
    assert pg.query(
        "SELECT count(*) FROM health.document_crosscheck WHERE agreement_rule = 'scan-strict'"
    ) == [(1,)]
    # A re-run replaces the record and keeps the saved result.
    again = store.record_crosscheck(document, strict_record(), "2011-02-13")
    assert again["imported"] == 0 and len(store.results()) == 1


@postgres
def test_a_value_unit_record_with_the_new_keys_matches_the_sqlite_store(pair, clock):
    document = pair.upload(doc_fields(), pdf("text"), review_of(LAB))
    record = strict_record(agreement_rule="value-unit")
    record["items"] = [
        item(
            "ferritin",
            "Ferritin",
            "agree",
            {"value": "222", "unit": "ng/mL"},
            {"value": "222", "unit": "ng/mL", "reference": "22 a 444"},
        ),
        item(
            "tsh",
            "TSH",
            "value_mismatch",
            {"value": "3,3", "unit": "mUI/L"},
            {"value": "33", "unit": "mUI/L"},
        ),
    ]
    pair.same("record_crosscheck", document, record, "2011-02-13")
    reviewed = pair.same("review", document)
    assert reviewed["crosscheck"]["agreement_rule"] == "value-unit"
    results = pair.same("results")
    assert not any("agreement" in result for result in results)
    pair.same("status")


@postgres
def test_page_hashes_are_written_with_the_send_and_read_back(pair):
    fields = {
        "document_id": "a" * 32,
        "title": "Synthetic",
        "at": "2026-03-01T08:00:00Z",
        "model": "synthetic/model",
        "pages": [1, 2],
        "page_count": 2,
        "provider": {"zdr": True},
        "status": "started",
        "requests": 0,
    }
    pair.same("log_egress", fields)
    pair.same("log_egress", {**fields, "page_sha256": [HASH, HASH2]})
    sends = pair.same("egress")
    assert [send.get("page_sha256") for send in sends] == [[HASH, HASH2], None]


@postgres
@pytest.mark.parametrize(
    "change",
    [
        {"agreement_rule": "loose"},
        {"agreement_rule": "value-unit"},  # the new outcomes are scan-strict only
        {"items": [item("tsh", "TSH", "flag_mismatch", reading("3,3", "mUI/L"), None)]},
        {
            "items": [
                item(
                    "tsh",
                    "TSH",
                    "agree",
                    reading("3,3", "mUI/L", None, ""),
                    reading("3,3", "mUI/L"),
                )
            ]
        },
        {
            "items": [
                item(
                    "tsh",
                    "TSH",
                    "agree",
                    reading("3,3", "mUI/L"),
                    reading("3,3", "mUI/L", None, "H" * 9),
                )
            ]
        },
        {
            "items": [
                item(
                    "tsh",
                    "TSH",
                    "agree",
                    reading("3,3", "mUI/L", "r" * 241),
                    reading("3,3", "mUI/L"),
                )
            ]
        },
        {
            "items": [
                item(
                    "tsh",
                    "TSH",
                    "agree",
                    {**reading("3,3", "mUI/L"), "note": "x"},
                    reading("3,3", "mUI/L"),
                )
            ]
        },
    ],
    ids=[
        "rule-unknown",
        "strict-outcome-under-value-unit",
        "flag-mismatch-one-reading",
        "flag-empty",
        "flag-long",
        "reference-long",
        "reading-extra-key",
    ],
)
def test_the_store_refuses_what_the_checks_refuse_before_writing(store, pg, change):
    # A value-unit record is only ever saved over a review not read by OCR (review L1).
    plain = change.get("agreement_rule") == "value-unit"
    document = lab_document(store, review_of(LAB) if plain else None)
    with pytest.raises(ClinicalRecordRejected):
        store.record_crosscheck(document, strict_record(**change), "2011-02-13")
    assert pg.query("SELECT count(*) FROM health.lab_result") == [(0,)]
    assert pg.query("SELECT count(*) FROM health.document_crosscheck") == [(0,)]


def test_the_validators_mirror_the_count_and_result_checks():
    base = {
        **strict_record(),
        "imported": 0,
        "pending": 0,
        "model_pending": 0,
        "counts": {**dict.fromkeys(store_module._COUNT_FIELDS, 0)},
    }
    with pytest.raises(ClinicalRecordRejected):  # scan-strict without its counts
        store_module._record_row(base)
    strict_counts = {**base["counts"], "range_mismatch": 0, "flag_mismatch": 0}
    assert store_module._record_row({**base, "counts": strict_counts})[-3:] == ("scan-strict", 0, 0)
    for counts in ({**strict_counts, "flag_mismatch": -1}, {**base["counts"], "range_mismatch": 0}):
        with pytest.raises(ClinicalRecordRejected):
            store_module._record_row({**base, "counts": counts})
    loose = {**base, "agreement_rule": "value-unit"}
    with pytest.raises(ClinicalRecordRejected):  # a value-unit record compares no range
        store_module._record_row({**loose, "counts": {**strict_counts, "range_mismatch": 1}})
    assert store_module._record_row({**loose, "counts": strict_counts})[-3:] == ("value-unit", 0, 0)
    older = {key: value for key, value in base.items() if key != "agreement_rule"}
    assert store_module._record_row(older)[-3:] == (None, None, None)
    result = {
        "date": "2011-02-13",
        "name": "Ferritin",
        "value": "222",
        "unit": "ng/mL",
        "document_id": "a" * 32,
        "source_page": 1,
        "agreement": "scan-strict",
    }
    with pytest.raises(ClinicalRecordRejected):  # an owner approval is never marked
        store_module._result_row(result, None)
    with pytest.raises(ClinicalRecordRejected):
        store_module._result_row(
            {**result, "verification": "machine-checked", "agreement": "value-unit"}, None
        )
    assert (
        store_module._result_row({**result, "verification": "machine-checked"}, None)[-1]
        == "scan-strict"
    )
    for hashes in ([HASH], [HASH, HASH2.upper()], [HASH, HASH2[:-1]], "ab", [HASH, None]):
        with pytest.raises(ClinicalRecordRejected):
            store_module._page_hashes(hashes, 2)
    assert store_module._page_hashes(None, 2) is None


def legacy_store(tmp_path) -> SqliteClinicalStore:
    home = tmp_path / "legacy-home"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    return SqliteClinicalStore(home)


@postgres
def test_import_all_carries_the_rule_readings_marks_and_hashes(store, tmp_path):
    legacy = legacy_store(tmp_path)
    summary, _ = legacy.capture_document({**doc_fields(), "_review": ocr_review()}, pdf("import"))
    document = summary["id"]
    legacy.record_crosscheck(document, strict_record(), "2011-02-13")
    legacy.log_egress(
        {
            "document_id": document,
            "title": "Synthetic",
            "at": "2026-03-01T08:00:00Z",
            "model": "synthetic/model",
            "pages": [1],
            "page_count": 1,
            "provider": {"zdr": True},
            "page_sha256": [HASH],
        }
    )
    export = legacy.export_all()
    # What the SQLite store holds once OCR-AGREE-07 counts the new outcomes and marks the
    # result it saves under the full rule.
    (entry,) = export["documents"]
    entry["fields"]["_crosscheck"]["counts"].update(range_mismatch=1, flag_mismatch=1)
    (result,) = export["results"]
    result["fields"]["agreement"] = "scan-strict"
    checked = store.import_all(copy.deepcopy(export), dry_run=True)
    assert checked["refused"] == 0
    # Refusals are counted, not written.
    broken = copy.deepcopy(export)
    broken["egress"][0]["fields"]["page_sha256"] = [HASH.upper()]
    del broken["results"][0]["fields"]["verification"]
    assert store.import_all(broken, dry_run=True)["refused"] == 2
    assert store.import_all(copy.deepcopy(export)) == checked
    assert store.review(document)["crosscheck"] == canonical(entry["fields"]["_crosscheck"])
    (imported,) = store.results()
    assert imported == {"id": result["id"], **canonical(result["fields"])}
    assert store.egress()[0]["page_sha256"] == [HASH]


@postgres
def test_an_unusable_model_flag_must_be_left_out_of_the_reading(store):
    """A model flag over 8 characters never agrees (security L1) and cannot be stored: the
    caller keeps the flag_mismatch outcome and leaves the flag out (hand-back note)."""
    document = lab_document(store)
    record = strict_record()
    record["items"][1]["model"]["flag"] = None
    stored = store.record_crosscheck(document, record, "2011-02-13")
    assert stored["counts"]["flag_mismatch"] == 1


# --------------------------------------------------------------------------- backup and restore


@postgres
def test_backup_carries_the_0014_columns_and_the_drill_restores_them(
    postgres_server, db, empty_db, postgres_roles, tmp_path
):
    if postgres_server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")
    query = {
        "document_crosscheck": "SELECT document_id, agreement_rule, range_mismatch_count,"
        " flag_mismatch_count FROM health.document_crosscheck ORDER BY 1",
        "crosscheck_item": "SELECT document_id, ordinal, outcome, local_reference, local_flag,"
        " model_reference, model_flag FROM health.crosscheck_item ORDER BY 1, 2",
        "lab_result": "SELECT result_id, agreement FROM health.lab_result ORDER BY 1",
        "egress_log": "SELECT egress_id, page_sha256 FROM health.egress_log ORDER BY 1",
    }
    with db.connect(postgres_roles.app) as conn:
        insert(conn, "clinical_document", document_row())
        insert(conn, "document_crosscheck", crosscheck_row(**STRICT))
        insert(
            conn,
            "crosscheck_item",
            item_row(
                local_reference="22 a 444",
                local_flag="*",
                model_reference="22 a 444",
                model_flag="*",
            ),
        )
        insert(
            conn, "crosscheck_item", item_row(ordinal=1, outcome="flag_mismatch", model_flag="↑")
        )
        insert(conn, "lab_result", result_row(agreement="scan-strict"))
        insert(conn, "egress_log", egress_row(page_sha256=[HASH, HASH2]))
        insert(conn, "egress_log", egress_row())
        rows = {table: conn.execute(statement).fetchall() for table, statement in query.items()}
    with db.connect(postgres_roles.migrator) as conn:
        before = maintenance.table_counts(conn, "health")
    prefix = (postgres_server.docker_cli or "docker", "exec", "-i", postgres_server.container_id)
    source = maintenance.DumpSource(
        "health", db.name, lambda: db.connect(postgres_roles.migrator, autocommit=False), prefix
    )
    result = maintenance.backup_database(
        source, backup_key=BACKUP_KEY, root=tmp_path, kind="manual", stamp=T0
    )
    assert result.manifest["tables"] == before
    assert maintenance.verify_backup(result.path, BACKUP_KEY)["schema_version"] == max(
        m.version for m in migrate.load_migrations(MIGRATIONS)
    )
    raw = result.path.read_bytes() + maintenance.manifest_path(result.path).read_bytes()
    assert HASH.encode() not in raw and b"scan-strict" not in raw  # the file is encrypted
    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=prefix, database=empty_db.name)
    with empty_db.connect(postgres_roles.migrator) as conn:
        lines = maintenance.check_restored(
            conn, result.manifest, root_key=exam_plan.STORE_KEY, migrations_dir=MIGRATIONS
        )
        assert "key check: passed" in lines
    with empty_db.connect(postgres_roles.app) as conn:
        assert {
            table: conn.execute(statement).fetchall() for table, statement in query.items()
        } == rows
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE health.egress_log SET page_sha256 = NULL")


def test_the_sqlite_store_keeps_the_new_keys_as_given(tmp_path):
    """The JSON store needs no migration (OCR_AGREEMENT 13): it keeps every key it is given."""
    legacy = legacy_store(tmp_path)
    send = legacy.log_egress(
        {"document_id": "a" * 32, "pages": [1], "page_count": 1, "page_sha256": [HASH]}
    )
    assert legacy.egress()[0] == {
        "id": send,
        "document_id": "a" * 32,
        "pages": [1],
        "page_count": 1,
        "page_sha256": [HASH],
    }
