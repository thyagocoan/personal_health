"""Schema tests for the local companion's migrations (STORAGE-05, STORAGE-05b, TRAINING-05).

Criteria: docs/architecture/LOCAL_STORAGE.md sections 2, 3.4, 9.1 (L1, L2, M2) and 9.2, and
docs/architecture/TRAINING_WORKOUTS.md 2.2 and 2.7 (0007).

* Every migration file applies, one transaction each, to an empty database, and
  ``python -m src.api.localdb.migrate status`` exits 0 afterwards.
* Every constraint in schema ``health`` (CHECK, PRIMARY KEY, UNIQUE, FOREIGN KEY, unique index
  and constraint trigger) has a failing-insert test; a coverage test fails when a migration adds
  a constraint without one, or a case names a constraint that does not exist.
* ``phi_migrator`` owns everything; ``phi_app`` has DML only, cannot run DDL, and has SELECT only
  on ``local_store_identity``, ``schema_migrations``, ``provider`` and the views. Egress tables
  (0004) are SELECT and INSERT only (L1).
* 0007 keeps routes, series and free text out of plaintext columns, and the training preference
  does not hang off the owner profile.
* 0009 (EXT-01, HEALTH_RECORD_EXTENSIONS.md 9.1): medicines, doses and journal notes keep owner
  text in sealed columns only; plan revisions are insert-only for ``phi_app``, seven days or a
  clearing, and go with the profile; ``timeline_event`` keeps its columns and its earlier rows
  and adds dated medicine and journal events that carry no text.
* 0010 (HEALTH-03C): ``printed_flag`` on review_candidate, lab_result and model_draft holds
  1 to 8 characters (its behaviour on existing rows is in ``test_migration_0010.py``).
* 0011 (NUT-03, NUTRITION_AND_CALENDAR.md 3): the planning tables check every closed set and
  limit of ``api.planning_store``; owner text is in sealed columns only (L7); ``target_set`` and
  ``risk_acceptance`` are insert-only for ``phi_app`` (RA-1); one accepted plan per week; a
  ``needs_review`` plan carries its closed codes (N-2); ``training_plan_day.start_time`` is
  optional, a whole minute and never on a rest day, and existing rows read NULL.
* 0013 (ASKME-01, ASK_ME.md 7.1): the share tables are insert-only, ``sharing_state`` is
  SELECT and UPDATE and ``askme_ledger_staging`` SELECT and DELETE for ``phi_app``; the
  constraints are exercised in ``test_askme_schema.py``.
* 0014 (OCR-AGREE-06, OCR_AGREEMENT.md 5.1): its constraints are exercised in
  ``test_ocr_agreement_schema.py``; the 0004 cases of the CHECKs it replaces still apply.

The tests apply a scratch copy of the real migration directory, which has no gap.

Docker-free checks run with a plain ``pytest``; the rest need ``--postgres``. All data here is
synthetic.
"""

from __future__ import annotations

import io
import os
import re
import secrets
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Json, Jsonb

from api.localdb import migrate
from api.localdb.identity import make_key_check

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
MIGRATIONS = REPO_ROOT / "src" / "api" / "localdb" / "migrations"
postgres = pytest.mark.postgres

T0 = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)


def token() -> str:
    return secrets.token_hex(4)


def digest32() -> bytes:
    return os.urandom(32)


# --------------------------------------------------------------------------- files


def real_versions() -> dict[int, Path]:
    found = {}
    for path in MIGRATIONS.glob("*.sql"):
        found[int(path.name[:4])] = path
    return found


def assemble(directory: Path) -> Path:
    """Copy the real migrations into a scratch directory."""
    directory.mkdir(parents=True, exist_ok=True)
    for path in real_versions().values():
        shutil.copyfile(path, directory / path.name)
    return directory


def code_lines(path: Path) -> str:
    """The file without ``--`` comments (the migrations put none inside strings)."""
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


def test_real_directory_is_contiguous_and_loads():
    found = real_versions()
    assert sorted(found) == list(range(1, max(found) + 1))
    assert set(range(1, 12)) <= set(found)
    loaded = migrate.load_migrations(MIGRATIONS)
    assert [m.version for m in loaded] == sorted(found)
    assert all(m.transactional for m in loaded)


def test_the_scratch_copy_is_byte_for_byte_the_real_directory(tmp_path):
    directory = assemble(tmp_path / "migrations")
    real = real_versions()
    for migration in migrate.load_migrations(directory):
        assert migration.checksum == migrate.checksum(real[migration.version].read_bytes())


def test_every_object_is_qualified_with_the_health_schema():
    patterns = (
        r"\bCREATE\s+(?:TABLE|VIEW|FUNCTION|SCHEMA)\s+([\w.]+)",
        r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+\w+\s+ON\s+([\w.]+)",
        r"\bON\s+(?:TABLE\s+)?([\w.]+)\s*(?:\(|FROM|TO|$|\n)",
        r"\bREFERENCES\s+([\w.]+)",
        r"\b(?:INSERT\s+INTO|ALTER\s+TABLE|FROM|JOIN)\s+([\w.]+)",
        r"\bEXECUTE\s+FUNCTION\s+([\w.]+)",
    )
    not_relations = {
        "SCHEMA", "PUBLIC", "TABLES", "FUNCTIONS", "PHI_APP", "PHI_MIGRATOR", "LATERAL"
    }
    for path in MIGRATIONS.glob("*.sql"):
        # extract(field FROM value) is not a table reference.
        text = re.sub(r"\bextract\([^)]*\)", "", code_lines(path), flags=re.IGNORECASE)
        for pattern in patterns:
            for name in re.findall(pattern, text, re.IGNORECASE):
                if name.upper() in not_relations:
                    continue
                assert name == "health" or name.startswith("health."), (path.name, name)


def test_0001_creates_no_migration_table_and_no_identity_row():
    foundation = code_lines(MIGRATIONS / "0001_foundation.sql")
    assert "schema_migrations" not in foundation
    for path in MIGRATIONS.glob("*.sql"):
        assert not re.search(r"INSERT\s+INTO\s+health\.local_store_identity", code_lines(path), re.IGNORECASE)


# --------------------------------------------------------------------------- databases


@dataclass
class Db:
    name: str
    conninfo: str = field(repr=False)
    roles: object = field(repr=False)

    def _connect(self, role: str | None, **kwargs) -> psycopg.Connection:
        target = self.conninfo
        if role is not None:
            target = make_conninfo(
                self.conninfo, user=role, password=self.roles.passwords[role]
            )
        kwargs.setdefault("autocommit", True)
        return psycopg.connect(target, connect_timeout=10, **kwargs)

    def admin(self, **kwargs) -> psycopg.Connection:
        return self._connect(None, **kwargs)

    def migrator(self, **kwargs) -> psycopg.Connection:
        return self._connect(self.roles.migrator, **kwargs)

    def app(self, **kwargs) -> psycopg.Connection:
        return self._connect(self.roles.app, **kwargs)

    def url_file(self, directory: Path, role: str) -> Path:
        path = directory / f"{role}-url"
        path.write_text(
            make_conninfo(self.conninfo, user=role, password=self.roles.passwords[role]),
            encoding="utf-8",
        )
        return path


def give_to_migrator(server, name: str, roles) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(roles.migrator)
            )
        )


def initialise(store_key: bytes) -> migrate.InitializeIdentity:
    return migrate.InitializeIdentity("test", lambda instance: make_key_check(store_key, instance))


@pytest.fixture(scope="module")
def schema_dir(tmp_path_factory) -> Path:
    return assemble(tmp_path_factory.mktemp("schema") / "migrations")


@pytest.fixture(scope="module")
def schema_template(postgres_server, postgres_roles, schema_dir) -> Iterator[str]:
    """A ``phi_test_tpl_*`` database with every migration applied and a ``test`` identity."""

    def init(database) -> None:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        db = Db(database.name, database.conninfo, postgres_roles)
        with db.migrator() as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                schema_dir,
                expect_class="test",
                initialize=initialise(os.urandom(32)),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


def clone(server, template: str, roles) -> Db:
    database = server.create_database(template=template)
    give_to_migrator(server, database.name, roles)
    return Db(database.name, database.conninfo, roles)


@pytest.fixture
def db(postgres_server, postgres_roles, schema_template) -> Iterator[Db]:
    """A fresh clone of the migrated template for one test."""
    database = clone(postgres_server, schema_template, postgres_roles)
    yield database
    postgres_server.drop_database(database.name)


@pytest.fixture
def empty_db(postgres_server, postgres_roles, postgres_database) -> Db:
    give_to_migrator(postgres_server, postgres_database.name, postgres_roles)
    return Db(postgres_database.name, postgres_database.conninfo, postgres_roles)


# --------------------------------------------------------------------------- apply and status


@postgres
def test_each_file_applies_in_turn_to_an_empty_database(empty_db, schema_dir):
    store_key = os.urandom(32)
    versions = [m.version for m in migrate.load_migrations(schema_dir)]
    with empty_db.migrator() as conn:
        out = io.StringIO()
        assert (
            migrate.apply(conn, schema_dir, expect_class="test", initialize=initialise(store_key),
                          dry_run=True, out=out)
            == migrate.EXIT_OK
        ), out.getvalue()
        assert conn.execute("SELECT to_regnamespace('health')").fetchone()[0] is None
        for version in versions:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                schema_dir,
                expect_class="test",
                initialize=initialise(store_key) if version == 1 else None,
                target=version,
                no_backup=True,
                out=out,
            )
            assert code == migrate.EXIT_OK, out.getvalue()
            applied = [
                row[0]
                for row in conn.execute("SELECT version FROM health.schema_migrations ORDER BY 1")
            ]
            assert applied == list(range(1, version + 1))
            expected = migrate.EXIT_OK if version == versions[-1] else migrate.EXIT_PENDING
            assert migrate.status(conn, schema_dir, expect_class="test") == expected
        # Re-running through the runner is safe: nothing is pending and nothing changes.
        out = io.StringIO()
        assert migrate.apply(conn, schema_dir, expect_class="test", no_backup=True, out=out) == 0
        assert "nothing pending" in out.getvalue()
        identity = conn.execute(
            "SELECT data_class, key_check FROM health.local_store_identity"
        ).fetchall()
        assert [row[0] for row in identity] == ["test"]
    with empty_db.app() as conn:
        assert migrate.verify(conn, schema_dir, expect_class="test") == migrate.EXIT_OK


@postgres
def test_0001_alone_creates_no_migration_table_and_no_identity_row(empty_db):
    with empty_db.migrator(autocommit=False) as conn:
        conn.execute((MIGRATIONS / "0001_foundation.sql").read_text("utf-8"), prepare=False)
        assert conn.execute("SELECT to_regclass('health.schema_migrations')").fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM health.local_store_identity").fetchone()[0] == 0
        owner = conn.execute(
            "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'health'"
        ).fetchone()[0]
        assert owner == "phi_migrator"
        conn.rollback()


@postgres
@pytest.mark.parametrize("role", ["phi_migrator", "phi_app"])
def test_status_command_exits_0_on_a_scratch_database_after_apply(db, schema_dir, tmp_path, role):
    url_file = db.url_file(tmp_path, role)
    result = subprocess.run(
        [sys.executable, "-m", "src.api.localdb.migrate", "status"]
        + ["--database-url-file", str(url_file), "--migrations-dir", str(schema_dir)]
        + ["--expect-class", "test"],
        cwd=REPO_ROOT,
        env={**os.environ, "LOCALAPPDATA": str(tmp_path / "no-profile")},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == migrate.EXIT_OK, result.stderr
    last = len(migrate.load_migrations(schema_dir))
    assert f"schema current at {last:04d}" in result.stdout
    assert "password" not in (result.stdout + result.stderr).lower()


# --------------------------------------------------------------------------- privileges

SELECT_ONLY = {
    "local_store_identity",
    "schema_migrations",
    "provider",
    "daily_total_current",
    "timeline_event",
}
# L1 (0004): the send record and its completion are written once and never changed.
INSERT_ONLY = {"egress_log", "egress_completion"}
# 0009: plan revisions are appended and go only with the profile (cascade).
REVISION_TABLES = {"training_plan_revision", "training_plan_revision_day"}
# 0011 (RA-1, NUTRITION_AND_CALENDAR.md 3): target history and the risk acceptance are appended.
PLANNING_INSERT_ONLY = {"target_set", "risk_acceptance"}
# 0013 (ASK_ME.md C4, M2a, CONTAINER_PLATFORM 7.5 M-5): the share log is insert-only, the stop
# latch is one row phi_app reads and updates, and only phi_migrator writes the ledger staging.
# MAINTAIN on askme_turn and askme_conversation is checked in test_askme_schema.py.
ASKME_PRIVILEGES = {
    "ai_share_log": {"SELECT", "INSERT"},
    "ai_share_completion": {"SELECT", "INSERT"},
    "sharing_state": {"SELECT", "UPDATE"},
    "askme_ledger_staging": {"SELECT", "DELETE"},
}
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_PRIVILEGES = {"SELECT", "INSERT", "UPDATE", "REFERENCES"}


def expected_privileges(relation: str) -> set[str]:
    if relation in SELECT_ONLY:
        return {"SELECT"}
    if relation in INSERT_ONLY | REVISION_TABLES | PLANNING_INSERT_ONLY:
        return {"SELECT", "INSERT"}
    if relation in ASKME_PRIVILEGES:
        return ASKME_PRIVILEGES[relation]
    return {"SELECT", "INSERT", "UPDATE", "DELETE"}


@postgres
def test_phi_app_privileges_are_exactly_dml_and_narrower_where_required(db):
    with db.admin() as conn:
        relations = [
            row[0]
            for row in conn.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'health' AND c.relkind IN ('r', 'v', 'm', 'p', 'f')"
                " ORDER BY 1"
            )
        ]
        assert {"local_store_identity", "schema_migrations", "health_sample"} <= set(relations)
        for relation in relations:
            qualified = f"health.{relation}"
            held = {
                privilege
                for privilege in TABLE_PRIVILEGES
                if conn.execute(
                    "SELECT has_table_privilege('phi_app', %s, %s)", (qualified, privilege)
                ).fetchone()[0]
                or (
                    privilege in COLUMN_PRIVILEGES
                    and conn.execute(
                        "SELECT has_any_column_privilege('phi_app', %s, %s)",
                        (qualified, privilege),
                    ).fetchone()[0]
                )
            }
            assert held == expected_privileges(relation), relation
            public = conn.execute(
                "SELECT count(*) FROM pg_class c,"
                " aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a"
                " WHERE c.oid = %s::regclass AND a.grantee = 0",
                (qualified,),
            ).fetchone()[0]
            assert public == 0, relation


@postgres
def test_phi_migrator_owns_every_object_and_phi_app_owns_none(db):
    with db.admin() as conn:
        owners = conn.execute(
            "SELECT DISTINCT c.relowner::regrole::text FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'health'"
        ).fetchall()
        assert owners == [("phi_migrator",)]
        functions = conn.execute(
            "SELECT p.proname, p.proowner::regrole::text,"
            " has_function_privilege('phi_app', p.oid, 'EXECUTE'),"
            " p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = 'health'"
        ).fetchall()
        assert functions, "expected the full-week trigger function"
        for name, owner, executable, security_definer in functions:
            assert owner == "phi_migrator", name
            assert not executable, name
            assert not security_definer, name
        schema = conn.execute(
            "SELECT nspowner::regrole::text, has_schema_privilege('phi_app', oid, 'CREATE'),"
            " has_schema_privilege('phi_app', oid, 'USAGE'),"
            " has_database_privilege('phi_app', current_database(), 'CREATE')"
            " FROM pg_namespace WHERE nspname = 'health'"
        ).fetchone()
        assert schema == ("phi_migrator", False, True, False)
        sequences = conn.execute(
            "SELECT c.relname, has_sequence_privilege('phi_app', c.oid, 'USAGE'),"
            " has_sequence_privilege('phi_app', c.oid, 'UPDATE'),"
            " has_sequence_privilege('phi_app', c.oid, 'SELECT')"
            " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'health' AND c.relkind = 'S'"
        ).fetchall()
        assert sequences
        for name, *rights in sequences:
            assert rights == [False, False, False], name


DDL_ATTEMPTS = {
    "create table in health": "CREATE TABLE health.app_table (x integer)",
    "create table in public": "CREATE TABLE public.app_table (x integer)",
    "create schema": "CREATE SCHEMA app_schema",
    "create view": "CREATE VIEW health.app_view AS SELECT 1 AS x",
    "create function": "CREATE FUNCTION health.app_fn() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
    "create index": "CREATE INDEX app_index ON health.health_sample (value)",
    "alter table": "ALTER TABLE health.health_sample ADD COLUMN app_column integer",
    "drop constraint": "ALTER TABLE health.health_sample DROP CONSTRAINT health_sample_value_check",
    "disable trigger": "ALTER TABLE health.weekly_routine DISABLE TRIGGER ALL",
    "drop table": "DROP TABLE health.sample_stat",
    "drop view": "DROP VIEW health.timeline_event",
    "truncate": "TRUNCATE health.upload_batch CASCADE",
    "comment": "COMMENT ON TABLE health.metric IS 'x'",
    "create trigger": (
        "CREATE TRIGGER app_trigger AFTER INSERT ON health.metric"
        " FOR EACH ROW EXECUTE FUNCTION health.check_full_week()"
    ),
    "become migrator": "SET ROLE phi_migrator",
    "move a sequence": "SELECT setval(pg_get_serial_sequence('health.health_sample', 'sample_id'), 1)",
    "write identity": "UPDATE health.local_store_identity SET data_class = 'real'",
    "delete identity": "DELETE FROM health.local_store_identity",
    "write migrations": "DELETE FROM health.schema_migrations",
    "write provider": "INSERT INTO health.provider VALUES (9, 'synthetic')",
}


@postgres
@pytest.mark.parametrize("statement", DDL_ATTEMPTS.values(), ids=DDL_ATTEMPTS.keys())
def test_phi_app_cannot_run_ddl_or_write_protected_tables(db, statement):
    with db.app() as conn:
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute(statement)
        assert excinfo.value.sqlstate == "42501", excinfo.value.sqlstate


# A real column of each insert-only table, so the attempt fails on privilege, not on a typo.
EGRESS_UPDATES = {
    "egress_log": "UPDATE health.egress_log SET document_title = NULL",
    "egress_completion": "UPDATE health.egress_completion SET status = 'completed'",
}


def egress_send(conn: psycopg.Connection, **changes) -> uuid.UUID:
    row = {
        "egress_id": uuid.uuid4(),
        "started_at": T0,
        "document_id": uuid.uuid4(),
        "page_count": 2,
        "pages": [1, 2],
        "document_title": "Synthetic panel",
        "model": "synthetic/model-1",
        "provider_policy": Jsonb({"data_collection": "deny", "zdr": True}),
        **changes,
    }
    insert(conn, "egress_log", row)
    return row["egress_id"]


