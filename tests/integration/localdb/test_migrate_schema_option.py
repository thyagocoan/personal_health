"""Acceptance tests for the runner's ``--schema`` option and the ``research`` class (RESEARCH-03).

Criteria: docs/architecture/RESEARCH_LAYER.md section 4 (``research.store_identity`` with classes
``research`` and ``test``, ``phi_research_migrator`` owns the schema, separation from
``phi_local``) and section 10, row RESEARCH-03 (``--schema`` and the ``research`` class;
``health`` behaviour unchanged, which ``test_migrate.py`` pins untouched).

Docker-free cases run with a plain ``pytest``; the others need ``--postgres``. Research
migration files here are small synthetic stand-ins written into ``tmp_path``; the real ones
arrive with RESEARCH-04 in ``src/api/research/migrations``.

``--schema ops`` (CONT-03): docs/architecture/CONTAINER_PLATFORM.md sections 4.2 and 4.3 and
the CONT-03 row (``phi_ops`` migrated by the same runner, its own identity row of class
``real`` or ``test``, ``phi_ops_migrator`` only, the four reader roles; health and research
unchanged). The ops cases apply the real files of ``src/api/platform/migrations`` (CONT-02)
through the command line; ``tests/integration/platform`` covers what those files create.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import secrets
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api.localdb import migrate
from api.platform import roles as ops_roles_module

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
HEALTH_FIXTURES = HERE / "migration_fixtures" / "base"
HEALTH_FILES = ("0001_foundation.sql", "0002_items.sql", "0003_item_tags.sql")
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")
OPS_MIGRATIONS = REPO_ROOT / "src" / "api" / "platform" / "migrations"
OPS_MIGRATOR = "phi_ops_migrator"
OPS_READERS = ("phi_ops_dashboard", "phi_ops_research", "phi_ops_health", "phi_ops_receiver")
postgres = pytest.mark.postgres

RESEARCH_0001 = """\
-- Synthetic stand-in for the research foundation (RESEARCH-04 writes the real one).
CREATE SCHEMA research;
GRANT USAGE ON SCHEMA research TO phi_research_job, phi_research_ui;
ALTER DEFAULT PRIVILEGES IN SCHEMA research
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO phi_research_job;
CREATE TABLE research.store_identity (
    singleton   boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL CHECK (data_class IN ('research', 'test'))
);
REVOKE ALL ON research.store_identity FROM phi_research_job;
GRANT SELECT ON research.store_identity TO phi_research_job, phi_research_ui;
"""
RESEARCH_0002 = """\
CREATE TABLE research.source (
    source_id text PRIMARY KEY,
    host      text NOT NULL,
    enabled   boolean NOT NULL DEFAULT true
);
"""


def research_dir(tmp_path: Path, name: str = "research-migrations") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    (directory / "0001_foundation.sql").write_bytes(RESEARCH_0001.encode("utf-8"))
    (directory / "0002_source.sql").write_bytes(RESEARCH_0002.encode("utf-8"))
    return directory


def health_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "health-migrations"
    directory.mkdir()
    for file_name in HEALTH_FILES:
        shutil.copyfile(HEALTH_FIXTURES / file_name, directory / file_name)
    return directory


@dataclass
class Run:
    code: int
    out: str
    err: str


def main(*argv: str) -> Run:
    out, err = io.StringIO(), io.StringIO()
    code = migrate.main(list(argv), out=out, err=err)
    return Run(code, out.getvalue(), err.getvalue())


def unreachable_url_file(tmp_path: Path) -> Path:
    path = tmp_path / "unreachable-url"
    path.write_text(
        make_conninfo(host="127.0.0.1", port=1, dbname="phi_test_none", user="x", password="x")
    )
    return path


# --------------------------------------------------------------------------- Docker-free


def test_health_profile_keeps_the_storage_03_constants():
    health = migrate.SCHEMAS["health"]
    assert health.name == "health" and health.identity_table == "local_store_identity"
    assert health.data_classes == migrate.DATA_CLASSES == ("real", "test")
    assert health.default_class == "real" and health.key_check
    assert health.migrator_role == migrate.DEFAULT_MIGRATOR_ROLE == "phi_migrator"
    assert health.reader_roles == (migrate.DEFAULT_APP_ROLE,) == ("phi_app",)
    assert health.migrations_dir == migrate.MIGRATIONS_DIR
    assert health.lock_key == migrate.ADVISORY_LOCK_KEY
    assert health.foreign_schemas == () and health.foreign_databases == ()
    assert not health.strict_readers


def test_research_profile_matches_the_design():
    research = migrate.SCHEMAS["research"]
    assert research.identity_table == "store_identity"
    assert research.data_classes == ("research", "test") and research.default_class == "research"
    assert not research.key_check
    assert research.migrator_role == "phi_research_migrator"
    assert research.reader_roles == ("phi_research_job", "phi_research_ui")
    assert research.migrations_dir == REPO_ROOT / "src" / "api" / "research" / "migrations"
    assert research.lock_key != migrate.ADVISORY_LOCK_KEY
    assert research.foreign_schemas == ("health",)
    assert research.foreign_databases == ("phi_local",)
    assert research.strict_readers


def test_ops_profile_matches_the_design():
    ops = migrate.SCHEMAS["ops"]
    assert ops.name == "ops" and ops.identity_table == "store_identity"
    # Lead decision: the design's "class ops" is an identity row of class real or test.
    assert ops.data_classes == ("real", "test") and ops.default_class == "real"
    assert not ops.key_check
    assert ops.migrator_role == OPS_MIGRATOR == ops_roles_module.MIGRATOR_ROLE
    assert ops.reader_roles == OPS_READERS == ops_roles_module.READER_ROLES
    assert ops.migrations_dir == OPS_MIGRATIONS
    expected_key = int.from_bytes(
        hashlib.sha256(b"phi.ops.migrate v1").digest()[:8], "big", signed=True
    )
    assert ops.lock_key == migrate.OPS_ADVISORY_LOCK_KEY == expected_key
    assert len({ops.lock_key, migrate.ADVISORY_LOCK_KEY, migrate.RESEARCH_ADVISORY_LOCK_KEY}) == 3
    assert ops.foreign_schemas == ("health", "research")
    assert ops.foreign_databases == (
        ops_roles_module.HEALTH_DATABASE,
        ops_roles_module.RESEARCH_DATABASE,
    )
    assert ops.strict_readers
    assert list(migrate.SCHEMAS) == ["health", "research", "ops"]


def test_ops_profile_finds_the_real_files():
    files = migrate.load_migrations(migrate.SCHEMAS["ops"].migrations_dir)
    assert [m.version for m in files] == list(range(1, len(files) + 1))
    assert files[0].label == "0001_foundation" and files[0].transactional


def test_all_data_classes_cover_every_schema():
    assert migrate.ALL_DATA_CLASSES == ("real", "research", "test")
    for profile in migrate.SCHEMAS.values():
        assert set(profile.data_classes) <= set(migrate.ALL_DATA_CLASSES)


def test_foreign_store_refusal_wording():
    state = migrate.DatabaseState(applied={}, identity_classes=(), foreign_store=True)
    with pytest.raises(migrate.MigrationError) as research:
        migrate.check_identity(state, "research")
    assert research.value.lines == (
        (
            "refused: this database holds the health store; "
            "research migrations need their own database"
        ),
    )
    with pytest.raises(migrate.MigrationError) as ops:
        migrate.check_identity(state, "real", schema="ops")
    assert ops.value.code == migrate.EXIT_REFUSED
    assert ops.value.lines == (
        "refused: this database holds another store; ops migrations need their own database",
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["status", "--schema", "ops", "--expect-class", "research"], "not a class of schema ops"),
        (
            ["apply", "--schema", "ops", "--initialize-class", "research"],
            "not a class of schema ops",
        ),
        (["status", "--schema", "ops"], "--schema ops needs --database-url-file"),
        (
            ["verify", "--schema", "ops", "--home", "unused"],
            "--schema ops needs --database-url-file",
        ),
        (
            ["apply", "--schema", "ops", "--migrator-role", OPS_MIGRATOR],
            "--schema ops needs --database-url-file",
        ),
        (
            ["status", "--schema", "ops", "--app-role", OPS_READERS[0]],
            "--schema ops needs --database-url-file",
        ),
    ],
)
def test_ops_usage_errors_exit_4_before_connecting(argv, message):
    run = main(*argv)
    assert run.code == migrate.EXIT_REFUSED
    assert run.err.startswith("refused:") and message in run.err
    assert run.out == ""


def test_ops_takes_no_store_key(tmp_path):
    key = tmp_path / "store-key"
    key.write_bytes(os.urandom(32))  # synthetic
    run = main(
        "apply",
        "--schema",
        "ops",
        "--database-url-file",
        str(unreachable_url_file(tmp_path)),
        "--initialize-class",
        "real",
        "--store-key-file",
        str(key),
    )
    assert run.code == migrate.EXIT_REFUSED
    assert "--store-key-file is not used with --schema ops" in run.err
    conn = SimpleNamespace(autocommit=True)  # refused before any database call
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(
            conn,
            "unused",
            schema="ops",
            initialize=migrate.InitializeIdentity("real", lambda _: b"x"),
        )
    assert "ops identity row takes no store key check" in excinfo.value.lines[0]
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(conn, "unused", schema="ops", expect_class="research")
    assert "not a class of schema ops" in excinfo.value.lines[0]


@pytest.mark.parametrize("roles", [["Bad-Role"], [OPS_READERS[0], "x;drop"]])
def test_ops_app_roles_are_validated(tmp_path, roles):
    more = [item for role in roles for item in ("--app-role", role)]
    run = main(
        "status",
        "--schema",
        "ops",
        "--database-url-file",
        str(unreachable_url_file(tmp_path)),
        *more,
    )
    assert run.code == migrate.EXIT_REFUSED and "not a valid role name" in run.err


def test_ops_unreachable_database_exits_1_without_detail(tmp_path):
    run = main(
        "status", "--schema", "ops", "--database-url-file", str(unreachable_url_file(tmp_path))
    )
    assert run.code == migrate.EXIT_FAILED
    assert run.err.startswith("cannot connect to the database (SQLSTATE")
    assert "127.0.0.1" not in run.err and "phi_test_none" not in run.err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["status", "--schema", "bogus"], "invalid choice"),
        (["status", "--schema", "research", "--expect-class", "real"], "not a class of schema"),
        (["status", "--expect-class", "research"], "not a class of schema health"),
        (["apply", "--initialize-class", "research"], "not a class of schema health"),
        (
            ["apply", "--schema", "research", "--initialize-class", "real"],
            "not a class of schema research",
        ),
        (["status", "--schema", "research"], "--schema research needs --database-url-file"),
        (
            ["verify", "--schema", "research", "--home", "unused"],
            "--schema research needs --database-url-file",
        ),
    ],
)
def test_schema_usage_errors_exit_4_before_connecting(argv, message):
    run = main(*argv)
    assert run.code == migrate.EXIT_REFUSED
    assert run.err.startswith("refused:") and message in run.err
    assert run.out == ""


def test_research_takes_no_store_key(tmp_path):
    key = tmp_path / "store-key"
    key.write_bytes(os.urandom(32))
    run = main(
        "apply",
        "--schema",
        "research",
        "--database-url-file",
        str(unreachable_url_file(tmp_path)),
        "--initialize-class",
        "research",
        "--store-key-file",
        str(key),
    )
    assert run.code == migrate.EXIT_REFUSED
    assert "--store-key-file is not used with --schema research" in run.err


def test_research_app_roles_are_validated(tmp_path):
    run = main(
        "status",
        "--schema",
        "research",
        "--database-url-file",
        str(unreachable_url_file(tmp_path)),
        "--app-role",
        "Bad-Role",
    )
    assert run.code == migrate.EXIT_REFUSED and "not a valid role name" in run.err


def test_api_refuses_a_key_check_that_does_not_fit_the_schema():
    conn = SimpleNamespace(autocommit=True)  # refused before any database call
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(
            conn,
            "unused",
            schema="research",
            initialize=migrate.InitializeIdentity("research", lambda _: b"x"),
        )
    assert excinfo.value.code == migrate.EXIT_REFUSED
    assert "research identity row takes no store key check" in excinfo.value.lines[0]
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(
            conn, "unused", expect_class="test", initialize=migrate.InitializeIdentity("test")
        )
    assert "health identity row needs a store key check" in excinfo.value.lines[0]
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(conn, "unused", schema="nope")
    assert excinfo.value.code == migrate.EXIT_REFUSED
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply(conn, "unused", schema="research", expect_class="real")
    assert "not a class of schema research" in excinfo.value.lines[0]


def test_help_lists_the_schema_option(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "src.api.localdb.migrate", "apply", "--help"],
        cwd=REPO_ROOT,
        env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
    # CONT-03 adds ops to the choices (this assertion pinned "{health,research}" before).
    help_text = " ".join(result.stdout.split())
    assert "--schema {health,research,ops}" in help_text
    assert "--expect-class {real,research,test}" in help_text
    assert "ops phi_ops_migrator" in help_text
    assert "phi_ops_receiver; repeatable for research and ops" in help_text


# --------------------------------------------------------------------------- PostgreSQL


@dataclass(frozen=True)
class ResearchRoles:
    passwords: dict[str, str]


@pytest.fixture(scope="session")
def research_roles(postgres_server):
    """The three research login roles (RESEARCH_LAYER.md section 4), as postgres_roles does."""
    passwords = {role: secrets.token_urlsafe(24) for role in RESEARCH_ROLES}
    created: list[str] = []
    with postgres_server.connect(autocommit=True) as conn:
        for role, password in passwords.items():
            exists = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
            ).fetchone()[0]
            conn.execute(
                sql.SQL(
                    "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                    "NOBYPASSRLS PASSWORD {}"
                ).format(
                    sql.SQL("ALTER" if exists else "CREATE"),
                    sql.Identifier(role),
                    sql.Literal(password),
                )
            )
            if not exists:
                created.append(role)
    try:
        yield ResearchRoles(passwords)
    finally:
        if created and postgres_server.container_id is None:
            with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
                for role in reversed(created):
                    c.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@dataclass
class Target:
    database: object
    url_files: dict[str, Path]
    passwords: dict[str, str]

    def connect(self, role: str, **kwargs) -> psycopg.Connection:
        kwargs.setdefault("autocommit", True)
        conninfo = make_conninfo(self.database.conninfo, user=role, password=self.passwords[role])
        return psycopg.connect(conninfo, connect_timeout=10, **kwargs)

    def admin(self) -> psycopg.Connection:
        return self.database.connect(autocommit=True)

    def run(self, command: str, directory: Path, *more: str, role="phi_research_migrator"):
        return main(
            command,
            "--schema",
            "research",
            "--database-url-file",
            str(self.url_files[role]),
            "--migrations-dir",
            str(directory),
            *more,
        )

    def scalar(self, query: str, *params):
        with self.admin() as conn:
            return conn.execute(query, params).fetchone()[0]

    def has_schema(self, name: str) -> bool:
        return self.scalar("SELECT to_regnamespace(%s) IS NOT NULL", name)

    def versions(self) -> list[int]:
        if not self.scalar("SELECT to_regclass('research.schema_migrations') IS NOT NULL"):
            return []
        with self.admin() as conn:
            return [
                row[0]
                for row in conn.execute("SELECT version FROM research.schema_migrations ORDER BY 1")
            ]


@pytest.fixture
def target(postgres_server, postgres_database, postgres_roles, research_roles, tmp_path):
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO phi_research_migrator").format(
                sql.Identifier(postgres_database.name)
            )
        )
    passwords = {**research_roles.passwords, **postgres_roles.passwords}
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    url_files = {}
    for role, password in passwords.items():
        path = secrets_dir / f"{role}-url"
        path.write_text(make_conninfo(postgres_database.conninfo, user=role, password=password))
        url_files[role] = path
    return Target(postgres_database, url_files, passwords)


def privileges(conn: psycopg.Connection, role: str, table: str) -> set[str]:
    names = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    return {
        name
        for name in names
        if conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, name)).fetchone()[0]
    }


@postgres
def test_first_research_apply_writes_research_tables_only(target, tmp_path):
    directory = research_dir(tmp_path)
    pending = target.run("status", directory)
    assert pending.code == migrate.EXIT_PENDING
    assert "pending 0001_foundation" in pending.out and "pending 0002_source" in pending.out
    assert target.run("verify", directory).code == migrate.EXIT_PENDING

    run = target.run("apply", directory, "--initialize-class", "research")
    assert run.code == migrate.EXIT_OK, run.err
    assert "applied 0002_source" in run.out and "schema at 0002" in run.out
    assert not target.has_schema("health")
    with target.admin() as conn:
        rows = conn.execute(
            "SELECT version, name, checksum, applied_by FROM research.schema_migrations"
            " ORDER BY version"
        ).fetchall()
        owner = conn.execute(
            "SELECT tableowner FROM pg_tables"
            " WHERE schemaname = 'research' AND tablename = 'schema_migrations'"
        ).fetchone()[0]
        identity = conn.execute("SELECT instance_id, data_class FROM research.store_identity")
        identity = identity.fetchall()
        granted = {
            role: privileges(conn, role, "research.schema_migrations")
            for role in RESEARCH_ROLES[1:]
        }
        public_acl = conn.execute(
            "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a"
            " WHERE c.oid = 'research.schema_migrations'::regclass AND a.grantee = 0"
        ).fetchone()[0]
    files = migrate.load_migrations(directory)
    assert [(r[0], r[1], bytes(r[2]), r[3]) for r in rows] == [
        (m.version, m.name, m.checksum, "phi_research_migrator") for m in files
    ]
    assert owner == "phi_research_migrator"
    ((instance_id, data_class),) = identity
    assert data_class == "research" and instance_id is not None
    assert granted == {"phi_research_job": {"SELECT"}, "phi_research_ui": {"SELECT"}}
    assert public_acl == 0

    status = target.run("status", directory)
    assert status.code == migrate.EXIT_OK and "schema current at 0002" in status.out
    verify = target.run("verify", directory)
    assert verify.code == migrate.EXIT_OK and verify.out.strip() == "verify: current"
    again = target.run("apply", directory, "--initialize-class", "research")
    assert again.code == migrate.EXIT_REFUSED and "identity row already exists" in again.err


@postgres
def test_research_readers_verify_read_only(target, tmp_path):
    directory = research_dir(tmp_path)
    assert target.run("apply", directory, "--initialize-class", "research").code == 0
    for role in ("phi_research_job", "phi_research_ui"):
        with target.connect(role, options="-c default_transaction_read_only=on") as conn:
            code = migrate.verify(conn, directory, schema="research")
            assert code == migrate.EXIT_OK, role
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                conn.execute(
                    "INSERT INTO research.schema_migrations (version, name, checksum,"
                    " execution_ms) VALUES (99, 'x', '\\x00', 0)"
                )
    with (
        target.connect("phi_research_job") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute(
            "INSERT INTO research.schema_migrations (version, name, checksum, execution_ms)"
            " VALUES (99, 'x', '\\x00', 0)"
        )


@postgres
def test_first_research_apply_needs_initialize_class(target, tmp_path):
    run = target.run("apply", research_dir(tmp_path))
    assert run.code == migrate.EXIT_REFUSED
    assert "--initialize-class research or --initialize-class test" in run.err
    assert not target.has_schema("research")


@postgres
@pytest.mark.parametrize("role", ["phi_migrator", "phi_research_job"])
def test_research_apply_refuses_any_role_but_the_research_migrator(target, tmp_path, role):
    run = target.run("apply", research_dir(tmp_path), "--initialize-class", "research", role=role)
    assert run.code == migrate.EXIT_REFUSED
    assert "must connect as phi_research_migrator" in run.err
    assert not target.has_schema("research")


@postgres
def test_research_class_guard(target, tmp_path):
    directory = research_dir(tmp_path)
    run = target.run("apply", directory, "--initialize-class", "test", "--expect-class", "test")
    assert run.code == migrate.EXIT_OK, run.err
    for command in ("status", "verify"):
        assert target.run(command, directory).code == migrate.EXIT_REFUSED, command
        assert target.run(command, directory, "--expect-class", "test").code == 0, command
    mismatch = target.run("apply", directory, "--initialize-class", "test")
    assert mismatch.code == migrate.EXIT_REFUSED and "on a 'research' target" in mismatch.err


@postgres
def test_research_never_migrates_the_health_store(target, postgres_server, tmp_path):
    # A health store in this database (built by the health runner as phi_migrator).
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO phi_migrator").format(
                sql.Identifier(target.database.name)
            )
        )
    key = tmp_path / "store-key"
    key.write_bytes(os.urandom(32))  # synthetic
    health_files = health_dir(tmp_path)
    health = main(
        "apply",
        "--database-url-file",
        str(target.url_files["phi_migrator"]),
        "--migrations-dir",
        str(health_files),
        "--expect-class",
        "test",
        "--initialize-class",
        "test",
        "--store-key-file",
        str(key),
    )
    assert health.code == migrate.EXIT_OK, health.err
    with postgres_server.connect(autocommit=True) as conn:  # let the research migrator in
        conn.execute(
            sql.SQL("GRANT CREATE ON DATABASE {} TO phi_research_migrator").format(
                sql.Identifier(target.database.name)
            )
        )
    directory = research_dir(tmp_path)
    for command, more in (
        ("status", ()),
        ("verify", ()),
        ("apply", ("--initialize-class", "research")),
        ("apply", ("--initialize-class", "research", "--dry-run")),
    ):
        run = target.run(command, directory, *more)
        assert run.code == migrate.EXIT_REFUSED, (command, more)
        if command == "verify":
            assert "holds another store" in run.err
        else:
            assert "holds the health store" in run.err
    assert not target.has_schema("research")
    with target.connect("phi_research_migrator") as conn:
        assert migrate.verify(conn, directory, schema="research") == migrate.EXIT_REFUSED
    # The health store is untouched and still current.
    with target.connect("phi_app") as conn:
        assert migrate.verify(conn, health_files, expect_class="test") == 0


@postgres
def test_health_runner_ignores_the_research_schema(target, tmp_path):
    directory = research_dir(tmp_path)
    assert target.run("apply", directory, "--initialize-class", "research").code == 0
    with target.connect("phi_research_migrator") as conn:
        state = migrate.read_state(conn)
        assert state.applied == {} and state.identity_classes == ()
        assert migrate.verify(conn, health_dir(tmp_path)) == migrate.EXIT_PENDING
        research = migrate.read_state(conn, schema="research")
        assert sorted(research.applied) == [1, 2] and research.identity_classes == ("research",)
        assert not research.foreign_store


@postgres
def test_research_drift_and_gap_are_detected(target, tmp_path):
    directory = research_dir(tmp_path)
    assert target.run("apply", directory, "--initialize-class", "research").code == 0
    with (directory / "0002_source.sql").open("a", encoding="utf-8") as handle:
        handle.write("-- edited after merge\n")
    (directory / "0003_more.sql").write_text("CREATE TABLE research.more (id integer);\n")
    status = target.run("status", directory)
    assert status.code == migrate.EXIT_DRIFT
    assert "drift: 0002_source differs from the applied file" in status.err
    assert target.run("verify", directory).code == migrate.EXIT_DRIFT
    run = target.run("apply", directory, "--no-backup")
    assert run.code == migrate.EXIT_DRIFT and "nothing was changed" in run.err
    assert target.versions() == [1, 2]


@postgres
def test_research_later_apply_needs_a_backup_then_records_in_research(target, tmp_path):
    directory = research_dir(tmp_path)
    assert (
        target.run("apply", directory, "--initialize-class", "research", "--target", "1").code == 0
    )
    assert target.versions() == [1]
    refused = target.run("apply", directory)
    assert refused.code == migrate.EXIT_REFUSED and "--no-backup" in refused.err
    rehearsal = target.run("apply", directory, "--dry-run")
    assert rehearsal.code == migrate.EXIT_OK and "rehearsed 0002_source" in rehearsal.out
    assert target.versions() == [1]
    run = target.run("apply", directory, "--no-backup")
    assert run.code == migrate.EXIT_OK, run.err
    assert target.versions() == [1, 2]
    assert not target.has_schema("health")


@postgres
def test_research_app_role_option_replaces_the_reader_list(target, tmp_path):
    directory = research_dir(tmp_path)
    run = target.run(
        "apply", directory, "--initialize-class", "research", "--app-role", "phi_research_ui"
    )
    assert run.code == migrate.EXIT_OK, run.err
    with target.admin() as conn:
        assert privileges(conn, "phi_research_ui", "research.schema_migrations") == {"SELECT"}
        assert privileges(conn, "phi_research_job", "research.schema_migrations") == set()


@postgres
def test_research_identity_table_must_come_from_0001(target, tmp_path):
    directory = tmp_path / "no-identity"
    directory.mkdir()
    (directory / "0001_foundation.sql").write_text("CREATE SCHEMA research;\n")
    run = target.run("apply", directory, "--initialize-class", "research")
    assert run.code == migrate.EXIT_REFUSED
    assert "did not create the identity table" in run.err
    assert "schema remains at 0000" in run.err
    assert not target.has_schema("research")


@postgres
def test_research_and_health_locks_are_independent(target, tmp_path):
    directory = research_dir(tmp_path)
    with target.connect("phi_research_migrator") as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.ADVISORY_LOCK_KEY,))
        with target.connect("phi_research_migrator") as conn:
            code = migrate.apply(
                conn,
                directory,
                schema="research",
                initialize=migrate.InitializeIdentity("research"),
                lock_timeout_s=1,
            )
        assert code == migrate.EXIT_OK
        (directory / "0003_more.sql").write_text("CREATE TABLE research.more (id integer);\n")
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.RESEARCH_ADVISORY_LOCK_KEY,))
        with (
            target.connect("phi_research_migrator") as conn,
            pytest.raises(migrate.MigrationError) as excinfo,
        ):
            migrate.apply(conn, directory, schema="research", no_backup=True, lock_timeout_s=1)
    assert excinfo.value.code == migrate.EXIT_FAILED
    assert "SQLSTATE 55P03" in excinfo.value.lines[0]
    assert target.versions() == [1, 2]


# --------------------------------------------------------------------------- PostgreSQL: ops


@pytest.fixture(scope="module")
def ops_roles(postgres_server):
    """The five ``phi_ops_*`` login roles with passwords for this module.

    Roles are cluster-wide and ``tests/integration/platform`` keeps its own session passwords
    for them, so the stored verifiers of roles that already exist are put back at the end.
    """
    names = (OPS_MIGRATOR, *OPS_READERS)
    passwords = {role: ops_roles_module.new_password() for role in names}
    saved: dict[str, str | None] = {}
    created: list[str] = []
    with postgres_server.connect(autocommit=True) as conn:
        for role in names:
            row = conn.execute(
                "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
            ).fetchone()
            if row is None:
                created.append(role)
            else:
                saved[role] = row[0]
            conn.execute(
                sql.SQL(
                    "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                    "NOBYPASSRLS PASSWORD {}"
                ).format(
                    sql.SQL("CREATE" if row is None else "ALTER"),
                    sql.Identifier(role),
                    sql.Literal(ops_roles_module.scram_verifier(passwords[role])),
                )
            )
    try:
        yield passwords
    finally:
        with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
            for role, verifier in saved.items():
                c.execute(
                    sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(verifier)
                    )
                )
            if created and postgres_server.container_id is None:
                for role in reversed(created):
                    c.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@dataclass
class OpsTarget(Target):
    def run(self, command: str, *more: str, role: str = OPS_MIGRATOR, directory=OPS_MIGRATIONS):
        return main(
            command,
            "--schema",
            "ops",
            "--database-url-file",
            str(self.url_files[role]),
            "--migrations-dir",
            str(directory),
            *more,
        )

    def versions(self) -> list[int]:
        if not self.scalar("SELECT to_regclass('ops.schema_migrations') IS NOT NULL"):
            return []
        with self.admin() as conn:
            return [
                row[0]
                for row in conn.execute("SELECT version FROM ops.schema_migrations ORDER BY 1")
            ]


@pytest.fixture
def ops_target(
    postgres_server, postgres_database, postgres_roles, research_roles, ops_roles, tmp_path
):
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(postgres_database.name), sql.Identifier(OPS_MIGRATOR)
            )
        )
    passwords = {**research_roles.passwords, **postgres_roles.passwords, **ops_roles}
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    url_files = {}
    for role, password in passwords.items():
        path = secrets_dir / f"{role}-url"
        path.write_text(make_conninfo(postgres_database.conninfo, user=role, password=password))
        url_files[role] = path
    return OpsTarget(postgres_database, url_files, passwords)


def ops_files() -> list[migrate.Migration]:
    return migrate.load_migrations(OPS_MIGRATIONS)


@postgres
def test_first_ops_apply_writes_the_ops_store_only(ops_target):
    files = ops_files()
    head = f"{files[-1].version:04d}"
    pending = ops_target.run("status", "--expect-class", "test")
    assert pending.code == migrate.EXIT_PENDING, pending.err
    assert all(f"pending {m.label}" in pending.out for m in files)
    assert ops_target.run("verify", "--expect-class", "test").code == migrate.EXIT_PENDING

    run = ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test")
    assert run.code == migrate.EXIT_OK, run.err
    assert run.out.splitlines()[-1] == f"schema at {head}"
    assert not ops_target.has_schema("health") and not ops_target.has_schema("research")
    with ops_target.admin() as conn:
        rows = conn.execute(
            "SELECT version, name, checksum, applied_by FROM ops.schema_migrations ORDER BY version"
        ).fetchall()
        owner = conn.execute(
            "SELECT tableowner FROM pg_tables"
            " WHERE schemaname = 'ops' AND tablename = 'schema_migrations'"
        ).fetchone()[0]
        identity = conn.execute("SELECT instance_id, data_class FROM ops.store_identity")
        identity = identity.fetchall()
        granted = {role: privileges(conn, role, "ops.schema_migrations") for role in OPS_READERS}
        others = {
            role: privileges(conn, role, "ops.schema_migrations")
            for role in ("phi_app", "phi_migrator", *RESEARCH_ROLES)
        }
        public_acl = conn.execute(
            "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a"
            " WHERE c.oid = 'ops.schema_migrations'::regclass AND a.grantee = 0"
        ).fetchone()[0]
    assert [(r[0], r[1], bytes(r[2]), r[3]) for r in rows] == [
        (m.version, m.name, m.checksum, OPS_MIGRATOR) for m in files
    ]
    assert owner == OPS_MIGRATOR
    ((instance_id, data_class),) = identity
    assert data_class == "test" and instance_id is not None
    assert granted == {role: {"SELECT"} for role in OPS_READERS}
    assert others == {role: set() for role in others}
    assert public_acl == 0

    status = ops_target.run("status", "--expect-class", "test")
    assert status.code == migrate.EXIT_OK and f"schema current at {head}" in status.out
    verify = ops_target.run("verify", "--expect-class", "test")
    assert verify.code == migrate.EXIT_OK and verify.out.strip() == "verify: current"
    # Default class is real: a test store is refused without --expect-class test.
    for command in ("status", "verify"):
        refused = ops_target.run(command)
        assert refused.code == migrate.EXIT_REFUSED, command
    again = ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test")
    assert again.code == migrate.EXIT_REFUSED and "identity row already exists" in again.err


@postgres
def test_ops_real_class_is_the_default(ops_target):
    run = ops_target.run("apply", "--initialize-class", "real")
    assert run.code == migrate.EXIT_OK, run.err
    assert ops_target.scalar("SELECT data_class FROM ops.store_identity") == "real"
    assert ops_target.run("verify").code == migrate.EXIT_OK
    assert ops_target.run("verify", "--expect-class", "test").code == migrate.EXIT_REFUSED
    mismatch = ops_target.run("apply", "--initialize-class", "test")
    assert mismatch.code == migrate.EXIT_REFUSED and "on a 'real' target" in mismatch.err


@postgres
def test_ops_first_apply_needs_initialize_class(ops_target):
    run = ops_target.run("apply", "--expect-class", "test")
    assert run.code == migrate.EXIT_REFUSED
    assert "--initialize-class real or --initialize-class test" in run.err
    assert not ops_target.has_schema("ops")


@postgres
def test_ops_readers_verify_and_cannot_write_the_tracking_table(ops_target):
    assert ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test").code == 0
    for role in OPS_READERS:
        run = ops_target.run("verify", "--expect-class", "test", role=role)
        assert run.code == migrate.EXIT_OK, (role, run.err)
        with (
            ops_target.connect(role) as conn,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            conn.execute(
                "INSERT INTO ops.schema_migrations (version, name, checksum, execution_ms)"
                " VALUES (99, 'x', '\\x00', 0)"
            )


@postgres
@pytest.mark.parametrize(
    "role", ["phi_migrator", "phi_research_migrator", "phi_ops_dashboard", "phi_ops_health"]
)
def test_ops_apply_refuses_any_role_but_the_ops_migrator(ops_target, role):
    run = ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test", role=role)
    assert run.code == migrate.EXIT_REFUSED
    assert "must connect as phi_ops_migrator" in run.err
    assert not ops_target.has_schema("ops")


@postgres
@pytest.mark.parametrize("store", ["health", "research"])
def test_ops_never_migrates_another_store(ops_target, store):
    with ops_target.admin() as conn:  # a stand-in for the other store's schema
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(store)))
    for command, more in (
        ("status", ()),
        ("verify", ()),
        ("apply", ("--initialize-class", "test")),
        ("apply", ("--initialize-class", "test", "--dry-run")),
    ):
        run = ops_target.run(command, "--expect-class", "test", *more)
        assert run.code == migrate.EXIT_REFUSED, (command, more)
        if command == "verify":
            assert "holds another store" in run.err
        else:
            assert (
                "this database holds another store; ops migrations need their own database"
                in run.err
            )
    assert not ops_target.has_schema("ops")
    with ops_target.connect(OPS_MIGRATOR) as conn:
        assert migrate.read_state(conn, schema="ops").foreign_store
        assert migrate.verify(conn, schema="ops", expect_class="test") == migrate.EXIT_REFUSED


@postgres
def test_health_and_research_runners_ignore_the_ops_schema(ops_target, tmp_path):
    assert ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test").code == 0
    with ops_target.connect(OPS_MIGRATOR) as conn:
        health = migrate.read_state(conn)
        assert health.applied == {} and health.identity_classes == ()
        research = migrate.read_state(conn, schema="research")
        assert research.applied == {} and research.identity_classes == ()
        assert not research.foreign_store  # unchanged: research only looks for health
        ops = migrate.read_state(conn, schema="ops")
        assert sorted(ops.applied) == [m.version for m in ops_files()]
        assert ops.identity_classes == ("test",) and not ops.foreign_store


@postgres
def test_ops_later_apply_needs_a_backup_and_dry_run_rolls_back(ops_target):
    files = ops_files()
    first = ops_target.run(
        "apply", "--expect-class", "test", "--initialize-class", "test", "--target", "1"
    )
    assert first.code == migrate.EXIT_OK, first.err
    assert ops_target.versions() == [1]
    refused = ops_target.run("apply", "--expect-class", "test")
    assert refused.code == migrate.EXIT_REFUSED and "--no-backup" in refused.err
    rehearsal = ops_target.run("apply", "--expect-class", "test", "--dry-run")
    assert rehearsal.code == migrate.EXIT_OK, rehearsal.err
    assert all(f"rehearsed {m.label}" in rehearsal.out for m in files[1:])
    assert ops_target.versions() == [1]
    run = ops_target.run("apply", "--expect-class", "test", "--no-backup")
    assert run.code == migrate.EXIT_OK, run.err
    assert ops_target.versions() == [m.version for m in files]


@postgres
def test_ops_drift_is_detected(ops_target, tmp_path):
    directory = tmp_path / "ops-migrations"
    shutil.copytree(OPS_MIGRATIONS, directory)
    assert ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test").code == 0
    last = max(directory.glob("*.sql"))
    with last.open("a", encoding="utf-8") as handle:
        handle.write("-- edited after merge\n")
    status = ops_target.run("status", "--expect-class", "test", directory=directory)
    assert status.code == migrate.EXIT_DRIFT
    assert f"drift: {last.stem} differs from the applied file" in status.err
    run = ops_target.run("apply", "--expect-class", "test", "--no-backup", directory=directory)
    assert run.code == migrate.EXIT_DRIFT and "nothing was changed" in run.err


@postgres
def test_ops_app_role_option_replaces_the_reader_list(ops_target):
    chosen = ("phi_ops_dashboard", "phi_ops_health")
    more = [item for role in chosen for item in ("--app-role", role)]
    run = ops_target.run("apply", "--expect-class", "test", "--initialize-class", "test", *more)
    assert run.code == migrate.EXIT_OK, run.err
    with ops_target.admin() as conn:
        granted = {role: privileges(conn, role, "ops.schema_migrations") for role in OPS_READERS}
    assert granted == {
        "phi_ops_dashboard": {"SELECT"},
        "phi_ops_research": set(),
        "phi_ops_health": {"SELECT"},
        "phi_ops_receiver": set(),
    }


@postgres
def test_ops_lock_is_independent_of_health_and_research(ops_target):
    with ops_target.connect(OPS_MIGRATOR) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.ADVISORY_LOCK_KEY,))
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.RESEARCH_ADVISORY_LOCK_KEY,))
        with ops_target.connect(OPS_MIGRATOR) as conn:
            code = migrate.apply(
                conn,
                schema="ops",
                expect_class="test",
                initialize=migrate.InitializeIdentity("test"),
                target=1,
                lock_timeout_s=1,
            )
        assert code == migrate.EXIT_OK
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.OPS_ADVISORY_LOCK_KEY,))
        with (
            ops_target.connect(OPS_MIGRATOR) as conn,
            pytest.raises(migrate.MigrationError) as excinfo,
        ):
            migrate.apply(conn, schema="ops", expect_class="test", no_backup=True, lock_timeout_s=1)
    assert excinfo.value.code == migrate.EXIT_FAILED
    assert "SQLSTATE 55P03" in excinfo.value.lines[0]
    assert ops_target.versions() == [1]
