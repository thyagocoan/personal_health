"""Schema, privilege and set-up tests for the research store (RESEARCH-04).

Criteria: docs/architecture/RESEARCH_LAYER.md section 4 (tables including ``ai_summary`` and
``model_request``; the role table; "no CONNECT on phi_local" and "phi_app has no CONNECT on
phi_research"), section 8 (``research_storage.py init`` then ``migrate apply --schema
research``) and the RESEARCH-04 row of section 10 (privileges in both directions; no password
on argv).

* Every real migration applies in turn to an empty database through the runner, re-running is
  a no-op, and ``status`` and ``verify`` exit 0 for the migrator and both reader roles.
* The privilege matrix for every table, sequence-free inserts, schema and database rights and
  ownership are exactly as designed, for the research roles and for ``phi_app`` and
  ``phi_migrator``.
* Every named constraint has a failing-insert case; a coverage test fails when a migration adds
  a constraint without one. Valid ``normalise.Item`` records of every kind fit the table.
* ``research_storage init`` writes its files once, refuses unsafe homes, never puts a password
  on a command line and sends the server only SCRAM verifiers; its end-to-end run against the
  disposable server leaves a database the runner can migrate.
* A backup and restore drill (``pg_dump -Fc`` then ``pg_restore`` inside the container) keeps
  rows, identity, privileges and the generated search column.

Docker-free checks run with a plain ``pytest``; the rest need ``--postgres``. All data here is
synthetic.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from api.localdb import migrate
from api.research import normalise
from scripts import research_storage

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")
MIGRATOR, JOB, UI = RESEARCH_ROLES
HEALTH_ROLES = ("phi_migrator", "phi_app")
T0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
TABLES = (
    "store_identity", "source", "topic", "fetch_cursor", "item", "item_topic", "item_link",
    "item_text", "owner_mark", "fetch_run", "index_run", "outbound_request", "chunk",
    "ai_summary", "model_request",
)
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
S, SI, SIU, SID, SIUD = (
    {"SELECT"},
    {"SELECT", "INSERT"},
    {"SELECT", "INSERT", "UPDATE"},
    {"SELECT", "INSERT", "DELETE"},
    {"SELECT", "INSERT", "UPDATE", "DELETE"},
)
# Section 4's role table. Two additions, both SELECT for the job, are recorded in the
# migrations: outbound_request (retention DELETE ... WHERE at < ...) and ai_summary
# (UPDATE/DELETE ... WHERE, ON CONFLICT DO UPDATE, the summary queue).
EXPECTED = {
    "schema_migrations": {JOB: S, UI: S},
    "store_identity": {JOB: S, UI: S},
    "source": {JOB: SIU, UI: S},
    "topic": {JOB: SIU, UI: S},
    "fetch_cursor": {JOB: SIU, UI: S},
    "item": {JOB: SIU, UI: S},
    "item_topic": {JOB: SIU, UI: S},
    "item_link": {JOB: SIU, UI: S},
    "item_text": {JOB: SIUD, UI: S},
    "owner_mark": {JOB: S, UI: SIUD},
    "fetch_run": {JOB: SIU, UI: S},
    "index_run": {JOB: SIU, UI: S},
    "outbound_request": {JOB: SID, UI: S},
    "chunk": {JOB: SIUD, UI: S},
    "ai_summary": {JOB: SIUD, UI: S},
    "model_request": {JOB: SI, UI: SI},
    # 0007 exam intervals (PANEL_EXAM_PLANNING 5.5); their cases are in test_interval_schema.py.
    "interval_extraction": {JOB: SIUD, UI: S},
    "interval_mention": {JOB: SIUD, UI: S},
}


def code_lines(path: Path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


# --------------------------------------------------------------------------- files (Docker-free)


def test_real_directory_is_contiguous_transactional_and_named():
    loaded = migrate.load_migrations(MIGRATIONS)
    assert [m.label for m in loaded] == [
        "0001_foundation", "0002_corpus", "0003_runs", "0004_ai", "0005_retention", "0006_chat",
        "0007_exam_intervals", "0008_askme", "0009_item_details",
    ]
    assert all(m.transactional for m in loaded)
    assert migrate.SCHEMAS["research"].migrations_dir == MIGRATIONS


def test_files_touch_only_the_research_schema_and_roles():
    for path in migration_files():
        text = code_lines(path)
        for name in re.findall(
            r"\b(?:CREATE\s+(?:TABLE|INDEX\s+\w+\s+ON|SCHEMA)|REFERENCES|ON\s+TABLE|ALTER\s+TABLE)"
            r"\s+([\w.]+)",
            text,
            re.IGNORECASE,
        ):
            assert name == "research" or name.startswith("research."), (path.name, name)
        assert not re.search(r"\bhealth\.|\bphi_app\b|\bphi_migrator\b|\bphi_local\b", text), path
        # Explicit grants only: a table a later file forgets to grant stays unreadable.
        assert not re.search(r"DEFAULT\s+PRIVILEGES[^;]*\bGRANT\b", text, re.IGNORECASE), path
        assert not re.search(r"INSERT\s+INTO\s+research\.store_identity", text, re.IGNORECASE)
        assert "schema_migrations" not in text, path


def test_every_constraint_is_named_in_the_files():
    # Runner output names constraints, never values; generated names would still be readable,
    # but naming them keeps the failing-insert cases stable.
    for path in migration_files():
        text = code_lines(path)
        for match in re.finditer(r"\b(?:CHECK|PRIMARY KEY|UNIQUE|REFERENCES)\b", text):
            # A table-level composite key (0007) reads CONSTRAINT x FOREIGN KEY (...) REFERENCES.
            assert re.search(r"CONSTRAINT\s+\w+\s*(?:FOREIGN\s+KEY\s*\([^)]*\)\s*)?$",
                             text[:match.start()]), (
                path.name, text[max(0, match.start() - 80):match.end()])


# --------------------------------------------------------------------------- research_storage init


@pytest.fixture
def profile(tmp_path) -> Path:
    """A synthetic profile with storage\\storage.json as local_storage init writes it."""
    root = tmp_path / "profile"
    (root / "storage" / "secrets").mkdir(parents=True)
    (root / "storage" / "storage.json").write_text(
        json.dumps({"version": 1, "data_class": "real",
                    "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_local"}}),
        encoding="utf-8",
    )
    return root


def test_init_files_layout_and_contents(tmp_path, profile):
    home = tmp_path / "research-home"
    settings, created = research_storage.create_files(home, profile)
    assert created and settings.database == "phi_research"
    names = sorted(p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file())
    assert names == [
        "research-storage.json",
        "secrets/research-job-password",
        "secrets/research-migrator-password",
        "secrets/research-migrator-url",
    ]
    ui_file = profile / "storage" / "secrets" / "research-ui-password"
    assert ui_file.is_file()
    passwords = {
        MIGRATOR: (home / "secrets" / "research-migrator-password").read_text("ascii"),
        JOB: (home / "secrets" / "research-job-password").read_text("ascii"),
        UI: ui_file.read_text("ascii"),
    }
    assert passwords == dict(settings.passwords)
    assert len(set(passwords.values())) == 3 and all(len(p) >= 40 for p in passwords.values())
    document = json.loads((home / "research-storage.json").read_text("utf-8"))
    assert document["data_class"] == "research"
    assert document["postgres"]["database"] == "phi_research"
    assert document["postgres"]["port"] == 55432
    flat = json.dumps(document)
    assert not any(password in flat for password in passwords.values())
    params = conninfo_to_dict(settings.migrator_url_file.read_text("utf-8").strip())
    assert params == {
        "host": "127.0.0.1", "port": "55432", "dbname": "phi_research",
        "user": MIGRATOR, "password": passwords[MIGRATOR],
        "sslmode": "disable", "require_auth": "scram-sha-256",
    }
    # Leaves nothing staged behind.
    assert not [p for p in home.iterdir() if p.name.startswith(".research-storage-")]


def test_init_is_idempotent_and_never_overwrites(tmp_path, profile):
    home = tmp_path / "research-home"
    first, created = research_storage.create_files(home, profile)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    again, created_again = research_storage.create_files(home, profile)
    assert created and not created_again
    assert dict(again.passwords) == dict(first.passwords)
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


def test_init_refuses_incomplete_or_different_settings(tmp_path, profile):
    home = tmp_path / "research-home"
    research_storage.create_files(home, profile)
    (home / "secrets" / "research-job-password").unlink()
    with pytest.raises(research_storage.StorageError, match="incomplete"):
        research_storage.create_files(home, profile)

    # A profile whose PostgreSQL port changed since init: refused, nothing rewritten.
    profile2 = tmp_path / "profile2"
    (profile2 / "storage" / "secrets").mkdir(parents=True)
    settings_path = profile2 / "storage" / "storage.json"
    settings_path.write_text(
        (profile / "storage" / "storage.json").read_text("utf-8"), encoding="utf-8")
    home2 = tmp_path / "home2"
    research_storage.create_files(home2, profile2)
    settings = json.loads(settings_path.read_text("utf-8"))
    settings["postgres"]["port"] = 55433
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(research_storage.StorageError, match="another host, port or database"):
        research_storage.create_files(home2, profile2)


@pytest.mark.parametrize("where", ["checkout", "profile", "onedrive", "database"])
def test_init_refuses_unsafe_places(tmp_path, profile, where):
    home, database = tmp_path / "research-home", "phi_research"
    if where == "checkout":
        home = REPO_ROOT / "research-home-should-not-exist"
    elif where == "profile":
        home = profile / "research"
    elif where == "onedrive":
        home = tmp_path / "OneDrive - Synthetic" / "research"
    else:
        database = "phi_local"
    with pytest.raises(research_storage.StorageError):
        research_storage.create_files(home, profile, database=database)
    assert not home.exists()
    assert not (profile / "storage" / "secrets" / "research-ui-password").exists()


def test_init_refuses_a_profile_whose_database_is_not_on_loopback(tmp_path, profile):
    path = profile / "storage" / "storage.json"
    settings = json.loads(path.read_text("utf-8"))
    settings["postgres"]["host"] = "192.0.2.10"
    path.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(research_storage.StorageError, match="loopback"):
        research_storage.create_files(tmp_path / "home", profile)


def test_scram_verifier_format():
    verifier = research_storage.scram_verifier("synthetic-password", salt=b"\x01" * 16)
    assert re.fullmatch(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}:"
                        r"[A-Za-z0-9+/=]{44}", verifier)
    assert verifier == research_storage.scram_verifier("synthetic-password", salt=b"\x01" * 16)
    assert verifier != research_storage.scram_verifier("synthetic-password")
    with pytest.raises(ValueError):
        research_storage.scram_verifier("not ascii é")


def test_init_puts_no_password_on_argv_and_sends_only_verifiers(tmp_path, profile, capsys):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    home = tmp_path / "research-home"
    code = research_storage.main(
        ["init", "--home", str(home), "--profile", str(profile)], runner=fake_run
    )
    assert code == 0
    passwords = research_storage.create_files(home, profile)[0].passwords.values()
    ((command, kwargs),) = calls
    assert command[1:4] == ["compose", "--env-file", str(profile.resolve() / "storage" /
                                                          "compose.env")]
    assert command[4:9] == ["-p", "personal-health-local", "-f",
                            str(REPO_ROOT / "compose.local-health.yaml"), "exec"]
    assert command[9:12] == ["-T", "postgres", "psql"]
    assert "--username" in command and "postgres" in command
    script = kwargs["input"]
    for password in passwords:
        assert not any(password in part for part in command)
        assert password not in script
    assert script.count("SCRAM-SHA-256$4096:") == 3
    assert "\\gexec" in script and "CREATE DATABASE" in script
    out = capsys.readouterr()
    for password in passwords:
        assert password not in out.out + out.err
    assert "--database-url-file" in out.out and "research-migrator-url" in out.out


def test_init_container_option_and_failure_messages(tmp_path, profile, capsys):
    def failing(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 3, "", "psql:<stdin>:12: ERROR:  phi-research: phi_app can connect to the "
            "research database\nLINE 1: ALTER ROLE x PASSWORD 'SCRAM-SHA-256$secret'\n"
        )

    home = tmp_path / "research-home"
    code = research_storage.main(
        ["init", "--home", str(home), "--profile", str(profile), "--container", "phi-test-pg-x"],
        runner=failing,
    )
    err = capsys.readouterr().err
    assert code == 1
    assert err.strip() == "phi-research: phi_app can connect to the research database"
    assert "SCRAM" not in err

    def opaque(command, **kwargs):
        assert command[:4] == ["docker", "exec", "-i", "phi-test-pg-x"] or command[1:4] == [
            "exec", "-i", "phi-test-pg-x"]
        return subprocess.CompletedProcess(command, 2, "", "LINE 1: SELECT 'secret-ish'\n")

    code = research_storage.main(
        ["init", "--home", str(home), "--profile", str(profile), "--container", "phi-test-pg-x"],
        runner=opaque,
    )
    err = capsys.readouterr().err
    assert code == 1 and "psql exit 2" in err and "secret-ish" not in err
    assert research_storage.main(
        ["init", "--home", str(home), "--profile", str(profile), "--container", "bad;name"]
    ) == 1


def test_files_only_touches_no_database(tmp_path, profile, capsys):
    def never(*args, **kwargs):
        raise AssertionError("no command may run with --files-only")

    home = tmp_path / "research-home"
    code = research_storage.main(
        ["init", "--home", str(home), "--profile", str(profile), "--files-only"], runner=never
    )
    assert code == 0 and (home / "secrets" / "research-migrator-url").is_file()
    assert "--files-only" in capsys.readouterr().out


def test_provisioning_refuses_unexpected_names():
    passwords = {role: "x" * 40 for role in RESEARCH_ROLES}
    for database, health in (("phi_local", "phi_local"), ("postgres", "phi_local"),
                             ("phi_research", "postgres"), ("phi_research", "phi_research")):
        with pytest.raises(research_storage.StorageError):
            research_storage.provisioning_steps(
                passwords, database=database, health_database=health
            )


# --------------------------------------------------------------------------- apply and status


def run_migrate(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = migrate.main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


@postgres
def test_each_file_applies_in_turn_and_rerunning_is_a_no_op(empty_research_db, tmp_path):
    db = empty_research_db
    versions = [m.version for m in migrate.load_migrations(MIGRATIONS)]
    with db.connect(MIGRATOR) as conn:
        out = io.StringIO()
        assert migrate.apply(
            conn, MIGRATIONS, schema="research", expect_class="test",
            initialize=migrate.InitializeIdentity("test"), dry_run=True, out=out,
        ) == migrate.EXIT_OK, out.getvalue()
        assert conn.execute("SELECT to_regnamespace('research')").fetchone()[0] is None
        for version in versions:
            out = io.StringIO()
            code = migrate.apply(
                conn, MIGRATIONS, schema="research", expect_class="test",
                initialize=migrate.InitializeIdentity("test") if version == 1 else None,
                target=version, no_backup=True, out=out,
            )
            assert code == migrate.EXIT_OK, out.getvalue()
            applied = [r[0] for r in conn.execute(
                "SELECT version FROM research.schema_migrations ORDER BY 1")]
            assert applied == list(range(1, version + 1))
            expected = migrate.EXIT_OK if version == versions[-1] else migrate.EXIT_PENDING
            assert migrate.status(conn, MIGRATIONS, schema="research",
                                  expect_class="test") == expected
        out = io.StringIO()
        assert migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                             no_backup=True, out=out) == migrate.EXIT_OK
        assert "nothing pending" in out.getvalue()
        assert conn.execute("SELECT data_class FROM research.store_identity").fetchall() == [
            ("test",)]
    for role in (JOB, UI):
        with db.connect(role, options="-c default_transaction_read_only=on") as conn:
            assert migrate.verify(conn, MIGRATIONS, schema="research",
                                  expect_class="test") == migrate.EXIT_OK, role
    code, out, err = run_migrate(
        "status", "--schema", "research", "--expect-class", "test",
        "--database-url-file", str(db.url_file(tmp_path)),
    )
    assert code == migrate.EXIT_OK and "schema current at 0009" in out, err


# --------------------------------------------------------------------------- privileges


def table_privileges(conn, role: str, table: str) -> set[str]:
    return {
        name for name in PRIVILEGES
        if conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                        (role, f"research.{table}", name)).fetchone()[0]
    }


@postgres
def test_privilege_matrix_is_exactly_section_4(research_db):
    with research_db.connect() as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'research' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')")}
        assert tables == set(EXPECTED), "a table without an expected privilege row"
        actual = {
            table: {role: table_privileges(conn, role, table) for role in (JOB, UI, *HEALTH_ROLES)}
            for table in tables
        }
        public = conn.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,"
            " aclexplode(c.relacl) a WHERE n.nspname = 'research' AND a.grantee = 0"
        ).fetchone()[0]
        column_grants = conn.execute(
            "SELECT count(*) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'research' AND a.attacl IS NOT NULL"
        ).fetchone()[0]
    expected = {
        table: {JOB: rights[JOB], UI: rights[UI], "phi_migrator": set(), "phi_app": set()}
        for table, rights in EXPECTED.items()
    }
    assert actual == expected
    assert public == 0 and column_grants == 0


@postgres
def test_schema_and_database_rights_both_directions(research_db, health_standin):
    with research_db.connect() as conn:

        def schema(role, name, privilege):
            return conn.execute("SELECT has_schema_privilege(%s, %s, %s)",
                                (role, name, privilege)).fetchone()[0]

        def database(role, name, privilege):
            return conn.execute("SELECT has_database_privilege(%s, %s, %s)",
                                (role, name, privilege)).fetchone()[0]

        for role in (JOB, UI):
            assert schema(role, "research", "USAGE") and not schema(role, "research", "CREATE")
            assert not schema(role, "public", "USAGE") and not schema(role, "public", "CREATE")
        for role in (*HEALTH_ROLES, "public"):
            assert not schema(role, "research", "USAGE") and not schema(role, "public", "CREATE")
        name = research_db.name
        assert {p: database(MIGRATOR, name, p) for p in ("CONNECT", "TEMPORARY", "CREATE")} == {
            "CONNECT": True, "TEMPORARY": True, "CREATE": True}
        assert {p: database(JOB, name, p) for p in ("CONNECT", "TEMPORARY", "CREATE")} == {
            "CONNECT": True, "TEMPORARY": True, "CREATE": False}
        assert {p: database(UI, name, p) for p in ("CONNECT", "TEMPORARY", "CREATE")} == {
            "CONNECT": True, "TEMPORARY": False, "CREATE": False}
        for role in (*HEALTH_ROLES, "public"):
            for privilege in ("CONNECT", "TEMPORARY", "CREATE"):
                assert not database(role, name, privilege), (role, privilege)
        for role in RESEARCH_ROLES:
            for privilege in ("CONNECT", "TEMPORARY", "CREATE"):
                assert not database(role, health_standin, privilege), (role, privilege)
        flags = conn.execute(
            "SELECT rolname, rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication"
            " OR rolbypassrls FROM pg_roles WHERE rolname = ANY(%s)", (list(RESEARCH_ROLES),)
        ).fetchall()
        assert sorted(flags) == sorted((role, False) for role in RESEARCH_ROLES)


@postgres
def test_connections_are_refused_in_both_directions(research_db, health_standin,
                                                    postgres_roles):
    from psycopg.conninfo import make_conninfo

    for role in HEALTH_ROLES:
        target = make_conninfo(research_db.conninfo, user=role,
                               password=postgres_roles.passwords[role])
        with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
            psycopg.connect(target, connect_timeout=10)
    for role in RESEARCH_ROLES:
        target = make_conninfo(research_db.role_conninfo(role), dbname=health_standin)
        with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
            psycopg.connect(target, connect_timeout=10)
    # The health roles still reach their own database: only the research side was closed.
    for role in HEALTH_ROLES:
        target = make_conninfo(research_db.conninfo, dbname=health_standin, user=role,
                               password=postgres_roles.passwords[role])
        psycopg.connect(target, connect_timeout=10).close()


@postgres
def test_migrator_owns_everything_and_readers_own_nothing(research_db):
    with research_db.connect() as conn:
        owners = conn.execute(
            "SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'research'"
        ).fetchall()
        assert owners == [(MIGRATOR,)]
        assert conn.execute(
            "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'research'"
        ).fetchone()[0] == MIGRATOR
        assert conn.execute(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()"
        ).fetchone()[0] == MIGRATOR
        # One function (0005 retention), owned by the migrator, callable by the job only.
        assert conn.execute(
            "SELECT p.proname, pg_get_userbyid(p.proowner), p.prosecdef,"
            " has_function_privilege('phi_research_job', p.oid, 'EXECUTE'),"
            " has_function_privilege('phi_research_ui', p.oid, 'EXECUTE')"
            " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = 'research'"
        ).fetchall() == [("prune_run_records", MIGRATOR, True, True, False)]


@postgres
@pytest.mark.parametrize(("role", "statement"), [
    (JOB, "CREATE TABLE research.extra (id integer)"),
    (UI, "CREATE TABLE research.extra (id integer)"),
    (JOB, "CREATE TABLE public.extra (id integer)"),
    (JOB, "TRUNCATE research.outbound_request"),
    (JOB, "DELETE FROM research.item"),
    (JOB, "DELETE FROM research.model_request"),
    (JOB, "UPDATE research.model_request SET cost_usd = 0"),
    (JOB, "DELETE FROM research.fetch_run"),
    (JOB, ("INSERT INTO research.owner_mark (item_id, mark)"
           " VALUES ('00000000-0000-0000-0000-000000000001', 'saved')")),
    (JOB, "UPDATE research.store_identity SET data_class = 'research'"),
    (UI, "UPDATE research.item SET title = 'x'"),
    (UI, "DELETE FROM research.ai_summary"),
    (UI, "UPDATE research.model_request SET cost_usd = 0"),
    (UI, "DELETE FROM research.outbound_request"),
    (UI, ("INSERT INTO research.schema_migrations (version, name, checksum, execution_ms)"
          " VALUES (99, 'x', '\\x00', 0)")),
])
def test_readers_cannot_run_ddl_or_write_outside_their_rights(research_db, role, statement):
    with research_db.connect(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(statement)


# --------------------------------------------------------------------------- seed and builders


@dataclass
class Seed:
    article: uuid.UUID
    preprint: uuid.UUID
    trial: uuid.UUID
    run_id: int
    index_run_id: int
    request_id: int
    model_request_id: int
    extra: dict = field(default_factory=dict)


def digest() -> bytes:
    return os.urandom(32)


def insert(conn, table: str, row: dict, *, overriding: bool = False, returning: str | None = None):
    columns = list(row)
    statement = sql.SQL("INSERT INTO {} ({}) {}VALUES ({})").format(
        sql.Identifier("research", table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL("OVERRIDING SYSTEM VALUE ") if overriding else sql.SQL(""),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    if returning:
        statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    cursor = conn.execute(statement, [row[c] for c in columns])
    return cursor.fetchone()[0] if returning else None


SOURCES = {
    "pubmed": ("eutils.ncbi.nlm.nih.gov", "Courtesy of the U.S. National Library of Medicine"),
    "biorxiv": ("api.biorxiv.org", "medRxiv and bioRxiv"),
    "ctgov": ("clinicaltrials.gov", "ClinicalTrials.gov"),
    "crossref": ("api.crossref.org", "Crossref"),
}


def source_row(source_id: str = "openalex") -> dict:
    host, attribution = SOURCES.get(source_id, ("api.openalex.org", "OpenAlex"))
    return {"source_id": source_id, "host": host, "terms_url": "https://example.org/terms",
            "attribution": attribution, "rights_reviewed_on": date(2026, 12, 11)}


def topic_row(key: str = "activity:run") -> dict:
    origin = {"exam": "catalogue", "custom": "custom"}.get(key.split(":")[0], "vocabulary")
    return {"topic_key": key, "label": "Synthetic topic", "group_key": "activity",
            "origin": origin, "query_version": "2026-12-11.1"}


def article_row(pmid: int = 31000001, **changes) -> dict:
    row = {
        "item_id": uuid.uuid4(), "canonical_key": f"pmid:{pmid}", "source_id": "pubmed",
        "kind": "article", "pmid": pmid, "doi": f"10.1000/synthetic.{pmid}",
        "title": "Synthetic article title", "journal": "Synthetic Journal", "language": "eng",
        "published_date": date(2026, 11, 1), "entry_date": date(2026, 11, 2),
        "study_type": ["journal_article", "systematic_review"], "population_tag": "human",
        "rights_class": "abstract_only", "record_revision": "v1:2026-11-02",
        "content_sha256": digest(), "first_seen_at": T0, "last_seen_at": T0,
    }
    row.update(changes)
    return row


def preprint_row(doi: str = "10.1101/2026.11.01.000001", **changes) -> dict:
    row = {
        "item_id": uuid.uuid4(), "canonical_key": f"ppr:biorxiv:{doi}", "source_id": "biorxiv",
        "kind": "preprint", "doi": doi, "preprint_server": "biorxiv", "preprint_version": 1,
        "title": "Synthetic preprint title", "study_type": ["preprint"],
        "rights_class": "preprint_licence", "licence": "cc by", "record_revision": "v1",
        "content_sha256": digest(), "first_seen_at": T0, "last_seen_at": T0,
    }
    row.update(changes)
    return row


def trial_row(nct: str = "NCT09000001", **changes) -> dict:
    row = {
        "item_id": uuid.uuid4(), "canonical_key": f"nct:{nct}", "source_id": "ctgov",
        "kind": "trial", "nct_id": nct, "title": "Synthetic trial title",
        "study_type": ["trial_registration", "interventional"], "rights_class": "registry",
        "trial_status": "recruiting", "trial_phase": "phase2|phase3",
        "record_revision": "2026-11-20", "content_sha256": digest(),
        "first_seen_at": T0, "last_seen_at": T0,
    }
    row.update(changes)
    return row


def builders(s: Seed) -> dict:
    return {
        "store_identity": lambda: {"singleton": True, "instance_id": uuid.uuid4(),
                                   "data_class": "test"},
        "source": source_row,
        "topic": topic_row,
        "fetch_cursor": lambda: {"source_id": "pubmed", "topic_key": "exam:ferritin",
                                 "covered_until": date(2026, 11, 30)},
        "item": lambda: article_row(31000777),
        "item_topic": lambda: {"item_id": s.preprint, "topic_key": "exam:ferritin",
                               "first_run_id": s.run_id},
        "item_link": lambda: {"from_item": s.article, "to_key": "pmid:31009999",
                              "relation": "erratum_in"},
        "item_text": lambda: {"item_id": s.article, "ordinal": 5, "part": "abstract",
                              "section_label": "RESULTS", "body": "Synthetic results text."},
        "owner_mark": lambda: {"item_id": s.preprint, "mark": "saved"},
        "fetch_run": lambda: {"started_at": T0, "finished_at": T0 + timedelta(minutes=9),
                              "outcome": "partial", "counts": Jsonb({"pubmed": {"new": 3}}),
                              "error_codes": ["openalex-budget-exhausted"],
                              "ctgov_data_timestamp": datetime(2026, 12, 1, 10, 0, 5)},
        "index_run": lambda: {"fetch_run_id": s.run_id, "build": "public_literature__me5l1024__v1",
                              "mode": "incremental",
                              "embedding_model": "intfloat/multilingual-e5-large",
                              "embedding_revision": "synthetic-rev-1", "dimensions": 1024,
                              "chunking_version": "c1", "started_at": T0},
        "outbound_request": lambda: {"run_id": s.run_id, "at": T0, "host": "api.crossref.org",
                                     "path": "/works", "window_from": date(2026, 11, 29),
                                     "window_to": date(2026, 12, 1), "http_status": 200,
                                     "bytes_in": 5120},
        "chunk": lambda: {"chunk_id": uuid.uuid4(), "item_id": s.article, "ordinal": 7,
                          "locator": "abstract", "body": "Synthetic ferritin chunk text.",
                          "language": "en", "token_count": 12, "body_sha256": digest(),
                          "chunking_version": "c1"},
        "ai_summary": lambda: {"item_id": s.article, "content_sha256": digest(),
                               "model": "anthropic/claude-haiku-5.5", "prompt_version": "summary_v1",
                               "state": "passed", "plain_summary": "The authors report a "
                               "synthetic finding.", "design": "systematic_review",
                               "population": "Synthetic adults", "sample_size": 120,
                               "sample_size_as_printed": "120", "follow_up": "12 weeks",
                               "main_finding": "A synthetic finding.",
                               "intervention_described": "dietary",
                               "limitations": Jsonb(["small sample"]),
                               "limitations_stated": True, "basis": "abstract",
                               "cost_usd": "0.000440", "design_disagrees_with_index": False},
        "model_request": lambda: {"at": T0, "feature": "summary",
                                  "model": "anthropic/claude-haiku-5.5", "provider": "Google",
                                  "prompt_tokens": 2100, "completion_tokens": 450,
                                  "cached_tokens": 1500, "cost_usd": "0.000440",
                                  "item_count": 1, "item_ids": [s.article],
                                  "includes_owner_question": False, "http_status": 200,
                                  "outcome": "ok"},
    }


def seed(conn) -> Seed:
    for source_id in SOURCES:
        insert(conn, "source", source_row(source_id))
    insert(conn, "topic", topic_row("exam:ferritin") | {"group_key": "iron"})
    article = insert(conn, "item", article_row(), returning="item_id")
    preprint = insert(conn, "item", preprint_row(), returning="item_id")
    trial = insert(conn, "item", trial_row(), returning="item_id")
    run_id = insert(conn, "fetch_run", {"started_at": T0}, returning="run_id")
    index_run_id = insert(conn, "index_run", builders(Seed(article, preprint, trial, run_id,
                                                           0, 0, 0))["index_run"](),
                          returning="run_id")
    request_id = insert(conn, "outbound_request", {"run_id": run_id, "at": T0,
                                                   "host": "eutils.ncbi.nlm.nih.gov",
                                                   "path": "/entrez/eutils/esearch.fcgi",
                                                   "topic_key": "exam:ferritin"},
                        returning="request_id")
    model_request_id = insert(conn, "model_request", {
        "at": T0, "feature": "price_refresh", "model": "openrouter", "includes_owner_question":
        False, "outcome": "ok"}, returning="request_id")
    insert(conn, "item_link", {"from_item": preprint, "to_key": "pmid:31000001",
                               "relation": "published_as"})
    insert(conn, "item_text", {"item_id": article, "ordinal": 0, "part": "abstract",
                               "body": "Synthetic abstract about ferritin."})
    return Seed(article, preprint, trial, run_id, index_run_id, request_id, model_request_id)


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
        conn = db.connect(MIGRATOR, autocommit=False)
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


@dataclass(frozen=True)
class Case:
    id: str
    table: str
    changes: dict
    sqlstate: str
    constraint: str
    first: dict | None = None  # inserted before the case row (unique and primary keys)
    overriding: bool = False


def C(table, constraint, changes, sqlstate=CHECK, **kwargs):
    return Case(f"{constraint}[{len(changes)}:{next(iter(changes), '')}]", table, changes,
                sqlstate, constraint, **kwargs)


SAME_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
# 0009 (RESEARCH-LIBRARY-DETAILS): failing updates in test_item_details.py.
CHECKED_IN_ITEM_DETAILS = frozenset({
    "item_authors_check", "item_sponsor_check", "item_licence_checked_by_check",
    "item_licence_checked_at_check", "chunk_vector_origin_check", "item_details_state_check",
    "item_details_tries_check", "item_details_at_check",
})  # fmt: skip
CASES = [
    C("store_identity", "store_identity_pkey", {}, UNIQUE),
    C("store_identity", "store_identity_singleton_check", {"singleton": False}),
    C("store_identity", "store_identity_data_class_check", {"data_class": "real"}),
    C("source", "source_pkey", {"source_id": "pubmed"}, UNIQUE),
    C("source", "source_source_id_check", {"source_id": "arxiv"}),
    C("source", "source_host_check", {"host": "Not A Host"}),
    C("source", "source_host_check", {"host": "localhost"}),
    C("source", "source_terms_url_check", {"terms_url": "http://example.org/terms"}),
    C("source", "source_attribution_check", {"attribution": ""}),
    C("topic", "topic_pkey", {"topic_key": "exam:ferritin", "origin": "catalogue"}, UNIQUE),
    C("topic", "topic_topic_key_check", {"topic_key": "exam:Ferritin", "origin": "catalogue"}),
    C("topic", "topic_topic_key_check", {"topic_key": "diagnosis:x", "origin": "vocabulary"}),
    C("topic", "topic_label_check", {"label": ""}),
    C("topic", "topic_group_key_check", {"group_key": "Blood-Count"}),
    C("topic", "topic_origin_check", {"origin": "catalogue"}),
    C("topic", "topic_origin_check", {"topic_key": "exam:tsh", "origin": "vocabulary"}),
    C("topic", "topic_query_version_check", {"query_version": ""}),
    C("fetch_cursor", "fetch_cursor_pkey", {}, UNIQUE, first={}),
    C("fetch_cursor", "fetch_cursor_source_id_fkey", {"source_id": "openalex"}, FOREIGN),
    C("fetch_cursor", "fetch_cursor_topic_key_check", {"topic_key": "ferritin"}),
    C("item", "item_pkey", {"item_id": SAME_ID, "canonical_key": "pmid:31000901",
                            "pmid": 31000901}, UNIQUE,
      first={"item_id": SAME_ID, "canonical_key": "pmid:31000900", "pmid": 31000900}),
    C("item", "item_canonical_key_key", {**preprint_row(), "item_id": uuid.uuid4()}, UNIQUE),
    C("item", "item_pmid_key", {**preprint_row("10.1101/2026.11.01.000777"),
                                "pmid": 31000001}, UNIQUE),
    C("item", "item_nct_id_key", {"nct_id": "NCT09000001"}, UNIQUE),
    C("item", "item_source_id_fkey", {"source_id": "openalex"}, FOREIGN),
    C("item", "item_kind_check", {"kind": "book"}),
    C("item", "item_pmid_check", {"pmid": 0, "canonical_key": "pmid:0"}),
    C("item", "item_pmcid_check", {"pmcid": "PMC"}),
    C("item", "item_doi_check", {"doi": "10.1000/UPPER"}),
    C("item", "item_doi_check", {"doi": "doi:10.1000/x"}),
    C("item", "item_nct_id_check", {"nct_id": "NCT123"}),
    C("item", "item_preprint_server_check", {"preprint_server": "arxiv"}),
    C("item", "item_preprint_version_check", {"preprint_version": 0}),
    C("item", "item_published_version_key_check", {"published_version_key": "isbn:1"}),
    C("item", "item_title_check", {"title": ""}),
    C("item", "item_journal_check", {"journal": "j" * 301}),
    C("item", "item_language_check", {"language": "English"}),
    C("item", "item_study_type_check", {"study_type": ["Systematic Review"]}),
    C("item", "item_study_type_check", {"study_type": ["review", None]}),
    C("item", "item_study_type_check", {"study_type": [f"t{i}" for i in range(25)]}),
    C("item", "item_population_tag_check", {"population_tag": "mice"}),
    C("item", "item_journal_flags_check", {"journal_flags": ["Hijacked?"]}),
    C("item", "item_status_check", {"status": "hidden"}),
    C("item", "item_status_sources_check", {"status_sources": ["europepmc"]}),
    C("item", "item_licence_check", {"licence": "CC BY"}),
    C("item", "item_rights_class_check", {"rights_class": "registry"}),
    C("item", "item_rights_class_check", {"rights_class": "proprietary"}),
    C("item", "item_trial_status_check", {"trial_status": "RECRUITING"}),
    C("item", "item_trial_phase_check", {"trial_phase": "phase2 phase3"}),
    C("item", "item_record_revision_check", {"record_revision": ""}),
    C("item", "item_content_sha256_check", {"content_sha256": b"\x00" * 16}),
    C("item", "item_seen_check", {"last_seen_at": T0 - timedelta(seconds=1)}),
    C("item", "item_canonical_key_check", {"canonical_key": "pmid:31000778"}),
    C("item", "item_canonical_key_check", {"canonical_key": "doi:10.1000/synthetic.31000777"}),
    C("item", "item_canonical_key_check", {**trial_row("NCT09000777"), "nct_id": None,
                                           "canonical_key": "nct:NCT09000777"}),
    C("item", "item_canonical_key_check", {**preprint_row("10.1101/2026.11.01.000778"),
                                           "canonical_key": "doi:10.1101/2026.11.01.000778"}),
    C("item", "item_canonical_key_check", {"pmid": None, "doi": None,
                                           "canonical_key": "pmid:31000777"}),
    C("item_topic", "item_topic_pkey", {}, UNIQUE, first={}),
    C("item_topic", "item_topic_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C("item_topic", "item_topic_topic_key_fkey", {"topic_key": "exam:tsh"}, FOREIGN),
    C("item_topic", "item_topic_first_run_id_check", {"first_run_id": 0}),
    C("item_link", "item_link_pkey", {}, UNIQUE, first={}),
    C("item_link", "item_link_from_item_fkey", {"from_item": uuid.uuid4()}, FOREIGN),
    C("item_link", "item_link_to_key_check", {"to_key": "pmid:0"}),
    C("item_link", "item_link_to_key_check", {"to_key": "ppr:arxiv:10.1000/x"}),
    C("item_link", "item_link_relation_check", {"relation": "cites"}),
    C("item_text", "item_text_pkey", {"ordinal": 0}, UNIQUE),
    C("item_text", "item_text_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C("item_text", "item_text_ordinal_check", {"ordinal": -1}),
    C("item_text", "item_text_part_check", {"part": "introduction"}),
    C("item_text", "item_text_section_label_check", {"section_label": ""}),
    C("item_text", "item_text_body_check", {"body": ""}),
    C("item_text", "item_text_body_check", {"body": "x" * 20001}),
    C("owner_mark", "owner_mark_pkey", {}, UNIQUE, first={}),
    C("owner_mark", "owner_mark_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C("owner_mark", "owner_mark_mark_check", {"mark": "liked"}),
    C("fetch_run", "fetch_run_pkey", {"run_id": "seed:run_id"}, UNIQUE, overriding=True),
    C("fetch_run", "fetch_run_outcome_check", {"outcome": "ok"}),
    C("fetch_run", "fetch_run_counts_check", {"counts": Jsonb([1, 2])}),
    C("fetch_run", "fetch_run_error_codes_check", {"error_codes": ["Free text error"]}),
    C("fetch_run", "fetch_run_error_codes_check", {"error_codes": ["a", None]}),
    C("fetch_run", "fetch_run_finished_check", {"outcome": None}),
    C("fetch_run", "fetch_run_finished_check", {"finished_at": T0 - timedelta(seconds=1)}),
    C("index_run", "index_run_pkey", {"run_id": "seed:index_run_id"}, UNIQUE, overriding=True),
    C("index_run", "index_run_fetch_run_id_fkey", {"fetch_run_id": 99999999}, FOREIGN),
    C("index_run", "index_run_build_check", {"build": "private_notes__v1"}),
    C("index_run", "index_run_mode_check", {"mode": "partial"}),
    C("index_run", "index_run_embedding_model_check", {"embedding_model": "model with spaces"}),
    C("index_run", "index_run_embedding_revision_check", {"embedding_revision": "rev 1"}),
    C("index_run", "index_run_dimensions_check", {"dimensions": 0}),
    C("index_run", "index_run_chunking_version_check", {"chunking_version": "C1"}),
    C("index_run", "index_run_outcome_check", {"outcome": "ok", "finished_at": T0}),
    C("index_run", "index_run_counts_check", {"counts": Jsonb("text")}),
    C("index_run", "index_run_error_codes_check", {"error_codes": ["Bad Code"]}),
    C("index_run", "index_run_finished_check", {"finished_at": T0}),
    C("outbound_request", "outbound_request_pkey", {"request_id": "seed:request_id"}, UNIQUE,
      overriding=True),
    C("outbound_request", "outbound_request_run_id_fkey", {"run_id": 99999999}, FOREIGN),
    C("outbound_request", "outbound_request_host_check", {"host": "openrouter.ai"}),
    C("outbound_request", "outbound_request_host_check", {"host": "example.org"}),
    C("outbound_request", "outbound_request_path_check", {"path": "/esearch.fcgi?term=x"}),
    C("outbound_request", "outbound_request_path_check", {"path": "works"}),
    C("outbound_request", "outbound_request_topic_key_check", {"topic_key": "*"}),
    C("outbound_request", "outbound_request_http_status_check", {"http_status": 99}),
    C("outbound_request", "outbound_request_bytes_in_check", {"bytes_in": -1}),
    C("outbound_request", "outbound_request_window_check", {"window_from": date(2026, 12, 2)}),
    C("chunk", "chunk_pkey", {"chunk_id": SAME_ID, "ordinal": 8}, UNIQUE,
      first={"chunk_id": SAME_ID, "ordinal": 9}),
    C("chunk", "chunk_item_id_ordinal_chunking_version_key", {"ordinal": 3}, UNIQUE,
      first={"ordinal": 3}),
    C("chunk", "chunk_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C("chunk", "chunk_ordinal_check", {"ordinal": -1}),
    C("chunk", "chunk_locator_check", {"locator": ""}),
    C("chunk", "chunk_body_check", {"body": ""}),
    C("chunk", "chunk_language_check", {"language": "EN"}),
    C("chunk", "chunk_token_count_check", {"token_count": 0}),
    C("chunk", "chunk_body_sha256_check", {"body_sha256": b"\x01"}),
    C("chunk", "chunk_chunking_version_check", {"chunking_version": ""}),
    C("chunk", "chunk_indexed_build_check", {"indexed_build": "literature_v1"}),
    C("ai_summary", "ai_summary_pkey", {"content_sha256": b"\x02" * 32}, UNIQUE,
      first={"content_sha256": b"\x02" * 32}),
    C("ai_summary", "ai_summary_item_id_fkey", {"item_id": uuid.uuid4()}, FOREIGN),
    C("ai_summary", "ai_summary_content_sha256_check", {"content_sha256": b"\x01"}),
    C("ai_summary", "ai_summary_model_check", {"model": "free text model"}),
    C("ai_summary", "ai_summary_prompt_version_check", {"prompt_version": "V1"}),
    C("ai_summary", "ai_summary_state_check", {"state": "draft"}),
    C("ai_summary", "ai_summary_state_consistency_check", {"rejection_codes": ["schema"]}),
    C("ai_summary", "ai_summary_state_consistency_check", {"plain_summary": None}),
    C("ai_summary", "ai_summary_state_consistency_check", {"state": "rejected"}),
    C("ai_summary", "ai_summary_rejection_codes_check", {"state": "rejected",
                                                         "rejection_codes": ["Has spaces"]}),
    C("ai_summary", "ai_summary_plain_summary_check", {"plain_summary": "x" * 1201}),
    C("ai_summary", "ai_summary_design_check", {"design": "Randomised Trial"}),
    C("ai_summary", "ai_summary_population_check", {"population": ""}),
    C("ai_summary", "ai_summary_sample_size_check", {"sample_size": 0}),
    C("ai_summary", "ai_summary_sample_size_as_printed_check", {"sample_size_as_printed": ""}),
    C("ai_summary", "ai_summary_follow_up_check", {"follow_up": ""}),
    C("ai_summary", "ai_summary_main_finding_check", {"main_finding": "x" * 601}),
    C("ai_summary", "ai_summary_intervention_described_check", {"intervention_described": ""}),
    C("ai_summary", "ai_summary_limitations_check", {"limitations": Jsonb({"a": 1})}),
    C("ai_summary", "ai_summary_limitations_check", {"limitations": Jsonb(["a", "b", "c", "d"])}),
    C("ai_summary", "ai_summary_basis_check", {"basis": "web"}),
    C("ai_summary", "ai_summary_cost_usd_check", {"cost_usd": "-0.000001"}),
    C("ai_summary", "ai_summary_design_disagrees_with_index_check",
      {"design_disagrees_with_index": True}),
    C("ai_summary", "ai_summary_design_disagrees_with_index_check",
      {"design_disagrees_with_index": True, "design": "unclear", "state": "rejected",
       "rejection_codes": ["blocked:dose:main_finding"], "plain_summary": None}),
    C("model_request", "model_request_pkey", {"request_id": "seed:model_request_id"}, UNIQUE,
      overriding=True),
    C("model_request", "model_request_feature_check", {"feature": "chat"}),
    C("model_request", "model_request_model_check", {"model": "what does my ferritin mean"}),
    C("model_request", "model_request_provider_check", {"provider": "Google; drop"}),
    C("model_request", "model_request_prompt_tokens_check", {"prompt_tokens": -1}),
    C("model_request", "model_request_completion_tokens_check", {"completion_tokens": -1}),
    C("model_request", "model_request_cached_tokens_check", {"cached_tokens": -1}),
    C("model_request", "model_request_cost_usd_check", {"cost_usd": "-1"}),
    C("model_request", "model_request_item_count_check", {"item_count": -1, "item_ids": []}),
    C("model_request", "model_request_item_ids_check", {"item_ids": [uuid.uuid4(),
                                                                     uuid.uuid4()]}),
    C("model_request", "model_request_item_ids_check", {"item_count": 2,
                                                        "item_ids": [uuid.uuid4(), None]}),
    C("model_request", "model_request_includes_owner_question_check",
      {"includes_owner_question": True, "question_chars": 40}),
    C("model_request", "model_request_includes_owner_question_check",
      {"feature": "answer", "includes_owner_question": False}),
    C("model_request", "model_request_question_chars_check", {"question_chars": 40}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "answer", "includes_owner_question": True, "question_chars": None}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "expand", "includes_owner_question": True, "question_chars": 0}),
    C("model_request", "model_request_http_status_check", {"http_status": 600}),
    C("model_request", "model_request_outcome_check", {"outcome": "the owner asked about x"}),
    # 0006 chat (CHAT-01, HEALTH_PAGE_AND_CHAT 7.6; M5 with HB-1). Checks fire in name order.
    C("model_request", "model_request_feature_check", {"feature": "nutrition"}),
    C("model_request", "model_request_feature_check", {"feature": "chat_summary"}),
    C("model_request", "model_request_includes_owner_question_check",
      {"feature": "chat_answer", "includes_owner_question": False}),
    C("model_request", "model_request_includes_owner_question_check",
      {"feature": "nutrition_targets", "includes_owner_question": False}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "chat_expand", "includes_owner_question": True, "question_chars": None}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "chat_answer", "includes_owner_question": True, "question_chars": 2001}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "nutrition_plan", "includes_owner_question": True, "question_chars": 0}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "price_refresh", "question_chars": 12}),
    # The answer step never receives the owner block (HB-1): its flag is always false.
    C("model_request", "model_request_includes_owner_data_check",
      {"feature": "chat_answer", "includes_owner_question": True, "question_chars": 30,
       "includes_owner_data": True, "owner_item_count": 2}),
    C("model_request", "model_request_includes_owner_data_check",
      {"feature": "answer", "includes_owner_question": True, "question_chars": 30,
       "includes_owner_data": True, "owner_item_count": 2}),
    C("model_request", "model_request_includes_owner_data_check",
      {"includes_owner_data": True, "owner_item_count": 1}),
    C("model_request", "model_request_owner_item_count_check",
      {"feature": "chat_expand", "includes_owner_question": True, "question_chars": 30,
       "includes_owner_data": True, "owner_item_count": None}),
    C("model_request", "model_request_owner_item_count_check",
      {"feature": "chat_rerank", "includes_owner_question": True, "question_chars": 30,
       "includes_owner_data": True, "owner_item_count": 0}),
    C("model_request", "model_request_owner_item_count_check",
      {"feature": "chat_expand", "includes_owner_question": True, "question_chars": 30,
       "includes_owner_data": False, "owner_item_count": 3}),
    C("model_request", "model_request_owner_item_count_check", {"owner_item_count": 1}),
    # 0008 Ask me (ASKME-02; ASK_ME 9.2, M3). The builder row lists one paper ID.
    C("model_request", "model_request_askme_item_ids_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": 40}),
    C("model_request", "model_request_askme_item_ids_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": 40,
       "item_count": 8, "includes_owner_data": True, "owner_item_count": 3}),
    C("model_request", "model_request_feature_check", {"feature": "askme"}),
    C("model_request", "model_request_includes_owner_question_check",
      {"feature": "askme_answer", "includes_owner_question": False, "item_ids": []}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": None,
       "item_ids": []}),
    C("model_request", "model_request_question_chars_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": 2001,
       "item_ids": []}),
    # The owner_item_count rule is unchanged for the new feature.
    C("model_request", "model_request_owner_item_count_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": 40,
       "item_ids": [], "includes_owner_data": True, "owner_item_count": 0}),
    C("model_request", "model_request_owner_item_count_check",
      {"feature": "askme_answer", "includes_owner_question": True, "question_chars": 40,
       "item_ids": [], "includes_owner_data": False, "owner_item_count": 2}),
]
VALID_TABLES = sorted(set(TABLES) - {"store_identity"})


def resolve(changes: dict, s: Seed) -> dict:
    return {k: getattr(s, v[5:]) if isinstance(v, str) and v.startswith("seed:") else v
            for k, v in changes.items()}


def build(table: str, s: Seed, changes: dict) -> dict:
    return {**builders(s)[table](), **resolve(changes, s)}


@postgres
@pytest.mark.parametrize("table", VALID_TABLES)
def test_valid_row_inserts(tx, table):
    insert(tx.conn, table, build(table, tx.seed, {}))


@postgres
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_constraint_rejects_invalid_insert(tx, case):
    conn = tx.conn
    if case.first is not None:
        insert(conn, case.table, build(case.table, tx.seed, case.first))
    with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
        insert(conn, case.table, build(case.table, tx.seed, case.changes),
               overriding=case.overriding)
    assert (excinfo.value.sqlstate, excinfo.value.diag.constraint_name) == (
        case.sqlstate, case.constraint)


@postgres
@pytest.mark.parametrize("table", TABLES)
def test_not_null_columns_reject_null(tx, table):
    conn = tx.conn
    columns = [r[0] for r in conn.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
        " AND NOT attisdropped AND attnotnull AND attidentity = '' AND attgenerated = ''"
        " ORDER BY attnum", (f"research.{table}",))]
    assert columns, table
    for column in columns:
        with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
            insert(conn, table, build(table, tx.seed, {column: None}))
        assert (excinfo.value.sqlstate, excinfo.value.diag.column_name) == (NOT_NULL, column)


@postgres
def test_every_constraint_has_a_failing_insert_test(shared):
    rows = shared.conn.execute(
        "SELECT c.conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace"
        " WHERE n.nspname = 'research' AND c.contype <> 'n'"
        " AND c.conrelid <> 'research.schema_migrations'::regclass"
        " UNION SELECT i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid"
        " JOIN pg_namespace n ON n.oid = i.relnamespace WHERE n.nspname = 'research'"
        " AND x.indisunique AND x.indrelid <> 'research.schema_migrations'::regclass"
        " AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = x.indexrelid"
        " AND c.contype IN ('p', 'u', 'x'))"
    ).fetchall()
    shared.conn.rollback()
    # 0007's two tables have their failing-insert cases in test_interval_schema.py, and 0009's
    # checks theirs in test_item_details.py.
    present = {row[0] for row in rows
               if not row[0].startswith(("interval_extraction_", "interval_mention_"))
               and row[0] not in CHECKED_IN_ITEM_DETAILS}
    covered = {case.constraint for case in CASES}
    assert present - covered == set(), "constraints without a failing-insert case"
    assert covered - present == set(), "cases name constraints that do not exist"


@postgres
def test_index_set_is_as_designed(shared):
    rows = shared.conn.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'research'"
        " AND tablename <> 'schema_migrations' ORDER BY 1").fetchall()
    shared.conn.rollback()
    names = {name for name, _ in rows}
    secondary = {name for name in names if not name.endswith(("_pkey", "_key"))}
    assert secondary == {
        "item_published_date", "item_study_type", "item_doi", "item_topic_topic",
        "item_link_target", "outbound_request_at", "chunk_body_tsv", "chunk_unindexed",
        "model_request_at", "interval_mention_topic", "chunk_version_item",  # 0009
    }
    definitions = dict(rows)
    assert "WHERE (doi IS NOT NULL)" in definitions["item_doi"]
    assert "WHERE (indexed_build IS NULL)" in definitions["chunk_unindexed"]
    assert "USING gin (body_tsv)" in definitions["chunk_body_tsv"]


# --------------------------------------------------------------------------- behaviour


def item_row(item: normalise.Item) -> dict:
    """The store's mapping of an Item to research.item (RESEARCH-11 writes the real one)."""
    return {
        "item_id": uuid.uuid4(), "canonical_key": item.canonical_key, "source_id": item.source_id,
        "kind": item.kind, "pmid": item.pmid, "pmcid": item.pmcid, "doi": item.doi,
        "nct_id": item.nct_id, "preprint_server": item.preprint_server,
        "preprint_version": item.preprint_version,
        "published_version_key": item.published_version_key, "title": item.title,
        "journal": item.journal, "language": item.language,
        "published_date": item.published_date, "entry_date": item.entry_date,
        "study_type": list(item.study_type), "population_tag": item.population_tag,
        "journal_flags": list(item.journal_flags), "status": item.status,
        "status_sources": list(item.status_sources), "licence": item.licence,
        "rights_class": item.rights_class, "is_open_access": item.is_open_access,
        "trial_status": item.trial_status, "trial_phase": item.trial_phase,
        "record_revision": item.record_revision,
        "content_sha256": normalise.content_sha256(item),
        "first_seen_at": T0, "last_seen_at": T0,
    }