@postgres
def test_phi_app_cannot_update_delete_or_truncate_egress_rows(db):
    """L1: the send record and its completion are written once and never changed by phi_app."""
    with db.app() as conn:
        send = egress_send(conn)
        insert(conn, "egress_completion", {"egress_id": send, "status": "completed", "requests": 1})
        for name in sorted(INSERT_ONLY):
            for statement in (
                EGRESS_UPDATES[name],
                f"DELETE FROM health.{name}",
                f"TRUNCATE health.{name}",
                f"SELECT * FROM health.{name} FOR UPDATE",
            ):
                with pytest.raises(psycopg.Error) as excinfo:
                    conn.execute(statement)
                assert excinfo.value.sqlstate == "42501", statement
        # One completion per send; INSERT ... ON CONFLICT DO NOTHING needs no UPDATE right.
        with pytest.raises(psycopg.Error) as excinfo:
            insert(conn, "egress_completion", {"egress_id": send, "status": "failed"})
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
            UNIQUE, "egress_completion_pkey"
        )
        conn.execute(
            "INSERT INTO health.egress_completion (egress_id, status) VALUES (%s, 'failed')"
            " ON CONFLICT (egress_id) DO NOTHING",
            (send,),
        )
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute(
                "INSERT INTO health.egress_completion (egress_id, status) VALUES (%s, 'failed')"
                " ON CONFLICT (egress_id) DO UPDATE SET status = excluded.status",
                (send,),
            )
        assert excinfo.value.sqlstate == "42501"
        assert conn.execute(
            "SELECT status, requests FROM health.egress_completion"
        ).fetchall() == [("completed", 1)]


@postgres
def test_egress_sends_list_newest_first_and_outlive_their_document(db):
    with db.app() as conn:
        s = seed(conn)
        sends = [egress_send(conn, document_id=s.document) for _ in range(3)]
        insert(conn, "egress_completion", {"egress_id": sends[1], "status": "provider-timeout",
                                           "requests": 2})
        rows = conn.execute(
            "SELECT l.egress_id, coalesce(c.status, 'started'), coalesce(c.requests, 0)"
            " FROM health.egress_log l LEFT JOIN health.egress_completion c USING (egress_id)"
            " WHERE l.document_id = %s ORDER BY l.sequence DESC",
            (s.document,),
        ).fetchall()
        assert rows == [
            (sends[2], "started", 0), (sends[1], "provider-timeout", 2), (sends[0], "started", 0)
        ]
        conn.execute("DELETE FROM health.clinical_document WHERE document_id = %s", (s.document,))
        assert conn.execute(
            "SELECT count(*) FROM health.egress_log WHERE document_id = %s", (s.document,)
        ).fetchone()[0] == 3


# --------------------------------------------------------------------------- valid rows


SEED_FIELDS = 16


@dataclass(frozen=True)
class Seed:
    batch: int
    metric: int
    unit: int
    source: int
    sample: int
    sample2: int
    archive: int
    workout: int
    workout2: int
    document: uuid.UUID  # reviewed, with a cross-check record
    bare_document: uuid.UUID
    egress: uuid.UUID  # a send without a completion
    medicine: uuid.UUID  # 0009, without dates, so it adds no timeline event
    plan_revision: int  # 0009, a clearing (no day rows)
    proposal: uuid.UUID  # 0011, an open target proposal
    plan: uuid.UUID  # 0011, a draft plan (version 1) with a breakfast on PLAN_WEEK


def builders(p: Seed) -> dict[str, Callable[[], dict]]:
    """A valid row per table; unique columns get fresh synthetic values on every call."""
    return {
        "local_store_identity": lambda: {
            "instance_id": uuid.uuid4(),
            "data_class": "test",
            "key_check": os.urandom(56),
        },
        "provider": lambda: {"provider_id": 100 + secrets.randbelow(30000), "name": f"p_{token()}"},
        "metric": lambda: {"name": f"m_{token()}"},
        "unit": lambda: {"label": f"u-{token()}"},
        "source": lambda: {"label": f"Synthetic source {token()}"},
        "upload_batch": lambda: {
            "provider_id": 1,
            "route": "detail",
            "received_at": T0,
            "received": 3,
            "stored": 3,
            "projected": 2,
            "unprojected": 1,
        },
        "health_sample": lambda: {
            "start_at": T0,
            "end_at": T0 + timedelta(minutes=1),
            "value": 72.0,
            "minimum": 60.0,
            "maximum": 80.0,
            "batch_id": p.batch,
            "source_id": p.source,
            "metric_id": p.metric,
            "unit_id": p.unit,
            "provider_id": 1,
            "start_offset_min": -180,
            "end_offset_min": -180,
            "dedupe_key": digest32(),
        },
        "sleep_segment": lambda: {
            "start_at": T0,
            "end_at": T0 + timedelta(minutes=30),
            "batch_id": p.batch,
            "source_id": p.source,
            "provider_id": 1,
            "start_offset_min": 0,
            "end_offset_min": 0,
            "stage": "core",
            "dedupe_key": digest32(),
        },
        "apple_archive_record": lambda: {
            "start_at": T0,
            "start_offset_min": 60,
            "batch_id": p.batch,
            "section": "ecg",
            "content_key": digest32(),
            "payload_enc": os.urandom(64),
        },
        "workout": lambda: {
            "start_at": T0,
            "end_at": T0 + timedelta(minutes=30),
            "duration_seconds": 1700.0,
            "archive_id": p.archive,
            "batch_id": p.batch,
            "source_id": p.source,
            "provider_id": 1,
            "start_offset_min": 0,
            "end_offset_min": 0,
            "external_id": f"w-{token()}",
            "name": "Synthetic Run",
            "content_hash": digest32(),
        },
        "workout_conflict": lambda: {
            "workout_id": p.workout,
            "first_batch_id": p.batch,
            "last_batch_id": p.batch,
        },
        "daily_total_label": lambda: {
            "rank": 1 + secrets.randbelow(10**9),
            "sample_id": p.sample,
            "batch_id": p.batch,
            "local_day": date(2026, 3, 1),
            "target": "steps",
        },
        "sample_stat": lambda: {
            "provider_id": 1,
            "metric_id": p.metric,
            "sample_count": 10,
            "max_span": timedelta(minutes=5),
        },
        "archive_stat": lambda: {"section": "ecg", "record_count": 4},
        "clinical_document": lambda: {
            "document_id": uuid.uuid4(),
            "document_date": date(2026, 2, 1),
            "byte_size": 1000,
            "category": "lab",
            "title": "Synthetic panel",
            "filename": "synthetic.pdf",
            "media_type": "application/pdf",
            "note": None,
            "content_key": digest32(),
            "date_source": "owner",
        },
        "clinical_document_content": lambda: {
            "document_id": p.document,
            "content_enc": os.urandom(100),
        },
        "document_review": lambda: {
            "document_id": p.bare_document,
            "extractor_version": 3,
            "report_date": date(2026, 2, 1),
            "report_markers": True,
            "extraction": "review",
            "detected_kind": "lab",
            "method": None,
            "reason": None,
            "detail": Jsonb({"exams": [], "exam_groups": []}),
        },
        "review_candidate": lambda: {
            "document_id": p.document,
            "ordinal": secrets.randbelow(10**6),
            "source_page": 1,
            "collection_date": date(2026, 2, 1),
            "exam_key": "glucose",
            "name": "Glucose",
            "value_text": "92",
            "unit": "mg/dL",
            "reference_range": "70 a 99",
            "match_key": f"k-{token()}",
        },
        "review_request_exam": lambda: {
            "document_id": p.document,
            "ordinal": secrets.randbelow(10**6),
            "source_page": 1,
            "exam_key": f"e-{token()}",
            "name": "Synthetic exam",
            "interval_every": 6,
            "interval_unit": "months",
            "interval_scope": "exam",
            "interval_source_text": "a cada 6 meses",
            "interval_source_page": 1,
        },
        "lab_result": lambda: {
            "result_id": uuid.uuid4(),
            "result_date": date(2026, 2, 1),
            "value_num": 92.0,
            "reference_low": 70.0,
            "reference_high": 99.0,
            "document_id": None,
            "source_page": None,
            "name": f"Synthetic test {token()}",
            "exam_key": "glucose",
            "value_text": "92",
            "unit": "mg/dL",
            "reference_range": "70 a 99",
            "match_key": None,
            "verification": "owner",
            "name_mapping": None,
            "printed_name": None,
            "printed_section": None,
        },
        "followup_item": lambda: {
            "item_id": uuid.uuid4(),
            "document_id": None,
            "origin": "owner",
            "label": "Synthetic item",
            "note": None,
            "status": "discuss",
            "exam_key": None,
            "override_every": None,
            "override_unit": None,
        },
        "reminder": lambda: {
            "next_date": date(2026, 4, 1),
            "interval_days": 30,
            "sequence": 0,
            "uid": uuid.uuid4(),
            "stamped_at": T0,
        },
        "owner_profile": lambda: {
            "display_name": "Synthetic Owner",
            "date_of_birth": date(1990, 1, 1),
            "location": "Synthetic City",
        },
        "body_measurement": lambda: {"kind": "weight_kg", "value": 70.5, "recorded_at": T0},
        "daily_goal": lambda: {"metric": "steps", "target": 8000.0},
        "weekly_routine": lambda: {
            "weekday": "mon",
            "day_type": "work",
            "wake_time": time(7, 0),
            "bed_time": time(23, 0),
        },
        "training_plan_day": lambda: {
            "weekday": "tue",
            "session_type": "run",
            "minutes": 30,
            "intensity": "easy",
        },
        "day_goal": lambda: {"goal_date": date(2026, 3, 2), "metric": "steps", "target": 0.0},
        # 0004
        "document_crosscheck": lambda: {
            "document_id": p.bare_document,
            "checked_at": T0,
            "model": "synthetic/model-1",
            "model_requested": "synthetic/model-1",
            "provider_policy": Jsonb({"data_collection": "deny", "zdr": True}),
            "pages_sent": [1, 2],
            "pages_total": 2,
            "date_status": "agreed",
            "date_local": date(2026, 2, 1),
            "date_model": ["01/02/2026"],
            "date_used": date(2026, 2, 1),
            "imported": 1,
            "pending": 2,
            "model_pending": 1,
            "agree_count": 1,
            "value_mismatch_count": 0,
            "unit_mismatch_count": 0,
            "local_only_count": 1,
            "model_only_count": 1,
            "unrecognised_count": 1,
            "not_covered_count": 0,
        },
        "crosscheck_item": lambda: {
            "document_id": p.document,
            "ordinal": secrets.randbelow(10**6),
            "page": 1,
            "outcome": "agree",
            "exam_key": "glucose",
            "name": "Glucose",
            "local_value": "92",
            "local_unit": "mg/dL",
            "model_value": "92",
            "model_unit": "mg/dL",
            "match_key": f"k-{token()}",
            "duplicate": False,
            "date_mismatch": False,
            "saved": True,
            "printed_name": None,
            "printed_section": None,
        },
        "model_draft": lambda: {
            "document_id": p.document,
            "ordinal": secrets.randbelow(10**6),
            "source_page": 1,
            "outcome": "model_only",
            "exam_key": "glucose",
            "name": "Glucose",
            "value_text": "92",
            "unit": "mg/dL",
            "reference_range": "70 a 99",
            "printed_name": "Glicose",
            "printed_section": "Bioquímica",
            "name_mapping": None,
            "match_key": f"k-{token()}",
        },
        "egress_log": lambda: {
            "egress_id": uuid.uuid4(),
            "started_at": T0,
            "document_id": uuid.uuid4(),
            "page_count": 2,
            "pages": [1, 2],
            "document_title": "Synthetic panel",
            "model": "synthetic/model-1",
            "provider_policy": Jsonb({"data_collection": "deny", "zdr": True}),
        },
        "egress_completion": lambda: {
            "egress_id": p.egress,
            "status": "completed",
            "requests": 1,
            "model": "synthetic/model-1",
            "counts": Jsonb({"agree": 1, "unrecognised": 0}),
        },
        "calendar_event": lambda: {
            "uid": uuid.uuid4(),
            "start_date": date(2026, 2, 28),
            "every": 1,
            "unit": "months",
            "source": "document",
            "anchor_day": 31,
            "cancelled": False,
            "sequence": 0,
            "stamped_at": T0,
        },
        # 0007
        "workout_detail": lambda: {
            "workout_id": p.workout,
            "archive_id": p.archive,
            "derivation_version": 1,
            "ref": os.urandom(16),
            "summary_enc": os.urandom(100),
            "detail_enc": os.urandom(200),
        },
        "workout_preference": lambda: {
            "map_mode": "ask",
            "map_max_zoom": 15,
            "hr_zone_upper": [120, 140, 160],
            "hr_zone_note_enc": os.urandom(60),
        },
        # 0009
        "medicine": lambda: {
            "medicine_id": uuid.uuid4(),
            "revision": 1,
            "start_date": date(2026, 1, 1),
            "stop_date": date(2026, 2, 1),
            "kind": "medicine",
            "form": "tablet",
            "entry_enc": os.urandom(60),
        },
        "medicine_dose": lambda: {
            "dose_id": uuid.uuid4(),
            "medicine_id": p.medicine,
            "taken_on": date(2026, 1, 15),
            "dose_enc": os.urandom(40),
        },
        "journal_entry": lambda: {
            "entry_id": uuid.uuid4(),
            "entry_date": date(2026, 3, 1),
            "revision": 1,
            "entry_enc": os.urandom(80),
        },
        "training_plan_revision": lambda: {"saved_at": T0, "cleared": False, "seeded": False},
        "training_plan_revision_day": lambda: {
            "revision_id": p.plan_revision,
            "weekday": "tue",
            "session_type": "run",
            "minutes": 30,
            "intensity": "easy",
        },
        # 0011
        "nutrition_profile": lambda: {
            "revision": 1,
            "updated_at": T0,
            "allergens": ["peanut", "sesame"],
            "intolerances": ["lactose"],
            "pattern": "vegetarian",
            "excluded_food_refs": ["afcd:r3:F000001", "usda:sr28:01001"],
            "excluded_groups": ["Example group A", "Example group B"],
            "meal_schedule_labels_enc": os.urandom(60),
            "training_gap_before_min": 90,
            "training_gap_after_min": 0,
            "clinician_flag": "not_said",
            "sex_for_reference": "not_said",
            "goal": "not_set",
            "calendar_privacy": "minimal",
        },
        "nutrition_meal_slot": lambda: {
            "day_type": "work", "slot": "dinner", "start_local": time(19, 0),
        },
        "safety_bound": lambda: {
            "nutrient": "energy_kcal",
            "revision": 1,
            "entered_at": T0,
            "low": 1800,
            "high": Decimal("2600.5"),
            "source": "clinician",
            "source_label_enc": os.urandom(50),
            "note_enc": os.urandom(80),
        },
        "target_proposal": lambda: {
            "proposal_id": uuid.uuid4(),
            "created_at": T0,
            "model": "synthetic/model-1",
            "prompt_version": "nutrition_targets_v1",
            "share_id": f"share_{token()}",
            "content_enc": os.urandom(120),
            "state": "proposed",
            "rejection_codes": [],
        },
        "target_set": lambda: {
            "version": 1 + secrets.randbelow(10**9),
            "accepted_at": T0,
            "origin": "proposal",
            "proposal_id": p.proposal,
            "energy_kcal": 2200,
            "protein_g": Decimal("120.5"),
            "carb_g": 250,
            "fat_g": 70,
            "fibre_g": 30,
            "limits": ["sugary_drinks"],
            "clinician_confirmed": True,
            "note_enc": os.urandom(60),
        },
        "meal_plan": lambda: {
            "plan_id": uuid.uuid4(),
            "version": 1,
            "week_start": PLAN_WEEK,
            "target_version": 1,
            "food_build": "foods-2026-12-01",
            "created_by": "owner",
            "model": None,
            "prompt_version": None,
            "share_id": None,
            "solver": Json({"residuals": {"energy_kcal": "-1.6"}}),
            "state": "draft",
            "review_codes": [],
            "created_at": T0,
            "accepted_at": None,
            "clinician_confirmed": None,
        },
        "meal_plan_meal": lambda: {
            "plan_id": p.plan,
            "version": 1,
            "day": PLAN_WEEK + timedelta(days=1 + secrets.randbelow(3000)),
            "slot": "lunch",
            "start_local": time(12, 30),
            "timing_basis": "schedule",
            "label_enc": os.urandom(40),
        },
        "meal_plan_item": lambda: {
            "plan_id": p.plan,
            "version": 1,
            "day": PLAN_WEEK,
            "slot": "breakfast",
            "position": 0,
            "food_ref": "afcd:r3:F000001",
            "food_name": "Example food A",
            "grams": Decimal("120.5"),
            "nutrients": Jsonb(snapshot()),
        },
        "calendar_entry": lambda: {
            "uid": f"ph-meal-{token()}@personal-health",
            "kind": "meal",
            "state_sha256": "a" * 64,
            "sequence": 0,
            "stamped_at": T0,
            "cancel_until": date(2026, 3, 1),
        },
        "risk_acceptance": lambda: {
            "accepted_at": T0, "text_version": "NUT-RA-1b", "text_sha256": "b" * 64,
        },
    }


PLAN_WEEK = date(2026, 12, 14)  # a Monday
SNAPSHOT_NUTRIENTS = (
    "energy_kj", "energy_kcal", "protein_g", "fat_g", "saturated_fat_g", "carb_g", "sugars_g",
    "fibre_g", "sodium_mg",
)


def snapshot(**changes) -> dict:
    """A valid item snapshot: known, missing and below the reporting limit (2.1)."""
    nutrients = {name: {"amount": "1.5", "state": "known"} for name in SNAPSHOT_NUTRIENTS}
    nutrients["energy_kcal"] = {"amount": "250", "state": "known"}
    nutrients["sodium_mg"] = {"amount": None, "state": "missing"}
    nutrients["fat_g"] = {"amount": "0", "state": "below_reporting_limit"}
    nutrients.update(changes)
    return {name: value for name, value in nutrients.items() if value is not ...}


# Tables phi_app may not write; their cases run as phi_migrator.
MIGRATOR_TABLES = {"local_store_identity", "provider"}
# Singleton tables seeded in the template or the module database: cleared first, inside the
# test's rolled-back transaction.
PREPARE = {
    "local_store_identity": "DELETE FROM health.local_store_identity",
    "owner_profile": "DELETE FROM health.owner_profile",
    "nutrition_profile": "DELETE FROM health.nutrition_profile",
}


@dataclass(frozen=True)
class Case:
    table: str
    changes: dict
    sqlstate: str
    constraint: str | None
    repeat: bool = False  # insert the same row first, so the second one collides
    first: dict | None = None  # or insert a row with these changes first
    overriding: bool = False  # OVERRIDING SYSTEM VALUE, to collide on an identity key

    @property
    def id(self) -> str:
        return f"{self.table}:{self.constraint or self.sqlstate}:{sorted(self.changes)}"


