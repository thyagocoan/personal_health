"""Schema tests for research migration 0007_exam_intervals (EXAMS-02).

Criteria: docs/architecture/PANEL_EXAM_PLANNING.md 5.5 and section 14, row EXAMS-02:

* the 5.5 DDL (revision 2): ``interval_extraction`` and ``interval_mention`` with every closed
  set and limit, the M7 location columns with their pairing check and the ER1 rule (a population
  other than ``not_stated`` needs its verbatim span), each named constraint tripped by a failing
  insert, and NOT NULL where designed;
* ``model_request_feature_check`` is widened to ``interval_extract`` under the same name; rows
  written before 0007 stay valid and unchanged, the table is not rewritten, and the owner flags
  stay false for the new feature;
* grants both ways: ``phi_research_job`` writes both tables, ``phi_research_ui`` only reads,
  the health roles have nothing and cannot connect, and the research roles cannot reach the
  health database;
* no other table changes: catalogue snapshots before and after 0007 differ only in the widened
  check;
* deleting an item or an extraction takes its mentions with it; a topic with mentions cannot be
  deleted;
* a backup made by ``localdb.maintenance`` carries both tables and restores them with their
  grants.

``PHI_EXPLAIN_VOLUME=<mentions>`` adds ``EXPLAIN (ANALYZE, BUFFERS)`` of the route, queue,
replacement and lookup queries on that many synthetic mentions (print with ``-s``).

All data here is synthetic. Everything except the file checks needs ``pytest --postgres``.
"""

from __future__ import annotations

import io
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api.localdb import maintenance, migrate

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
FILE = MIGRATIONS / "0007_exam_intervals.sql"
MIGRATOR, JOB, UI = "phi_research_migrator", "phi_research_job", "phi_research_ui"
HEALTH_ROLES = ("phi_migrator", "phi_app")
NEW_TABLES = ("interval_extraction", "interval_mention")
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
BACKUP_KEY = bytes(range(140, 172))
MODEL = "anthropic/claude-haiku-5.5"
QUOTE = "Serum ferritin was measured every 6 months in adults on long-term iron therapy."
OLD_FEATURES = (
    "summary", "embed_bulk", "expand", "rerank", "answer", "price_refresh", "chat_expand",
    "chat_rerank", "chat_answer", "nutrition_plan", "nutrition_targets",
)  # fmt: skip
QUESTION_FEATURES = {"expand", "rerank", "answer", "chat_expand", "chat_rerank", "chat_answer",
                     "nutrition_plan", "nutrition_targets"}  # fmt: skip