def sample_items() -> list[normalise.Item]:
    texts = normalise.make_texts([("abstract", "BACKGROUND", "Synthetic background."),
                                  ("abstract", "RESULTS", "Synthetic results.")])
    article = normalise.Item(
        kind="article", source_id="pubmed", title="Synthetic ferritin review",
        record_revision="v1:2026-11-02", pmid=39000001, pmcid="PMC9000001",
        doi="10.1000/synthetic.a", journal="Synthetic Journal", language="eng",
        published_date=date(2026, 11, 1), study_type=("systematic_review", "journal_article"),
        population_tag="human", status="corrected", status_sources=("pubmed", "crossref"),
        licence="cc by", is_open_access=True, texts=texts,
        links=(normalise.Link("erratum_in", "pmid:39000002"),
               normalise.Link("trial_of", "nct:NCT09900001")),
        topics=frozenset({"exam:ferritin"}),
    )
    doi_only = normalise.Item(kind="article", source_id="pubmed", title="Synthetic DOI-only",
                              record_revision="v1", doi="10.1000/synthetic.b",
                              journal_flags=("is_in_doaj",))
    preprint = normalise.Item(
        kind="preprint", source_id="biorxiv", title="Synthetic preprint", record_revision="v2",
        doi="10.1101/2026.10.01.900001", preprint_server="medrxiv", preprint_version=2,
        published_version_key="doi:10.1000/synthetic.a", study_type=("preprint",),
        status="withdrawn", status_sources=("biorxiv",), licence="cc by nc nd",
        links=(normalise.Link("published_as", "doi:10.1000/synthetic.a"),),
    )
    pubmed_preprint = normalise.Item(kind="preprint", source_id="pubmed",
                                     title="Synthetic PubMed preprint", record_revision="v1",
                                     pmid=39000003, study_type=("preprint",))
    trial = normalise.Item(
        kind="trial", source_id="ctgov", title="Synthetic trial", record_revision="2026-11-20",
        nct_id="NCT09900001", language="eng", study_type=("trial_registration",),
        trial_status="recruiting", trial_phase="phase2|phase3",
        texts=normalise.make_texts([("trial_summary", None, "Synthetic trial summary.")]),
        links=(normalise.Link("publication_of", "pmid:39000001"),),
    )
    return [article, doi_only, preprint, pubmed_preprint, trial]