CHECK, UNIQUE, FK, NOT_NULL = "23514", "23505", "23503", "23502"
BIG = 10**9
NAN, INF = float("nan"), float("inf")


def C(table, changes, sqlstate, constraint, **kwargs) -> Case:  # a table of cases
    return Case(table, changes, sqlstate, constraint, **kwargs)


# crosscheck_item rows of the kinds only the AI model read (items[] and unrecognised[]).
MODEL_ONLY = {
    "outcome": "model_only", "local_value": None, "local_unit": None, "match_key": None,
    "saved": False, "printed_name": "Glicose",
}
UNRECOGNISED = {**MODEL_ONLY, "outcome": "unrecognised", "exam_key": None, "name": "Glicose"}

# 0011 planning (NUT-03). Each case trips one constraint only.
ACCEPTED = {"state": "accepted", "accepted_at": T0, "clinician_confirmed": True}
INVALID = {"state": "invalid"}
PLANNING_CASES = [
    # nutrition profile
    C("nutrition_profile", {"singleton": False}, CHECK, "nutrition_profile_singleton_check"),
    C("nutrition_profile", {}, UNIQUE, "nutrition_profile_pkey", repeat=True),
    C("nutrition_profile", {"revision": 0}, CHECK, "nutrition_profile_revision_check"),
    C("nutrition_profile", {"training_gap_before_min": 241}, CHECK, "nutrition_profile_gap_before_check"),
    C("nutrition_profile", {"training_gap_before_min": -1}, CHECK, "nutrition_profile_gap_before_check"),
    C("nutrition_profile", {"training_gap_after_min": 241}, CHECK, "nutrition_profile_gap_after_check"),
    *(
        C("nutrition_profile", {"allergens": value}, CHECK, "nutrition_profile_allergens_check")
        for value in (["peanuts"], ["Peanut"], [None], ["peanut", None], [["peanut"], ["sesame"]])
    ),
    *(
        C("nutrition_profile", {"intolerances": value}, CHECK, "nutrition_profile_intolerances_check")
        for value in (["dairy"], [None], [["lactose"]])
    ),
    C("nutrition_profile", {"pattern": "keto"}, CHECK, "nutrition_profile_pattern_check"),
    *(
        C("nutrition_profile", {"excluded_food_refs": value}, CHECK,
          "nutrition_profile_food_refs_check")
        for value in (
            ["afcd:r3"], ["afcd:r3:F1:x"], ["afcd:r3:F 1"], ["afcd:r3:F1 usda:sr28:2"], [""],
            [None], ["afcd:r3:F1", None], [["afcd:r3:F1"]], ["a" * 41 + ":r3:F1"],
            [f"afcd:r3:F{n}" for n in range(501)],
        )
    ),
    *(
        C("nutrition_profile", {"excluded_groups": value}, CHECK, "nutrition_profile_groups_check")
        for value in (
            [""], ["Example group", ""], ["g" * 121], ["Bad\x07group"], ["Bad\x1fgroup"],
            ["Bad\u0085group"], [None], [["Example group"]], [f"Group {n}" for n in range(101)],
        )
    ),
    C("nutrition_profile", {"meal_schedule_labels_enc": b"\x30" * 28}, CHECK,
      "nutrition_profile_labels_check"),
    C("nutrition_profile", {"meal_schedule_labels_enc": b"\x30" * 2077}, CHECK,
      "nutrition_profile_labels_check"),
    C("nutrition_profile", {"clinician_flag": "maybe"}, CHECK, "nutrition_profile_clinician_flag_check"),
    C("nutrition_profile", {"sex_for_reference": "other"}, CHECK, "nutrition_profile_sex_check"),
    C("nutrition_profile", {"goal": "bulk"}, CHECK, "nutrition_profile_goal_check"),
    C("nutrition_profile", {"calendar_privacy": "full"}, CHECK,
      "nutrition_profile_calendar_privacy_check"),
    # meal times
    C("nutrition_meal_slot", {"profile_slot": False}, FK, "nutrition_meal_slot_profile_fkey"),
    C("nutrition_meal_slot", {"start_local": time(19, 0, 30)}, CHECK, "nutrition_meal_slot_start_check"),
    C("nutrition_meal_slot", {"day_type": "rest"}, CHECK, "nutrition_meal_slot_day_type_check"),
    C("nutrition_meal_slot", {"slot": "brunch"}, CHECK, "nutrition_meal_slot_slot_check"),
    C("nutrition_meal_slot", {"slot": "Dinner"}, CHECK, "nutrition_meal_slot_slot_check"),
    C("nutrition_meal_slot", {"start_local": time(20, 0)}, UNIQUE, "nutrition_meal_slot_pkey",
      first={}),
    C("nutrition_meal_slot", {"slot": "lunch"}, UNIQUE, "nutrition_meal_slot_time_key", first={}),
    # clinician bounds (N-1)
    C("safety_bound", {}, UNIQUE, "safety_bound_pkey", repeat=True),
    C("safety_bound", {"nutrient": "sodium_mg"}, CHECK, "safety_bound_nutrient_check"),
    C("safety_bound", {"revision": 0}, CHECK, "safety_bound_revision_check"),
    C("safety_bound", {"source": "ai"}, CHECK, "safety_bound_source_check"),
    C("safety_bound", {"source_label_enc": b"\x31" * 28}, CHECK, "safety_bound_source_label_check"),
    C("safety_bound", {"source_label_enc": b"\x31" * 511}, CHECK, "safety_bound_source_label_check"),
    C("safety_bound", {"note_enc": b"\x32" * 28}, CHECK, "safety_bound_note_check"),
    C("safety_bound", {"note_enc": b"\x32" * 4031}, CHECK, "safety_bound_note_check"),
    *(
        C("safety_bound", changes, CHECK, "safety_bound_value_check")
        for changes in (
            {"low": None, "high": None}, {"low": 2601, "high": 2600}, {"low": -1},
            {"low": None, "high": -1}, {"high": 20001}, {"low": Decimal("NaN"), "high": None},
            {"nutrient": "protein_pct", "low": 10, "high": 101},
            {"nutrient": "carb_pct", "low": None, "high": Decimal("100.5")},
            {"nutrient": "protein_g", "low": 1001, "high": None},
            {"nutrient": "fibre_g", "low": 301, "high": None},
        )
    ),
    # target proposals
    C("target_proposal", {"proposal_id": uuid.UUID(int=30)}, UNIQUE, "target_proposal_pkey", repeat=True),
    C("target_proposal", {"model": ""}, CHECK, "target_proposal_model_check"),
    C("target_proposal", {"model": "synthetic model"}, CHECK, "target_proposal_model_check"),
    C("target_proposal", {"prompt_version": "-v1"}, CHECK, "target_proposal_prompt_version_check"),
    C("target_proposal", {"share_id": "s" * 65}, CHECK, "target_proposal_share_id_check"),
    C("target_proposal", {"share_id": "share/1"}, CHECK, "target_proposal_share_id_check"),
    C("target_proposal", {"content_enc": b"\x33" * 28}, CHECK, "target_proposal_content_check"),
    C("target_proposal", {"content_enc": b"\x33" * 65629}, CHECK, "target_proposal_content_check"),
    C("target_proposal", {"state": "pending"}, CHECK, "target_proposal_state_check"),
    *(
        C("target_proposal", {**INVALID, "rejection_codes": value}, CHECK,
          "target_proposal_rejection_codes_check")
        for value in (
            ["Out_of_bounds"], ["1code"], ["a,b"], ["c" * 41], [None], ["bound", None],
            [["bound"]], [f"code_{n}" for n in range(41)],
        )
    ),
    C("target_proposal", INVALID, CHECK, "target_proposal_state_codes_check"),
    C("target_proposal", {"rejection_codes": ["out_of_bounds"]}, CHECK,
      "target_proposal_state_codes_check"),
    C("target_proposal", {"state": "rejected", "rejection_codes": ["out_of_bounds"]}, CHECK,
      "target_proposal_state_codes_check"),
    # target history
    C("target_set", {"version": 70}, UNIQUE, "target_set_pkey", repeat=True),
    C("target_set", {"version": 0}, CHECK, "target_set_version_check"),
    C("target_set", {"proposal_id": uuid.UUID(int=31)}, FK, "target_set_proposal_id_fkey"),
    C("target_set", {"origin": "ai"}, CHECK, "target_set_origin_check"),
    *(
        C("target_set", {"limits": value}, CHECK, "target_set_limits_check")
        for value in (
            ["Sugary"], ["a,b"], [None], [["sweets"]], [f"group_{n}" for n in range(21)],
        )
    ),
    C("target_set", {"note_enc": b"\x34" * 28}, CHECK, "target_set_note_check"),
    C("target_set", {"note_enc": b"\x34" * 4031}, CHECK, "target_set_note_check"),
    C("target_set", {"proposal_id": None}, CHECK, "target_set_origin_proposal_check"),
    C("target_set", dict.fromkeys(("energy_kcal", "protein_g", "carb_g", "fat_g", "fibre_g")),
      CHECK, "target_set_present_check"),
    *(
        C("target_set", changes, CHECK, "target_set_values_check")
        for changes in (
            {"energy_kcal": 0}, {"energy_kcal": 20001}, {"energy_kcal": Decimal("NaN")},
            {"protein_g": 2001}, {"carb_g": -1}, {"fat_g": Decimal("2000.1")}, {"fibre_g": 301},
        )
    ),
    # meal plans (N-2)
    C("meal_plan", {"plan_id": uuid.UUID(int=32)}, UNIQUE, "meal_plan_pkey", repeat=True),
    C("meal_plan", {"version": 0}, CHECK, "meal_plan_version_check"),
    C("meal_plan", {"week_start": PLAN_WEEK + timedelta(days=1)}, CHECK, "meal_plan_week_start_check"),
    C("meal_plan", {"week_start": date(1999, 12, 27)}, CHECK, "meal_plan_week_start_check"),
    C("meal_plan", {"target_version": 0}, CHECK, "meal_plan_target_version_check"),
    C("meal_plan", {"state": "archived"}, CHECK, "meal_plan_state_check"),
    C("meal_plan", {"state": "needs_review", "review_codes": ["nuts"]}, CHECK,
      "meal_plan_review_codes_check"),
    C("meal_plan", {"state": "needs_review", "review_codes": [None]}, CHECK,
      "meal_plan_review_codes_check"),
    C("meal_plan", {"state": "needs_review", "review_codes": [["allergen"]]}, CHECK,
      "meal_plan_review_codes_check"),
    C("meal_plan", {"created_by": "system"}, CHECK, "meal_plan_created_by_check"),
    C("meal_plan", {"food_build": " foods"}, CHECK, "meal_plan_food_build_check"),
    C("meal_plan", {"model": "synthetic model"}, CHECK, "meal_plan_model_check"),
    C("meal_plan", {"prompt_version": ""}, CHECK, "meal_plan_prompt_version_check"),
    C("meal_plan", {"share_id": "share 1"}, CHECK, "meal_plan_share_id_check"),
    C("meal_plan", {"solver": Json([1])}, CHECK, "meal_plan_solver_check"),
    C("meal_plan", {"solver": Json("residuals")}, CHECK, "meal_plan_solver_check"),
    C("meal_plan", {"solver": Json({"note": "x" * 32800})}, CHECK, "meal_plan_solver_check"),
    C("meal_plan", {"state": "accepted"}, CHECK, "meal_plan_acceptance_check"),
    C("meal_plan", {**ACCEPTED, "clinician_confirmed": None}, CHECK, "meal_plan_acceptance_check"),
    C("meal_plan", {"accepted_at": None, "clinician_confirmed": False}, CHECK,
      "meal_plan_acceptance_check"),
    C("meal_plan", {**ACCEPTED, "state": "draft"}, CHECK, "meal_plan_acceptance_check"),
    C("meal_plan", {"state": "needs_review"}, CHECK, "meal_plan_review_state_check"),
    C("meal_plan", {"review_codes": ["allergen"]}, CHECK, "meal_plan_review_state_check"),
    C("meal_plan", {**ACCEPTED, "review_codes": ["allergen"]}, CHECK, "meal_plan_review_state_check"),
    C("meal_plan", ACCEPTED, UNIQUE, "meal_plan_one_accepted_week", first=ACCEPTED),
    # meals
    C("meal_plan_meal", {"plan_id": uuid.UUID(int=33)}, FK, "meal_plan_meal_plan_fkey"),
    C("meal_plan_meal", {"version": 2}, FK, "meal_plan_meal_plan_fkey"),
    C("meal_plan_meal", {"day": date(1999, 12, 31)}, CHECK, "meal_plan_meal_day_check"),
    C("meal_plan_meal", {"start_local": time(12, 30, 1)}, CHECK, "meal_plan_meal_start_check"),
    C("meal_plan_meal", {"slot": "brunch"}, CHECK, "meal_plan_meal_slot_check"),
    C("meal_plan_meal", {"timing_basis": "ai"}, CHECK, "meal_plan_meal_timing_basis_check"),
    C("meal_plan_meal", {"label_enc": b"\x35" * 28}, CHECK, "meal_plan_meal_label_check"),
    C("meal_plan_meal", {"label_enc": b"\x35" * 191}, CHECK, "meal_plan_meal_label_check"),
    C("meal_plan_meal", {"day": PLAN_WEEK, "slot": "breakfast"}, UNIQUE, "meal_plan_meal_pkey"),
    # items and their snapshots
    C("meal_plan_item", {"slot": "dinner"}, FK, "meal_plan_item_meal_fkey"),
    C("meal_plan_item", {"grams": Decimal("4.9")}, CHECK, "meal_plan_item_grams_check"),
    C("meal_plan_item", {"grams": Decimal("600.1")}, CHECK, "meal_plan_item_grams_check"),
    C("meal_plan_item", {"position": 12}, CHECK, "meal_plan_item_position_check"),
    C("meal_plan_item", {"position": -1}, CHECK, "meal_plan_item_position_check"),
    *(
        C("meal_plan_item", {"food_ref": value}, CHECK, "meal_plan_item_food_ref_check")
        for value in ("afcd:r3", "afcd:r3:F1:x", "afcd:r3:F 1", "")
    ),
    *(
        C("meal_plan_item", {"food_name": value}, CHECK, "meal_plan_item_food_name_check")
        for value in ("", "f" * 201, "Example\nfood", "Example\x7ffood")
    ),
    *(
        C("meal_plan_item", {"nutrients": Jsonb(value)}, CHECK, "meal_plan_item_nutrients_check")
        for value in (
            [], "known", snapshot(sodium_mg=...), {**snapshot(), "vitamin_c_mg": None},
            snapshot(protein_g={"amount": None, "state": "known"}),
            snapshot(protein_g={"amount": "1.23456", "state": "known"}),
            snapshot(protein_g={"amount": "01", "state": "known"}),
            snapshot(protein_g={"amount": 1.5, "state": "known"}),
            snapshot(protein_g={"amount": ["1.5"], "state": "known"}),
            snapshot(sodium_mg={"amount": "1", "state": "missing"}),
            snapshot(sodium_mg={"amount": [None], "state": "missing"}),
            snapshot(fat_g={"amount": "0.0", "state": "below_reporting_limit"}),
            snapshot(fat_g={"amount": 0, "state": "below_reporting_limit"}),
            snapshot(fat_g={"amount": None, "state": "below_reporting_limit"}),
            snapshot(fat_g={"amount": "1", "state": "unknown"}),
            snapshot(fat_g={"amount": "1", "state": 5}),
            snapshot(fat_g={"amount": "1", "state": ["known"]}),
            snapshot(fat_g={"amount": "1"}), snapshot(fat_g={"state": "missing"}),
            snapshot(fat_g={"amount": "1", "state": "known", "unit": "g"}),
            snapshot(fat_g="1"), snapshot(fat_g=None),
        )
    ),
    C("meal_plan_item", {}, UNIQUE, "meal_plan_item_pkey", repeat=True),
    # calendar entry states
    C("calendar_entry", {"uid": "ph-meal-1@personal-health"}, UNIQUE, "calendar_entry_pkey", repeat=True),
    *(
        C("calendar_entry", {"uid": value}, CHECK, "calendar_entry_uid_check")
        for value in ("-ph", "ph meal", "ph\nmeal", "u" * 201, "")
    ),
    C("calendar_entry", {"sequence": -1}, CHECK, "calendar_entry_sequence_check"),
    C("calendar_entry", {"cancel_until": date(1999, 12, 31)}, CHECK, "calendar_entry_cancel_until_check"),
    C("calendar_entry", {"kind": "lab"}, CHECK, "calendar_entry_kind_check"),
    C("calendar_entry", {"state_sha256": "A" * 64}, CHECK, "calendar_entry_state_check"),
    C("calendar_entry", {"state_sha256": "a" * 63}, CHECK, "calendar_entry_state_check"),
    # risk acceptance (RA-1)
    C("risk_acceptance", {"acceptance_id": BIG}, UNIQUE, "risk_acceptance_pkey", repeat=True,
      overriding=True),
    *(
        C("risk_acceptance", {"text_version": value}, CHECK, "risk_acceptance_text_version_check")
        for value in ("NUT-RA-", "RA-1b", "NUT-RA-123456789", "nut-ra-1b", "NUT-RA-1 b")
    ),
    C("risk_acceptance", {"text_sha256": "g" * 64}, CHECK, "risk_acceptance_text_sha256_check"),
    C("risk_acceptance", {"text_sha256": "b" * 65}, CHECK, "risk_acceptance_text_sha256_check"),
]

