"""Schema tests for health migration 0012_exam_plan (EXAMS-03).

Criteria: docs/architecture/PANEL_EXAM_PLANNING.md 6.1 and section 14, row EXAMS-03:

* the 6.1 DDL: one row per exam key, modes ``interval`` (owner or evidence), ``date`` and
  ``none``, the interval limits of ``clinical_exams.INTERVAL_LIMITS``, and an evidence snapshot
  only for an interval chosen from a publication; each named constraint is tripped by a failing
  insert (including the NULL cases a plain comparison would let through);
* ``phi_app`` has DML only on the table and no other role has any right on it;
* no earlier table is altered: catalogue snapshots and the rows of the checklist, reminder and
  calendar tables are identical before and after 0012, and no table file is rewritten;
* ``exam_plan`` belongs to the ``clinical`` reset scope and is cleared with it;
* a backup made by ``localdb.maintenance`` carries the table and the restore drill brings its
  rows back, with the key check passing and ``phi_app``'s rights restored.

All data here is synthetic. Everything except the file checks needs ``pytest --postgres``.
"""

from __future__ import annotations

import io
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from api.clinical_exams import EXAM_GROUPS, INTERVAL_LIMITS
from api.localdb import maintenance, migrate
from api.localdb.identity import make_key_check

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "localdb" / "migrations"
FILE = MIGRATIONS / "0012_exam_plan.sql"
STORE_KEY = bytes(range(60, 92))
BACKUP_KEY = bytes(range(110, 142))
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
EVIDENCE = {
    "mention_id": "5e5e0000-0000-4000-8000-000000000001", "canonical_key": "pmid:31000001",
    "title": "Synthetic article title", "journal": "Synthetic Journal", "year": 2026,
    "study_type": ["practice_guideline"], "is_preprint": False,
    "quote": "Serum ferritin was measured every 3 to 6 months in adults on iron therapy.",
    "interval_as_printed": "every 3 to 6 months", "every_low": 3, "every_high": 6,
    "unit": "months", "population": "people_on_a_treatment", "basis": "abstract",
    "model": "anthropic/claude-haiku-5.5", "extractor": "interval_v1",
    "extracted_at": "2026-12-12T09:00:00+00:00",
}  # fmt: skip


def code_lines(path: Path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


# --------------------------------------------------------------------------- file (Docker-free)


def test_0012_is_the_next_contiguous_transactional_file():
    loaded = migrate.load_migrations(MIGRATIONS)
    labels = [m.label for m in loaded]
    assert labels[10:12] == ["0011_planning", "0012_exam_plan"]
    migration = loaded[11]
    assert migration.version == 12 and migration.transactional
    assert migration.checksum == migrate.checksum(FILE.read_bytes())
    assert b"\r\n" not in FILE.read_bytes()


def test_0012_creates_one_table_and_alters_nothing():
    text = code_lines(FILE)
    assert re.findall(r"\bCREATE\s+(\w+)\s+([\w.]+)", text) == [("TABLE", "health.exam_plan")]
    assert not re.search(r"\b(?:ALTER|DROP|UPDATE|DELETE\s+FROM|INSERT|TRUNCATE|COMMENT)\b",
                         re.sub(r"\bGRANT\b[^;]*;", "", text), re.IGNORECASE)
    assert re.findall(r"\bGRANT\s+([^;]+);", text) == [
        "SELECT, INSERT, UPDATE, DELETE ON TABLE health.exam_plan TO phi_app"]
    for match in re.finditer(r"\b(?:CHECK|PRIMARY KEY|UNIQUE|REFERENCES)\b", text):
        assert re.search(r"CONSTRAINT\s+\w+\s*$", text[:match.start()]), (
            text[max(0, match.start() - 80):match.end()])


def test_the_checks_mirror_the_catalogue_and_interval_limits():
    text = code_lines(FILE)
    for unit, limit in INTERVAL_LIMITS.items():
        assert f"WHEN '{unit}' THEN every BETWEEN 1 AND {limit}" in text
    pattern = re.search(r"exam_key ~ '([^']+)'", text).group(1)
    keys = [key for _, (_, members) in EXAM_GROUPS.items() for key in members]
    assert keys and all(re.fullmatch(pattern, key) for key in keys)


# --------------------------------------------------------------------------- databases


@dataclass
class Db:
    name: str
    conninfo: str = field(repr=False)
    passwords: dict = field(repr=False)

    def connect(self, role: str | None = None, **kwargs) -> psycopg.Connection:
        kwargs.setdefault("autocommit", True)
        target = self.conninfo if role is None else make_conninfo(
            self.conninfo, user=role, password=self.passwords[role])
        return psycopg.connect(target, connect_timeout=10, **kwargs)


def give_to(server, name: str, owner: str) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
            sql.Identifier(name), sql.Identifier(owner)))