@postgres
def test_normalised_items_of_every_kind_fit_and_round_trip(research_db):
    items = sample_items()
    with research_db.connect(JOB) as conn:
        for source_id in ("pubmed", "biorxiv", "ctgov"):
            insert(conn, "source", source_row(source_id))
        insert(conn, "topic", topic_row("exam:ferritin"))
        run_id = insert(conn, "fetch_run", {"started_at": T0}, returning="run_id")
        for item in items:
            item_id = insert(conn, "item", item_row(item), returning="item_id")
            for text in item.texts:
                insert(conn, "item_text", {"item_id": item_id, "ordinal": text.ordinal,
                                           "part": text.part, "section_label": text.section_label,
                                           "body": text.body})
            for link in item.links:
                insert(conn, "item_link", {"from_item": item_id, "to_key": link.to_key,
                                           "relation": link.relation})
            for topic in item.topics:
                insert(conn, "item_topic", {"item_id": item_id, "topic_key": topic,
                                            "first_run_id": run_id})
        rows = conn.execute(
            "SELECT canonical_key, kind, rights_class, content_sha256 FROM research.item"
            " ORDER BY canonical_key").fetchall()
    assert rows == sorted(
        (i.canonical_key, i.kind, i.rights_class, normalise.content_sha256(i)) for i in items)


