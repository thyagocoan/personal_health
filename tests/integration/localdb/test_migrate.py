"""Acceptance tests for the migration runner ``src/api/localdb/migrate.py`` (STORAGE-03).

Criteria: docs/architecture/LOCAL_STORAGE.md section 3.2 (lock, schema_migrations as
phi_migrator, LF checksums, drift and gap, one transaction per file, failed file, dry run by
rollback, exit codes, output limited to versions and SQLSTATEs) and section 9.1 L2, L3 and M1.

Docker-free cases run with a plain ``pytest``; the others need ``--postgres``. Migration files
are the synthetic fixtures in ``migration_fixtures/``, copied into ``tmp_path`` per test.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api.localdb import migrate

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
FIXTURES = HERE / "migration_fixtures"
BASE_FILES = ("0001_foundation.sql", "0002_items.sql", "0003_item_tags.sql")
CANARY = "canary-"
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- helpers


def migrations_dir(tmp_path: Path, *extra: str, name: str = "migrations") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    for file_name in BASE_FILES:
        shutil.copyfile(FIXTURES / "base" / file_name, directory / file_name)
    for file_name in extra:
        shutil.copyfile(FIXTURES / "extra" / file_name, directory / file_name)
    return directory


def write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_bytes(text.encode("utf-8"))
    return path


@dataclass
class Run:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err


def assert_safe_output(run: Run) -> None:
    lowered = run.text.lower()
    assert CANARY not in lowered
    for leak in ("traceback", "detail", "violates", "failing row", "insert into", "password"):
        assert leak not in lowered, leak


@dataclass
class Target:
    server: object
    database: object
    roles: object
    url_file: Path
    app_url_file: Path
    superuser_url_file: Path
    key_file: Path
    store_key: bytes

    def migrator(self, **kwargs) -> psycopg.Connection:
        conninfo = self.roles.conninfo(self.database, self.roles.migrator)
        kwargs.setdefault("autocommit", True)
        return psycopg.connect(conninfo, connect_timeout=10, **kwargs)

    def app(self, **kwargs) -> psycopg.Connection:
        conninfo = self.roles.conninfo(self.database, self.roles.app)
        kwargs.setdefault("autocommit", True)
        return psycopg.connect(conninfo, connect_timeout=10, **kwargs)

    def admin(self) -> psycopg.Connection:
        return self.database.connect(autocommit=True)

    def run(self, command: str, directory: Path, *more: str, expect: str = "test", url=None):
        argv = [
            command,
            "--database-url-file",
            str(url or self.url_file),
            "--migrations-dir",
            str(directory),
            "--expect-class",
            expect,
            *more,
        ]
        out, err = io.StringIO(), io.StringIO()
        code = migrate.main(argv, out=out, err=err)
        return Run(code, out.getvalue(), err.getvalue())

    def initialise(self, directory: Path, *more: str, url=None) -> Run:
        return self.run(
            "apply",
            directory,
            "--initialize-class",
            "test",
            "--store-key-file",
            str(self.key_file),
            *more,
            url=url,
        )

    def versions(self) -> list[int]:
        with self.admin() as conn:
            if not self.exists(conn, "health.schema_migrations"):
                return []
            return [
                row[0]
                for row in conn.execute("SELECT version FROM health.schema_migrations ORDER BY 1")
            ]

    @staticmethod
    def exists(conn: psycopg.Connection, name: str) -> bool:
        return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]

    def has(self, name: str) -> bool:
        with self.admin() as conn:
            return self.exists(conn, name)

    def has_schema(self) -> bool:
        with self.admin() as conn:
            return conn.execute("SELECT to_regnamespace('health') IS NOT NULL").fetchone()[0]


@pytest.fixture
def target(postgres_server, postgres_database, postgres_roles, tmp_path) -> Target:
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(postgres_database.name), sql.Identifier(postgres_roles.migrator)
            )
        )
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    url_file = secrets_dir / "migrator-url"
    url_file.write_text(postgres_roles.conninfo(postgres_database, postgres_roles.migrator))
    app_url_file = secrets_dir / "app-url"
    app_url_file.write_text(postgres_roles.conninfo(postgres_database, postgres_roles.app))
    superuser_url_file = secrets_dir / "superuser-url"
    superuser_url_file.write_text(postgres_database.conninfo)
    store_key = os.urandom(32)  # synthetic
    key_file = secrets_dir / "store-key"
    key_file.write_bytes(store_key)
    return Target(
        postgres_server,
        postgres_database,
        postgres_roles,
        url_file,
        app_url_file,
        superuser_url_file,
        key_file,
        store_key,
    )


# --------------------------------------------------------------------------- Docker-free


def test_checksum_is_sha256_of_the_lf_normalised_file(tmp_path):
    lf = migrations_dir(tmp_path, name="lf")
    crlf = migrations_dir(tmp_path, name="crlf")
    for path in crlf.iterdir():
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert b"\r\n" in (crlf / BASE_FILES[1]).read_bytes()
    lf_set, crlf_set = migrate.load_migrations(lf), migrate.load_migrations(crlf)
    assert [m.checksum for m in lf_set] == [m.checksum for m in crlf_set]
    expected = hashlib.sha256((lf / BASE_FILES[1]).read_bytes()).digest()
    assert lf_set[1].checksum == expected
    assert [(m.version, m.name, m.transactional) for m in lf_set] == [
        (1, "foundation", True),
        (2, "items", True),
        (3, "item_tags", True),
    ]


def test_split_statements_follows_quotes_comments_and_bodies():
    text = (
        "-- phi:no-transaction\n"
        "/* outer /* nested ; */ still comment ; */\n"
        "CREATE TABLE t (a text DEFAULT 'x;y', \"b;c\" text DEFAULT E'it\\'s;');\n"
        "CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $fn$ BEGIN COMMIT; END; $fn$;\n"
        "CREATE FUNCTION g(x int) RETURNS int LANGUAGE sql BEGIN ATOMIC "
        "SELECT CASE WHEN x > 0 THEN 1 ELSE 0 END; SELECT 2; END;\n"
        "SELECT $$;$$, 1 -- trailing ; comment\n"
        ";\n-- only a comment;\n"
    )
    statements = migrate.split_statements(text)
    assert [first for first, _ in statements] == ["create", "create", "create", "select"]
    assert statements[2][1].endswith("SELECT 2; END")
    with pytest.raises(ValueError):
        migrate.split_statements("SELECT 'open")
    with pytest.raises(ValueError):
        migrate.split_statements("SELECT $q$ open")


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"0001-foundation.sql": "SELECT 1;"}, "file name"),
        ({"1_foundation.sql": "SELECT 1;"}, "file name"),
        ({"0000_zero.sql": "SELECT 1;"}, "file name"),
        ({"0001_Foundation.sql": "SELECT 1;"}, "file name"),
        ({"0001_a.sql": "SELECT 1;", "0001_b.sql": "SELECT 1;"}, "two files"),
        ({"0001_a.sql": "SELECT 1;", "0003_c.sql": "SELECT 1;"}, "0002 is missing"),
        ({"0002_b.sql": "SELECT 1;"}, "0001 is missing"),
        ({"0001_a.sql": "-- nothing here\n"}, "no statement"),
        ({"0001_a.sql": "SELECT 1;\nCOMMIT;"}, "transaction control (COMMIT)"),
        ({"0001_a.sql": "begin;\nSELECT 1;"}, "transaction control (BEGIN)"),
        ({"0001_a.sql": "START TRANSACTION;"}, "transaction control (START)"),
        ({"0001_a.sql": "SAVEPOINT s; SELECT 1;"}, "transaction control (SAVEPOINT)"),
        ({"0001_a.sql": "SELECT 1; END;"}, "transaction control (END)"),
        ({"0001_a.sql": "PREPARE TRANSACTION 'x';"}, "transaction control (PREPARE)"),
        ({"0001_a.sql": "-- phi:no-transaction\nSELECT 1;"}, "must run in a transaction"),
        ({"0001_a.sql": "SELECT 'unterminated;"}, "unterminated"),
        ({"0001_a.sql": "\ufeffSELECT 1;"}, "byte-order mark"),
    ],
)
def test_invalid_file_sets_are_refused_as_drift(tmp_path, files, message):
    for name, text in files.items():
        write(tmp_path, name, text)
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.load_migrations(tmp_path)
    assert excinfo.value.code == migrate.EXIT_DRIFT
    assert message in " ".join(excinfo.value.lines)


def test_non_utf8_file_and_missing_directory(tmp_path):
    (tmp_path / "0001_a.sql").write_bytes(b"SELECT '\xff';")
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.load_migrations(tmp_path)
    assert excinfo.value.code == migrate.EXIT_DRIFT
    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.load_migrations(tmp_path / "absent")
    assert excinfo.value.code == migrate.EXIT_REFUSED


def test_other_files_are_ignored_and_bodies_may_hold_transaction_words(tmp_path):
    write(tmp_path, "README.md", "not a migration")
    write(
        tmp_path,
        "0001_a.sql",
        "-- COMMIT; in a comment\nSELECT 'ROLLBACK;';\n"
        "DO $$ BEGIN PERFORM 1; END $$;\n"
        "CREATE PROCEDURE p() LANGUAGE plpgsql AS $p$ BEGIN COMMIT; END $p$;\n",
    )
    (migration,) = migrate.load_migrations(tmp_path)
    assert len(migration.statements) == 3


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["drop"],
        ["apply", "--initialize-class", "production"],
        ["status", "--home", "x", "--database-url-file", "y"],
        ["apply", "--target", "two"],
        ["status", "--expect-class", "prod"],
    ],
)
def test_usage_errors_exit_4_without_touching_anything(argv):
    out, err = io.StringIO(), io.StringIO()
    assert migrate.main(argv, out=out, err=err) == migrate.EXIT_REFUSED
    assert err.getvalue().startswith("refused:")


def test_profile_target_without_storage_json_is_refused(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = migrate.main(["status", "--home", str(tmp_path)], out=out, err=err)
    assert code == migrate.EXIT_REFUSED
    assert "storage.json" in err.getvalue()


def test_role_options_need_a_database_url_file(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = migrate.main(
        ["status", "--home", str(tmp_path), "--migrator-role", "postgres"], out=out, err=err
    )
    assert code == migrate.EXIT_REFUSED


def test_key_check_round_trip():
    from api.localdb import identity

    assert migrate.make_key_check is identity.make_key_check
    assert migrate.key_check_matches is identity.key_check_matches
    key, instance_id = os.urandom(32), uuid.uuid4()
    value = migrate.make_key_check(key, instance_id)
    assert migrate.key_check_matches(key, instance_id, value)
    assert not migrate.key_check_matches(os.urandom(32), instance_id, value)
    assert not migrate.key_check_matches(key, uuid.uuid4(), value)
    assert value != migrate.make_key_check(key, instance_id)  # fresh nonce


def test_module_runs_with_dash_m_from_the_checkout(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "src.api.localdb.migrate", "--help"],
        cwd=REPO_ROOT,
        env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
    assert "status" in result.stdout and "apply" in result.stdout


# --------------------------------------------------------------------------- PostgreSQL


@postgres
def test_status_and_verify_on_an_empty_database_change_nothing(target, tmp_path):
    directory = migrations_dir(tmp_path)
    run = target.run("status", directory)
    assert run.code == migrate.EXIT_PENDING
    assert "pending 0001_foundation" in run.out and "pending 0003_item_tags" in run.out
    assert target.run("verify", directory).code == migrate.EXIT_PENDING
    assert not target.has_schema()


@postgres
@pytest.mark.parametrize(
    "setup",
    [
        (),
        ("CREATE SCHEMA health",),
        (
            "CREATE SCHEMA health",
            "CREATE TABLE health.local_store_identity (data_class text NOT NULL)",
            "GRANT USAGE ON SCHEMA health TO phi_app",
            "GRANT SELECT ON health.local_store_identity TO phi_app",
        ),
    ],
    ids=["empty", "schema-only", "empty-identity-table"],
)
def test_unmigrated_database_reports_pending_not_wrong_database(target, tmp_path, setup):
    # Lead decision (11 December): not migrated yet means schema_behind, not wrong_database.
    with target.migrator() as conn:  # owns the database, as phi_migrator owns phi_local
        for statement in setup:
            conn.execute(statement)
    directory = migrations_dir(tmp_path)
    with target.app() as conn:
        assert migrate.verify(conn, directory, expect_class="real") == migrate.EXIT_PENDING
        assert migrate.verify(conn, directory, expect_class="test") == migrate.EXIT_PENDING
    assert target.run("verify", directory, expect="real").code == migrate.EXIT_PENDING
    assert target.run("status", directory, expect="real").code == migrate.EXIT_PENDING


@postgres
def test_first_apply_writes_identity_and_version_rows(target, tmp_path):
    directory = migrations_dir(tmp_path)
    run = target.initialise(directory)
    assert run.code == migrate.EXIT_OK, run.text
    assert "applied 0001_foundation" in run.out and "schema at 0003" in run.out
    with target.admin() as conn:
        rows = conn.execute(
            "SELECT version, name, checksum, applied_by, execution_ms, applied_at <= now()"
            " FROM health.schema_migrations ORDER BY version"
        ).fetchall()
        owner = conn.execute(
            "SELECT tableowner FROM pg_tables"
            " WHERE schemaname = 'health' AND tablename = 'schema_migrations'"
        ).fetchone()[0]
        identity = conn.execute(
            "SELECT instance_id, data_class, key_check FROM health.local_store_identity"
        ).fetchall()
    files = migrate.load_migrations(directory)
    assert [(r[0], r[1], bytes(r[2])) for r in rows] == [
        (m.version, m.name, m.checksum) for m in files
    ]
    assert all(r[3] == "phi_migrator" and r[4] >= 0 and r[5] for r in rows)
    assert owner == "phi_migrator"
    ((instance_id, data_class, key_check),) = identity
    assert data_class == "test"
    assert migrate.key_check_matches(target.store_key, instance_id, bytes(key_check))
    status = target.run("status", directory)
    assert status.code == migrate.EXIT_OK and "schema current at 0003" in status.out
    assert target.run("verify", directory).code == migrate.EXIT_OK
    again = target.run("apply", directory)
    assert again.code == migrate.EXIT_OK and "nothing pending" in again.out


@postgres
def test_first_apply_without_initialize_class_is_refused(target, tmp_path):
    run = target.run("apply", migrations_dir(tmp_path), "--no-backup")
    assert run.code == migrate.EXIT_REFUSED
    assert "--initialize-class" in run.err
    assert not target.has_schema()


@postgres
def test_initialize_class_is_refused_when_an_identity_row_exists(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    run = target.initialise(directory, "--no-backup")
    assert run.code == migrate.EXIT_REFUSED
    assert "identity row already exists" in run.err
    assert target.versions() == [1, 2, 3]
    (directory / "0004_more.sql").unlink()
    assert target.initialise(directory).code == migrate.EXIT_REFUSED


@postgres
def test_identity_row_written_by_0001_itself_is_refused(target, tmp_path):
    write(
        tmp_path,
        "0001_foundation.sql",
        (FIXTURES / "base" / BASE_FILES[0]).read_text(encoding="utf-8")
        + "\nINSERT INTO health.local_store_identity (instance_id, data_class, key_check)"
        " VALUES (gen_random_uuid(), 'test', '\\x00');\n",
    )
    run = target.initialise(tmp_path)
    assert run.code == migrate.EXIT_REFUSED
    assert "identity row already exists" in run.err and "schema remains at 0000" in run.err
    assert not target.has_schema()


@postgres
def test_initialize_class_must_match_the_expected_class(target, tmp_path):
    run = target.run(
        "apply",
        migrations_dir(tmp_path),
        "--initialize-class",
        "test",
        "--store-key-file",
        str(target.key_file),
        expect="real",
    )
    assert run.code == migrate.EXIT_REFUSED
    assert not target.has_schema()


@postgres
def test_initialize_class_needs_a_32_byte_store_key(target, tmp_path):
    short = tmp_path / "short-key"
    short.write_bytes(b"x" * 16)
    run = target.run(
        "apply",
        migrations_dir(tmp_path),
        "--initialize-class",
        "test",
        "--store-key-file",
        str(short),
    )
    assert run.code == migrate.EXIT_REFUSED
    missing = target.run("apply", tmp_path / "migrations", "--initialize-class", "test")
    assert missing.code == migrate.EXIT_REFUSED and "--store-key-file" in missing.err
    assert not target.has_schema()


@postgres
def test_guard_refuses_a_database_of_another_class(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    for command, more in (("status", ()), ("verify", ()), ("apply", ("--no-backup",))):
        run = target.run(command, directory, *more, expect="real")
        assert run.code == migrate.EXIT_REFUSED, command
    assert target.versions() == [1, 2, 3]


@postgres
def test_migrated_database_without_identity_row_is_refused(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    with target.admin() as conn:
        conn.execute("DELETE FROM health.local_store_identity")
    run = target.run("status", directory)
    assert run.code == migrate.EXIT_REFUSED and "no identity row" in run.err
    assert target.run("verify", directory).code == migrate.EXIT_REFUSED


@postgres
def test_schema_migrations_is_select_only_for_the_app_role(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    with target.admin() as conn:
        granted = {
            privilege: conn.execute(
                "SELECT has_table_privilege('phi_app', 'health.schema_migrations', %s)",
                (privilege,),
            ).fetchone()[0]
            for privilege in privileges
        }
        # The fixture's default privileges did reach other tables, so the revoke mattered.
        item_insert = conn.execute(
            "SELECT has_table_privilege('phi_app', 'health.item', 'INSERT')"
        ).fetchone()[0]
        public_acl = conn.execute(
            "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a"
            " WHERE c.oid = 'health.schema_migrations'::regclass AND a.grantee = 0"
        ).fetchone()[0]
    assert granted == {privilege: privilege == "SELECT" for privilege in privileges}
    assert item_insert and public_acl == 0
    with target.app() as conn:
        assert migrate.verify(conn, directory, expect_class="test") == migrate.EXIT_OK
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO health.schema_migrations (version, name, checksum, execution_ms)"
                " VALUES (99, 'x', '\\x00', 0)"
            )


@postgres
@pytest.mark.parametrize("who", ["superuser", "app"])
def test_apply_refuses_any_role_but_the_migrator(target, tmp_path, who):
    url = target.superuser_url_file if who == "superuser" else target.app_url_file
    run = target.initialise(migrations_dir(tmp_path), url=url)
    assert run.code == migrate.EXIT_REFUSED
    assert "must connect as phi_migrator" in run.err
    assert not target.has_schema()


@postgres
def test_changed_applied_file_is_drift_and_blocks_apply(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    with (directory / BASE_FILES[1]).open("a", encoding="utf-8") as handle:
        handle.write("-- edited after merge\n")
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    status = target.run("status", directory)
    assert status.code == migrate.EXIT_DRIFT
    assert "drift: 0002_items differs from the applied file" in status.err
    assert target.run("verify", directory).code == migrate.EXIT_DRIFT
    run = target.run("apply", directory, "--no-backup")
    assert run.code == migrate.EXIT_DRIFT and "nothing was changed" in run.err
    assert target.versions() == [1, 2, 3] and not target.has("health.more")


@postgres
def test_missing_or_renamed_applied_file_is_drift(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    (directory / BASE_FILES[2]).unlink()
    run = target.run("status", directory)
    assert run.code == migrate.EXIT_DRIFT and "0003 is applied but has no file" in run.err
    shutil.copyfile(FIXTURES / "base" / BASE_FILES[2], directory / "0003_tags.sql")
    run = target.run("status", directory)
    assert run.code == migrate.EXIT_DRIFT and "0003 was applied under another name" in run.err


@postgres
def test_crlf_checkout_is_not_drift(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    for path in directory.iterdir():
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert target.run("status", directory).code == migrate.EXIT_OK
    assert target.run("verify", directory).code == migrate.EXIT_OK


@postgres
def test_pending_version_below_the_newest_applied_is_a_gap(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    with target.admin() as conn:
        conn.execute("DELETE FROM health.schema_migrations WHERE version = 2")
    status = target.run("status", directory)
    assert status.code == migrate.EXIT_DRIFT
    assert "gap: 0002_items is pending below applied version 0003" in status.err
    assert target.run("apply", directory, "--no-backup").code == migrate.EXIT_DRIFT
    assert target.versions() == [1, 3]


@postgres
def test_gap_in_the_files_changes_nothing(target, tmp_path):
    directory = migrations_dir(tmp_path)
    (directory / BASE_FILES[2]).unlink()
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    assert target.run("status", directory).code == migrate.EXIT_DRIFT
    run = target.initialise(directory)
    assert run.code == migrate.EXIT_DRIFT and "0003 is missing" in run.err
    assert not target.has_schema()


@postgres
@pytest.mark.parametrize(
    ("file_name", "sqlstate", "constraint"),
    [
        ("0004_check_canary.sql", "23514", "item_label_not_blank"),
        ("0004_unique_canary.sql", "23505", "item_tag_lower_uq"),
    ],
)
def test_failed_file_rolls_back_stops_and_prints_only_version_and_sqlstate(
    target, tmp_path, file_name, sqlstate, constraint
):
    directory = migrations_dir(tmp_path, file_name, "0005_after_slow.sql")
    assert target.initialise(directory, "--target", "3").code == migrate.EXIT_OK
    run = target.run("apply", directory, "--no-backup")
    assert run.code == migrate.EXIT_FAILED
    assert run.err.splitlines() == [
        f"failed 0004: SQLSTATE {sqlstate}, constraint {constraint}",
        "rolled back; schema remains at 0003",
    ]
    assert run.out == ""
    assert_safe_output(run)
    assert target.versions() == [1, 2, 3]
    assert not target.has("health.created_then_rolled_back")
    assert not target.has("health.after_slow")
    with target.admin() as conn:
        assert conn.execute("SELECT count(*) FROM health.item").fetchone()[0] == 0
    assert target.run("status", directory).code == migrate.EXIT_PENDING


@postgres
def test_each_file_commits_in_its_own_transaction(target, tmp_path):
    directory = migrations_dir(tmp_path, "0004_check_canary.sql")
    run = target.initialise(directory)
    assert run.code == migrate.EXIT_FAILED
    assert "applied 0003_item_tags" in run.out
    assert "failed 0004: SQLSTATE 23514" in run.err
    assert_safe_output(run)
    assert target.versions() == [1, 2, 3]
    assert target.run("verify", directory).code == migrate.EXIT_PENDING


@postgres
def test_dry_run_rehearses_every_file_and_rolls_back(target, tmp_path):
    directory = migrations_dir(tmp_path)
    run = target.initialise(directory, "--dry-run")
    assert run.code == migrate.EXIT_OK, run.text
    assert [line.split(" (")[0] for line in run.out.splitlines()] == [
        "rehearsed 0001_foundation",
        "rehearsed 0002_items",
        "rehearsed 0003_item_tags",
        "dry run rolled back; schema remains at 0000",
    ]
    assert not target.has_schema()
    assert target.initialise(directory).code == migrate.EXIT_OK


@postgres
def test_dry_run_reports_a_failing_file_and_changes_nothing(target, tmp_path):
    directory = migrations_dir(tmp_path, "0004_unique_canary.sql")
    assert target.initialise(directory, "--target", "3").code == migrate.EXIT_OK
    # A rehearsal needs no backup and no --no-backup.
    run = target.run("apply", directory, "--dry-run")
    assert run.code == migrate.EXIT_FAILED
    assert "failed 0004: SQLSTATE 23505, constraint item_tag_lower_uq" in run.err
    assert "dry run rolled back; schema remains at 0003" in run.err
    assert_safe_output(run)
    assert target.versions() == [1, 2, 3]
    with target.admin() as conn:
        assert conn.execute("SELECT count(*) FROM health.item").fetchone()[0] == 0


@postgres
def test_apply_to_a_non_empty_database_needs_a_backup(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    run = target.run("apply", directory)
    assert run.code == migrate.EXIT_REFUSED and "--no-backup" in run.err
    assert target.versions() == [1, 2, 3]

    calls: list[bool] = []

    def backup() -> None:
        with target.admin() as conn:
            held = conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            ).fetchone()[0]
        calls.append(held == 1 and not target.has("health.more"))

    with target.migrator() as conn:
        code = migrate.apply(conn, directory, expect_class="test", backup=backup)
    assert code == migrate.EXIT_OK and calls == [True]
    assert target.versions() == [1, 2, 3, 4]


@postgres
def test_target_stops_early_and_never_goes_back(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory, "--target", "1").code == migrate.EXIT_OK
    assert target.versions() == [1]
    assert target.run("status", directory).code == migrate.EXIT_PENDING
    assert target.run("apply", directory, "--no-backup", "--target", "2").code == 0
    assert target.versions() == [1, 2]
    for bad in ("1", "4"):
        run = target.run("apply", directory, "--no-backup", "--target", bad)
        assert run.code == migrate.EXIT_REFUSED, bad
    assert target.versions() == [1, 2]


@postgres
def test_no_transaction_file_runs_statement_by_statement(target, tmp_path):
    directory = migrations_dir(tmp_path, "0004_concurrent_index.sql")
    assert target.initialise(directory, "--target", "3").code == migrate.EXIT_OK
    rehearsal = target.run("apply", directory, "--dry-run")
    assert rehearsal.code == migrate.EXIT_REFUSED
    assert "cannot be rehearsed" in rehearsal.err
    assert not target.has("health.item_label_idx")
    run = target.run("apply", directory, "--no-backup")
    assert run.code == migrate.EXIT_OK, run.text
    assert target.has("health.item_label_idx") and target.has("health.item_note_idx")
    assert target.versions() == [1, 2, 3, 4]
    assert target.run("verify", directory).code == migrate.EXIT_OK


@postgres
def test_transaction_control_in_a_file_is_refused_before_any_change(target, tmp_path):
    directory = migrations_dir(tmp_path, "0004_commit.sql")
    assert target.initialise(directory, "--target", "3").code == migrate.EXIT_DRIFT
    assert not target.has_schema()
    (directory / "0004_commit.sql").unlink()
    assert target.initialise(directory).code == migrate.EXIT_OK
    shutil.copyfile(FIXTURES / "extra" / "0004_commit.sql", directory / "0004_commit.sql")
    assert target.run("apply", directory, "--no-backup").code == migrate.EXIT_DRIFT
    assert not target.has("health.should_not_exist")
    assert target.versions() == [1, 2, 3]


@postgres
def test_lock_timeout_fails_with_sqlstate_and_changes_nothing(target, tmp_path):
    directory = migrations_dir(tmp_path)
    assert target.initialise(directory).code == migrate.EXIT_OK
    write(directory, "0004_more.sql", "CREATE TABLE health.more (id integer);")
    with target.migrator() as holder, target.migrator() as conn:
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.ADVISORY_LOCK_KEY,))
        with pytest.raises(migrate.MigrationError) as excinfo:
            migrate.apply(conn, directory, expect_class="test", no_backup=True, lock_timeout_s=1)
    assert excinfo.value.code == migrate.EXIT_FAILED
    assert "SQLSTATE 55P03" in excinfo.value.lines[0]
    assert target.versions() == [1, 2, 3]


@postgres
def test_second_runner_waits_for_the_lock_then_finds_nothing_pending(target, tmp_path):
    directory = migrations_dir(tmp_path, "0004_slow.sql", "0005_after_slow.sql")
    assert target.initialise(directory, "--target", "3").code == migrate.EXIT_OK
    runs: dict[str, Run] = {}

    def runner(name: str) -> None:
        runs[name] = target.run("apply", directory, "--no-backup")

    def advisory(granted: bool) -> int:
        with target.admin() as conn:
            return conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted = %s"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                (granted,),
            ).fetchone()[0]

    def wait_for(condition, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.05)

    first = threading.Thread(target=runner, args=("first",))
    first.start()
    wait_for(lambda: advisory(True) == 1)
    second = threading.Thread(target=runner, args=("second",))
    second.start()
    wait_for(lambda: advisory(False) == 1 or not first.is_alive())
    waited = advisory(False) == 1
    first.join(30)
    second.join(30)
    assert waited, "the second runner did not wait for the lock"
    assert runs["first"].code == runs["second"].code == migrate.EXIT_OK
    assert "applied 0004_slow" in runs["first"].out and "applied 0005" in runs["first"].out
    assert runs["second"].out.strip() == "nothing pending; schema at 0005"
    assert target.versions() == [1, 2, 3, 4, 5]


@postgres
def test_verify_is_read_only(target, tmp_path):
    directory = migrations_dir(tmp_path)
    with target.migrator(options="-c default_transaction_read_only=on") as conn:
        assert migrate.verify(conn, directory, expect_class="test") == migrate.EXIT_PENDING
    assert target.initialise(directory).code == migrate.EXIT_OK
    with target.app(options="-c default_transaction_read_only=on") as conn:
        assert migrate.verify(conn, directory, expect_class="test") == migrate.EXIT_OK
    with target.app(autocommit=False) as conn:
        conn.execute("SELECT 1")  # caller's open transaction is kept
        assert migrate.verify(conn, directory, expect_class="test") == migrate.EXIT_OK
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS


@postgres
def test_cli_with_a_profile_storage_json(target, tmp_path):
    home = tmp_path / "profile"
    storage = home / "storage"
    (storage / "secrets").mkdir(parents=True)
    (storage / "secrets" / "migrator-password").write_text(
        target.roles.passwords["phi_migrator"] + "\n"
    )
    (home / "store-key").write_bytes(target.store_key)
    settings = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": target.server.host,
            "port": target.server.port,
            "database": target.database.name,
            "migrator_role": "phi_migrator",
            "migrator_password_file": "secrets/migrator-password",
            "app_role": "phi_app",
            "app_password_file": "secrets/app-password",
        },
    }
    (storage / "storage.json").write_text(json.dumps(settings))
    directory = migrations_dir(tmp_path)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "src.api.localdb.migrate", *args, "--home", str(home)]
            + ["--migrations-dir", str(directory)],
            cwd=REPO_ROOT,
            env={**os.environ, "LOCALAPPDATA": str(tmp_path / "no-profile")},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    assert cli("status").returncode == migrate.EXIT_PENDING
    refused = cli("apply", "--initialize-class", "real")
    assert refused.returncode == migrate.EXIT_REFUSED, refused.stderr
    applied = cli("apply", "--initialize-class", "test")
    assert applied.returncode == migrate.EXIT_OK, applied.stderr
    assert "applied 0003_item_tags" in applied.stdout and applied.stderr == ""
    assert cli("verify").returncode == migrate.EXIT_OK
    assert cli("status", "--expect-class", "real").returncode == migrate.EXIT_REFUSED

    settings["postgres"]["migrator_password_file"] = "../../outside"
    (storage / "storage.json").write_text(json.dumps(settings))
    assert cli("status").returncode == migrate.EXIT_REFUSED


def test_unreachable_database_exits_1_without_detail(tmp_path):
    url = tmp_path / "unreachable"
    url.write_text(
        make_conninfo(
            host="127.0.0.1", port=1, dbname="phi_test_none", user="phi_migrator", password="x"
        )
    )
    out, err = io.StringIO(), io.StringIO()
    argv = ["status", "--database-url-file", str(url), "--migrations-dir"]
    code = migrate.main([*argv, str(migrations_dir(tmp_path))], out=out, err=err)
    assert code == migrate.EXIT_FAILED
    assert err.getvalue().startswith("cannot connect to the database (SQLSTATE")
    assert "127.0.0.1" not in out.getvalue() + err.getvalue()