def initialise() -> migrate.InitializeIdentity:
    return migrate.InitializeIdentity("test", lambda instance: make_key_check(STORE_KEY, instance))


def apply(conn, **kwargs) -> str:
    out = io.StringIO()
    code = migrate.apply(conn, MIGRATIONS, expect_class="test", no_backup=True, out=out, **kwargs)
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


@pytest.fixture(scope="module")
def template(postgres_server, postgres_roles) -> Iterator[str]:
    def init(database) -> None:
        give_to(postgres_server, database.name, postgres_roles.migrator)
        with Db(database.name, database.conninfo, dict(postgres_roles.passwords)).connect(
            postgres_roles.migrator
        ) as conn:
            apply(conn, initialize=initialise())

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


def new_db(server, roles, template_name: str | None) -> Db:
    database = server.create_database(template=template_name)
    give_to(server, database.name, roles.migrator)
    return Db(database.name, database.conninfo, dict(roles.passwords))


@pytest.fixture
def db(postgres_server, postgres_roles, template) -> Iterator[Db]:
    database = new_db(postgres_server, postgres_roles, template)
    yield database
    postgres_server.drop_database(database.name)


@pytest.fixture
def empty_db(postgres_server, postgres_roles) -> Iterator[Db]:
    database = new_db(postgres_server, postgres_roles, None)
    yield database
    postgres_server.drop_database(database.name)


def insert(conn, table: str, row: dict) -> None:
    columns = list(row)
    conn.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier("health", table),
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() * len(columns))),
        [row[c] for c in columns])


def plan_row(**changes) -> dict:
    row = {"exam_key": "ferritin", "mode": "interval", "every": 6, "unit": "months",
           "interval_source": "owner", "target_date": None, "set_on": date(2026, 12, 12),
           "evidence": None, "created_at": T0, "updated_at": T0}
    row.update(changes)
    return row


DATE_PLAN = {"mode": "date", "every": None, "unit": None, "interval_source": None,
             "target_date": date(2027, 3, 1)}
NONE_PLAN = {"mode": "none", "every": None, "unit": None, "interval_source": None}
FROM_EVIDENCE = {"interval_source": "evidence", "every": 4, "evidence": Jsonb(EVIDENCE)}


@pytest.fixture(scope="module")
def app_conn(postgres_server, postgres_roles, template) -> Iterator[psycopg.Connection]:
    database = new_db(postgres_server, postgres_roles, template)
    try:
        conn = database.connect(postgres_roles.app, autocommit=False)
        try:
            yield conn
        finally:
            conn.close()
    finally:
        postgres_server.drop_database(database.name)


@pytest.fixture
def app(app_conn) -> Iterator[psycopg.Connection]:
    try:
        yield app_conn
    finally:
        app_conn.rollback()


# --------------------------------------------------------------------------- constraint cases

CHECK, UNIQUE, NOT_NULL = "23514", "23505", "23502"


@dataclass(frozen=True)
class Case:
    id: str
    changes: dict
    sqlstate: str
    constraint: str
    repeat: bool = False


def C(constraint, changes, sqlstate=CHECK, **kwargs):
    label = "-".join(f"{k}={v}" for k, v in changes.items() if not isinstance(v, Jsonb))
    return Case(f"{constraint}[{label[:60]}]", changes, sqlstate, constraint, **kwargs)