@postgres
def test_deleting_an_item_cascades_its_derived_rows_but_keeps_owner_marks(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
        b = builders(s)
        insert(conn, "chunk", b["chunk"]())
        insert(conn, "ai_summary", b["ai_summary"]())
        insert(conn, "item_topic", {"item_id": s.article, "topic_key": "exam:ferritin",
                                    "first_run_id": s.run_id})
        insert(conn, "item_link", {"from_item": s.article, "to_key": "nct:NCT09000001",
                                   "relation": "trial_of"})
        insert(conn, "owner_mark", {"item_id": s.preprint, "mark": "hidden"})
        conn.execute("DELETE FROM research.item WHERE item_id = %s", (s.article,))
        for table, column in (("item_text", "item_id"), ("chunk", "item_id"),
                              ("ai_summary", "item_id"), ("item_topic", "item_id"),
                              ("item_link", "from_item")):
            count = conn.execute(
                sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
                    sql.Identifier("research", table), sql.Identifier(column)),
                (s.article,)).fetchone()[0]
            assert count == 0, table
        with pytest.raises(psycopg.errors.ForeignKeyViolation) as excinfo:
            conn.execute("DELETE FROM research.item WHERE item_id = %s", (s.preprint,))
        assert excinfo.value.diag.constraint_name == "owner_mark_item_id_fkey"
        # A pruned fetch_run leaves its request log and index runs, unlinked.
        conn.execute("DELETE FROM research.fetch_run WHERE run_id = %s", (s.run_id,))
        assert conn.execute("SELECT run_id FROM research.outbound_request WHERE request_id = %s",
                            (s.request_id,)).fetchone()[0] is None
        assert conn.execute("SELECT fetch_run_id FROM research.index_run WHERE run_id = %s",
                            (s.index_run_id,)).fetchone()[0] is None