CASES = [
    # 0001
    C("local_store_identity", {"singleton": False}, CHECK, "local_store_identity_singleton_check"),
    C("local_store_identity", {"data_class": "prod"}, CHECK, "local_store_identity_data_class_check"),
    C("local_store_identity", {"key_check": b"\x00" * 12}, CHECK, "local_store_identity_key_check_check"),
    C("local_store_identity", {}, UNIQUE, "local_store_identity_pkey", repeat=True),
    # 0002 dimensions
    C("provider", {"provider_id": 1}, UNIQUE, "provider_pkey"),
    C("provider", {"name": "apple"}, UNIQUE, "provider_name_key"),
    C("metric", {"name": "Step_Count"}, CHECK, "metric_name_check"),
    C("metric", {"name": "1steps"}, CHECK, "metric_name_check"),
    C("metric", {"name": "a" * 101}, CHECK, "metric_name_check"),
    C("metric", {"name": "steps\n"}, CHECK, "metric_name_check"),
    C("metric", {"name": "m_dup"}, UNIQUE, "metric_name_key", repeat=True),
    C("metric", {"metric_id": BIG}, UNIQUE, "metric_pkey", repeat=True, overriding=True),
    C("unit", {"label": ""}, CHECK, "unit_label_check"),
    C("unit", {"label": "u" * 201}, CHECK, "unit_label_check"),
    C("unit", {"label": "u-dup"}, UNIQUE, "unit_label_key", repeat=True),
    C("unit", {"unit_id": BIG}, UNIQUE, "unit_pkey", repeat=True, overriding=True),
    C("source", {"label": ""}, CHECK, "source_label_check"),
    C("source", {"label": "s" * 201}, CHECK, "source_label_check"),
    C("source", {"label": "s-dup"}, UNIQUE, "source_label_key", repeat=True),
    C("source", {"source_id": BIG}, UNIQUE, "source_pkey", repeat=True, overriding=True),
    # 0002 uploads
    C("upload_batch", {"provider_id": 99}, FK, "upload_batch_provider_id_fkey"),
    C("upload_batch", {"route": "manual"}, CHECK, "upload_batch_route_check"),
    C("upload_batch", {"received": -1}, CHECK, "upload_batch_counts_check"),
    C("upload_batch", {"stored": -1}, CHECK, "upload_batch_counts_check"),
    C("upload_batch", {"labels_new": -1}, CHECK, "upload_batch_counts_check"),
    C("upload_batch", {"conflicts": -1}, CHECK, "upload_batch_counts_check"),
    C("upload_batch", {"batch_id": BIG}, UNIQUE, "upload_batch_pkey", repeat=True, overriding=True),
    # 0002 samples
    C("health_sample", {"value": 1e13, "minimum": None, "maximum": None}, CHECK,
      "health_sample_value_check"),
    C("health_sample", {"value": NAN, "minimum": None, "maximum": None}, CHECK, "health_sample_value_check"),
    C("health_sample", {"value": -INF, "minimum": None, "maximum": None}, CHECK, "health_sample_value_check"),
    C("health_sample", {"minimum": -2e12}, CHECK, "health_sample_minimum_check"),
    C("health_sample", {"maximum": 2e12}, CHECK, "health_sample_maximum_check"),
    C("health_sample", {"batch_id": BIG}, FK, "health_sample_batch_id_fkey"),
    C("health_sample", {"source_id": BIG}, FK, "health_sample_source_id_fkey"),
    C("health_sample", {"metric_id": BIG}, FK, "health_sample_metric_id_fkey"),
    C("health_sample", {"unit_id": BIG}, FK, "health_sample_unit_id_fkey"),
    C("health_sample", {"provider_id": 99}, FK, "health_sample_provider_id_fkey"),
    C("health_sample", {"start_offset_min": 1440}, CHECK, "health_sample_start_offset_check"),
    C("health_sample", {"end_offset_min": -1440}, CHECK, "health_sample_end_offset_check"),
    C("health_sample", {"dedupe_key": b"\x01" * 31}, CHECK, "health_sample_dedupe_key_check"),
    C("health_sample", {"end_at": T0 - timedelta(seconds=1)}, CHECK, "health_sample_interval_check"),
    C("health_sample", {"end_offset_min": None}, CHECK, "health_sample_end_pair_check"),
    C("health_sample", {"end_at": None}, CHECK, "health_sample_end_pair_check"),
    C("health_sample", {"maximum": None}, CHECK, "health_sample_range_pair_check"),
    C("health_sample", {"minimum": 73.0}, CHECK, "health_sample_range_order_check"),
    C("health_sample", {"maximum": 71.0}, CHECK, "health_sample_range_order_check"),
    C("health_sample", {"dedupe_key": b"\x02" * 32}, UNIQUE, "health_sample_dedupe", repeat=True),
    C("health_sample", {"sample_id": BIG}, UNIQUE, "health_sample_pkey", repeat=True, overriding=True),
    # 0002 sleep
    C("sleep_segment", {"batch_id": BIG}, FK, "sleep_segment_batch_id_fkey"),
    C("sleep_segment", {"source_id": BIG}, FK, "sleep_segment_source_id_fkey"),
    C("sleep_segment", {"provider_id": 99}, FK, "sleep_segment_provider_id_fkey"),
    C("sleep_segment", {"start_offset_min": 1500}, CHECK, "sleep_segment_start_offset_check"),
    C("sleep_segment", {"end_offset_min": -1500}, CHECK, "sleep_segment_end_offset_check"),
    C("sleep_segment", {"stage": "light"}, CHECK, "sleep_segment_stage_check"),
    C("sleep_segment", {"dedupe_key": b"\x03" * 33}, CHECK, "sleep_segment_dedupe_key_check"),
    C("sleep_segment", {"end_at": T0}, CHECK, "sleep_segment_interval_check"),
    C("sleep_segment", {"dedupe_key": b"\x04" * 32}, UNIQUE, "sleep_segment_dedupe_key_key", repeat=True),
    C("sleep_segment", {"segment_id": BIG}, UNIQUE, "sleep_segment_pkey", repeat=True, overriding=True),
    # 0002 archive
    C("apple_archive_record", {"batch_id": BIG}, FK, "apple_archive_record_batch_id_fkey"),
    C("apple_archive_record", {"start_offset_min": 1440}, CHECK, "apple_archive_record_start_offset_check"),
    C("apple_archive_record", {"section": "sleep"}, CHECK, "apple_archive_record_section_check"),
    C("apple_archive_record", {"content_key": b"\x05" * 16}, CHECK, "apple_archive_record_content_key_check"),
    C("apple_archive_record", {"payload_enc": b"\x06" * 28}, CHECK, "apple_archive_record_payload_check"),
    C("apple_archive_record", {"start_offset_min": None}, CHECK, "apple_archive_record_start_pair_check"),
    C("apple_archive_record", {"start_at": None}, CHECK, "apple_archive_record_start_pair_check"),
    C("apple_archive_record", {"content_key": b"\x07" * 32}, UNIQUE,
      "apple_archive_record_content_key_key", repeat=True),
    C("apple_archive_record", {"archive_id": BIG}, UNIQUE, "apple_archive_record_pkey",
      repeat=True, overriding=True),
    # 0002 workouts
    C("workout", {"archive_id": BIG}, FK, "workout_archive_id_fkey"),
    C("workout", {"batch_id": BIG}, FK, "workout_batch_id_fkey"),
    C("workout", {"source_id": BIG}, FK, "workout_source_id_fkey"),
    C("workout", {"provider_id": 99}, FK, "workout_provider_id_fkey"),
    C("workout", {"start_offset_min": 1440}, CHECK, "workout_start_offset_check"),
    C("workout", {"end_offset_min": -1440}, CHECK, "workout_end_offset_check"),
    C("workout", {"external_id": ""}, CHECK, "workout_external_id_check"),
    C("workout", {"external_id": "w" * 201}, CHECK, "workout_external_id_check"),
    C("workout", {"name": ""}, CHECK, "workout_name_check"),
    C("workout", {"name": "n" * 201}, CHECK, "workout_name_check"),
    C("workout", {"content_hash": b"\x08" * 20}, CHECK, "workout_content_hash_check"),
    C("workout", {"end_at": T0, "duration_seconds": 0.5}, CHECK, "workout_interval_check"),
    C("workout", {"duration_seconds": 0.0}, CHECK, "workout_duration_check"),
    C("workout", {"duration_seconds": 1802.0}, CHECK, "workout_duration_check"),
    C("workout", {"duration_seconds": NAN}, CHECK, "workout_duration_check"),
    C("workout", {"external_id": "w-dup"}, UNIQUE, "workout_external_key", repeat=True),
    C("workout", {"workout_id": BIG}, UNIQUE, "workout_pkey", repeat=True, overriding=True),
    C("workout_conflict", {"workout_id": BIG}, FK, "workout_conflict_workout_id_fkey"),
    C("workout_conflict", {"first_batch_id": BIG, "last_batch_id": BIG}, FK,
      "workout_conflict_first_batch_id_fkey"),
    C("workout_conflict", {"last_batch_id": BIG}, FK, "workout_conflict_last_batch_id_fkey"),
    C("workout_conflict", {"first_batch_id": BIG}, CHECK, "workout_conflict_batch_order_check"),
    C("workout_conflict", {}, UNIQUE, "workout_conflict_pkey", repeat=True),
    # 0002 labels and counters
    C("daily_total_label", {"rank": 0}, CHECK, "daily_total_label_rank_check"),
    C("daily_total_label", {"target": "sleep_hours"}, CHECK, "daily_total_label_target_check"),
    C("daily_total_label", {"sample_id": BIG}, FK, "daily_total_label_sample_id_fkey"),
    C("daily_total_label", {"batch_id": BIG}, FK, "daily_total_label_batch_id_fkey"),
    C("daily_total_label", {}, UNIQUE, "daily_total_label_sample_id_key", repeat=True),
    C("daily_total_label", {"rank": -5}, UNIQUE, "daily_total_label_pkey", first={"rank": -5, "sample_id": "sample2"}),
    C("sample_stat", {"provider_id": 99}, FK, "sample_stat_provider_id_fkey"),
    C("sample_stat", {"metric_id": BIG}, FK, "sample_stat_metric_id_fkey"),
    C("sample_stat", {"sample_count": -1}, CHECK, "sample_stat_count_check"),
    C("sample_stat", {"max_span": timedelta(seconds=-1)}, CHECK, "sample_stat_max_span_check"),
    C("sample_stat", {}, UNIQUE, "sample_stat_pkey", repeat=True),
    C("archive_stat", {"section": "Metrics"}, CHECK, "archive_stat_section_check"),
    C("archive_stat", {"record_count": -1}, CHECK, "archive_stat_count_check"),
    C("archive_stat", {}, UNIQUE, "archive_stat_pkey", repeat=True),
    # 0003 documents
    C("clinical_document", {"document_date": date(1899, 12, 31)}, CHECK, "clinical_document_date_check"),
    C("clinical_document", {"byte_size": 0}, CHECK, "clinical_document_byte_size_check"),
    C("clinical_document", {"byte_size": 10485761}, CHECK, "clinical_document_byte_size_check"),
    C("clinical_document", {"category": "invoice"}, CHECK, "clinical_document_category_check"),
    C("clinical_document", {"title": ""}, CHECK, "clinical_document_title_check"),
    C("clinical_document", {"title": "t" * 161}, CHECK, "clinical_document_title_check"),
    C("clinical_document", {"filename": ""}, CHECK, "clinical_document_filename_check"),
    C("clinical_document", {"filename": "f" * 151}, CHECK, "clinical_document_filename_check"),
    C("clinical_document", {"media_type": "image/gif"}, CHECK, "clinical_document_media_type_check"),
    C("clinical_document", {"note": ""}, CHECK, "clinical_document_note_check"),
    C("clinical_document", {"note": "n" * 601}, CHECK, "clinical_document_note_check"),
    C("clinical_document", {"content_key": b"\x09" * 31}, CHECK, "clinical_document_content_key_check"),
    C("clinical_document", {"content_key": b"\x0a" * 32}, UNIQUE,
      "clinical_document_content_key_key", repeat=True),
    C("clinical_document", {"document_id": uuid.UUID(int=1)}, UNIQUE, "clinical_document_pkey", repeat=True),
    C("clinical_document", {"date_source": "import"}, CHECK, "clinical_document_date_source_check"),
    C("clinical_document", {"date_source": None}, CHECK, "clinical_document_date_source_pair_check"),
    C("clinical_document", {"document_date": None, "date_source": "extracted"}, CHECK,
      "clinical_document_date_source_pair_check"),
    C("clinical_document", {"document_date": None, "date_source": "crosscheck-agreed"}, CHECK,
      "clinical_document_date_source_pair_check"),
    C("clinical_document_content", {"document_id": uuid.UUID(int=2)}, FK,
      "clinical_document_content_document_id_fkey"),
    C("clinical_document_content", {"content_enc": b"\x0b" * 28}, CHECK, "clinical_document_content_enc_check"),
    C("clinical_document_content", {}, UNIQUE, "clinical_document_content_pkey", repeat=True),
    # 0003 reviews
    C("document_review", {"document_id": uuid.UUID(int=3)}, FK, "document_review_document_id_fkey"),
    C("document_review", {"extractor_version": -1}, CHECK, "document_review_version_check"),
    C("document_review", {"report_date": date(1800, 1, 1)}, CHECK, "document_review_report_date_check"),
    C("document_review", {"extraction": "ocr"}, CHECK, "document_review_extraction_check"),
    C("document_review", {"detected_kind": "Lab Report"}, CHECK, "document_review_kind_check"),
    C("document_review", {"detected_kind": ""}, CHECK, "document_review_kind_check"),
    C("document_review", {"method": ""}, CHECK, "document_review_method_check"),
    C("document_review", {"reason": "r" * 201}, CHECK, "document_review_reason_check"),
    C("document_review", {"detail": Jsonb([])}, CHECK, "document_review_detail_check"),
    C("document_review", {}, UNIQUE, "document_review_pkey", repeat=True),
    C("review_candidate", {"document_id": "bare_document"}, FK, "review_candidate_document_id_fkey"),
    C("review_candidate", {"ordinal": -1}, CHECK, "review_candidate_ordinal_check"),
    C("review_candidate", {"source_page": 0}, CHECK, "review_candidate_source_page_check"),
    C("review_candidate", {"collection_date": date(1899, 1, 1)}, CHECK,
      "review_candidate_collection_date_check"),
    C("review_candidate", {"exam_key": ""}, CHECK, "review_candidate_exam_key_check"),
    C("review_candidate", {"name": ""}, CHECK, "review_candidate_name_check"),
    C("review_candidate", {"match_key": ""}, CHECK, "review_candidate_match_key_check"),
    C("review_candidate", {"ordinal": 7}, UNIQUE, "review_candidate_pkey", repeat=True),
    # 0010 printed_flag (HEALTH-03C): 1 to 8 characters as printed
    C("review_candidate", {"printed_flag": ""}, CHECK, "review_candidate_printed_flag_check"),
    C("review_candidate", {"printed_flag": "H" * 9}, CHECK, "review_candidate_printed_flag_check"),
    C("review_request_exam", {"document_id": "bare_document"}, FK, "review_request_exam_document_id_fkey"),
    C("review_request_exam", {"ordinal": -1}, CHECK, "review_request_exam_ordinal_check"),
    C("review_request_exam", {"source_page": 0}, CHECK, "review_request_exam_source_page_check"),
    C("review_request_exam", {"exam_key": ""}, CHECK, "review_request_exam_exam_key_check"),
    C("review_request_exam", {"name": ""}, CHECK, "review_request_exam_name_check"),
    C("review_request_exam", {"exam_key": "glucose", "ordinal": 2}, UNIQUE, "review_request_exam_pkey",
      first={"exam_key": "glucose", "ordinal": 1}),
    C("review_request_exam", {"ordinal": 3}, UNIQUE, "review_request_exam_ordinal_key", repeat=True),
    C("review_request_exam", {"interval_source_page": 0}, CHECK, "review_request_exam_interval_page_check"),
    C("review_request_exam", {"interval_unit": "hours"}, CHECK, "review_request_exam_interval_unit_check"),
    C("review_request_exam", {"interval_scope": "page"}, CHECK, "review_request_exam_interval_scope_check"),
    C("review_request_exam", {"interval_source_text": ""}, CHECK, "review_request_exam_interval_text_check"),
    C("review_request_exam", {"interval_every": 61}, CHECK, "review_request_exam_interval_value_check"),
    C("review_request_exam", {"interval_every": 0}, CHECK, "review_request_exam_interval_value_check"),
    C("review_request_exam", {"interval_unit": "days", "interval_every": 731}, CHECK,
      "review_request_exam_interval_value_check"),
    C("review_request_exam", {"interval_unit": "weeks", "interval_every": 105}, CHECK,
      "review_request_exam_interval_value_check"),
    C("review_request_exam", {"interval_unit": "years", "interval_every": 6}, CHECK,
      "review_request_exam_interval_value_check"),
    C("review_request_exam", {"interval_scope": None}, CHECK, "review_request_exam_interval_pair_check"),
    C("review_request_exam", {"interval_every": None, "interval_unit": None}, CHECK,
      "review_request_exam_interval_pair_check"),
    # 0003 results
    C("lab_result", {"result_date": date(1899, 12, 31)}, CHECK, "lab_result_date_check"),
    C("lab_result", {"value_num": INF}, CHECK, "lab_result_value_num_check"),
    C("lab_result", {"value_num": NAN}, CHECK, "lab_result_value_num_check"),
    C("lab_result", {"reference_low": -INF}, CHECK, "lab_result_reference_low_check"),
    C("lab_result", {"reference_high": NAN}, CHECK, "lab_result_reference_high_check"),
    C("lab_result", {"document_id": uuid.UUID(int=4), "match_key": "k"}, FK, "lab_result_document_id_fkey"),
    C("lab_result", {"source_page": 0}, CHECK, "lab_result_source_page_check"),
    C("lab_result", {"name": ""}, CHECK, "lab_result_name_check"),
    C("lab_result", {"name": "n" * 161}, CHECK, "lab_result_name_check"),
    C("lab_result", {"exam_key": ""}, CHECK, "lab_result_exam_key_check"),
    C("lab_result", {"value_text": ""}, CHECK, "lab_result_value_text_check"),
    C("lab_result", {"value_text": "9" * 81}, CHECK, "lab_result_value_text_check"),
    C("lab_result", {"unit": "u" * 61}, CHECK, "lab_result_unit_check"),
    C("lab_result", {"reference_range": ""}, CHECK, "lab_result_reference_range_check"),
    C("lab_result", {"reference_range": "r" * 121}, CHECK, "lab_result_reference_range_check"),
    C("lab_result", {"document_id": "document", "match_key": ""}, CHECK, "lab_result_match_key_check"),
    C("lab_result", {"verification": "model", "document_id": "document", "match_key": "k"}, CHECK,
      "lab_result_verification_check"),
    C("lab_result", {"reference_low": 100.0}, CHECK, "lab_result_reference_order_check"),
    C("lab_result", {"document_id": "document"}, CHECK, "lab_result_document_match_pair_check"),
    C("lab_result", {"match_key": "k"}, CHECK, "lab_result_document_match_pair_check"),
    C("lab_result", {"verification": "machine-checked"}, CHECK, "lab_result_machine_checked_check"),
    C("lab_result", {"name": "Synthetic fixed", "reference_range": None}, UNIQUE,
      "lab_result_identity", repeat=True),
    C("lab_result", {"document_id": "document", "match_key": "mk", "source_page": 2}, UNIQUE,
      "lab_result_document_match", repeat=True, first={"document_id": "document", "match_key": "mk"}),
    C("lab_result", {"result_id": uuid.UUID(int=5)}, UNIQUE, "lab_result_pkey", repeat=True),
    C("lab_result", {"document_id": "document", "match_key": "k", "exam_key": None,
                     "name_mapping": "auto"}, CHECK, "lab_result_name_mapping_check"),
    C("lab_result", {"document_id": "document", "match_key": "k", "printed_name": ""}, CHECK,
      "lab_result_printed_name_check"),
    C("lab_result", {"document_id": "document", "match_key": "k", "printed_name": "n" * 161}, CHECK,
      "lab_result_printed_name_check"),
    C("lab_result", {"document_id": "document", "match_key": "k", "printed_name": "Glicose",
                     "printed_section": "s" * 301}, CHECK, "lab_result_printed_section_check"),
    C("lab_result", {"printed_name": "Glicose"}, CHECK, "lab_result_printed_document_check"),
    C("lab_result", {"exam_key": None, "name_mapping": "none"}, CHECK, "lab_result_printed_document_check"),
    C("lab_result", {"document_id": "document", "match_key": "k", "printed_section": "Urina"}, CHECK,
      "lab_result_printed_pair_check"),
    C("lab_result", {"document_id": "document", "match_key": "k", "name_mapping": "none"}, CHECK,
      "lab_result_name_mapping_exam_check"),
    # 0010 printed_flag (HEALTH-03C)
    C("lab_result", {"printed_flag": ""}, CHECK, "lab_result_printed_flag_check"),
    C("lab_result", {"printed_flag": "H" * 9}, CHECK, "lab_result_printed_flag_check"),
    # 0003 checklist and reminder
    C("followup_item", {"origin": "doctor"}, CHECK, "followup_item_origin_check"),
    C("followup_item", {"label": ""}, CHECK, "followup_item_label_check"),
    C("followup_item", {"label": "l" * 161}, CHECK, "followup_item_label_check"),
    C("followup_item", {"note": "n" * 601}, CHECK, "followup_item_note_check"),
    C("followup_item", {"status": "open"}, CHECK, "followup_item_status_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": ""},
      CHECK, "followup_item_exam_key_check"),
    C("followup_item", {"label": None}, CHECK, "followup_item_origin_shape_check"),
    C("followup_item", {"document_id": "document"}, CHECK, "followup_item_origin_shape_check"),
    C("followup_item", {"exam_key": "glucose"}, CHECK, "followup_item_origin_shape_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document"}, CHECK,
      "followup_item_origin_shape_check"),
    C("followup_item", {"origin": "request", "document_id": "document", "exam_key": "glucose"},
      CHECK, "followup_item_origin_shape_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": uuid.UUID(int=6),
                        "exam_key": "glucose"}, FK, "followup_item_document_id_fkey"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document",
                        "exam_key": "glucose", "status": "recommended"}, UNIQUE,
      "followup_item_document_exam_key", repeat=True),
    C("followup_item", {"item_id": uuid.UUID(int=7)}, UNIQUE, "followup_item_pkey", repeat=True),
    C("followup_item", {"origin": "review-request", "label": None, "document_id": "document",
                        "exam_key": "glucose"}, CHECK, "followup_item_origin_shape_check"),
    C("followup_item", {"origin": "review-request", "document_id": "document"}, CHECK,
      "followup_item_origin_shape_check"),
    C("followup_item", {"origin": "review-request", "label": None, "document_id": "document"}, UNIQUE,
      "followup_item_review_request", repeat=True),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 3, "override_unit": "hours"}, CHECK,
      "followup_item_override_unit_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 61, "override_unit": "months"}, CHECK,
      "followup_item_override_value_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 731, "override_unit": "days"}, CHECK,
      "followup_item_override_value_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 105, "override_unit": "weeks"}, CHECK,
      "followup_item_override_value_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 6, "override_unit": "years"}, CHECK,
      "followup_item_override_value_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 0, "override_unit": "days"}, CHECK,
      "followup_item_override_value_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": 3, "override_unit": None}, CHECK,
      "followup_item_override_pair_check"),
    C("followup_item", {"origin": "request", "label": None, "document_id": "document", "exam_key": "glucose",
                        "override_every": None, "override_unit": "months"}, CHECK,
      "followup_item_override_pair_check"),
    C("followup_item", {"override_every": 3, "override_unit": "months"}, CHECK,
      "followup_item_override_origin_check"),
    C("followup_item", {"origin": "review-request", "label": None, "document_id": "document",
                        "override_every": 3, "override_unit": "months"}, CHECK,
      "followup_item_override_origin_check"),
    C("reminder", {"slot": False}, CHECK, "reminder_slot_check"),
    C("reminder", {"next_date": date(1899, 12, 31)}, CHECK, "reminder_next_date_check"),
    C("reminder", {"interval_days": 0}, CHECK, "reminder_interval_days_check"),
    C("reminder", {"interval_days": 3661}, CHECK, "reminder_interval_days_check"),
    C("reminder", {"sequence": -1}, CHECK, "reminder_sequence_check"),
    C("reminder", {}, UNIQUE, "reminder_pkey", repeat=True),
    # 0005 profile
    C("owner_profile", {"slot": False}, CHECK, "owner_profile_slot_check"),
    C("owner_profile", {"date_of_birth": date(1899, 12, 31)}, CHECK, "owner_profile_date_of_birth_check"),
    C("owner_profile", {"display_name": ""}, CHECK, "owner_profile_display_name_check"),
    C("owner_profile", {"display_name": "n" * 161}, CHECK, "owner_profile_display_name_check"),
    C("owner_profile", {"location": "l" * 161}, CHECK, "owner_profile_location_check"),
    C("owner_profile", {}, UNIQUE, "owner_profile_pkey", repeat=True),
    C("body_measurement", {"profile_slot": False}, FK, "body_measurement_profile_fkey"),
    C("body_measurement", {"kind": "bmi"}, CHECK, "body_measurement_kind_check"),
    C("body_measurement", {"value": 0.05}, CHECK, "body_measurement_value_check"),
    C("body_measurement", {"value": 1000.5}, CHECK, "body_measurement_value_check"),
    C("body_measurement", {"value": NAN}, CHECK, "body_measurement_value_check"),
    C("body_measurement", {"kind": "height_cm", "value": 19.9}, CHECK, "body_measurement_value_check"),
    C("body_measurement", {"kind": "height_cm", "value": 300.1}, CHECK, "body_measurement_value_check"),
    C("body_measurement", {"measurement_id": BIG}, UNIQUE, "body_measurement_pkey",
      repeat=True, overriding=True),
    C("daily_goal", {"profile_slot": False}, FK, "daily_goal_profile_fkey"),
    C("daily_goal", {"metric": "floors"}, CHECK, "daily_goal_metric_check"),
    C("daily_goal", {"target": 0.0}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"target": 200001.0}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "sleep_hours", "target": 24.5}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "sleep_hours", "target": 0.05}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "exercise_minutes", "target": 1441.0}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "distance_km", "target": 501.0}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "active_energy_kcal", "target": 20001.0}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"metric": "basal_energy_kcal", "target": 0.5}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {"target": NAN}, CHECK, "daily_goal_target_check"),
    C("daily_goal", {}, UNIQUE, "daily_goal_pkey", repeat=True),
    C("weekly_routine", {"profile_slot": False}, FK, "weekly_routine_profile_fkey"),
    C("weekly_routine", {"weekday": "monday"}, CHECK, "weekly_routine_weekday_check"),
    C("weekly_routine", {"day_type": "holiday"}, CHECK, "weekly_routine_day_type_check"),
    C("weekly_routine", {"wake_time": time(7, 0, 30)}, CHECK, "weekly_routine_wake_time_check"),
    C("weekly_routine", {"bed_time": time(22, 59, 59)}, CHECK, "weekly_routine_bed_time_check"),
    C("weekly_routine", {"bed_time": time(7, 0)}, CHECK, "weekly_routine_wake_bed_check"),
    C("weekly_routine", {}, UNIQUE, "weekly_routine_pkey", repeat=True),
    C("training_plan_day", {"profile_slot": False}, FK, "training_plan_day_profile_fkey"),
    C("training_plan_day", {"weekday": "Tue"}, CHECK, "training_plan_day_weekday_check"),
    C("training_plan_day", {"session_type": "dance"}, CHECK, "training_plan_day_session_type_check"),
    C("training_plan_day", {"intensity": "max"}, CHECK, "training_plan_day_intensity_check"),
    C("training_plan_day", {"session_type": "rest"}, CHECK, "training_plan_day_session_check"),
    C("training_plan_day", {"session_type": "rest", "minutes": None}, CHECK,
      "training_plan_day_session_check"),
    C("training_plan_day", {"minutes": None}, CHECK, "training_plan_day_session_check"),
    C("training_plan_day", {"minutes": 0}, CHECK, "training_plan_day_session_check"),
    C("training_plan_day", {"minutes": 601}, CHECK, "training_plan_day_session_check"),
    C("training_plan_day", {}, UNIQUE, "training_plan_day_pkey", repeat=True),
    # 0011: an optional session start time, a whole minute, never on a rest day
    C("training_plan_day", {"start_time": time(7, 30, 15)}, CHECK, "training_plan_day_start_time_check"),
    C("training_plan_day", {"session_type": "rest", "minutes": None, "intensity": None,
                            "start_time": time(7, 0)}, CHECK, "training_plan_day_start_rest_check"),
    C("day_goal", {"profile_slot": False}, FK, "day_goal_profile_fkey"),
    C("day_goal", {"goal_date": date(1899, 12, 31)}, CHECK, "day_goal_date_check"),
    C("day_goal", {"metric": "floors"}, CHECK, "day_goal_metric_check"),
    C("day_goal", {"target": -1.0}, CHECK, "day_goal_target_check"),
    C("day_goal", {"target": 0.5}, CHECK, "day_goal_target_check"),
    C("day_goal", {"metric": "sleep_hours", "target": 24.25}, CHECK, "day_goal_target_check"),
    C("day_goal", {"target": NAN}, CHECK, "day_goal_target_check"),
    C("day_goal", {}, UNIQUE, "day_goal_pkey", repeat=True),
    # 0008 day-goal metric order
    C("day_goal", {"metric_order": -1}, CHECK, "day_goal_metric_order_check"),
    C("day_goal", {"metric_order": 6}, CHECK, "day_goal_metric_order_check"),
    # 0004 cross-check records
    C("document_crosscheck", {"document_id": uuid.UUID(int=8)}, FK, "document_crosscheck_document_id_fkey"),
    C("document_crosscheck", {}, UNIQUE, "document_crosscheck_pkey", repeat=True),
    C("document_crosscheck", {"date_local": date(1899, 12, 31), "date_used": date(1899, 12, 31)}, CHECK,
      "document_crosscheck_date_local_check"),
    C("document_crosscheck", {"pending": -1}, CHECK, "document_crosscheck_counts_check"),
    C("document_crosscheck", {"not_covered_count": -1}, CHECK, "document_crosscheck_counts_check"),
    C("document_crosscheck", {"pages_sent": []}, CHECK, "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"pages_sent": [0, 1]}, CHECK, "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"pages_sent": [1, 3]}, CHECK, "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"pages_sent": [1, None]}, CHECK, "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"pages_sent": [[1], [2]]}, CHECK, "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"pages_total": 0, "pages_sent": [1]}, CHECK,
      "document_crosscheck_pages_sent_check"),
    C("document_crosscheck", {"date_model": ["01/02/2026", None]}, CHECK,
      "document_crosscheck_date_model_check"),
    C("document_crosscheck", {"date_model": ["01/02/2026"] * 401}, CHECK,
      "document_crosscheck_date_model_check"),
    C("document_crosscheck", {"model": ""}, CHECK, "document_crosscheck_model_check"),
    C("document_crosscheck", {"model_requested": "m" * 201}, CHECK, "document_crosscheck_model_requested_check"),
    C("document_crosscheck", {"date_status": "unknown"}, CHECK, "document_crosscheck_date_status_check"),
    C("document_crosscheck", {"provider_policy": Jsonb([])}, CHECK, "document_crosscheck_provider_check"),
    C("document_crosscheck", {"date_status": "missing"}, CHECK, "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_status": "missing", "date_local": None}, CHECK,
      "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_status": "local_only", "date_used": None}, CHECK,
      "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_status": "local_only", "date_local": None, "date_used": None,
                              "date_model": []}, CHECK, "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_used": None}, CHECK, "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_used": date(2026, 2, 2)}, CHECK,
      "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_model": []}, CHECK, "document_crosscheck_date_status_shape_check"),
    C("document_crosscheck", {"date_status": "mismatch"}, CHECK, "document_crosscheck_date_status_shape_check"),
    C("crosscheck_item", {"document_id": "bare_document"}, FK, "crosscheck_item_document_id_fkey"),
    C("crosscheck_item", {"ordinal": -1}, CHECK, "crosscheck_item_ordinal_check"),
    C("crosscheck_item", {"page": 0}, CHECK, "crosscheck_item_page_check"),
    C("crosscheck_item", {"outcome": "not_covered"}, CHECK, "crosscheck_item_outcome_check"),
    C("crosscheck_item", {"exam_key": ""}, CHECK, "crosscheck_item_exam_key_check"),
    C("crosscheck_item", {"name": ""}, CHECK, "crosscheck_item_name_check"),
    C("crosscheck_item", {"match_key": ""}, CHECK, "crosscheck_item_match_key_check"),
    C("crosscheck_item", {**MODEL_ONLY, "printed_name": ""}, CHECK, "crosscheck_item_printed_name_check"),
    C("crosscheck_item", {**MODEL_ONLY, "printed_section": "s" * 301}, CHECK,
      "crosscheck_item_printed_section_check"),
    C("crosscheck_item", {"ordinal": 5}, UNIQUE, "crosscheck_item_pkey", repeat=True),
    C("crosscheck_item", {"local_unit": None}, CHECK, "crosscheck_item_local_pair_check"),
    C("crosscheck_item", {"model_unit": None}, CHECK, "crosscheck_item_model_pair_check"),
    C("crosscheck_item", {"model_value": None, "model_unit": None}, CHECK, "crosscheck_item_outcome_shape_check"),
    C("crosscheck_item", {"outcome": "local_only"}, CHECK, "crosscheck_item_outcome_shape_check"),
    C("crosscheck_item", {**MODEL_ONLY, "local_value": "92", "local_unit": "mg/dL", "match_key": "k"},
      CHECK, "crosscheck_item_outcome_shape_check"),
    C("crosscheck_item", {**MODEL_ONLY, "model_value": None, "model_unit": None}, CHECK,
      "crosscheck_item_outcome_shape_check"),
    C("crosscheck_item", {"match_key": None}, CHECK, "crosscheck_item_match_key_pair_check"),
    C("crosscheck_item", {**MODEL_ONLY, "match_key": "k"}, CHECK, "crosscheck_item_match_key_pair_check"),
    C("crosscheck_item", {"printed_name": "Glicose"}, CHECK, "crosscheck_item_printed_check"),
    C("crosscheck_item", {"printed_section": "Bioquímica"}, CHECK, "crosscheck_item_printed_check"),
    C("crosscheck_item", {**MODEL_ONLY, "printed_name": None, "printed_section": None}, CHECK,
      "crosscheck_item_printed_check"),
    C("crosscheck_item", {**MODEL_ONLY, "printed_name": None, "printed_section": "Urina"}, CHECK,
      "crosscheck_item_printed_check"),
    C("crosscheck_item", {**UNRECOGNISED, "exam_key": "glucose"}, CHECK, "crosscheck_item_unrecognised_check"),
    C("crosscheck_item", {**UNRECOGNISED, "name": None}, CHECK, "crosscheck_item_unrecognised_check"),
    C("crosscheck_item", {**UNRECOGNISED, "saved": True}, CHECK, "crosscheck_item_unrecognised_check"),
    C("crosscheck_item", {**UNRECOGNISED, "duplicate": True}, CHECK, "crosscheck_item_unrecognised_check"),
    C("crosscheck_item", {**UNRECOGNISED, "date_mismatch": True}, CHECK,
      "crosscheck_item_unrecognised_check"),
    C("crosscheck_item", {**MODEL_ONLY, "exam_key": None}, CHECK, "crosscheck_item_model_only_check"),
    # 0004 AI drafts
    C("model_draft", {"document_id": uuid.UUID(int=9)}, FK, "model_draft_document_id_fkey"),
    C("model_draft", {"ordinal": -1}, CHECK, "model_draft_ordinal_check"),
    C("model_draft", {"source_page": 0}, CHECK, "model_draft_source_page_check"),
    C("model_draft", {"source": "local"}, CHECK, "model_draft_source_check"),
    C("model_draft", {"outcome": "agree"}, CHECK, "model_draft_outcome_check"),
    C("model_draft", {"exam_key": ""}, CHECK, "model_draft_exam_key_check"),
    C("model_draft", {"name": ""}, CHECK, "model_draft_name_check"),
    C("model_draft", {"name": "n" * 161}, CHECK, "model_draft_name_check"),
    C("model_draft", {"value_text": ""}, CHECK, "model_draft_value_text_check"),
    C("model_draft", {"value_text": "9" * 81}, CHECK, "model_draft_value_text_check"),
    C("model_draft", {"unit": "u" * 61}, CHECK, "model_draft_unit_check"),
    C("model_draft", {"reference_range": ""}, CHECK, "model_draft_reference_range_check"),
    C("model_draft", {"reference_range": "r" * 121}, CHECK, "model_draft_reference_range_check"),
    C("model_draft", {"printed_name": ""}, CHECK, "model_draft_printed_name_check"),
    C("model_draft", {"printed_name": "n" * 161}, CHECK, "model_draft_printed_name_check"),
    C("model_draft", {"printed_section": "s" * 301}, CHECK, "model_draft_printed_section_check"),
    # 0010 printed_flag (HEALTH-03C)
    C("model_draft", {"printed_flag": ""}, CHECK, "model_draft_printed_flag_check"),
    C("model_draft", {"printed_flag": "H" * 9}, CHECK, "model_draft_printed_flag_check"),
    C("model_draft", {"outcome": "unrecognised", "exam_key": None, "name_mapping": "auto"}, CHECK,
      "model_draft_name_mapping_check"),
    C("model_draft", {"match_key": ""}, CHECK, "model_draft_match_key_check"),
    C("model_draft", {"ordinal": 11}, UNIQUE, "model_draft_pkey", repeat=True),
    C("model_draft", {"match_key": "mk-dup"}, UNIQUE, "model_draft_match_key_key", repeat=True),
    C("model_draft", {"printed_name": None}, CHECK, "model_draft_printed_pair_check"),
    C("model_draft", {"exam_key": None}, CHECK, "model_draft_outcome_shape_check"),
    C("model_draft", {"name_mapping": "none"}, CHECK, "model_draft_outcome_shape_check"),
    C("model_draft", {"outcome": "unrecognised"}, CHECK, "model_draft_outcome_shape_check"),
    C("model_draft", {"outcome": "unrecognised", "exam_key": None}, CHECK, "model_draft_outcome_shape_check"),
    # 0004 egress (inserted as phi_app: L1 still allows INSERT)
    C("egress_log", {"egress_id": uuid.UUID(int=10)}, UNIQUE, "egress_log_pkey", repeat=True),
    C("egress_log", {"sequence": BIG}, UNIQUE, "egress_log_sequence_key", repeat=True, overriding=True),
    C("egress_log", {"document_title": ""}, CHECK, "egress_log_document_title_check"),
    C("egress_log", {"document_title": "t" * 161}, CHECK, "egress_log_document_title_check"),
    C("egress_log", {"model": ""}, CHECK, "egress_log_model_check"),
    C("egress_log", {"provider_policy": Jsonb("deny")}, CHECK, "egress_log_provider_check"),
    C("egress_log", {"page_count": 3}, CHECK, "egress_log_pages_check"),
    C("egress_log", {"pages": [], "page_count": 0}, CHECK, "egress_log_pages_check"),
    C("egress_log", {"pages": [0], "page_count": 1}, CHECK, "egress_log_pages_check"),
    C("egress_log", {"pages": [1, None]}, CHECK, "egress_log_pages_check"),
    C("egress_completion", {"egress_id": uuid.UUID(int=11)}, FK, "egress_completion_egress_id_fkey"),
    C("egress_completion", {}, UNIQUE, "egress_completion_pkey", repeat=True),
    C("egress_completion", {"requests": -1}, CHECK, "egress_completion_requests_check"),
    C("egress_completion", {"status": "started", "counts": None}, CHECK, "egress_completion_status_check"),
    C("egress_completion", {"status": "Provider error: synthetic text", "counts": None}, CHECK,
      "egress_completion_status_check"),
    C("egress_completion", {"status": "p" * 41, "counts": None}, CHECK, "egress_completion_status_check"),
    C("egress_completion", {"model": ""}, CHECK, "egress_completion_model_check"),
    C("egress_completion", {"status": "failed"}, CHECK, "egress_completion_counts_check"),
    C("egress_completion", {"counts": Jsonb([1])}, CHECK, "egress_completion_counts_check"),
    # 0004 calendar events
    C("calendar_event", {"uid": uuid.UUID(int=12)}, UNIQUE, "calendar_event_pkey", repeat=True),
    C("calendar_event", {"start_date": date(1899, 12, 31), "anchor_day": None}, CHECK,
      "calendar_event_start_date_check"),
    C("calendar_event", {"anchor_day": 28}, CHECK, "calendar_event_anchor_day_check"),
    C("calendar_event", {"anchor_day": 32}, CHECK, "calendar_event_anchor_day_check"),
    C("calendar_event", {"sequence": -1}, CHECK, "calendar_event_sequence_check"),
    C("calendar_event", {"unit": "hours", "anchor_day": None}, CHECK, "calendar_event_unit_check"),
    C("calendar_event", {"source": "lab"}, CHECK, "calendar_event_source_check"),
    C("calendar_event", {"every": 61}, CHECK, "calendar_event_value_check"),
    C("calendar_event", {"every": 0}, CHECK, "calendar_event_value_check"),
    C("calendar_event", {"unit": "days", "every": 731, "anchor_day": None}, CHECK, "calendar_event_value_check"),
    C("calendar_event", {"unit": "weeks", "every": 105, "anchor_day": None}, CHECK, "calendar_event_value_check"),
    C("calendar_event", {"unit": "years", "every": 6}, CHECK, "calendar_event_value_check"),
    C("calendar_event", {"unit": "weeks", "every": 2}, CHECK, "calendar_event_anchor_shape_check"),
    C("calendar_event", {"start_date": date(2026, 3, 31)}, CHECK, "calendar_event_anchor_shape_check"),
    # 0007 workout details and the training preference
    C("workout_detail", {"workout_id": BIG}, FK, "workout_detail_workout_id_fkey"),
    C("workout_detail", {"archive_id": BIG}, FK, "workout_detail_archive_id_fkey"),
    C("workout_detail", {"derivation_version": 0}, CHECK, "workout_detail_version_check"),
    C("workout_detail", {"ref": b"\x0c" * 15}, CHECK, "workout_detail_ref_check"),
    C("workout_detail", {"ref": b"\x0d" * 17}, CHECK, "workout_detail_ref_check"),
    C("workout_detail", {"ref": b"\x0e" * 16, "workout_id": "workout2"}, UNIQUE, "workout_detail_ref_key",
      first={"ref": b"\x0e" * 16}),
    C("workout_detail", {}, UNIQUE, "workout_detail_pkey", repeat=True),
    C("workout_detail", {"summary_enc": b"\x0f" * 28}, CHECK, "workout_detail_summary_check"),
    C("workout_detail", {"summary_enc": b"\x0f" * 65565}, CHECK, "workout_detail_summary_check"),
    C("workout_detail", {"detail_enc": b"\x10" * 28}, CHECK, "workout_detail_payload_check"),
    C("workout_preference", {"singleton": False}, CHECK, "workout_preference_singleton_check"),
    C("workout_preference", {}, UNIQUE, "workout_preference_pkey", repeat=True),
    C("workout_preference", {"map_max_zoom": 11}, CHECK, "workout_preference_zoom_check"),
    C("workout_preference", {"map_max_zoom": 18}, CHECK, "workout_preference_zoom_check"),
    C("workout_preference", {"hr_zone_note_enc": b"\x11" * 28}, CHECK, "workout_preference_note_check"),
    C("workout_preference", {"hr_zone_note_enc": b"\x11" * 829}, CHECK, "workout_preference_note_check"),
    C("workout_preference", {"map_mode": "always"}, CHECK, "workout_preference_map_check"),
    C("workout_preference", {"hr_zone_upper": None}, CHECK, "workout_preference_note_zones_check"),
    *(
        C("workout_preference", {"hr_zone_upper": zones}, CHECK, "workout_preference_zones_check")
        for zones in (
            [150], list(range(100, 180, 10)), [0, 100], [100, 401], [140, 120], [100, 100],
            [100, None, 150], [100, 120, 119], [100, 110, 120, 130, 140, 150, 149],
            [[100, 120], [130, 140]], [],
        )
    ),
    # 0009 medicines, doses, journal and plan revisions
    C("medicine", {"medicine_id": uuid.UUID(int=20)}, UNIQUE, "medicine_pkey", repeat=True),
    C("medicine", {"revision": 0}, CHECK, "medicine_revision_check"),
    C("medicine", {"start_date": date(1899, 12, 31), "stop_date": None}, CHECK,
      "medicine_start_date_check"),
    C("medicine", {"start_date": None, "stop_date": date(1899, 12, 31)}, CHECK,
      "medicine_stop_date_check"),
    C("medicine", {"kind": "drug"}, CHECK, "medicine_kind_check"),
    C("medicine", {"kind": "Medicine"}, CHECK, "medicine_kind_check"),
    C("medicine", {"form": "pill"}, CHECK, "medicine_form_check"),
    C("medicine", {"entry_enc": b"\x12" * 28}, CHECK, "medicine_entry_check"),
    C("medicine", {"entry_enc": b"\x12" * 12317}, CHECK, "medicine_entry_check"),
    C("medicine", {"start_date": date(2026, 3, 2), "stop_date": date(2026, 3, 1)}, CHECK,
      "medicine_dates_check"),
    C("medicine_dose", {"dose_id": uuid.UUID(int=21)}, UNIQUE, "medicine_dose_pkey", repeat=True),
    C("medicine_dose", {"medicine_id": uuid.UUID(int=22)}, FK, "medicine_dose_medicine_id_fkey"),
    C("medicine_dose", {"taken_on": date(1899, 12, 31)}, CHECK, "medicine_dose_taken_on_check"),
    C("medicine_dose", {"dose_enc": b"\x13" * 28}, CHECK, "medicine_dose_enc_check"),
    C("medicine_dose", {"dose_enc": b"\x13" * 2829}, CHECK, "medicine_dose_enc_check"),
    C("journal_entry", {"entry_id": uuid.UUID(int=23)}, UNIQUE, "journal_entry_pkey", repeat=True),
    C("journal_entry", {"entry_date": date(1899, 12, 31)}, CHECK, "journal_entry_date_check"),
    C("journal_entry", {"revision": 0}, CHECK, "journal_entry_revision_check"),
    C("journal_entry", {"entry_enc": b"\x14" * 28}, CHECK, "journal_entry_enc_check"),
    C("journal_entry", {"entry_enc": b"\x14" * 17437}, CHECK, "journal_entry_enc_check"),
    C("training_plan_revision", {"revision_id": BIG}, UNIQUE, "training_plan_revision_pkey",
      repeat=True, overriding=True),
    C("training_plan_revision", {"profile_slot": False}, FK, "training_plan_revision_profile_fkey"),
    C("training_plan_revision", {"seeded": True, "cleared": True}, CHECK,
      "training_plan_revision_seeded_check"),
    C("training_plan_revision_day", {"revision_id": BIG}, FK,
      "training_plan_revision_day_revision_fkey"),
    C("training_plan_revision_day", {"weekday": "Tue"}, CHECK,
      "training_plan_revision_day_weekday_check"),
    C("training_plan_revision_day", {"session_type": "dance"}, CHECK,
      "training_plan_revision_day_session_type_check"),
    C("training_plan_revision_day", {"intensity": "max"}, CHECK,
      "training_plan_revision_day_intensity_check"),
    C("training_plan_revision_day", {"session_type": "rest"}, CHECK,
      "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {"session_type": "rest", "minutes": None}, CHECK,
      "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {"session_type": "rest", "intensity": None}, CHECK,
      "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {"minutes": None}, CHECK, "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {"minutes": 0}, CHECK, "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {"minutes": 601}, CHECK, "training_plan_revision_day_session_check"),
    C("training_plan_revision_day", {}, UNIQUE, "training_plan_revision_day_pkey", repeat=True),
    *PLANNING_CASES,
]