BIG = {**EVIDENCE, "quote": "x" * 4000}
CASES = [
    # coalesce: a 'date' or 'none' plan has no interval_source, and NULL = true is not false.
    C("exam_plan_evidence_check", {**DATE_PLAN, "evidence": Jsonb(EVIDENCE)}),
    C("exam_plan_evidence_check", {**NONE_PLAN, "evidence": Jsonb(EVIDENCE)}),
    C("exam_plan_evidence_check", {"evidence": Jsonb(EVIDENCE)}),
    C("exam_plan_evidence_check", {"interval_source": "evidence"}),
    C("exam_plan_evidence_check", {**FROM_EVIDENCE, "evidence": Jsonb([EVIDENCE])}),
    C("exam_plan_evidence_check", {**FROM_EVIDENCE, "evidence": Jsonb("snapshot")}),
    C("exam_plan_evidence_check", {**FROM_EVIDENCE, "evidence": Jsonb(None)}),
    C("exam_plan_evidence_check", {**FROM_EVIDENCE, "evidence": Jsonb(BIG)}),
    C("exam_plan_exam_key_check", {"exam_key": "Ferritin"}),
    C("exam_plan_exam_key_check", {"exam_key": ""}),
    C("exam_plan_exam_key_check", {"exam_key": "vitamin-d"}),
    C("exam_plan_exam_key_check", {"exam_key": "a" * 65}),
    C("exam_plan_interval_source_check", {"interval_source": "clinician"}),
    C("exam_plan_mode_check", {"mode": "weekly"}),
    C("exam_plan_pkey", {}, UNIQUE, repeat=True),
    C("exam_plan_shape_check", {"unit": None}),
    C("exam_plan_shape_check", {"every": None}),
    C("exam_plan_shape_check", {"interval_source": None}),
    C("exam_plan_shape_check", {"target_date": date(2027, 3, 1)}),
    C("exam_plan_shape_check", {**DATE_PLAN, "target_date": None}),
    C("exam_plan_shape_check", {**DATE_PLAN, "every": 6}),
    C("exam_plan_shape_check", {**DATE_PLAN, "unit": "months"}),
    C("exam_plan_shape_check", {**DATE_PLAN, "interval_source": "owner"}),
    C("exam_plan_shape_check", {**NONE_PLAN, "every": 6, "unit": "months"}),
    C("exam_plan_shape_check", {**NONE_PLAN, "unit": "months"}),
    C("exam_plan_shape_check", {**NONE_PLAN, "target_date": date(2027, 3, 1)}),
    C("exam_plan_shape_check", {**NONE_PLAN, "interval_source": "owner"}),
    C("exam_plan_target_date_check", {**DATE_PLAN, "target_date": date(1899, 12, 31)}),
    C("exam_plan_unit_check", {"unit": "decades"}),
    C("exam_plan_value_check", {"unit": "days", "every": 731}),
    C("exam_plan_value_check", {"unit": "days", "every": 0}),
    C("exam_plan_value_check", {"unit": "weeks", "every": 105}),
    C("exam_plan_value_check", {"unit": "months", "every": 61}),
    C("exam_plan_value_check", {"unit": "months", "every": -1}),
    C("exam_plan_value_check", {"unit": "years", "every": 6}),
    C("exam_plan_value_check", {**FROM_EVIDENCE, "unit": "years", "every": 6}),
]
VALID = [
    {},
    {"unit": "days", "every": 730},
    {"unit": "weeks", "every": 1},
    {"unit": "years", "every": 5},
    FROM_EVIDENCE,
    {**FROM_EVIDENCE, "evidence": Jsonb({})},
    DATE_PLAN,
    {**DATE_PLAN, "target_date": date(1900, 1, 1)},
    NONE_PLAN,
    {"exam_key": "a" * 64},
    {"exam_key": "vitamin_d", "set_on": date(2027, 1, 31)},
]


@postgres
@pytest.mark.parametrize("changes", VALID, ids=[str(n) for n in range(len(VALID))])
def test_valid_plans_insert_as_phi_app(app, changes):
    insert(app, "exam_plan", plan_row(**changes))


@postgres
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_constraint_rejects_invalid_insert(app, case):
    if case.repeat:
        insert(app, "exam_plan", plan_row(**case.changes))
    with pytest.raises(psycopg.Error) as excinfo, app.transaction():
        insert(app, "exam_plan", plan_row(**case.changes))
    error = excinfo.value
    assert (error.sqlstate, error.diag.constraint_name) == (case.sqlstate, case.constraint)