@postgres
def test_job_and_ui_write_what_their_features_need(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
    b = builders(s)
    with research_db.connect(JOB) as conn:
        # No sequence grant is needed for identity columns.
        run_id = insert(conn, "fetch_run", {"started_at": T0}, returning="run_id")
        conn.execute("UPDATE research.fetch_run SET finished_at = %s, outcome = 'done',"
                     " counts = %s, ctgov_data_timestamp = %s WHERE run_id = %s",
                     (T0 + timedelta(minutes=5), Jsonb({"openalex": {"requests": 3}}),
                      datetime(2026, 12, 1, 10, 0, 5), run_id))
        insert(conn, "outbound_request", b["outbound_request"]() | {"run_id": run_id})
        conn.execute("DELETE FROM research.outbound_request WHERE at < %s",
                     (T0 - timedelta(days=90),))
        insert(conn, "chunk", b["chunk"]())
        conn.execute("UPDATE research.chunk SET indexed_build = %s WHERE indexed_build IS NULL",
                     ("public_literature__me5l1024__v1",))
        conn.execute("DELETE FROM research.item_text WHERE item_id = %s", (s.article,))
        summary = b["ai_summary"]()
        insert(conn, "ai_summary", summary)
        # A design that disagrees with the index is stored as 'unclear' with the flag set.
        flagged = b["ai_summary"]() | {"design": "unclear", "design_disagrees_with_index": True}
        insert(conn, "ai_summary", flagged)
        conn.execute("DELETE FROM research.ai_summary WHERE content_sha256 = %s",
                     (flagged["content_sha256"],))
        conn.execute(
            "INSERT INTO research.ai_summary (item_id, content_sha256, model, prompt_version,"
            " state, rejection_codes, basis, cost_usd) VALUES (%s, %s, %s, %s, 'rejected',"
            " %s, 'abstract', 0) ON CONFLICT (item_id, content_sha256, model, prompt_version)"
            " DO UPDATE SET state = excluded.state, rejection_codes = excluded.rejection_codes,"
            " plain_summary = NULL",
            (summary["item_id"], summary["content_sha256"], summary["model"],
             summary["prompt_version"], ["numerical_fidelity"]))
        conn.execute("DELETE FROM research.ai_summary WHERE item_id = %s", (s.article,))
        insert(conn, "model_request", b["model_request"]())
        spent = conn.execute("SELECT sum(cost_usd) FROM research.model_request WHERE at >= %s"
                             " AND at < %s", (T0, T0 + timedelta(days=1))).fetchone()[0]
        assert str(spent) == "0.000440"
        assert conn.execute("SELECT count(*) FROM research.owner_mark").fetchone()[0] == 0
    with research_db.connect(UI) as conn:
        insert(conn, "owner_mark", {"item_id": s.preprint, "mark": "saved"})
        conn.execute("UPDATE research.owner_mark SET mark = 'hidden' WHERE item_id = %s",
                     (s.preprint,))
        conn.execute("DELETE FROM research.owner_mark WHERE item_id = %s", (s.preprint,))
        insert(conn, "model_request", {
            "at": T0, "feature": "answer", "model": "anthropic/claude-sonnet-5.5",
            "includes_owner_question": True, "question_chars": 87, "item_count": 2,
            "item_ids": [s.article, s.preprint], "cost_usd": "0.017000", "outcome": "ok"})


@postgres
def test_full_text_fallback_column_is_generated(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
        insert(conn, "chunk", builders(s)["chunk"]() | {"body": "Ferritina e ferro sérico."})
        found = conn.execute(
            "SELECT count(*) FROM research.chunk WHERE body_tsv @@ to_tsquery('simple', %s)",
            ("ferritina",)).fetchone()[0]
        assert found == 1
        with pytest.raises(psycopg.errors.GeneratedAlways):
            conn.execute("UPDATE research.chunk SET body_tsv = to_tsvector('simple', 'x')")


@postgres
def test_model_request_has_no_column_for_question_prompt_or_answer(research_db):
    with research_db.connect() as conn:
        columns = [r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'research'"
            " AND table_name = 'model_request' ORDER BY ordinal_position")]
    assert columns == [
        "request_id", "at", "feature", "model", "provider", "prompt_tokens", "completion_tokens",
        "cached_tokens", "cost_usd", "item_count", "item_ids", "includes_owner_question",
        "question_chars", "http_status", "outcome", "includes_owner_data", "owner_item_count",
    ]


# --------------------------------------------------------------------------- 0006 chat (CHAT-01)

MODEL_REQUEST_COLUMNS = (
    "at", "feature", "model", "provider", "prompt_tokens", "completion_tokens", "cached_tokens",
    "cost_usd", "item_count", "item_ids", "includes_owner_question", "question_chars",
    "http_status", "outcome",
)  # fmt: skip


@postgres
def test_chat_and_nutrition_rows_fit_and_owner_data_only_where_allowed(research_db):
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
    rows = [
        {"feature": "chat_expand", "question_chars": 27, "includes_owner_data": True,
         "owner_item_count": 2},
        {"feature": "chat_rerank", "question_chars": 27, "item_count": 2,
         "item_ids": [s.article, s.preprint], "includes_owner_data": True, "owner_item_count": 1},
        {"feature": "chat_answer", "question_chars": 27, "item_count": 1, "item_ids": [s.article]},
        {"feature": "chat_expand", "question_chars": 2000},
        # Nutrition rows may carry no question length (ADR-019), with or without owner data.
        {"feature": "nutrition_plan", "question_chars": None, "includes_owner_data": True,
         "owner_item_count": 3},
        {"feature": "nutrition_targets", "question_chars": 40},
        {"feature": "nutrition_targets", "question_chars": None},
    ]  # fmt: skip
    with research_db.connect(UI) as conn:
        for row in rows:
            insert(conn, "model_request", {
                "at": T0, "model": "anthropic/claude-haiku-5.5", "includes_owner_question": True,
                "cost_usd": "0.000100", "outcome": "ok", **row})  # fmt: skip
        stored = conn.execute(
            "SELECT feature, question_chars, includes_owner_data, owner_item_count"
            " FROM research.model_request WHERE feature <> 'price_refresh' ORDER BY request_id"
        ).fetchall()
    assert stored == [
        (r["feature"], r["question_chars"], r.get("includes_owner_data", False),
         r.get("owner_item_count")) for r in rows
    ]  # fmt: skip


@postgres
def test_spend_ledger_inserts_match_the_columns(research_db):
    """spend.INSERT_SQL leaves the 0006 columns to their defaults; INSERT_OWNER_SQL names them
    (CHAT-02 wrote both before this migration existed)."""
    from api.research import spend
    from api.research.store import BorrowedConnection

    records = [
        spend.ModelRequestRecord(
            at=T0, feature="chat_answer", model="anthropic/claude-sonnet-5.5", outcome="ok",
            includes_owner_question=True, cost_usd="0.0213", provider="Amazon Bedrock",
            prompt_tokens=9000, completion_tokens=800, item_count=1,
            item_ids=("5e5e0000-0000-4000-8000-000000000001",), question_chars=27,
            http_status=200),
        spend.ModelRequestRecord(
            at=T0 + timedelta(seconds=1), feature="chat_expand",
            model="anthropic/claude-haiku-5.5", outcome="ok", includes_owner_question=True,
            cost_usd="0.0004", question_chars=27, includes_owner_data=True, owner_item_count=2),
        spend.ModelRequestRecord(
            at=T0 + timedelta(seconds=2), feature="nutrition_targets",
            model="anthropic/claude-haiku-5.5", outcome="ok", includes_owner_question=True,
            cost_usd="0.0010", question_chars=1, includes_owner_data=True, owner_item_count=5),
        spend.ModelRequestRecord(
            at=T0 + timedelta(seconds=3), feature="summary", model="anthropic/claude-haiku-5.5",
            outcome="ok", includes_owner_question=False, cost_usd="0.0003"),
    ]  # fmt: skip
    with research_db.connect(UI) as conn:
        ledger = spend.PostgresLedger(BorrowedConnection(conn))
        for record in records:
            ledger.record(record)
        assert ledger.spent(spend.QUESTION_FEATURES, T0, T0 + timedelta(days=1)) == Decimal(
            "0.0227")
        stored = conn.execute(
            "SELECT feature, includes_owner_question, question_chars, includes_owner_data,"
            " owner_item_count, cost_usd FROM research.model_request ORDER BY at").fetchall()
    assert stored == [
        ("chat_answer", True, 27, False, None, Decimal("0.021300")),
        ("chat_expand", True, 27, True, 2, Decimal("0.000400")),
        ("nutrition_targets", True, 1, True, 5, Decimal("0.001000")),
        ("summary", False, None, False, None, Decimal("0.000300")),
    ]
    # Every record field is a column, and the two owner fields are the 0006 ones.
    assert set(records[0].as_row()) == set(MODEL_REQUEST_COLUMNS) | {
        "includes_owner_data", "owner_item_count"}


@postgres
def test_0006_upgrades_a_database_holding_rows_without_changing_or_rewriting_them(
    empty_research_db,
):
    db = empty_research_db
    with db.connect(MIGRATOR) as conn:
        out = io.StringIO()
        assert migrate.apply(
            conn, MIGRATIONS, schema="research", expect_class="test",
            initialize=migrate.InitializeIdentity("test"), target=5, no_backup=True, out=out,
        ) == migrate.EXIT_OK, out.getvalue()  # fmt: skip
        s = seed(conn)
    old_rows = [
        {"feature": "summary", "includes_owner_question": False, "item_count": 1,
         "item_ids": [s.article], "cost_usd": "0.000440"},
        {"feature": "answer", "includes_owner_question": True, "question_chars": 87,
         "item_count": 2, "item_ids": [s.article, s.preprint], "cost_usd": "0.017000"},
        {"feature": "expand", "includes_owner_question": True, "question_chars": 1},
        {"feature": "embed_bulk", "includes_owner_question": False, "item_count": 40},
    ]  # fmt: skip
    with db.connect(JOB) as conn:
        insert(conn, "model_request", {"at": T0, "model": "anthropic/claude-haiku-5.5",
                                       "outcome": "ok", **old_rows[0]})  # fmt: skip
        insert(conn, "model_request", {"at": T0, "model": "intfloat/multilingual-e5-large",
                                       "outcome": "ok", **old_rows[3]})  # fmt: skip
    with db.connect(UI) as conn:
        for row in old_rows[1:3]:
            insert(conn, "model_request", {"at": T0, "model": "anthropic/claude-sonnet-5.5",
                                           "outcome": "rejected", **row})  # fmt: skip
    listing = sql.SQL("SELECT {} FROM research.model_request ORDER BY request_id").format(
        sql.SQL(", ").join(map(sql.Identifier, ("request_id", *MODEL_REQUEST_COLUMNS))))
    with db.connect(MIGRATOR) as conn:
        before = conn.execute(listing).fetchall()
        filenode = conn.execute(
            "SELECT pg_relation_filenode('research.model_request')").fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            insert(conn, "model_request", {"at": T0, "feature": "chat_answer", "model": "m",
                                           "includes_owner_question": True,
                                           "question_chars": 5, "outcome": "ok"})  # fmt: skip
        out = io.StringIO()
        assert migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                             no_backup=True, out=out) == migrate.EXIT_OK, out.getvalue()
        assert "applied 0006_chat" in out.getvalue()
        after = conn.execute(listing).fetchall()
        added = conn.execute(
            "SELECT includes_owner_data, owner_item_count FROM research.model_request"
            " ORDER BY request_id").fetchall()
        # A constant default is metadata only: the table file is the same one.
        assert conn.execute(
            "SELECT pg_relation_filenode('research.model_request')").fetchone()[0] == filenode
        assert migrate.status(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK
    assert after == before and len(before) == len(old_rows) + 1  # plus the seed's price row
    assert added == [(False, None)] * len(before)
    with db.connect(UI) as conn:
        insert(conn, "model_request", {"at": T0, "feature": "chat_answer", "model": "m",
                                       "includes_owner_question": True, "question_chars": 5,
                                       "outcome": "ok"})  # fmt: skip
        assert migrate.verify(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK


# --------------------------------------------------------------------------- 0008 Ask me (ASKME-02)

# Every feature allowed before 0008, with its 0006/0007 question rule.
PRE_0008_FEATURES = (
    "summary", "embed_bulk", "expand", "rerank", "answer", "price_refresh", "chat_expand",
    "chat_rerank", "chat_answer", "nutrition_plan", "nutrition_targets", "interval_extract",
)  # fmt: skip
PRE_0008_QUESTION_FEATURES = {"expand", "rerank", "answer", "chat_expand", "chat_rerank",
                              "chat_answer", "nutrition_plan", "nutrition_targets"}  # fmt: skip
CHANGED_BY_0008 = {
    "model_request_feature_check", "model_request_includes_owner_question_check",
    "model_request_question_chars_check", "model_request_includes_owner_data_check",
}


def askme_row(**changes) -> dict:
    """One Ask me attempt as ASK_ME 2.3 records it: counts only, no paper ID (M3)."""
    return {"at": T0, "feature": "askme_answer", "model": "anthropic/claude-sonnet-5.5",
            "provider": "Google", "prompt_tokens": 9000, "completion_tokens": 900,
            "cost_usd": "0.031000", "item_count": 8, "item_ids": [],
            "includes_owner_question": True, "question_chars": 120, "http_status": 200,
            "outcome": "ok", **changes}  # fmt: skip


def research_catalogue(conn) -> dict:
    """Columns, constraints, indexes, grants and table files of the research schema."""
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


@postgres
def test_askme_rows_fit_with_and_without_owner_data(research_db):
    with research_db.connect(MIGRATOR) as conn:
        seed(conn)
    rows = [
        askme_row(),  # own data off
        askme_row(includes_owner_data=True, owner_item_count=60, item_count=0),  # no papers
        askme_row(question_chars=1, outcome="http-error", http_status=502, cost_usd="0"),
        askme_row(question_chars=2000, includes_owner_data=True, owner_item_count=1),
    ]
    with research_db.connect(UI) as conn:  # the dashboard writes the Ask me ledger rows
        for row in rows:
            insert(conn, "model_request", row)
        stored = conn.execute(
            "SELECT feature, item_count, item_ids, includes_owner_question, question_chars,"
            " includes_owner_data, owner_item_count FROM research.model_request"
            " WHERE feature = 'askme_answer' ORDER BY request_id").fetchall()
    assert stored == [
        ("askme_answer", r["item_count"], [], True, r["question_chars"],
         r.get("includes_owner_data", False), r.get("owner_item_count")) for r in rows
    ]  # fmt: skip


@postgres
def test_askme_canary_paper_id_never_reaches_model_request(research_db):
    """AM20 (M3): a paper ID sent with an Ask me question cannot be stored beside it."""
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
    canary = s.article
    with research_db.connect(UI) as conn:
        for changes in ({}, {"includes_owner_data": True, "owner_item_count": 4}):
            with pytest.raises(psycopg.errors.CheckViolation) as excinfo, conn.transaction():
                insert(conn, "model_request", askme_row(item_ids=[canary], **changes))
            assert excinfo.value.diag.constraint_name == "model_request_askme_item_ids_check"
        # The same ID is still fine for a public-only feature, and an Ask me row with counts only.
        insert(conn, "model_request", {"at": T0, "feature": "summary", "model": "m",
                                       "includes_owner_question": False, "item_count": 1,
                                       "item_ids": [canary], "outcome": "ok"})  # fmt: skip
        insert(conn, "model_request", askme_row())
        linked = conn.execute(
            "SELECT count(*) FROM research.model_request"
            " WHERE feature = 'askme_answer' AND %s = ANY(item_ids)", (canary,)).fetchone()[0]
        anywhere = conn.execute(
            "SELECT count(*) FROM research.model_request WHERE feature = 'askme_answer'"
            " AND cardinality(item_ids) > 0").fetchone()[0]
    assert linked == 0 and anywhere == 0


@postgres
def test_0008_keeps_old_rows_and_grants_and_changes_only_the_checks(empty_research_db):
    db = empty_research_db
    with db.connect(MIGRATOR) as conn:
        out = io.StringIO()
        assert migrate.apply(
            conn, MIGRATIONS, schema="research", expect_class="test",
            initialize=migrate.InitializeIdentity("test"), target=7, no_backup=True, out=out,
        ) == migrate.EXIT_OK, out.getvalue()  # fmt: skip
        s = seed(conn)
    with db.connect(JOB) as conn:
        for feature in PRE_0008_FEATURES:
            asks = feature in PRE_0008_QUESTION_FEATURES
            insert(conn, "model_request", {
                "at": T0, "feature": feature, "model": "anthropic/claude-haiku-5.5",
                "outcome": "ok", "includes_owner_question": asks,
                "question_chars": 12 if asks else None, "item_count": 2,
                "item_ids": [s.article, s.preprint], "cost_usd": "0.000100"})  # fmt: skip
    with db.connect(UI) as conn:
        insert(conn, "model_request", {
            "at": T0, "feature": "chat_expand", "model": "anthropic/claude-haiku-5.5",
            "outcome": "ok", "includes_owner_question": True, "question_chars": 30,
            "includes_owner_data": True, "owner_item_count": 2})  # fmt: skip
        with pytest.raises(psycopg.errors.CheckViolation) as excinfo, conn.transaction():
            insert(conn, "model_request", askme_row())
        assert excinfo.value.diag.constraint_name == "model_request_feature_check"
    listing = "SELECT * FROM research.model_request ORDER BY request_id"
    with db.connect(MIGRATOR) as conn:
        rows_before = conn.execute(listing).fetchall()
        before = research_catalogue(conn)
        out = io.StringIO()
        assert migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                             target=8, no_backup=True, out=out) == migrate.EXIT_OK, out.getvalue()
        assert "applied 0008_askme" in out.getvalue()
        assert conn.execute(listing).fetchall() == rows_before
        after = research_catalogue(conn)
        # Later files (0009+) are checked in their own tests.
        assert migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                             no_backup=True, out=io.StringIO()) == migrate.EXIT_OK
        assert migrate.status(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK
    changed = {name for name, definition in before["constraints"].items()
               if after["constraints"].get(name) != definition}
    assert changed == CHANGED_BY_0008
    assert set(after["constraints"]) - set(before["constraints"]) == {
        "model_request_askme_item_ids_check"}
    assert "'askme_answer'::text" in after["constraints"]["model_request_askme_item_ids_check"]
    for name in CHANGED_BY_0008:
        assert "'askme_answer'::text" in after["constraints"][name], name
        assert "'askme_answer'" not in before["constraints"][name], name
    feature_check = after["constraints"]["model_request_feature_check"]
    for feature in PRE_0008_FEATURES:
        assert f"'{feature}'::text" in feature_check, feature
    # The owner_item_count rule, columns, indexes and grants are exactly as before.
    assert after["constraints"]["model_request_owner_item_count_check"] == (
        before["constraints"]["model_request_owner_item_count_check"])
    assert after["columns"] == before["columns"]
    assert after["indexes"] == before["indexes"]
    assert after["grants"] == before["grants"]
    # Replacing and adding a CHECK validates the rows but does not rewrite the table.
    assert after["files"] == before["files"]
    with db.connect(UI) as conn:
        insert(conn, "model_request", askme_row(includes_owner_data=True, owner_item_count=3))
        assert migrate.verify(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK


# --------------------------------------------------------------------------- research_storage, end to end


def write_profile(root: Path, server) -> Path:
    (root / "storage" / "secrets").mkdir(parents=True)
    (root / "storage" / "storage.json").write_text(json.dumps({
        "version": 1, "data_class": "real",
        "postgres": {"host": server.host, "port": server.port, "database": "phi_local"}}),
        encoding="utf-8")
    return root


@postgres
def test_storage_creates_the_database_when_missing(postgres_server, research_roles,
                                                   health_standin):
    name = f"phi_test_{secrets.token_hex(6)}"
    try:
        with postgres_server.connect(autocommit=True) as conn:
            steps = research_storage.provisioning_steps(
                research_roles.passwords, database=name, health_database=health_standin)
            research_storage.PsycopgAdmin(conn).run(steps)
            research_storage.PsycopgAdmin(conn).run(steps)  # idempotent
            owner = conn.execute("SELECT pg_get_userbyid(datdba) FROM pg_database"
                                 " WHERE datname = %s", (name,)).fetchone()
            assert owner == (MIGRATOR,)
            encoding = conn.execute("SELECT pg_encoding_to_char(encoding) FROM pg_database"
                                    " WHERE datname = %s", (name,)).fetchone()[0]
            assert encoding == "UTF8"
    finally:
        with postgres_server.connect(autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(name)))


@postgres
def test_storage_refuses_a_database_owned_by_another_role(postgres_server, research_roles,
                                                          health_standin, research_kit):
    database = postgres_server.create_database()
    try:
        research_kit.give_to(postgres_server, database.name, "phi_migrator")
        with (
            postgres_server.connect(autocommit=True) as conn,
            pytest.raises(research_storage.StorageError, match="not owned by"),
        ):
            research_storage.PsycopgAdmin(conn).run(research_storage.provisioning_steps(
                research_roles.passwords, database=database.name,
                health_database=health_standin))
    finally:
        postgres_server.drop_database(database.name)


@postgres
def test_storage_check_fails_when_a_health_role_can_connect(research_db, research_roles,
                                                            postgres_server, health_standin):
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO phi_app").format(
            sql.Identifier(research_db.name)))
        with pytest.raises(research_storage.StorageError,
                           match="phi_app can connect to the research database"):
            research_storage.PsycopgAdmin(conn).run([research_storage.Step(
                research_storage.verification_sql(database=research_db.name,
                                                  health_database=health_standin))])
        # init itself repairs it: its REVOKE runs before the check.
        research_storage.PsycopgAdmin(conn).run(research_storage.provisioning_steps(
            research_roles.passwords, database=research_db.name, health_database=health_standin))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO PUBLIC").format(
            sql.Identifier(health_standin)))
        try:
            with pytest.raises(research_storage.StorageError,
                               match="can connect to the health database"):
                research_storage.PsycopgAdmin(conn).run(research_storage.provisioning_steps(
                    research_roles.passwords, database=research_db.name,
                    health_database=health_standin))
        finally:
            conn.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(health_standin)))