# Covered by dedicated tests below rather than by a single insert.
COVERED_ELSEWHERE = {
    "weekly_routine_full_week", "training_plan_day_full_week",
    "training_plan_revision_complete", "training_plan_revision_day_complete",
    # exam_plan constraints are exercised in test_exam_plan_schema.py.
    "exam_plan_pkey", "exam_plan_exam_key_check", "exam_plan_mode_check",
    "exam_plan_unit_check", "exam_plan_interval_source_check",
    "exam_plan_target_date_check", "exam_plan_shape_check",
    "exam_plan_value_check", "exam_plan_evidence_check",
    # 0013 (ASKME-01) constraints are exercised in test_askme_schema.py.
    "askme_conversation_pkey", "askme_conversation_revision_check",
    "askme_conversation_turn_count_check", "askme_conversation_conversation_enc_check",
    "askme_turn_pkey", "askme_turn_conversation_id_fkey", "askme_turn_ordinal_check",
    "askme_turn_seal_revision_check", "askme_turn_turn_enc_check",
    "askme_turn_conversation_id_ordinal_key",
    "askme_setting_pkey", "askme_setting_slot_check", "askme_setting_revision_check",
    "askme_setting_setting_enc_check",
    "sharing_state_pkey", "sharing_state_slot_check", "sharing_state_revision_check",
    "askme_chunk_pkey", "askme_chunk_journal_entry_id_fkey", "askme_chunk_document_id_fkey",
    "askme_chunk_source_stamp_check", "askme_chunk_ordinal_check", "askme_chunk_page_check",
    "askme_chunk_model_tag_check", "askme_chunk_chunk_version_check",
    "askme_chunk_vector_enc_check", "askme_chunk_text_enc_check", "askme_chunk_check",
    "askme_index_state_pkey", "askme_index_state_document_id_fkey",
    "askme_index_state_outcome_check",
    "ai_share_log_pkey", "ai_share_log_feature_check", "ai_share_log_step_check",
    "ai_share_log_item_count_check", "ai_share_log_question_chars_check",
    "ai_share_log_turn_check", "ai_share_log_field_classes_check",
    "ai_share_log_consent_shape_check", "ai_share_log_consent_step_check",
    "ai_share_completion_pkey", "ai_share_completion_share_id_fkey",
    "ai_share_completion_status_check", "ai_share_completion_attempts_check",
    "askme_ledger_staging_pkey", "askme_ledger_staging_ordinal_check",
    "askme_ledger_staging_entry_check", "askme_ledger_staging_mac_check",
    "askme_ledger_staging_key_generation_check",
    # 0014 (OCR-AGREE-06) constraints are exercised in test_ocr_agreement_schema.py; the three
    # 0004 CHECKs it replaces under the same names keep their cases above.
    "document_crosscheck_agreement_rule_check", "document_crosscheck_rule_counts_check",
    "crosscheck_item_local_reference_check", "crosscheck_item_model_reference_check",
    "crosscheck_item_local_flag_check", "crosscheck_item_model_flag_check",
    "crosscheck_item_reading_extra_check",
    "lab_result_agreement_check", "lab_result_agreement_verification_check",
    "egress_log_page_sha256_check",
}