@postgres
def test_not_null_columns_reject_null(app):
    columns = [r[0] for r in app.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'health.exam_plan'::regclass"
        " AND attnum > 0 AND NOT attisdropped AND attnotnull ORDER BY attnum")]
    assert columns == ["exam_key", "mode", "set_on", "created_at", "updated_at"]
    for column in columns:
        with pytest.raises(psycopg.Error) as excinfo, app.transaction():
            insert(app, "exam_plan", plan_row(**{column: None}))
        assert (excinfo.value.sqlstate, excinfo.value.diag.column_name) == (NOT_NULL, column)


@postgres
def test_every_constraint_has_a_failing_insert_case_and_types_are_as_designed(app):
    present = {r[0] for r in app.execute(
        "SELECT conname FROM pg_constraint WHERE conrelid = 'health.exam_plan'::regclass"
        " AND contype <> 'n'")}
    assert present == {case.constraint for case in CASES}
    types = dict(app.execute(
        "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute"
        " WHERE attrelid = 'health.exam_plan'::regclass AND attnum > 0 AND NOT attisdropped"))
    assert types == {
        "exam_key": "text", "mode": "text", "every": "integer", "unit": "text",
        "interval_source": "text", "target_date": "date", "set_on": "date", "evidence": "jsonb",
        "created_at": "timestamp with time zone", "updated_at": "timestamp with time zone"}
    indexes = [r[0] for r in app.execute(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'health' AND tablename = 'exam_plan'")]
    assert indexes == ["exam_plan_pkey"]


@postgres
def test_phi_app_can_upsert_read_and_delete_a_plan(app):
    insert(app, "exam_plan", plan_row())
    app.execute(
        "INSERT INTO health.exam_plan (exam_key, mode, target_date, set_on) VALUES (%s, 'date',"
        " %s, %s) ON CONFLICT (exam_key) DO UPDATE SET mode = excluded.mode, every = NULL,"
        " unit = NULL, interval_source = NULL, evidence = NULL,"
        " target_date = excluded.target_date, set_on = excluded.set_on, updated_at = now()",
        ("ferritin", date(2027, 3, 1), date(2026, 12, 13)))
    assert app.execute("SELECT mode, target_date, every FROM health.exam_plan").fetchall() == [
        ("date", date(2027, 3, 1), None)]
    assert app.execute("DELETE FROM health.exam_plan WHERE exam_key = %s",
                       ("ferritin",)).rowcount == 1


# --------------------------------------------------------------------------- privileges


@postgres
def test_phi_app_has_dml_only_and_no_other_role_has_rights(db, postgres_roles):
    with db.connect() as conn:
        held = {p for p in TABLE_PRIVILEGES if conn.execute(
            "SELECT has_table_privilege('phi_app', 'health.exam_plan', %s)", (p,)).fetchone()[0]}
        acl = conn.execute(
            "SELECT a.grantee::regrole::text, a.privilege_type FROM pg_class c,"
            " aclexplode(c.relacl) a WHERE c.oid = 'health.exam_plan'::regclass"
            " AND a.grantee <> c.relowner ORDER BY 1, 2").fetchall()
        owner = conn.execute("SELECT relowner::regrole::text FROM pg_class"
                             " WHERE oid = 'health.exam_plan'::regclass").fetchone()[0]
        column_grants = conn.execute(
            "SELECT count(*) FROM pg_attribute WHERE attrelid = 'health.exam_plan'::regclass"
            " AND attacl IS NOT NULL").fetchone()[0]
        research_roles = [r[0] for r in conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname LIKE 'phi\\_research\\_%'")]
        for role in research_roles:
            for privilege in TABLE_PRIVILEGES:
                assert not conn.execute("SELECT has_table_privilege(%s, 'health.exam_plan', %s)",
                                        (role, privilege)).fetchone()[0], (role, privilege)
    assert held == {"SELECT", "INSERT", "UPDATE", "DELETE"}
    assert acl == [("phi_app", p) for p in ("DELETE", "INSERT", "SELECT", "UPDATE")]
    assert owner == postgres_roles.migrator and column_grants == 0
    with db.connect(postgres_roles.app) as conn:
        for statement in ("TRUNCATE health.exam_plan",
                          "ALTER TABLE health.exam_plan DROP CONSTRAINT exam_plan_value_check",
                          "CREATE INDEX app_index ON health.exam_plan (mode)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


# --------------------------------------------------------------------------- 0012 on existing rows

KEPT_TABLES = ("followup_item", "reminder", "calendar_event", "clinical_document", "lab_result")


def catalogue(conn) -> dict:
    return {
        "columns": conn.execute(
            "SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod),"
            " a.attnotnull, pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a"
            " JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
            " WHERE n.nspname = 'health' AND c.relkind IN ('r', 'v') AND a.attnum > 0"
            " AND NOT a.attisdropped AND c.relname <> 'exam_plan' ORDER BY 1, 2").fetchall(),
        "constraints": conn.execute(
            "SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid)"
            " FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace"
            " WHERE n.nspname = 'health' AND c.conrelid::regclass::text <> 'health.exam_plan'"
            " ORDER BY 1, 2").fetchall(),
        "indexes": conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'health'"
            " AND tablename <> 'exam_plan' ORDER BY 1").fetchall(),
        "triggers": conn.execute(
            "SELECT tgrelid::regclass::text, tgname FROM pg_trigger t JOIN pg_class c"
            " ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'health' ORDER BY 1, 2").fetchall(),
        "grants": conn.execute(
            "SELECT c.relname, c.relacl::text FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health' AND c.relname <> 'exam_plan'"
            " AND c.relkind IN ('r', 'v', 'S') ORDER BY 1").fetchall(),
        "files": conn.execute(
            "SELECT c.relname, pg_relation_filenode(c.oid) FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health' AND c.relkind = 'r'"
            " AND c.relname <> 'exam_plan' ORDER BY 1").fetchall(),
        "functions": conn.execute(
            "SELECT p.proname, md5(p.prosrc) FROM pg_proc p JOIN pg_namespace n"
            " ON n.oid = p.pronamespace WHERE n.nspname = 'health' ORDER BY 1").fetchall(),
    }


def rows(conn) -> dict:
    return {table: conn.execute(sql.SQL("SELECT * FROM {} ORDER BY 1").format(
        sql.Identifier("health", table))).fetchall() for table in KEPT_TABLES}


def seed_clinical(conn) -> None:
    """A request document with an owner interval on its item, an owner question, a saved
    result, the reminder and a calendar event. Synthetic only."""
    document = uuid.uuid4()
    conn.execute(
        "INSERT INTO health.clinical_document (document_id, byte_size, category, title, filename,"
        " media_type, content_key) VALUES (%s, 10, 'request', 'Synthetic request',"
        " 'synthetic.pdf', 'application/pdf', %s)", (document, bytes(32)))
    conn.execute(
        "INSERT INTO health.followup_item (item_id, document_id, origin, status, exam_key,"
        " override_every, override_unit) VALUES (%s, %s, 'request', 'recommended', 'ferritin',"
        " 6, 'months')", (uuid.uuid4(), document))
    conn.execute(
        "INSERT INTO health.followup_item (item_id, origin, status, label, note) VALUES"
        " (%s, 'owner', 'discuss', 'Synthetic question', 'Synthetic note')", (uuid.uuid4(),))
    conn.execute(
        "INSERT INTO health.reminder (next_date, interval_days, uid, stamped_at) VALUES"
        " (DATE '2027-01-15', 180, %s, %s)", (uuid.uuid4(), T0))
    conn.execute(
        "INSERT INTO health.calendar_event (uid, start_date, every, sequence, stamped_at, unit,"
        " source) VALUES (%s, DATE '2027-03-03', 6, 0, %s, 'months', 'owner')",
        (uuid.uuid4(), T0))


@postgres
def test_0012_alters_no_earlier_table_and_keeps_every_row(empty_db, postgres_roles):
    with empty_db.connect(postgres_roles.migrator) as conn:
        apply(conn, initialize=initialise(), target=11)
    with empty_db.connect(postgres_roles.app) as conn:
        seed_clinical(conn)
    with empty_db.connect(postgres_roles.migrator) as conn:
        assert conn.execute("SELECT to_regclass('health.exam_plan')").fetchone()[0] is None
        before, kept = catalogue(conn), rows(conn)
        assert "applied 0012_exam_plan" in apply(conn, target=12)
        assert catalogue(conn) == before
        assert rows(conn) == kept
        assert conn.execute("SELECT count(*) FROM health.exam_plan").fetchone()[0] == 0
        apply(conn)  # later migrations (0013_askme onward)
        assert migrate.status(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
    with empty_db.connect(postgres_roles.app) as conn:
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK


# --------------------------------------------------------------------------- reset


def seed_plans(conn) -> None:
    insert(conn, "exam_plan", plan_row())
    insert(conn, "exam_plan", plan_row(exam_key="vitamin_d", **FROM_EVIDENCE))
    insert(conn, "exam_plan", plan_row(exam_key="tsh", **DATE_PLAN))
    insert(conn, "exam_plan", plan_row(exam_key="glucose", **NONE_PLAN))


@postgres
def test_exam_plan_is_cleared_with_the_clinical_scope(db, postgres_roles):
    assert "exam_plan" in maintenance.RESET_SCOPES["clinical"]
    assert "exam_plan" in maintenance.reset_tables({"clinical"})
    assert "exam plans" in maintenance.RESET_LABELS["clinical"]
    with db.connect(postgres_roles.app) as conn:
        seed_plans(conn)
        seed_clinical(conn)
    with db.connect(postgres_roles.migrator) as conn:
        inventory = {size.scope: size.rows for size in maintenance.reset_inventory(
            conn, {"clinical"})}
        assert inventory["clinical"] >= 4
        assert maintenance.clear_scopes(conn, {"profile"}) == 0
        assert conn.execute("SELECT count(*) FROM health.exam_plan").fetchone()[0] == 4
        maintenance.clear_scopes(conn, {"clinical"})
        assert conn.execute("SELECT count(*) FROM health.exam_plan").fetchone()[0] == 0
        assert maintenance.remaining_rows(conn, {"clinical"}) == 0
        listed = [t for scope in maintenance.RESET_SCOPES.values() for t in scope]
        assert sorted(listed + list(maintenance.RESET_KEPT)) == sorted(
            maintenance.store_tables(conn, "health"))


# --------------------------------------------------------------------------- backup and restore


@postgres
def test_backup_carries_exam_plan_and_the_drill_restores_it(postgres_server, db, empty_db,
                                                            postgres_roles, tmp_path):
    if postgres_server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")
    with db.connect(postgres_roles.app) as conn:
        seed_plans(conn)
        plans = conn.execute("SELECT * FROM health.exam_plan ORDER BY exam_key").fetchall()
    with db.connect(postgres_roles.migrator) as conn:
        before = maintenance.table_counts(conn, "health")
    assert before["health.exam_plan"] == 4
    prefix = (postgres_server.docker_cli or "docker", "exec", "-i", postgres_server.container_id)
    source = maintenance.DumpSource(
        "health", db.name, lambda: db.connect(postgres_roles.migrator, autocommit=False), prefix)
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    assert result.manifest["tables"] == before
    assert maintenance.verify_backup(result.path, BACKUP_KEY)["schema_version"] == max(
        m.version for m in migrate.load_migrations(MIGRATIONS))
    raw = result.path.read_bytes() + maintenance.manifest_path(result.path).read_bytes()
    assert b"Serum ferritin" not in raw and b"vitamin_d" not in raw  # the file is encrypted
    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=prefix,
                               database=empty_db.name)
    with empty_db.connect(postgres_roles.migrator) as conn:
        lines = maintenance.check_restored(conn, result.manifest, root_key=STORE_KEY,
                                           migrations_dir=MIGRATIONS)
        assert "key check: passed" in lines
    with empty_db.connect(postgres_roles.app) as conn:
        assert conn.execute("SELECT * FROM health.exam_plan ORDER BY exam_key").fetchall() == (
            plans)
        assert conn.execute("SELECT evidence FROM health.exam_plan WHERE exam_key = 'vitamin_d'"
                            ).fetchone()[0] == EVIDENCE
        conn.execute("UPDATE health.exam_plan SET set_on = set_on WHERE exam_key = 'tsh'")
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