@postgres
def test_init_then_migrate_end_to_end_through_docker_exec(
    postgres_server, research_roles, health_standin, research_kit, tmp_path, capsys
):
    if postgres_server.container_id is None:
        pytest.skip("needs the harness's own container for docker exec")
    database = postgres_server.create_database()
    try:
        research_kit.give_to(postgres_server, database.name)
        profile = write_profile(tmp_path / "profile", postgres_server)
        home = tmp_path / "research-home"
        argv = ["init", "--home", str(home), "--profile", str(profile), "--container",
                postgres_server.container_id, "--database", database.name,
                "--health-database", health_standin]
        assert research_storage.main(argv) == 0, capsys.readouterr().err
        assert research_storage.main(argv) == 0, capsys.readouterr().err  # safe to re-run
        settings, created = research_storage.create_files(home, profile, database=database.name)
        assert not created
        output = capsys.readouterr()
        for password in settings.passwords.values():
            assert password not in output.out + output.err
        url_file = str(settings.migrator_url_file)
        code, out, err = run_migrate("apply", "--schema", "research", "--database-url-file",
                                     url_file, "--expect-class", "test",
                                     "--initialize-class", "test")
        assert code == migrate.EXIT_OK, err
        code, out, err = run_migrate("status", "--schema", "research", "--database-url-file",
                                     url_file, "--expect-class", "test")
        assert code == migrate.EXIT_OK and "schema current at 0009" in out, err
        db = research_kit.ResearchDb(database.name, database.conninfo, settings.passwords)
        with db.connect(JOB) as conn:
            assert migrate.verify(conn, schema="research", expect_class="test") == 0
        with db.connect(UI) as conn:
            assert migrate.verify(conn, schema="research", expect_class="test") == 0
    finally:
        postgres_server.drop_database(database.name)
        # init set new passwords for the cluster-wide research roles; restore the session's.
        with postgres_server.connect(autocommit=True) as conn:
            for role, password in research_roles.passwords.items():
                conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)))