# --------------------------------------------------------------------------- module database


@dataclass
class Shared:
    app: psycopg.Connection
    migrator: psycopg.Connection
    seed: Seed

    def connection(self, table: str) -> psycopg.Connection:
        return self.migrator if table in MIGRATOR_TABLES else self.app


def insert(conn: psycopg.Connection, table: str, row: dict, *, overriding: bool = False):
    columns = list(row)
    statement = sql.SQL("INSERT INTO {} ({}) {}VALUES ({})").format(
        sql.Identifier("health", table),
        sql.SQL(", ").join(sql.Identifier(column) for column in columns),
        sql.SQL("OVERRIDING SYSTEM VALUE " if overriding else ""),
        sql.SQL(", ").join([sql.Placeholder()] * len(columns)),
    )
    conn.execute(statement, [row[column] for column in columns])


def returning(conn: psycopg.Connection, table: str, row: dict, key: str):
    columns = list(row)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING {}").format(
        sql.Identifier("health", table),
        sql.SQL(", ").join(sql.Identifier(column) for column in columns),
        sql.SQL(", ").join([sql.Placeholder()] * len(columns)),
        sql.Identifier(key),
    )
    return conn.execute(statement, [row[column] for column in columns]).fetchone()[0]


def seed(conn: psycopg.Connection) -> Seed:
    """Parent rows every case can reference, written as phi_app."""
    batch = returning(conn, "upload_batch", {
        "provider_id": 1, "route": "detail", "received_at": T0,
        "received": 2, "stored": 2, "projected": 2, "unprojected": 0,
    }, "batch_id")
    metric = returning(conn, "metric", {"name": "step_count"}, "metric_id")
    unit = returning(conn, "unit", {"label": "count"}, "unit_id")
    source = returning(conn, "source", {"label": "Synthetic Watch"}, "source_id")
    samples = [
        returning(conn, "health_sample", {
            "start_at": T0, "value": float(value), "batch_id": batch, "metric_id": metric,
            "unit_id": unit, "provider_id": 1, "start_offset_min": 0, "dedupe_key": digest32(),
        }, "sample_id")
        for value in (1000, 2000)
    ]
    archive = returning(conn, "apple_archive_record", {
        "batch_id": batch, "section": "workouts", "content_key": digest32(),
        "payload_enc": os.urandom(64),
    }, "archive_id")
    workout, workout2 = (
        returning(conn, "workout", {
            "start_at": T0, "end_at": T0 + timedelta(hours=1), "duration_seconds": 3000.0,
            "batch_id": batch, "provider_id": 1, "start_offset_min": 0, "end_offset_min": 0,
            "external_id": f"seed-workout-{number}", "name": "Synthetic Walk",
            "content_hash": digest32(),
        }, "workout_id")
        for number in (1, 2)
    )
    documents = []
    for title in ("Synthetic reviewed", "Synthetic bare"):
        documents.append(returning(conn, "clinical_document", {
            "document_id": uuid.uuid4(), "byte_size": 10, "category": "lab", "title": title,
            "filename": "synthetic.pdf", "media_type": "application/pdf",
            "content_key": digest32(),
        }, "document_id"))
    insert(conn, "document_review", {
        "document_id": documents[0], "extractor_version": 3, "extraction": "review",
        "detected_kind": "lab",
    })
    insert(conn, "document_crosscheck", {
        **builders(Seed(*[0] * SEED_FIELDS))["document_crosscheck"](), "document_id": documents[0],
    })
    insert(conn, "owner_profile", {"display_name": "Synthetic Owner"})
    egress = egress_send(conn)
    medicine = returning(conn, "medicine", {
        **builders(Seed(*[0] * SEED_FIELDS))["medicine"](), "start_date": None, "stop_date": None,
    }, "medicine_id")
    plan_revision = returning(conn, "training_plan_revision", {"saved_at": T0, "cleared": True},
                              "revision_id")
    blank = builders(Seed(*[0] * SEED_FIELDS))
    insert(conn, "nutrition_profile", blank["nutrition_profile"]())
    proposal = returning(conn, "target_proposal", blank["target_proposal"](), "proposal_id")
    plan = returning(conn, "meal_plan", blank["meal_plan"](), "plan_id")
    insert(conn, "meal_plan_meal", {
        **blank["meal_plan_meal"](), "plan_id": plan, "day": PLAN_WEEK, "slot": "breakfast",
        "start_local": time(7, 30),
    })
    return Seed(batch, metric, unit, source, samples[0], samples[1], archive, workout, workout2,
                *documents, egress, medicine, plan_revision, proposal, plan)


@pytest.fixture(scope="module")
def shared(postgres_server, postgres_roles, schema_template) -> Iterator[Shared]:
    database = clone(postgres_server, schema_template, postgres_roles)
    try:
        with database.app() as conn:
            seeded = seed(conn)
        app = database.app(autocommit=False)
        migrator = database.migrator(autocommit=False)
        try:
            yield Shared(app, migrator, seeded)
        finally:
            app.close()
            migrator.close()
    finally:
        postgres_server.drop_database(database.name)


@pytest.fixture
def tx(shared) -> Iterator[Shared]:
    """Each test runs in transactions that are rolled back afterwards."""
    try:
        yield shared
    finally:
        shared.app.rollback()
        shared.migrator.rollback()


def resolve(changes: dict, s: Seed) -> dict:
    """Seed references written as strings in the case table."""
    names = {"document", "bare_document", "sample2", "workout2"}
    return {k: getattr(s, v) if isinstance(v, str) and v in names else v for k, v in changes.items()}


def build(table: str, s: Seed, changes: dict) -> dict:
    return {**builders(s)[table](), **resolve(changes, s)}


def prepare(conn: psycopg.Connection, table: str) -> None:
    if table in PREPARE:
        conn.execute(PREPARE[table])


# --------------------------------------------------------------------------- constraint tests


@postgres
@pytest.mark.parametrize("table", sorted(builders(Seed(*[0] * SEED_FIELDS))))
def test_valid_row_inserts(tx, table):
    conn = tx.connection(table)
    prepare(conn, table)
    insert(conn, table, build(table, tx.seed, {}))


@postgres
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_constraint_rejects_invalid_insert(tx, case):
    conn = tx.connection(case.table)
    prepare(conn, case.table)
    if case.repeat or case.first is not None:
        first = case.first if case.first is not None else case.changes
        insert(conn, case.table, build(case.table, tx.seed, first), overriding=case.overriding)
    with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
        insert(conn, case.table, build(case.table, tx.seed, case.changes), overriding=case.overriding)
    error = excinfo.value
    assert (error.sqlstate, error.diag.constraint_name) == (case.sqlstate, case.constraint)


@postgres
@pytest.mark.parametrize("table", sorted(builders(Seed(*[0] * SEED_FIELDS))))
def test_not_null_columns_reject_null(tx, table):
    conn = tx.connection(table)
    columns = conn.execute(
        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = %s::regclass AND a.attnum > 0"
        " AND NOT a.attisdropped AND a.attnotnull AND a.attidentity = '' ORDER BY a.attnum",
        (f"health.{table}",),
    ).fetchall()
    assert columns, table
    prepare(conn, table)
    for (column,) in columns:
        with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
            insert(conn, table, build(table, tx.seed, {column: None}))
        assert (excinfo.value.sqlstate, excinfo.value.diag.column_name) == (NOT_NULL, column)