def code_lines(path: Path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


# --------------------------------------------------------------------------- file (Docker-free)


def test_0007_is_the_next_contiguous_transactional_file():
    loaded = migrate.load_migrations(MIGRATIONS)
    labels = [m.label for m in loaded]
    assert labels[5:7] == ["0006_chat", "0007_exam_intervals"]
    migration = loaded[6]
    assert migration.version == 7 and migration.transactional
    assert migration.checksum == migrate.checksum(FILE.read_bytes())
    assert b"\r\n" not in FILE.read_bytes()


def test_0007_touches_only_the_research_schema_and_alters_only_the_feature_check():
    text = code_lines(FILE)
    for name in re.findall(
        r"\b(?:CREATE\s+(?:TABLE|INDEX\s+\w+\s+ON)|REFERENCES|ON\s+TABLE|ALTER\s+TABLE)\s+([\w.]+)",
        text, re.IGNORECASE,
    ):
        assert name.startswith("research."), name
    assert not re.search(r"\bhealth\.|\bphi_app\b|\bphi_migrator\b|\bphi_local\b", text)
    assert not re.search(r"DEFAULT\s+PRIVILEGES|schema_migrations|store_identity", text)
    assert re.findall(r"ALTER\s+TABLE\s+([\w.]+)", text) == ["research.model_request"]
    assert re.findall(r"(DROP|ADD)\s+CONSTRAINT\s+(\w+)", text) == [
        ("DROP", "model_request_feature_check"), ("ADD", "model_request_feature_check")]
    statements = re.sub(r"\bGRANT\b[^;]*;|\bON\s+DELETE\s+CASCADE\b", "", text, flags=re.IGNORECASE)
    assert not re.search(r"\b(?:DROP\s+(?:TABLE|COLUMN|INDEX)|ADD\s+COLUMN|UPDATE|DELETE|INSERT)\b",
                         statements, re.IGNORECASE)
    # Every constraint is named (the composite foreign key names itself on its own line).
    for match in re.finditer(r"\b(?:CHECK|PRIMARY KEY|UNIQUE|REFERENCES)\b", text):
        before = text[:match.start()]
        assert re.search(r"CONSTRAINT\s+\w+\s*(?:FOREIGN\s+KEY\s*\([^)]*\)\s*)?$", before), (
            text[max(0, match.start() - 80):match.end()])


# --------------------------------------------------------------------------- seed and builders


def insert(conn, table: str, row: dict, *, returning: str | None = None):
    columns = list(row)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier("research", table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    if returning:
        statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    cursor = conn.execute(statement, [row[c] for c in columns])
    return cursor.fetchone()[0] if returning else None


@dataclass
class Seed:
    item: uuid.UUID
    item_sha: bytes
    other: uuid.UUID


def seed(conn) -> Seed:
    """A source, two exam topics and two articles. Synthetic only."""
    insert(conn, "source", {"source_id": "pubmed", "host": "eutils.ncbi.nlm.nih.gov",
                            "terms_url": "https://example.org/terms",
                            "attribution": "Synthetic attribution",
                            "rights_reviewed_on": date(2026, 12, 11)})
    for key in ("exam:ferritin", "exam:vitamin_d"):
        insert(conn, "topic", {"topic_key": key, "label": "Synthetic topic", "group_key": "iron",
                               "origin": "catalogue", "query_version": "2026-12-11.1"})
    ids = []
    for pmid in (31000001, 31000002):
        sha = os.urandom(32)
        ids.append((insert(conn, "item", {
            "item_id": uuid.uuid4(), "canonical_key": f"pmid:{pmid}", "source_id": "pubmed",
            "kind": "article", "pmid": pmid, "title": "Synthetic article title",
            "rights_class": "abstract_only", "record_revision": "v1", "content_sha256": sha,
            "first_seen_at": T0, "last_seen_at": T0}, returning="item_id"), sha))
    insert(conn, "interval_extraction", extraction_row(ids[0][0], ids[0][1]))
    return Seed(ids[0][0], ids[0][1], ids[1][0])


def extraction_row(item_id, sha: bytes, **changes) -> dict:
    row = {"item_id": item_id, "content_sha256": sha, "basis": "abstract",
           "extractor": "interval_v1", "model": MODEL, "created_at": T0, "state": "passed",
           "topic_keys": ["exam:ferritin", "exam:vitamin_d"], "rejection_codes": [],
           "cost_usd": Decimal("0.000540")}
    row.update(changes)
    return row


def mention_row(s: Seed, **changes) -> dict:
    row = {"mention_id": uuid.uuid4(), "item_id": s.item, "content_sha256": s.item_sha,
           "basis": "abstract", "extractor": "interval_v1", "model": MODEL,
           "topic_key": "exam:ferritin", "ordinal": 1, "statement_kind": "authors_conclusion",
           "every_low": 6, "every_high": None, "unit": "months",
           "interval_as_printed": "every 6 months", "quote": QUOTE, "part": "abstract",
           "part_ordinal": 0, "quote_offset": 0, "population": "people_on_a_treatment",
           "population_span": "adults on long-term iron therapy",
           # M7 locations: the quote's length in the stored part, the interval within the
           # quote, and the population span's own part, ordinal and offset.
           "quote_length": len(QUOTE), "interval_offset": QUOTE.index("every 6 months"),
           "population_part": "abstract", "population_part_ordinal": 0,
           "population_offset": QUOTE.index("adults on long-term")}
    row.update(changes)
    return row


def builders(s: Seed) -> dict:
    return {
        # A second reading of the seeded item version, by the pre-filter.
        "interval_extraction": lambda: extraction_row(
            s.item, s.item_sha, extractor="prefilter_v1", model="none", state="no_cue",
            cost_usd=Decimal(0), topic_keys=["exam:ferritin"]),
        "interval_mention": lambda: mention_row(s),
    }


@dataclass
class Shared:
    conn: psycopg.Connection
    seed: Seed


@pytest.fixture(scope="module")
def shared(postgres_server, research_roles, research_template, health_standin,
           research_kit) -> Iterator[Shared]:
    db = research_kit.new_research_db(postgres_server, research_roles, health_standin,
                                      research_template)
    try:
        with db.connect(MIGRATOR) as conn:
            seeded = seed(conn)
        conn = db.connect(JOB, autocommit=False)
        try:
            yield Shared(conn, seeded)
        finally:
            conn.close()
    finally:
        postgres_server.drop_database(db.name)


@pytest.fixture
def tx(shared) -> Iterator[Shared]:
    try:
        yield shared
    finally:
        shared.conn.rollback()


# --------------------------------------------------------------------------- constraint cases

CHECK, UNIQUE, FOREIGN, NOT_NULL = "23514", "23505", "23503", "23502"
SAME_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")


@dataclass(frozen=True)
class Case:
    id: str
    table: str
    changes: dict
    sqlstate: str
    constraint: str
    first: dict | None = None


def C(table, constraint, changes, sqlstate=CHECK, **kwargs):
    return Case(f"{constraint}[{'-'.join(map(str, changes))}:{len(changes)}]", table, changes,
                sqlstate, constraint, **kwargs)


E, M = "interval_extraction", "interval_mention"
NO_SPAN = {"population_span": None, "population_part": None, "population_part_ordinal": None,
           "population_offset": None}
REJECTED = {"state": "rejected", "model": MODEL, "cost_usd": Decimal("0.0003")}
CASES = [
    C(E, "interval_extraction_basis_check", {"basis": "methods"}),
    C(E, "interval_extraction_content_sha256_check", {"content_sha256": b"\x01" * 31}),
    C(E, "interval_extraction_cost_usd_check", {"state": "passed", "model": MODEL,
                                                "cost_usd": Decimal("-0.000001")}),
    C(E, "interval_extraction_extractor_check", {"extractor": "Interval_v1"}),
    C(E, "interval_extraction_extractor_check", {"extractor": ""}),
    C(E, "interval_extraction_extractor_check", {"extractor": "a" * 33}),
    C(E, "interval_extraction_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C(E, "interval_extraction_model_check", {"state": "passed", "model": "a model"}),
    # 'none' and no cost exactly for no_cue
    C(E, "interval_extraction_no_cue_check", {"model": MODEL}),
    C(E, "interval_extraction_no_cue_check", {"state": "passed"}),
    C(E, "interval_extraction_no_cue_check", {"state": "none_found"}),
    C(E, "interval_extraction_no_cue_check", {"cost_usd": Decimal("0.000001")}),
    C(E, "interval_extraction_pkey", {}, UNIQUE, first={}),
    C(E, "interval_extraction_rejected_check", {**REJECTED, "rejection_codes": []}),
    C(E, "interval_extraction_rejected_check", {"state": "passed", "model": MODEL,
                                                "rejection_codes": ["schema"]}),
    C(E, "interval_extraction_rejected_check", {"rejection_codes": ["schema"]}),
    C(E, "interval_extraction_rejection_codes_check", {**REJECTED, "rejection_codes": ["Schema"]}),
    C(E, "interval_extraction_rejection_codes_check", {**REJECTED, "rejection_codes": ["a,b"]}),
    C(E, "interval_extraction_rejection_codes_check",
      {**REJECTED, "rejection_codes": ["schema", None]}),
    C(E, "interval_extraction_rejection_codes_check",
      {**REJECTED, "rejection_codes": [f"code-{n}" for n in range(33)]}),
    C(E, "interval_extraction_rejection_codes_check",
      {**REJECTED, "rejection_codes": [["schema"], ["quote-length"]]}),
    C(E, "interval_extraction_rejection_codes_check", {**REJECTED, "rejection_codes": [""]}),
    C(E, "interval_extraction_state_check", {"state": "done", "model": MODEL}),
    C(E, "interval_extraction_topic_keys_check", {"topic_keys": []}),
    C(E, "interval_extraction_topic_keys_check", {"topic_keys": ["activity:run"]}),
    C(E, "interval_extraction_topic_keys_check", {"topic_keys": ["exam:Ferritin"]}),
    C(E, "interval_extraction_topic_keys_check", {"topic_keys": ["exam:ferritin exam:iron"]}),
    C(E, "interval_extraction_topic_keys_check", {"topic_keys": ["exam:ferritin", None]}),
    C(E, "interval_extraction_topic_keys_check",
      {"topic_keys": [f"exam:t{n}" for n in range(33)]}),
    C(E, "interval_extraction_topic_keys_check",
      {"topic_keys": [["exam:ferritin"], ["exam:iron"]]}),
    C(M, "interval_mention_every_high_check", {"every_high": 6}),
    C(M, "interval_mention_every_high_check", {"every_high": 3}),
    C(M, "interval_mention_extraction_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C(M, "interval_mention_extraction_fkey", {"extractor": "interval_v2"}, FOREIGN),
    C(M, "interval_mention_interval_as_printed_check", {"interval_as_printed": ""}),
    C(M, "interval_mention_interval_as_printed_check", {"interval_as_printed": "x" * 65}),
    C(M, "interval_mention_ordinal_check", {"ordinal": 0}),
    C(M, "interval_mention_ordinal_check", {"ordinal": 13}),
    C(M, "interval_mention_ordinal_key", {"ordinal": 2}, UNIQUE, first={"ordinal": 2}),
    C(M, "interval_mention_part_basis_check", {"part": "full_text"}),
    C(M, "interval_mention_part_basis_check", {"population_part": "full_text"}),
    C(M, "interval_mention_part_check", {"part": "methods"}),
    C(M, "interval_mention_part_check", {"part": "trial_summary"}),
    C(M, "interval_mention_part_ordinal_check", {"part_ordinal": -1}),
    C(M, "interval_mention_pkey", {"mention_id": SAME_ID, "ordinal": 3}, UNIQUE,
      first={"mention_id": SAME_ID, "ordinal": 4}),
    C(M, "interval_mention_population_check", {"population": "adults"}),
    C(M, "interval_mention_population_span_check", {"population_span": ""}),
    # ER1: a population other than not_stated needs its span (and so its location).
    C(M, "interval_mention_population_span_required_check", NO_SPAN),
    C(M, "interval_mention_population_span_required_check",
      {**NO_SPAN, "population": "general_adults"}),
    # M7: the span and its three location columns come together or not at all.
    C(M, "interval_mention_population_location_check", {"population_offset": None}),
    C(M, "interval_mention_population_location_check", {"population_part": None}),
    C(M, "interval_mention_population_location_check", {"population_part_ordinal": None}),
    C(M, "interval_mention_population_location_check",
      {**NO_SPAN, "population": "not_stated", "population_part": "abstract"}),
    C(M, "interval_mention_population_location_check",
      {"population": "not_stated", "population_span": None}),
    C(M, "interval_mention_population_part_check", {"population_part": "methods"}),
    C(M, "interval_mention_population_part_ordinal_check", {"population_part_ordinal": -1}),
    C(M, "interval_mention_population_offset_check", {"population_offset": -1}),
    C(M, "interval_mention_quote_length_check", {"quote_length": 19}),
    C(M, "interval_mention_quote_length_check", {"quote_length": 601}),
    C(M, "interval_mention_interval_offset_check", {"interval_offset": -1}),
    C(M, "interval_mention_population_span_check", {"population_span": "x" * 201}),
    C(M, "interval_mention_quote_check", {"quote": "x" * 19}),
    C(M, "interval_mention_quote_check", {"quote": "x" * 601}),
    C(M, "interval_mention_quote_offset_check", {"quote_offset": -1}),
    C(M, "interval_mention_statement_kind_check", {"statement_kind": "opinion"}),
    C(M, "interval_mention_topic_key_check", {"topic_key": "activity:run"}),
    C(M, "interval_mention_topic_key_check", {"topic_key": "exam:Ferritin"}),
    C(M, "interval_mention_topic_key_fkey", {"topic_key": "exam:not_listed"}, FOREIGN),
    C(M, "interval_mention_unit_check", {"unit": "decades"}),
    C(M, "interval_mention_value_check", {"unit": "days", "every_low": 731}),
    C(M, "interval_mention_value_check", {"unit": "days", "every_low": 0}),
    C(M, "interval_mention_value_check", {"unit": "weeks", "every_low": 105}),
    C(M, "interval_mention_value_check", {"unit": "months", "every_low": 61}),
    C(M, "interval_mention_value_check", {"unit": "months", "every_low": 3, "every_high": 61}),
    C(M, "interval_mention_value_check", {"unit": "years", "every_low": 6}),
    C(M, "interval_mention_value_check", {"unit": "years", "every_low": 1, "every_high": 6}),
    C(M, "interval_mention_value_check", {"unit": "months", "every_low": -1}),
]
VALID_VARIANTS = [
    (E, {"state": "passed", "model": MODEL}),
    (E, {"state": "none_found", "model": MODEL, "basis": "full_text"}),
    (E, {**REJECTED, "rejection_codes": ["quote-not-verbatim", "interval-unparsed"]}),
    (E, {"topic_keys": [f"exam:t{n}" for n in range(32)]}),
    (M, {"every_low": 3, "every_high": 6, "interval_as_printed": "every 3 to 6 months"}),
    (M, {"unit": "days", "every_low": 730, "every_high": None}),
    (M, {"unit": "weeks", "every_low": 1, "every_high": 104}),
    (M, {"unit": "years", "every_low": 1, "every_high": 5}),
    (M, {"part": "title", "population": "not_stated", **NO_SPAN}),
    (M, {"population": "not_stated"}),  # a span may still be quoted for "not stated"
    (M, {"basis": "abstract", "population_part": "title", "population_part_ordinal": 0}),
    (M, {"quote_length": 20, "interval_offset": 0}),
    (M, {"quote_length": 600}),
    (M, {"ordinal": 12, "statement_kind": "guideline_or_consensus", "quote": "x" * 600}),
    (M, {"topic_key": "exam:vitamin_d", "quote": "x" * 20, "interval_as_printed": "x" * 64}),
]


def build(table: str, s: Seed, changes: dict) -> dict:
    return {**builders(s)[table](), **changes}


@postgres
@pytest.mark.parametrize(("table", "changes"), VALID_VARIANTS,
                         ids=[f"{t}-{i}" for i, (t, _) in enumerate(VALID_VARIANTS)])
def test_valid_rows_insert_as_the_job(tx, table, changes):
    insert(tx.conn, table, build(table, tx.seed, changes))


@postgres
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_constraint_rejects_invalid_insert(tx, case):
    conn = tx.conn
    if case.first is not None:
        insert(conn, case.table, build(case.table, tx.seed, case.first))
    with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
        insert(conn, case.table, build(case.table, tx.seed, case.changes))
    assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
        case.sqlstate, case.constraint)


@postgres
@pytest.mark.parametrize("table", NEW_TABLES)
def test_not_null_columns_reject_null(tx, table):
    conn = tx.conn
    columns = [r[0] for r in conn.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
        " AND NOT attisdropped AND attnotnull ORDER BY attnum", (f"research.{table}",))]
    expected = {
        E: ["item_id", "content_sha256", "basis", "extractor", "model", "created_at", "state",
            "topic_keys", "rejection_codes", "cost_usd"],
        M: ["mention_id", "item_id", "content_sha256", "basis", "extractor", "model",
            "topic_key", "ordinal", "statement_kind", "every_low", "unit",
            "interval_as_printed", "quote", "part", "part_ordinal", "quote_offset", "population",
            "quote_length", "interval_offset"],
    }[table]
    assert columns == expected
    for column in columns:
        with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
            insert(conn, table, build(table, tx.seed, {column: None}))
        assert (excinfo.value.sqlstate, excinfo.value.diag.column_name) == (NOT_NULL, column)


@postgres
def test_every_new_constraint_has_a_failing_insert_case(shared):
    rows = shared.conn.execute(
        "SELECT c.conname FROM pg_constraint c WHERE c.contype <> 'n'"
        " AND c.conrelid = ANY (ARRAY['research.interval_extraction'::regclass,"
        " 'research.interval_mention'::regclass])"
    ).fetchall()
    shared.conn.rollback()
    present = {row[0] for row in rows}
    covered = {case.constraint for case in CASES}
    assert present == covered


@postgres
def test_column_types_and_index_set_are_as_designed(shared):
    conn = shared.conn
    types = dict(conn.execute(
        "SELECT attrelid::regclass::text || '.' || attname, format_type(atttypid, atttypmod)"
        " FROM pg_attribute WHERE attrelid = ANY (ARRAY['research.interval_extraction'::regclass,"
        " 'research.interval_mention'::regclass]) AND attnum > 0 AND NOT attisdropped"
    ).fetchall())
    indexes = dict(conn.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'research'"
        " AND tablename = ANY (%s)", (list(NEW_TABLES),)).fetchall())
    conn.rollback()
    assert types["research.interval_extraction.content_sha256"] == "bytea"
    assert types["research.interval_extraction.topic_keys"] == "text[]"
    assert types["research.interval_extraction.cost_usd"] == "numeric(10,6)"
    assert types["research.interval_mention.every_low"] == "smallint"
    assert types["research.interval_mention.every_high"] == "smallint"
    assert types["research.interval_mention.ordinal"] == "smallint"
    assert set(indexes) == {"interval_extraction_pkey", "interval_mention_pkey",
                            "interval_mention_ordinal_key", "interval_mention_topic"}
    assert indexes["interval_mention_topic"].endswith(
        "ON research.interval_mention USING btree (topic_key)")
    assert indexes["interval_mention_ordinal_key"].endswith(
        "(item_id, content_sha256, basis, extractor, model, topic_key, ordinal)")


# --------------------------------------------------------------------------- 0007 on existing rows


def catalogue(conn) -> dict:
    """Columns, constraints, indexes, grants and table files of every research table."""
    return {
        "columns": conn.execute(
            "SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod),"
            " a.attnotnull, pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a"
            " JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
            " WHERE n.nspname = 'research' AND c.relkind = 'r' AND a.attnum > 0"
            " AND NOT a.attisdropped ORDER BY 1, 2").fetchall(),
        "constraints": dict(conn.execute(
            "SELECT c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c"
            " JOIN pg_namespace n ON n.oid = c.connamespace WHERE n.nspname = 'research'"
        ).fetchall()),
        "indexes": dict(conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'research'").fetchall()),
        "grants": conn.execute(
            "SELECT c.relname, c.relacl::text FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'research'"
            " AND c.relkind = 'r' ORDER BY 1").fetchall(),
        "files": dict(conn.execute(
            "SELECT c.relname, pg_relation_filenode(c.oid) FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'research'"
            " AND c.relkind = 'r'").fetchall()),
    }


def old_request(feature: str, item_id) -> dict:
    asks = feature in QUESTION_FEATURES
    return {"at": T0, "feature": feature, "model": MODEL, "outcome": "ok",
            "includes_owner_question": asks, "question_chars": 12 if asks else None,
            "item_count": 1, "item_ids": [item_id], "cost_usd": Decimal("0.000100")}


def apply(conn, **kwargs) -> str:
    out = io.StringIO()
    code = migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                         no_backup=True, out=out, **kwargs)
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


@postgres
def test_0007_keeps_old_rows_valid_and_alters_nothing_but_the_feature_check(empty_research_db):
    db = empty_research_db
    with db.connect(MIGRATOR) as conn:
        apply(conn, initialize=migrate.InitializeIdentity("test"), target=6)
        item = seed_items_only(conn)
        for feature in OLD_FEATURES:
            insert(conn, "model_request", old_request(feature, item))
        insert(conn, "model_request", old_request("chat_expand", item) | {
            "includes_owner_data": True, "owner_item_count": 2})
        with pytest.raises(psycopg.errors.CheckViolation) as excinfo, conn.transaction():
            insert(conn, "model_request", old_request("interval_extract", item))
        assert excinfo.value.diag.constraint_name == "model_request_feature_check"
        listing = "SELECT * FROM research.model_request ORDER BY request_id"
        rows_before = conn.execute(listing).fetchall()
        before = catalogue(conn)
        assert "applied 0007_exam_intervals" in apply(conn, target=7)
        after = catalogue(conn)
        assert conn.execute(listing).fetchall() == rows_before
        apply(conn)  # later migrations (0008+) are checked in their own tests
        assert migrate.status(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK
    # Only the feature check changed among earlier objects, and it only gained one value.
    changed = {name for name, definition in before["constraints"].items()
               if after["constraints"].get(name) != definition}
    assert changed == {"model_request_feature_check"}
    assert "'interval_extract'::text" in after["constraints"]["model_request_feature_check"]
    old_definition = before["constraints"]["model_request_feature_check"]
    for feature in OLD_FEATURES:
        assert f"'{feature}'::text" in old_definition
        assert f"'{feature}'::text" in after["constraints"]["model_request_feature_check"]
    new = {n for n in after["constraints"] if n not in before["constraints"]}
    assert all(n.startswith(("interval_extraction_", "interval_mention_")) for n in new), new
    assert [c for c in after["columns"] if c[0] not in NEW_TABLES] == before["columns"]
    assert {k: v for k, v in after["indexes"].items() if k in before["indexes"]} == (
        before["indexes"])
    assert set(after["indexes"]) - set(before["indexes"]) == {
        "interval_extraction_pkey", "interval_mention_pkey", "interval_mention_ordinal_key",
        "interval_mention_topic"}
    assert [g for g in after["grants"] if g[0] not in NEW_TABLES] == before["grants"]
    # Replacing a CHECK validates the rows but does not rewrite the table.
    assert {k: v for k, v in after["files"].items() if k not in NEW_TABLES} == before["files"]
    # The new feature carries only public text: no question, no owner data.
    with db.connect(JOB) as conn:
        insert(conn, "model_request", old_request("interval_extract", item))
        for changes, constraint in (
            ({"includes_owner_question": True, "question_chars": 5},
             "model_request_includes_owner_question_check"),
            ({"question_chars": 5}, "model_request_question_chars_check"),
            ({"includes_owner_data": True, "owner_item_count": 1},
             "model_request_includes_owner_data_check"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation) as excinfo, conn.transaction():
                insert(conn, "model_request", old_request("interval_extract", item) | changes)
            assert excinfo.value.diag.constraint_name == constraint
    with db.connect(UI, options="-c default_transaction_read_only=on") as conn:
        assert migrate.verify(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK


def seed_items_only(conn) -> uuid.UUID:
    insert(conn, "source", {"source_id": "pubmed", "host": "eutils.ncbi.nlm.nih.gov",
                            "terms_url": "https://example.org/terms",
                            "attribution": "Synthetic attribution",
                            "rights_reviewed_on": date(2026, 12, 11)})
    return insert(conn, "item", {
        "item_id": uuid.uuid4(), "canonical_key": "pmid:31000009", "source_id": "pubmed",
        "kind": "article", "pmid": 31000009, "title": "Synthetic article title",
        "rights_class": "abstract_only", "record_revision": "v1",
        "content_sha256": os.urandom(32), "first_seen_at": T0, "last_seen_at": T0,
    }, returning="item_id")


# --------------------------------------------------------------------------- privileges


def table_privileges(conn, role: str, table: str) -> set[str]:
    return {name for name in PRIVILEGES if conn.execute(
        "SELECT has_table_privilege(%s, %s, %s)", (role, f"research.{table}", name)).fetchone()[0]}


@postgres
def test_job_writes_ui_reads_and_health_roles_have_nothing(research_db):
    with research_db.connect() as conn:
        actual = {table: {role: table_privileges(conn, role, table)
                          for role in (JOB, UI, *HEALTH_ROLES)} for table in NEW_TABLES}
        acl = conn.execute(
            "SELECT c.relname, a.grantee::regrole::text, a.privilege_type FROM pg_class c,"
            " aclexplode(c.relacl) a WHERE c.oid = ANY (ARRAY["
            "'research.interval_extraction'::regclass, 'research.interval_mention'::regclass])"
            " AND a.grantee <> c.relowner ORDER BY 1, 2, 3").fetchall()
        owners = conn.execute(
            "SELECT DISTINCT relowner::regrole::text FROM pg_class WHERE oid = ANY (ARRAY["
            "'research.interval_extraction'::regclass, 'research.interval_mention'::regclass,"
            " 'research.interval_mention_topic'::regclass])").fetchall()
        column_grants = conn.execute(
            "SELECT count(*) FROM pg_attribute WHERE attacl IS NOT NULL AND attrelid = ANY (ARRAY["
            "'research.interval_extraction'::regclass, 'research.interval_mention'::regclass])"
        ).fetchone()[0]
    siud = {"SELECT", "INSERT", "UPDATE", "DELETE"}
    assert actual == {table: {JOB: siud, UI: {"SELECT"}, "phi_migrator": set(), "phi_app": set()}
                      for table in NEW_TABLES}
    # Explicit grants to the two research roles only: no PUBLIC, no health role, no column ACL.
    assert {(grantee, privilege) for _, grantee, privilege in acl} == {
        (JOB, p) for p in siud} | {(UI, "SELECT")}
    assert owners == [(MIGRATOR,)] and column_grants == 0


@postgres
def test_the_job_can_run_the_extraction_writes(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
    with research_db.connect(JOB) as conn:
        insert(conn, M, mention_row(s))
        # Upsert of a re-read (ON CONFLICT needs SELECT and UPDATE), then the replacement of an
        # item's older rows in one transaction.
        conn.execute(
            "INSERT INTO research.interval_extraction (item_id, content_sha256, basis, extractor,"
            " model, state, topic_keys, cost_usd) VALUES (%s, %s, 'abstract', 'interval_v1', %s,"
            " 'passed', %s, 0.0005) ON CONFLICT (item_id, content_sha256, basis, extractor, model)"
            " DO UPDATE SET created_at = now(), cost_usd = excluded.cost_usd",
            (s.item, s.item_sha, MODEL, ["exam:ferritin"]))
        with conn.transaction():
            conn.execute("DELETE FROM research.interval_extraction WHERE item_id = %s"
                         " AND extractor <> 'interval_v2'", (s.item,))
            insert(conn, E, extraction_row(s.item, s.item_sha, extractor="interval_v2"))
            insert(conn, M, mention_row(s, extractor="interval_v2"))
        assert conn.execute("SELECT extractor FROM research.interval_mention").fetchall() == [
            ("interval_v2",)]
        conn.execute("UPDATE research.interval_mention SET population = 'not_stated',"
                     " population_span = NULL, population_part = NULL,"
                     " population_part_ordinal = NULL, population_offset = NULL")
        # The job still cannot touch tables outside its grants.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("TRUNCATE research.interval_mention")
    with research_db.connect(UI) as conn:
        assert conn.execute("SELECT count(*) FROM research.interval_mention"
                            " WHERE topic_key = %s", ("exam:ferritin",)).fetchone()[0] == 1


@postgres
@pytest.mark.parametrize("statement", [
    ("INSERT INTO research.interval_extraction (item_id, content_sha256, basis, extractor, model,"
     " state, topic_keys) VALUES (gen_random_uuid(), '\\x00', 'abstract', 'x', 'none', 'no_cue',"
     " '{exam:x}')"),
    "UPDATE research.interval_extraction SET cost_usd = 0",
    "DELETE FROM research.interval_extraction",
    "UPDATE research.interval_mention SET quote = 'x'",
    "DELETE FROM research.interval_mention",
    "TRUNCATE research.interval_mention",
    "ALTER TABLE research.interval_mention DROP CONSTRAINT interval_mention_quote_check",
], ids=["insert", "update", "delete", "update-mention", "delete-mention", "truncate", "ddl"])
def test_the_ui_role_only_reads(research_db, statement):
    with research_db.connect(UI) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(statement)


@postgres
def test_no_cross_database_access(research_db, health_standin, postgres_roles):
    for role in HEALTH_ROLES:
        target = make_conninfo(research_db.conninfo, user=role,
                               password=postgres_roles.passwords[role])
        with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
            psycopg.connect(target, connect_timeout=10)
    for role in (MIGRATOR, JOB, UI):
        target = make_conninfo(research_db.role_conninfo(role), dbname=health_standin)
        with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
            psycopg.connect(target, connect_timeout=10)


# --------------------------------------------------------------------------- cascades


@postgres
def test_items_and_extractions_take_their_mentions_and_topics_are_kept(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
        other_sha = conn.execute("SELECT content_sha256 FROM research.item WHERE item_id = %s",
                                 (s.other,)).fetchone()[0]
        insert(conn, E, extraction_row(s.other, other_sha))
        insert(conn, M, mention_row(s))
        insert(conn, M, mention_row(s, item_id=s.other, content_sha256=other_sha))
        with pytest.raises(psycopg.errors.ForeignKeyViolation) as excinfo, conn.transaction():
            conn.execute("DELETE FROM research.topic WHERE topic_key = 'exam:ferritin'")
        assert excinfo.value.diag.constraint_name == "interval_mention_topic_key_fkey"
        conn.execute("DELETE FROM research.interval_extraction WHERE item_id = %s", (s.other,))
        assert conn.execute("SELECT count(*) FROM research.interval_mention WHERE item_id = %s",
                            (s.other,)).fetchone()[0] == 0
        conn.execute("DELETE FROM research.item WHERE item_id = %s", (s.item,))
        for table in NEW_TABLES:
            assert conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
                sql.Identifier("research", table))).fetchone()[0] == 0, table


# --------------------------------------------------------------------------- backup and restore


@postgres
def test_backup_carries_both_tables_and_restores_them_with_their_grants(
    postgres_server, research_db, research_roles, health_standin, research_kit, tmp_path
):
    if postgres_server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
        insert(conn, M, mention_row(s))
        insert(conn, M, mention_row(s, ordinal=2, every_low=3, every_high=6,
                                    interval_as_printed="every 3 to 6 months"))
        insert(conn, E, builders(s)[E]())
        insert(conn, "model_request", old_request("interval_extract", s.item))
        before = maintenance.table_counts(conn, "research")
        rows = {t: conn.execute(sql.SQL("SELECT * FROM {} ORDER BY 1, 2, 3, 4, 5").format(
            sql.Identifier("research", t))).fetchall() for t in NEW_TABLES}
    assert before["research.interval_extraction"] == 2
    assert before["research.interval_mention"] == 2
    prefix = (postgres_server.docker_cli or "docker", "exec", "-i", postgres_server.container_id)
    source = maintenance.DumpSource(
        "research", research_db.name,
        lambda: research_db.connect(MIGRATOR, autocommit=False), prefix)
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    assert result.manifest["tables"] == before
    # The newest research migration (0009_item_details since RESEARCH-LIBRARY-DETAILS).
    assert maintenance.verify_backup(result.path, BACKUP_KEY)["schema_version"] == 9
    target = research_kit.new_research_db(postgres_server, research_roles, health_standin, None)
    try:
        maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=prefix,
                                   database=target.name)
        with target.connect(MIGRATOR) as conn:
            lines = maintenance.check_restored(conn, result.manifest)
            assert any("all equal" in line for line in lines), lines
            for table in NEW_TABLES:
                assert conn.execute(sql.SQL("SELECT * FROM {} ORDER BY 1, 2, 3, 4, 5").format(
                    sql.Identifier("research", table))).fetchall() == rows[table]
        with target.connect() as conn:
            restored = {t: {r: table_privileges(conn, r, t) for r in (JOB, UI, *HEALTH_ROLES)}
                        for t in NEW_TABLES}
        assert restored == {t: {JOB: {"SELECT", "INSERT", "UPDATE", "DELETE"}, UI: {"SELECT"},
                                "phi_migrator": set(), "phi_app": set()} for t in NEW_TABLES}
        with target.connect(UI) as conn:
            assert migrate.verify(conn, MIGRATIONS, schema="research",
                                  expect_class="test") == migrate.EXIT_OK
    finally:
        postgres_server.drop_database(target.name)


# --------------------------------------------------------------------------- plans at volume

VOLUME = os.environ.get("PHI_EXPLAIN_VOLUME", "")
TOPICS = 144  # exam topics in topic_queries.json 2026-12-11.1

ROUTE = """
SELECT m.mention_id, m.statement_kind, m.every_low, m.every_high, m.unit, m.quote, i.title,
       i.journal, i.published_date
FROM research.interval_mention m
JOIN research.interval_extraction e USING (item_id, content_sha256, basis, extractor, model)
JOIN research.item i ON i.item_id = m.item_id AND i.content_sha256 = m.content_sha256
WHERE m.topic_key = %(topic)s AND e.state = 'passed'
  AND i.status NOT IN ('retracted', 'withdrawn') AND i.population_tag <> 'animal'
  AND NOT EXISTS (SELECT 1 FROM research.owner_mark o
                  WHERE o.item_id = i.item_id AND o.mark = 'hidden')
ORDER BY CASE m.statement_kind WHEN 'guideline_or_consensus' THEN 1
              WHEN 'review_finding' THEN 2 ELSE 3 END,
         i.published_date DESC NULLS LAST, m.item_id, m.ordinal
LIMIT 50"""
QUEUE = """
SELECT i.item_id FROM research.item i
WHERE EXISTS (SELECT 1 FROM research.item_topic t
              WHERE t.item_id = i.item_id AND t.topic_key LIKE 'exam:%%')
  AND NOT EXISTS (SELECT 1 FROM research.interval_extraction e
                  WHERE e.item_id = i.item_id AND e.content_sha256 = i.content_sha256
                    AND e.basis = 'abstract' AND e.extractor IN ('prefilter_v1', 'interval_v1'))
ORDER BY i.item_id LIMIT 100"""
REPLACE = "DELETE FROM research.interval_extraction WHERE item_id = %(item)s"
LOOKUP = "SELECT * FROM research.interval_mention WHERE mention_id = %(mention)s"
COUNT = "SELECT count(*) FROM research.item_topic WHERE topic_key = %(topic)s"


@postgres
@pytest.mark.skipif(not VOLUME.isdigit(), reason="set PHI_EXPLAIN_VOLUME to a mention count")
def test_query_plans_at_volume(research_db):
    """EXPLAIN (ANALYZE, BUFFERS) on PHI_EXPLAIN_VOLUME synthetic mentions, five per passed
    extraction, over twice as many exam-tagged items (half of them not read yet)."""
    mentions = int(VOLUME)
    readings = max(1, mentions // 5)
    items = readings * 2
    with research_db.connect(MIGRATOR) as conn:
        conn.execute("SET maintenance_work_mem = '256MB'")
        conn.execute(
            "INSERT INTO research.source (source_id, host, terms_url, attribution,"
            " rights_reviewed_on) VALUES ('pubmed', 'eutils.ncbi.nlm.nih.gov',"
            " 'https://example.org/terms', 'Synthetic', DATE '2026-12-11')")
        conn.execute(
            "INSERT INTO research.topic (topic_key, label, origin, query_version)"
            " SELECT format('exam:t%%s', g), 'Synthetic topic', 'catalogue', '2026-12-11.1'"
            " FROM generate_series(1, %s) g", (TOPICS,))
        conn.execute(
            "INSERT INTO research.item (item_id, canonical_key, source_id, kind, pmid, title,"
            " published_date, status, rights_class, record_revision, content_sha256,"
            " first_seen_at, last_seen_at)"
            " SELECT md5('item' || g)::uuid, 'pmid:' || g, 'pubmed', 'article', g,"
            " 'Synthetic title ' || g, DATE '2000-01-01' + (g %% 9000),"
            " CASE WHEN g %% 97 = 0 THEN 'retracted' ELSE 'active' END, 'abstract_only', 'v1',"
            " sha256(int8send(g)), %s, %s FROM generate_series(1, %s) g", (T0, T0, items))
        conn.execute(
            "INSERT INTO research.item_topic (item_id, topic_key, first_run_id)"
            " SELECT md5('item' || g)::uuid, format('exam:t%%s', 1 + g %% %s), 1"
            " FROM generate_series(1, %s) g", (TOPICS, items))
        conn.execute(
            "INSERT INTO research.interval_extraction (item_id, content_sha256, basis, extractor,"
            " model, created_at, state, topic_keys, cost_usd)"
            " SELECT md5('item' || g)::uuid, sha256(int8send(g)), 'abstract', 'interval_v1',"
            " %s, %s, 'passed', ARRAY[format('exam:t%%s', 1 + g %% %s)], 0.00054"
            " FROM generate_series(1, %s) g", (MODEL, T0, TOPICS, readings))
        conn.execute(
            "INSERT INTO research.interval_mention (mention_id, item_id, content_sha256, basis,"
            " extractor, model, topic_key, ordinal, statement_kind, every_low, unit,"
            " interval_as_printed, quote, part, part_ordinal, quote_offset, population,"
            " quote_length, interval_offset)"
            " SELECT md5('mention' || g)::uuid, md5('item' || r)::uuid, sha256(int8send(r)),"
            " 'abstract', 'interval_v1', %s, format('exam:t%%s', 1 + r %% %s), 1 + g %% 5,"
            " (ARRAY['guideline_or_consensus', 'review_finding', 'authors_conclusion'])"
            "[1 + g %% 3], 6, 'months', 'every 6 months', %s, 'abstract', 0, 0, 'not_stated',"
            " 80, 28"
            " FROM generate_series(0, %s - 1) g, LATERAL (SELECT 1 + g / 5 AS r) x",
            (MODEL, TOPICS, QUOTE, mentions))
        conn.execute("ANALYZE")
        params = {"topic": "exam:t7", "item": uuid.UUID(bytes=bytes(16)),
                  "mention": uuid.UUID(bytes=bytes(16))}
        for name, query in (("route", ROUTE), ("queue", QUEUE), ("replace", REPLACE),
                            ("lookup", LOOKUP), ("count", COUNT)):
            plan = "\n".join(row[0] for row in conn.execute(
                "EXPLAIN (ANALYZE, BUFFERS) " + query, params))
            print(f"\n--- {name} ({mentions} mentions, {readings} readings, {items} items)\n{plan}")
        sizes = conn.execute(
            "SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) FROM pg_class"
            " WHERE relname IN ('interval_mention', 'interval_extraction',"
            " 'interval_mention_topic')").fetchall()
        print(f"\n--- sizes {sizes}")
        assert conn.execute("SELECT count(*) FROM research.interval_mention").fetchone()[0] == (
            mentions)