# --------------------------------------------------------------------------- backup and restore drill


def docker(server, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run([server.docker_cli or "docker", *args], input=data,
                            capture_output=True, timeout=300, check=False)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-400:]
    return result.stdout


def counts(conn) -> dict[str, int]:
    return {table: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
        sql.Identifier("research", table))).fetchone()[0] for table in (*TABLES,
                                                                       "schema_migrations")}


@postgres
def test_backup_and_restore_drill(research_db, postgres_server, research_roles, health_standin,
                                  research_kit, tmp_path):
    if postgres_server.container_id is None:
        pytest.skip("the drill runs pg_dump and pg_restore inside the harness's container")
    with research_db.connect(MIGRATOR) as conn:
        s = seed(conn)
        b = builders(s)
        insert(conn, "chunk", b["chunk"]())
        insert(conn, "ai_summary", b["ai_summary"]())
        insert(conn, "model_request", b["model_request"]())
        # 0008: an Ask me row restores under its checks (counts only, no paper IDs).
        insert(conn, "model_request", askme_row(includes_owner_data=True, owner_item_count=2))
        insert(conn, "owner_mark", {"item_id": s.preprint, "mark": "saved"})
        before = counts(conn)
        identity = conn.execute("SELECT instance_id, data_class FROM research.store_identity"
                                ).fetchone()
        tsv = conn.execute("SELECT body_tsv::text FROM research.chunk").fetchall()
    # Backup: custom-format dump over the container's local socket (what RESEARCH-16 encrypts).
    dump = docker(postgres_server, "exec", postgres_server.container_id, "pg_dump",
                  "--username", "postgres", "--format", "custom", "--dbname", research_db.name)
    assert dump.startswith(b"PGDMP")
    # Restore into a new database prepared as init prepares phi_research.
    target = research_kit.new_research_db(postgres_server, research_roles, health_standin, None)
    try:
        docker(postgres_server, "exec", "-i", postgres_server.container_id, "pg_restore",
               "--username", "postgres", "--dbname", target.name, "--exit-on-error",
               "--single-transaction", data=dump)
        code, _, err = run_migrate("status", "--schema", "research", "--expect-class", "test",
                                   "--database-url-file", str(target.url_file(tmp_path)))
        assert code == migrate.EXIT_OK, err
        with target.connect(MIGRATOR) as conn:
            assert counts(conn) == before
            assert conn.execute("SELECT instance_id, data_class FROM research.store_identity"
                                ).fetchone() == identity
            assert conn.execute("SELECT body_tsv::text FROM research.chunk").fetchall() == tsv
            # Identity sequences continue after the restored rows.
            insert(conn, "fetch_run", {"started_at": T0})
        with target.connect() as conn:
            restored = {table: {role: table_privileges(conn, role, table)
                                for role in (JOB, UI, *HEALTH_ROLES)} for table in EXPECTED}
        assert restored == {table: {JOB: r[JOB], UI: r[UI], "phi_migrator": set(),
                                    "phi_app": set()} for table, r in EXPECTED.items()}
        with target.connect(JOB) as conn:
            assert migrate.verify(conn, schema="research", expect_class="test") == 0
    finally:
        postgres_server.drop_database(target.name)