@postgres
def test_every_constraint_has_a_failing_insert_test(shared):
    covered = {case.constraint for case in CASES} | COVERED_ELSEWHERE
    rows = shared.migrator.execute(
        "SELECT c.conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace"
        " WHERE n.nspname = 'health' AND c.contype <> 'n'"
        " AND c.conrelid <> 'health.schema_migrations'::regclass"
        " UNION"
        " SELECT i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid"
        " JOIN pg_namespace n ON n.oid = i.relnamespace"
        " WHERE n.nspname = 'health' AND x.indisunique"
        " AND x.indrelid <> 'health.schema_migrations'::regclass"
        " AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = x.indexrelid"
        "                 AND c.conrelid = x.indrelid AND c.contype IN ('p', 'u', 'x'))"
    ).fetchall()
    shared.migrator.rollback()
    present = {row[0] for row in rows}
    assert present - covered == set(), "constraints without a failing-insert case"
    assert covered - present == set(), "cases name constraints that do not exist"


@postgres
def test_jsonb_rejects_nul_so_the_store_must_strip_it(tx):
    conn = tx.app
    with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
        insert(conn, "document_review", build("document_review", tx.seed, {
            "detail": Jsonb({"exams": ["synthetic\x00name"]}),
        }))
    assert excinfo.value.sqlstate == "22P05"
    # psycopg refuses NUL in text before anything is sent.
    with pytest.raises(psycopg.DataError), conn.transaction():
        insert(conn, "lab_result", build("lab_result", tx.seed, {"name": "synthetic\x00"}))


# --------------------------------------------------------------------------- behaviour

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@postgres
@pytest.mark.parametrize(
    ("table", "trigger", "row"),
    [
        ("weekly_routine", "weekly_routine_full_week",
         {"day_type": "free", "wake_time": time(8, 0), "bed_time": None}),
        ("training_plan_day", "training_plan_day_full_week",
         {"session_type": "rest", "minutes": None, "intensity": None}),
    ],
)
def test_a_weekly_plan_is_all_seven_days_or_none(db, table, trigger, row):
    with db.app() as conn:
        insert(conn, "owner_profile", {"display_name": None})
    target = sql.Identifier("health", table)

    def week(conn, days):
        for day in days:
            insert(conn, table, {**row, "weekday": day})

    with db.app(autocommit=False) as conn:
        week(conn, WEEKDAYS[:6])
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == ("23514", trigger)
        conn.rollback()
        week(conn, WEEKDAYS)
        conn.commit()
        conn.execute(sql.SQL("DELETE FROM {} WHERE weekday = 'sun'").format(target))
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert excinfo.value.diag.constraint_name == trigger
        conn.rollback()
        # Replacing the week row by row inside one transaction is fine.
        conn.execute(sql.SQL("DELETE FROM {}").format(target))
        week(conn, WEEKDAYS)
        conn.commit()
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}").format(target)).fetchone()[0] == 7
        # Deleting the profile removes the plan with it.
        conn.execute("DELETE FROM health.owner_profile")
        conn.commit()
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}").format(target)).fetchone()[0] == 0


@postgres
def test_deleting_the_profile_removes_every_profile_row(db):
    with db.app() as conn:
        insert(conn, "owner_profile", {"display_name": "Synthetic Owner"})
        insert(conn, "body_measurement", {"kind": "weight_kg", "value": 70.0, "recorded_at": T0})
        insert(conn, "body_measurement", {"kind": "weight_kg", "value": None, "recorded_at": T0})
        insert(conn, "daily_goal", {"metric": "steps", "target": 9000.0})
        insert(conn, "day_goal", {"goal_date": date(2026, 3, 2), "metric": "steps", "target": 0.0})
        insert(conn, "day_goal", {"goal_date": date(2026, 3, 2), "metric": "sleep_hours", "target": 7.5})
        with conn.transaction():
            for day in WEEKDAYS:
                insert(conn, "weekly_routine", {"weekday": day, "day_type": "work"})
                insert(conn, "training_plan_day", {"weekday": day, "session_type": "rest"})
        conn.execute("DELETE FROM health.owner_profile")
        for table in ("body_measurement", "daily_goal", "day_goal", "weekly_routine", "training_plan_day"):
            count = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
            ).fetchone()[0]
            assert count == 0, table


@postgres
def test_document_links_restrict_cascade_and_set_null_as_designed(db):
    with db.app() as conn:
        s = seed(conn)
        insert(conn, "clinical_document_content", {"document_id": s.document, "content_enc": os.urandom(64)})
        insert(conn, "review_candidate", build("review_candidate", s, {}))
        insert(conn, "review_request_exam", build("review_request_exam", s, {}))
        insert(conn, "followup_item", build("followup_item", s, {
            "origin": "request", "label": None, "document_id": s.document, "exam_key": "glucose",
        }))
        insert(conn, "lab_result", build("lab_result", s, {"document_id": s.document, "match_key": "k"}))
        insert(conn, "crosscheck_item", build("crosscheck_item", s, {}))
        insert(conn, "model_draft", build("model_draft", s, {}))
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute("DELETE FROM health.clinical_document WHERE document_id = %s", (s.document,))
        # The existing "This document is linked to a reviewed result" 409. PostgreSQL
        # reports ON DELETE RESTRICT as a foreign-key violation.
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
            "23503", "lab_result_document_id_fkey"
        )
        conn.execute("DELETE FROM health.lab_result")
        conn.execute("DELETE FROM health.clinical_document WHERE document_id = %s", (s.document,))
        for table in ("clinical_document_content", "document_review", "review_candidate",
                      "review_request_exam", "followup_item", "document_crosscheck",
                      "crosscheck_item", "model_draft"):
            count = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
            ).fetchone()[0]
            assert count == 0, table
        insert(conn, "workout_conflict", build("workout_conflict", s, {}))
        conn.execute("DELETE FROM health.apple_archive_record WHERE archive_id = %s", (s.archive,))
        conn.execute("DELETE FROM health.workout WHERE workout_id = %s", (s.workout,))
        assert conn.execute("SELECT count(*) FROM health.workout_conflict").fetchone()[0] == 0


@postgres
def test_an_archive_delete_keeps_the_workout_summary(db):
    with db.app() as conn:
        s = seed(conn)
        workout = returning(conn, "workout", build("workout", s, {}), "workout_id")
        conn.execute("DELETE FROM health.apple_archive_record WHERE archive_id = %s", (s.archive,))
        assert conn.execute(
            "SELECT archive_id FROM health.workout WHERE workout_id = %s", (workout,)
        ).fetchone() == (None,)


@postgres
def test_daily_total_current_keeps_the_largest_rank(db):
    with db.app() as conn:
        s = seed(conn)
        for rank, value in ((-2, 10.0), (-1, 20.0), (3, 30.0), (1, 40.0)):
            sample = returning(conn, "health_sample", build("health_sample", s, {
                "value": value, "minimum": None, "maximum": None,
            }), "sample_id")
            insert(conn, "daily_total_label", {
                "rank": rank, "sample_id": sample, "batch_id": s.batch,
                "local_day": date(2026, 3, 1), "target": "steps",
            })
        insert(conn, "daily_total_label", {
            "rank": 9, "sample_id": s.sample, "batch_id": s.batch, "local_day": None,
            "target": "steps",
        })
        rows = conn.execute(
            "SELECT local_day, target, rank, value, unit FROM health.daily_total_current"
        ).fetchall()
        assert rows == [(date(2026, 3, 1), "steps", 3, 30.0, "count")]


@postgres
def test_timeline_dates_follow_each_records_own_offset(db):
    minus3 = timezone(timedelta(hours=-3))
    late = datetime(2026, 3, 1, 23, 30, tzinfo=minus3)  # 02:30 UTC on 2 March
    with db.app() as conn:
        s = seed(conn)
        sleep_metric = returning(conn, "metric", {"name": "sleep_total"}, "metric_id")
        weight_metric = returning(conn, "metric", {"name": "body_mass"}, "metric_id")
        insert(conn, "workout", build("workout", s, {
            "start_at": late, "end_at": late + timedelta(minutes=30), "start_offset_min": -180,
            "end_offset_min": -180, "archive_id": None,
        }))
        for metric in (sleep_metric, weight_metric):
            insert(conn, "health_sample", build("health_sample", s, {
                "metric_id": metric, "start_at": late, "end_at": None, "end_offset_min": None,
                "start_offset_min": -180, "minimum": None, "maximum": None, "value": 7.0,
            }))
        insert(conn, "apple_archive_record", build("apple_archive_record", s, {
            "start_at": late, "start_offset_min": -180, "section": "stateOfMind",
        }))
        insert(conn, "apple_archive_record", build("apple_archive_record", s, {"section": "metrics"}))
        insert(conn, "daily_total_label", {
            "rank": 1, "sample_id": s.sample, "batch_id": s.batch,
            "local_day": date(2026, 2, 27), "target": "steps",
        })
        insert(conn, "lab_result", build("lab_result", s, {"result_date": date(2026, 2, 3)}))
        insert(conn, "reminder", build("reminder", s, {}))
        insert(conn, "body_measurement", {"kind": "height_cm", "value": 180.0, "recorded_at": T0})
        insert(conn, "body_measurement", {"kind": "weight_kg", "value": None, "recorded_at": T0})
        conn.execute(
            "UPDATE health.clinical_document SET document_date = NULL, created_at = %s",
            (datetime(2026, 3, 5, 1, 0, tzinfo=UTC),),
        )
        rows = conn.execute(
            "SELECT kind, event_id, event_date, title FROM health.timeline_event"
            " WHERE event_date BETWEEN %s AND %s"
            " ORDER BY event_date DESC, event_at DESC NULLS LAST, event_id",
            (date(2026, 1, 1), date(2026, 12, 31)),
        ).fetchall()
    by_kind: dict[str, list] = {}
    for kind, event_id, event_date, title in rows:
        assert event_id.startswith(f"{kind}:") or kind in {"health_record", "body_measurement"}
        by_kind.setdefault(kind, []).append((event_date, title))
    assert (date(2026, 3, 1), "Synthetic Run") in by_kind["workout"]
    assert by_kind["sleep_summary"] == [(date(2026, 3, 1), "sleep_total")]
    assert (date(2026, 3, 1), "body_mass") in by_kind["body_measurement"]
    assert (date(2026, 3, 1), "height_cm") in by_kind["body_measurement"]
    assert len(by_kind["body_measurement"]) == 2  # a cleared value is not an event
    assert by_kind["health_record"] == [(date(2026, 3, 1), "stateOfMind")]
    assert by_kind["daily_total"] == [(date(2026, 2, 27), "steps")]
    assert by_kind["lab_result"][0][0] == date(2026, 2, 3)
    assert by_kind["reminder"] == [(date(2026, 4, 1), "Appointment reminder")]
    # The seeded cross-check ran at T0 (UTC).
    assert by_kind["crosscheck"] == [(date(2026, 3, 1), "Cross-check")]
    # Undated documents are dated by their upload, in UTC.
    assert sorted(by_kind["document"]) == [
        (date(2026, 3, 5), "Synthetic bare"),
        (date(2026, 3, 5), "Synthetic reviewed"),
    ]
    assert set(by_kind) == {
        "workout", "sleep_summary", "body_measurement", "health_record", "daily_total",
        "lab_result", "reminder", "document", "crosscheck",
    }


@postgres
def test_timeline_crosscheck_and_document_events_carry_no_values(db):
    with db.app() as conn:
        s = seed(conn)
        conn.execute(
            "UPDATE health.clinical_document SET document_date = %s, date_source = 'crosscheck-agreed'"
            " WHERE document_id = %s",
            (date(2026, 2, 1), s.document),
        )
        rows = dict(conn.execute(
            "SELECT event_id, detail FROM health.timeline_event"
            " WHERE kind IN ('crosscheck', 'document') AND document_id = %s",
            (s.document,),
        ).fetchall())
    hexid = s.document.hex
    assert rows[f"document:{hexid}"]["date_source"] == "crosscheck-agreed"
    detail = rows[f"crosscheck:{hexid}"]
    assert set(detail) == {
        "model", "date_status", "imported", "pending", "model_pending", "agree", "value_mismatch",
        "unit_mismatch", "local_only", "model_only", "unrecognised", "not_covered",
    }
    assert detail["agree"] == 1 and detail["date_status"] == "agreed"


# --------------------------------------------------------------------------- 0004 behaviour


@postgres
def test_a_draft_without_its_printed_name_is_stale_and_stale_cannot_be_written(db):
    with db.app() as conn:
        s = seed(conn)
        current = build("model_draft", s, {"ordinal": 0})
        legacy = build("model_draft", s, {"ordinal": 1, "printed_name": None, "printed_section": None})
        insert(conn, "model_draft", current)
        insert(conn, "model_draft", legacy)
        assert conn.execute(
            "SELECT ordinal, stale FROM health.model_draft ORDER BY ordinal"
        ).fetchall() == [(0, False), (1, True)]
        with pytest.raises(psycopg.Error) as excinfo:
            insert(conn, "model_draft", {**build("model_draft", s, {"ordinal": 2}), "stale": False})
        assert excinfo.value.sqlstate == "428C9"


@postgres
def test_drafts_and_cross_check_rows_go_with_their_document_but_results_block_it(db):
    with db.app() as conn:
        s = seed(conn)
        insert(conn, "model_draft", build("model_draft", s, {"match_key": "mk"}))
        insert(conn, "lab_result", build("lab_result", s, {
            "document_id": s.document, "match_key": "mk", "exam_key": None, "name_mapping": "none",
            "printed_name": "Glicose", "printed_section": "Urina tipo 1",
        }))
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute("DELETE FROM health.clinical_document WHERE document_id = %s", (s.document,))
        assert excinfo.value.diag.constraint_name == "lab_result_document_id_fkey"
        # Replacing the cross-check record removes its rows.
        insert(conn, "crosscheck_item", build("crosscheck_item", s, {}))
        conn.execute("DELETE FROM health.document_crosscheck WHERE document_id = %s", (s.document,))
        assert conn.execute("SELECT count(*) FROM health.crosscheck_item").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM health.model_draft").fetchone()[0] == 1


# --------------------------------------------------------------------------- 0007 behaviour

WORKOUT_TABLES = ("workout_detail", "workout_preference")


@postgres
def test_0007_keeps_routes_series_and_free_text_out_of_plaintext_columns(db):
    """L8 and ADR-015 decision 2: only closed sets are text; everything else is sealed bytes."""
    with db.admin() as conn:
        columns = conn.execute(
            "SELECT table_name, column_name, data_type, udt_name, column_default"
            " FROM information_schema.columns WHERE table_schema = 'health'"
            " AND table_name = ANY(%s) ORDER BY table_name, ordinal_position",
            (list(WORKOUT_TABLES),),
        ).fetchall()
        textual = {
            (table, column) for table, column, data_type, udt, _ in columns
            if data_type in {"text", "character varying", "character", "json", "jsonb", "xml"}
            or udt in {"_text", "_varchar", "_json", "_jsonb", "point", "box", "path", "polygon"}
        }
        assert textual == {("workout_preference", "map_mode")}
        sealed = {(table, column) for table, column, data_type, *_ in columns if data_type == "bytea"}
        assert sealed == {
            ("workout_detail", "ref"), ("workout_detail", "summary_enc"),
            ("workout_detail", "detail_enc"), ("workout_preference", "hr_zone_note_enc"),
        }
        names = " ".join(column for _, column, *_ in columns)
        assert not re.search(r"lat|lon|coord|bbox|bound|route|point|series|stroke|salinity|text", names)
        # map_mode is a closed set with no default (M2); the application always writes it.
        defaults = {column: default for table, column, _, _, default in columns
                    if table == "workout_preference"}
        assert defaults["map_mode"] is None
        assert defaults["map_max_zoom"] == "15"


@postgres
def test_the_training_preference_does_not_hang_off_the_profile(db):
    with db.admin() as conn:
        referenced = conn.execute(
            "SELECT confrelid::regclass::text FROM pg_constraint"
            " WHERE contype = 'f' AND conrelid = 'health.workout_preference'::regclass"
        ).fetchall()
    assert referenced == []
    with db.app() as conn:
        insert(conn, "owner_profile", {"display_name": "Synthetic Owner"})
        insert(conn, "workout_preference", build("workout_preference", Seed(*[0] * SEED_FIELDS),
                                                 {"map_mode": "off"}))
        conn.execute("DELETE FROM health.owner_profile")
        assert conn.execute(
            "SELECT map_mode, map_max_zoom, hr_zone_upper FROM health.workout_preference"
        ).fetchall() == [("off", 15, [120, 140, 160])]


@postgres
def test_a_workout_detail_goes_with_its_workout_or_its_original(db):
    with db.app() as conn:
        s = seed(conn)
        insert(conn, "workout_detail", build("workout_detail", s, {}))
        conn.execute("DELETE FROM health.apple_archive_record WHERE archive_id = %s", (s.archive,))
        assert conn.execute("SELECT count(*) FROM health.workout_detail").fetchone()[0] == 0
        archive = returning(conn, "apple_archive_record", build("apple_archive_record", s, {
            "section": "workouts",
        }), "archive_id")
        insert(conn, "workout_detail", build("workout_detail", s, {"archive_id": archive}))
        conn.execute("DELETE FROM health.workout WHERE workout_id = %s", (s.workout,))
        assert conn.execute("SELECT count(*) FROM health.workout_detail").fetchone()[0] == 0
        # The archived original is kept when only the workout goes.
        assert conn.execute(
            "SELECT count(*) FROM health.apple_archive_record WHERE archive_id = %s", (archive,)
        ).fetchone()[0] == 1


# --------------------------------------------------------------------------- 0009 behaviour

EXTENSION_TABLES = (
    "medicine", "medicine_dose", "journal_entry", "training_plan_revision",
    "training_plan_revision_day",
)
TIMELINE_COLUMNS = [
    ("kind", "text"), ("event_id", "text"), ("event_date", "date"),
    ("event_at", "timestamp with time zone"), ("end_at", "timestamp with time zone"),
    ("title", "text"), ("detail", "jsonb"), ("document_id", "uuid"),
]
NEW_KINDS = ("medicine_start", "medicine_stop", "medicine_dose", "journal")


def view_columns(conn: psycopg.Connection) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a"
        " WHERE a.attrelid = 'health.timeline_event'::regclass AND a.attnum > 0"
        " AND NOT a.attisdropped ORDER BY a.attnum"
    ).fetchall()


def timeline_0006_query() -> str:
    """The SELECT of the 0006 view, as written in that file."""
    text = code_lines(MIGRATIONS / "0006_views.sql")
    start = text.index("CREATE VIEW health.timeline_event AS") + len(
        "CREATE VIEW health.timeline_event AS")
    return text[start:text.index(";", start)]


@postgres
def test_0009_keeps_owner_text_out_of_plaintext_columns(db):
    """L7 and OD2: only closed sets are text; names, amounts, notes and journal text are sealed."""
    with db.admin() as conn:
        columns = conn.execute(
            "SELECT table_name, column_name, data_type, udt_name FROM information_schema.columns"
            " WHERE table_schema = 'health' AND table_name = ANY(%s)"
            " ORDER BY table_name, ordinal_position",
            (list(EXTENSION_TABLES),),
        ).fetchall()
    assert {table for table, *_ in columns} == set(EXTENSION_TABLES)
    textual = {
        (table, column) for table, column, data_type, udt in columns
        if data_type in {"text", "character varying", "character", "json", "jsonb", "xml"}
        or udt.startswith("_")
    }
    assert textual == {
        ("medicine", "kind"), ("medicine", "form"), ("training_plan_revision_day", "weekday"),
        ("training_plan_revision_day", "session_type"), ("training_plan_revision_day", "intensity"),
    }
    sealed = {(table, column) for table, column, data_type, _ in columns if data_type == "bytea"}
    assert sealed == {
        ("medicine", "entry_enc"), ("medicine_dose", "dose_enc"), ("journal_entry", "entry_enc"),
    }
    names = " ".join(column for _, column, *_ in columns)
    assert not re.search(r"name|amount|schedule|note|text|tag", names)


@postgres
def test_0009_keeps_the_timeline_view_columns(empty_db, schema_dir):
    with empty_db.migrator() as conn:
        out = io.StringIO()
        assert migrate.apply(conn, schema_dir, expect_class="test", target=8, no_backup=True,
                             initialize=initialise(os.urandom(32)), out=out) == 0, out.getvalue()
        before = view_columns(conn)
        out = io.StringIO()
        assert migrate.apply(conn, schema_dir, expect_class="test", target=9, no_backup=True,
                             out=out) == 0, out.getvalue()
        after = view_columns(conn)
    assert before == after == TIMELINE_COLUMNS


@postgres
def test_0009_timeline_keeps_every_earlier_row(db):
    """The restated branches give exactly what the 0006 query gives on the same rows."""
    late = datetime(2026, 3, 1, 23, 30, tzinfo=timezone(timedelta(hours=-3)))
    with db.app() as conn:
        s = seed(conn)
        sleep_metric = returning(conn, "metric", {"name": "sleep_total"}, "metric_id")
        weight_metric = returning(conn, "metric", {"name": "body_mass"}, "metric_id")
        insert(conn, "workout", build("workout", s, {
            "start_at": late, "end_at": late + timedelta(minutes=30), "start_offset_min": -180,
            "end_offset_min": -180, "archive_id": None,
        }))
        for metric in (sleep_metric, weight_metric):
            insert(conn, "health_sample", build("health_sample", s, {
                "metric_id": metric, "start_at": late, "end_at": None, "end_offset_min": None,
                "start_offset_min": -180, "minimum": None, "maximum": None, "value": 7.0,
            }))
        insert(conn, "apple_archive_record", build("apple_archive_record", s, {
            "start_at": late, "start_offset_min": -180, "section": "stateOfMind",
        }))
        insert(conn, "daily_total_label", {
            "rank": 1, "sample_id": s.sample, "batch_id": s.batch,
            "local_day": date(2026, 2, 27), "target": "steps",
        })
        insert(conn, "lab_result", build("lab_result", s, {"result_date": date(2026, 2, 3)}))
        insert(conn, "reminder", build("reminder", s, {}))
        insert(conn, "body_measurement", {"kind": "height_cm", "value": 180.0, "recorded_at": T0})
        insert(conn, "medicine", build("medicine", s, {}))
        insert(conn, "journal_entry", build("journal_entry", s, {}))
        order = " ORDER BY kind, event_id"
        old = conn.execute("SELECT * FROM (" + timeline_0006_query() + ") t" + order).fetchall()
        new = conn.execute(
            "SELECT * FROM health.timeline_event WHERE kind <> ALL(%s)" + order, (list(NEW_KINDS),)
        ).fetchall()
    assert len(old) >= 10
    assert new == old


@postgres
def test_0009_timeline_events_carry_dates_and_form_only(db):
    with db.app() as conn:
        s = seed(conn)
        dated = returning(conn, "medicine", build("medicine", s, {"form": "injection"}),
                          "medicine_id")
        open_ended = returning(conn, "medicine", build("medicine", s, {
            "kind": "supplement", "form": "powder", "stop_date": None,
        }), "medicine_id")
        doses = [
            returning(conn, "medicine_dose", build("medicine_dose", s, {
                "medicine_id": dated, "taken_on": day, "dose_enc": None,
            }), "dose_id")
            for day in (date(2026, 1, 8), date(2026, 1, 15))
        ]
        entry = returning(conn, "journal_entry", build("journal_entry", s, {}), "entry_id")
        rows = conn.execute(
            "SELECT kind, event_id, event_date, event_at, end_at, title, detail, document_id"
            " FROM health.timeline_event WHERE kind = ANY(%s)"
            " ORDER BY event_date, kind, event_id",
            (list(NEW_KINDS),),
        ).fetchall()
    form = {"form": "injection"}
    expected = sorted([
        ("medicine_start", f"medicine_start:{dated.hex}", date(2026, 1, 1), "Medicine", form),
        ("medicine_stop", f"medicine_stop:{dated.hex}", date(2026, 2, 1), "Medicine", form),
        ("medicine_start", f"medicine_start:{open_ended.hex}", date(2026, 1, 1), "Medicine",
         {"form": "powder"}),
        *(("medicine_dose", f"medicine_dose:{dose.hex}", day, "Medicine", form)
          for dose, day in zip(doses, (date(2026, 1, 8), date(2026, 1, 15)), strict=True)),
        ("journal", f"journal:{entry.hex}", date(2026, 3, 1), "Journal entry", {}),
    ], key=lambda row: (row[2], row[0], row[1]))
    # The seeded medicine has no dates and therefore no event; nothing carries a time.
    assert [(kind, event_id, day, title, detail)
            for kind, event_id, day, _, _, title, detail, _ in rows] == expected
    assert all(row[3] is None and row[4] is None and row[7] is None for row in rows)


@postgres
def test_a_plan_revision_is_seven_days_or_a_clearing(db):
    with db.app() as conn:
        insert(conn, "owner_profile", {"display_name": None})

    def revision(conn, *, cleared: bool, seeded: bool = False) -> int:
        return returning(conn, "training_plan_revision",
                         {"saved_at": T0, "cleared": cleared, "seeded": seeded}, "revision_id")

    def week(conn, revision_id: int, days) -> None:
        for day in days:
            insert(conn, "training_plan_revision_day", {
                "revision_id": revision_id, "weekday": day, "session_type": "rest",
            })

    with db.app(autocommit=False) as conn:
        week(conn, revision(conn, cleared=False), WEEKDAYS[:6])
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
            "23514", "training_plan_revision_complete")
        conn.rollback()
        revision(conn, cleared=False)
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert excinfo.value.diag.constraint_name == "training_plan_revision_complete"
        conn.rollback()
        saved = revision(conn, cleared=False, seeded=True)
        week(conn, saved, WEEKDAYS)
        cleared = revision(conn, cleared=True)
        conn.commit()
        week(conn, cleared, WEEKDAYS[:1])
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
            "23514", "training_plan_revision_day_complete")
        conn.rollback()
        # phi_app can only append; a revision is never changed or removed by the application.
        for statement in (
            "UPDATE health.training_plan_revision SET cleared = true",
            "DELETE FROM health.training_plan_revision",
            "UPDATE health.training_plan_revision_day SET minutes = 30",
            "DELETE FROM health.training_plan_revision_day",
        ):
            with pytest.raises(psycopg.Error) as excinfo:
                conn.execute(statement)
            assert excinfo.value.sqlstate == "42501", statement
            conn.rollback()
        assert conn.execute(
            "SELECT revision_id, cleared, seeded, (SELECT count(*) FROM"
            " health.training_plan_revision_day d WHERE d.revision_id = r.revision_id)"
            " FROM health.training_plan_revision r ORDER BY revision_id"
        ).fetchall() == [(saved, False, True, 7), (cleared, True, False, 0)]
        conn.rollback()
    # The migrator's own edits are checked at commit too.
    with db.migrator(autocommit=False) as conn:
        conn.execute("DELETE FROM health.training_plan_revision_day WHERE revision_id = %s"
                     " AND weekday = 'sun'", (saved,))
        with pytest.raises(psycopg.Error) as excinfo:
            conn.commit()
        assert excinfo.value.diag.constraint_name == "training_plan_revision_day_complete"
        conn.rollback()
    # Deleting the profile, as phi_app, removes every revision through the cascade alone.
    with db.app() as conn:
        conn.execute("DELETE FROM health.owner_profile")
        for table in ("training_plan_revision", "training_plan_revision_day"):
            count = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
            ).fetchone()[0]
            assert count == 0, table


@postgres
def test_a_medicine_takes_its_doses_with_it_and_may_have_no_dates(db):
    with db.app() as conn:
        s = seed(conn)
        kept = returning(conn, "medicine", build("medicine", s, {}), "medicine_id")
        # Either date may be missing ("Start date not set", "No stop date entered").
        for start, stop in ((None, date(2026, 2, 1)), (date(2026, 1, 1), None), (None, None),
                            (date(2026, 1, 1), date(2026, 1, 1))):
            insert(conn, "medicine", build("medicine", s, {"start_date": start, "stop_date": stop}))
        for medicine in (s.medicine, kept):
            for day in range(1, 4):
                insert(conn, "medicine_dose", build("medicine_dose", s, {
                    "medicine_id": medicine, "taken_on": date(2026, 1, day),
                }))
        conn.execute("DELETE FROM health.medicine WHERE medicine_id = %s", (s.medicine,))
        assert conn.execute(
            "SELECT medicine_id, count(*) FROM health.medicine_dose GROUP BY 1"
        ).fetchall() == [(kept, 3)]
        # The dose page reads one medicine's doses newest first from medicine_dose_time.
        assert conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'health'"
            " AND indexname = 'medicine_dose_time'"
        ).fetchone()[0].endswith("(medicine_id, taken_on DESC, dose_id DESC)")


# --------------------------------------------------------------------------- 0011 behaviour

PLANNING_TABLES = (
    "nutrition_profile", "nutrition_meal_slot", "safety_bound", "target_proposal", "target_set",
    "meal_plan", "meal_plan_meal", "meal_plan_item", "calendar_entry", "risk_acceptance",
)


@postgres
def test_0011_keeps_owner_text_out_of_plaintext_columns(db):
    """L7: owner-typed text is sealed; the text columns are closed sets or checked tokens only."""
    with db.admin() as conn:
        columns = conn.execute(
            "SELECT table_name, column_name, data_type, udt_name FROM information_schema.columns"
            " WHERE table_schema = 'health' AND table_name = ANY(%s)"
            " ORDER BY table_name, ordinal_position",
            (list(PLANNING_TABLES),),
        ).fetchall()
    assert {table for table, *_ in columns} == set(PLANNING_TABLES)
    sealed = {(table, column) for table, column, data_type, _ in columns if data_type == "bytea"}
    assert sealed == {
        ("nutrition_profile", "meal_schedule_labels_enc"), ("safety_bound", "source_label_enc"),
        ("safety_bound", "note_enc"), ("target_proposal", "content_enc"),
        ("target_set", "note_enc"), ("meal_plan_meal", "label_enc"),
    }
    textual = {
        (table, column) for table, column, data_type, udt in columns
        if data_type in {"text", "character varying", "character", "json", "jsonb", "xml"}
        or udt.startswith("_")
    }
    assert textual == {
        ("nutrition_profile", "allergens"), ("nutrition_profile", "intolerances"),
        ("nutrition_profile", "pattern"), ("nutrition_profile", "excluded_food_refs"),
        ("nutrition_profile", "excluded_groups"), ("nutrition_profile", "clinician_flag"),
        ("nutrition_profile", "sex_for_reference"), ("nutrition_profile", "goal"),
        ("nutrition_profile", "calendar_privacy"),
        ("nutrition_meal_slot", "day_type"), ("nutrition_meal_slot", "slot"),
        ("safety_bound", "nutrient"), ("safety_bound", "source"),
        ("target_proposal", "model"), ("target_proposal", "prompt_version"),
        ("target_proposal", "share_id"), ("target_proposal", "state"),
        ("target_proposal", "rejection_codes"),
        ("target_set", "origin"), ("target_set", "limits"),
        ("meal_plan", "state"), ("meal_plan", "review_codes"), ("meal_plan", "created_by"),
        ("meal_plan", "food_build"), ("meal_plan", "model"), ("meal_plan", "prompt_version"),
        ("meal_plan", "share_id"), ("meal_plan", "solver"),
        ("meal_plan_meal", "slot"), ("meal_plan_meal", "timing_basis"),
        ("meal_plan_item", "slot"), ("meal_plan_item", "food_ref"),
        ("meal_plan_item", "food_name"), ("meal_plan_item", "nutrients"),
        ("calendar_entry", "uid"), ("calendar_entry", "kind"), ("calendar_entry", "state_sha256"),
        ("risk_acceptance", "text_version"), ("risk_acceptance", "text_sha256"),
    }
    # No plaintext column for a label, a source label or a note (L7).
    plain = " ".join(column for table, column, data_type, _ in columns if data_type != "bytea")
    assert not re.search(r"label|note|values|citation", plain)


@postgres
def test_0011_target_history_and_risk_acceptance_are_insert_only(db):
    """RA-1 and section 3: phi_app appends; it cannot change, remove or lock a row."""
    with db.app() as conn:
        s = seed(conn)
        insert(conn, "target_set", build("target_set", s, {}))
        insert(conn, "risk_acceptance", build("risk_acceptance", s, {}))
        for statement in (
            "UPDATE health.target_set SET clinician_confirmed = false",
            "DELETE FROM health.target_set",
            "TRUNCATE health.target_set",
            "SELECT * FROM health.target_set FOR UPDATE",
            "UPDATE health.risk_acceptance SET text_version = 'NUT-RA-2'",
            "DELETE FROM health.risk_acceptance",
            "TRUNCATE health.risk_acceptance",
        ):
            with pytest.raises(psycopg.Error) as excinfo:
                conn.execute(statement)
            assert excinfo.value.sqlstate == "42501", statement
        assert conn.execute("SELECT count(*) FROM health.target_set").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM health.risk_acceptance").fetchone()[0] == 1
        # The cited proposal's state can still change (accepted), and it cannot be deleted
        # while a version cites it.
        conn.execute("UPDATE health.target_proposal SET state = 'accepted' WHERE proposal_id = %s",
                     (s.proposal,))
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute("DELETE FROM health.target_proposal WHERE proposal_id = %s", (s.proposal,))
        assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
            FK, "target_set_proposal_id_fkey")


@postgres
def test_0011_plans_take_their_meals_and_the_profile_its_meal_times(db):
    with db.app() as conn:
        s = seed(conn)
        insert(conn, "meal_plan_item", build("meal_plan_item", s, {}))
        insert(conn, "meal_plan_item", build("meal_plan_item", s, {"position": 1}))
        insert(conn, "nutrition_meal_slot", build("nutrition_meal_slot", s, {}))
        other = returning(conn, "meal_plan", build("meal_plan", s, {}), "plan_id")
        insert(conn, "meal_plan_meal", build("meal_plan_meal", s, {"plan_id": other}))
        conn.execute("DELETE FROM health.meal_plan WHERE plan_id = %s", (s.plan,))
        assert conn.execute("SELECT count(*) FROM health.meal_plan_item").fetchone()[0] == 0
        assert conn.execute(
            "SELECT plan_id FROM health.meal_plan_meal").fetchall() == [(other,)]
        conn.execute("DELETE FROM health.nutrition_profile")
        assert conn.execute("SELECT count(*) FROM health.nutrition_meal_slot").fetchone()[0] == 0
        # A needs_review plan with codes, then superseded, keeps them; one accepted per week.
        needs = returning(conn, "meal_plan", build("meal_plan", s, {
            "state": "needs_review", "review_codes": ["allergen", "pattern"],
        }), "plan_id")
        conn.execute("UPDATE health.meal_plan SET state = 'superseded' WHERE plan_id = %s",
                     (needs,))
        for _ in range(2):
            insert(conn, "meal_plan", build("meal_plan", s, {**ACCEPTED, "state": "superseded"}))
        insert(conn, "meal_plan", build("meal_plan", s, ACCEPTED))
        insert(conn, "meal_plan", build("meal_plan", s, {
            **ACCEPTED, "week_start": PLAN_WEEK + timedelta(days=7)}))


@postgres
def test_0011_calendar_uids_sort_bytewise(db):
    """The feed lists uids in byte order, as SQLite does, whatever the database collation."""
    uids = ["ph-meal-a@x", "PH-meal-b@x", "ph.meal@x", "ph_meal@x", "ph-Meal@x", "ph0@x"]
    with db.app() as conn:
        s = seed(conn)
        for uid in uids:
            insert(conn, "calendar_entry", build("calendar_entry", s, {"uid": uid}))
        listed = [row[0] for row in conn.execute(
            "SELECT uid FROM health.calendar_entry ORDER BY uid")]
    assert listed == sorted(uids, key=lambda uid: uid.encode())


@postgres
def test_0011_training_start_time_reads_null_on_existing_rows(empty_db, schema_dir):
    """Additive: a plan saved before 0011 keeps its rows, each with no start time."""
    with empty_db.migrator() as conn:
        out = io.StringIO()
        assert migrate.apply(conn, schema_dir, expect_class="test", target=10, no_backup=True,
                             initialize=initialise(os.urandom(32)), out=out) == 0, out.getvalue()
        with conn.transaction():
            insert(conn, "owner_profile", {"display_name": None})
            for day in WEEKDAYS:
                insert(conn, "training_plan_day", {
                    "weekday": day, "session_type": "run" if day == "mon" else "rest",
                    "minutes": 40 if day == "mon" else None,
                })
        out = io.StringIO()
        assert migrate.apply(conn, schema_dir, expect_class="test", target=11, no_backup=True,
                             out=out) == 0, out.getvalue()
        rows = conn.execute(
            "SELECT weekday, session_type, start_time FROM health.training_plan_day"
            " ORDER BY weekday").fetchall()
        assert len(rows) == 7 and all(start is None for _, _, start in rows)
        assert conn.execute(
            "SELECT format_type(atttypid, atttypmod), attnotnull FROM pg_attribute"
            " WHERE attrelid = 'health.training_plan_day'::regclass AND attname = 'start_time'"
        ).fetchone() == ("time(0) without time zone", False)
        conn.execute("UPDATE health.training_plan_day SET start_time = '06:45' WHERE weekday = 'mon'")
        for table in PLANNING_TABLES:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("health", table))
            ).fetchone()[0] == 0, table
