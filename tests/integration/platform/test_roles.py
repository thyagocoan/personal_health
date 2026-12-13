"""Role, privilege, row-security and separation tests for ``phi_ops`` (CONT-02).

Criteria: docs/architecture/CONTAINER_PLATFORM.md section 4.3 (role table; "no phi_ops_* role can
connect to phi_local or phi_research, and no other role can connect to phi_ops"; init checks every
direction) and the CONT-02 row of section 16 (RLS per worker; password verifiers never on argv).

* ``api.platform.roles`` sends the server SCRAM verifiers only (never a plaintext password),
  starts no process, refuses unexpected names, and is idempotent.
* The separation holds in every direction, by ``has_database_privilege`` and by real logins, and
  ``roles.check`` refuses each kind of gap; ``roles.provision`` repairs the grants it owns.
* The table and column privilege matrix is exactly the design's (plus the recorded additions).
* Row-level security per worker and per service, tried with each role's own login.

Docker-free checks run with a plain ``pytest``; the rest need ``--postgres``. All data here is
synthetic.
"""

from __future__ import annotations

import ast
import uuid
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
import test_ops_schema as schema
from psycopg import sql
from psycopg.types.json import Jsonb

from api.platform import roles

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
ROLES_SOURCE = REPO_ROOT / "src" / "api" / "platform" / "roles.py"
MIGRATOR, DASHBOARD, RESEARCH, HEALTH, RECEIVER = roles.OPS_ROLES
READERS = roles.READER_ROLES
OTHERS = (*roles.HEALTH_ROLES, *roles.RESEARCH_ROLES)
PASSWORDS = {role: f"synthetic-{role}-password-0123456789" for role in roles.OPS_ROLES}


# --------------------------------------------------------------------------- Docker-free


def test_scram_verifier_matches_research_storage():
    from scripts import research_storage

    salt = bytes(range(16))
    password = PASSWORDS[DASHBOARD]
    ours = roles.scram_verifier(password, salt=salt)
    assert ours == research_storage.scram_verifier(password, salt=salt)
    assert ours.startswith("SCRAM-SHA-256$4096:") and password not in ours
    assert roles.scram_verifier(password) != roles.scram_verifier(password)  # random salt


@pytest.mark.parametrize("bad", ["short", "pässword-long-enough-1234", "tab\tpassword-012345678",
                                 "x" * 257, None])
def test_scram_verifier_refuses_unusable_passwords(bad):
    with pytest.raises(ValueError):
        roles.scram_verifier(bad)


def test_new_password_is_usable():
    password = roles.new_password()
    assert len(password) >= 40 and password.isascii() and password.isprintable()
    roles.scram_verifier(password)


def test_provisioning_steps_carry_verifiers_never_passwords():
    steps = roles.provisioning_steps(PASSWORDS, database="phi_ops")
    text = "\n".join(step.statement.as_string() for step in steps)
    for role, password in PASSWORDS.items():
        assert password not in text
        assert text.count(f'ALTER ROLE "{role}" WITH LOGIN') == 1
    assert text.count("PASSWORD 'SCRAM-SHA-256$4096:") == len(roles.OPS_ROLES)
    assert "NOBYPASSRLS" in text and "REVOKE ALL ON DATABASE \"phi_ops\" FROM PUBLIC" in text
    assert [step.gexec for step in steps].count(True) == 1


@pytest.mark.parametrize("names", [
    {"database": "phi_local"},
    {"database": "phi_ops; DROP"},
    {"health_database": "phi_ops"},
    {"research_database": "phi_local"},
    {"database": "phi_test_a", "health_database": "phi_test_a"},
    {"research_database": "postgres"},
])
def test_provisioning_refuses_unexpected_database_names(names):
    with pytest.raises(roles.ProvisioningError):
        roles.provisioning_steps(PASSWORDS, **names)
    with pytest.raises(roles.ProvisioningError):
        roles.separation_check(**names)


def test_provisioning_needs_exactly_the_ops_roles():
    with pytest.raises(roles.ProvisioningError):
        roles.provisioning_steps({k: v for k, v in PASSWORDS.items() if k != RECEIVER})
    with pytest.raises(roles.ProvisioningError):
        roles.provisioning_steps({**PASSWORDS, "phi_app": PASSWORDS[DASHBOARD]})


def test_roles_module_starts_no_process_and_prints_nothing():
    tree = ast.parse(ROLES_SOURCE.read_text("utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree) if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    assert not imported & {"subprocess", "os", "sys", "shlex", "pty", "multiprocessing"}
    calls = {
        node.func.id for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not calls & {"print", "exec", "eval", "open"}


def test_password_file_names_follow_section_2_5():
    assert set(roles.PASSWORD_FILES) == set(roles.OPS_ROLES)
    assert all(name.startswith("ops-") and name.endswith("-password")
               for name in roles.PASSWORD_FILES.values())


# --------------------------------------------------------------------------- provisioning


@postgres
def test_server_stores_exactly_the_verifier_sent(empty_ops_db, ops_cluster):
    steps = roles.provisioning_steps(
        {role: ops_cluster.passwords[role] for role in roles.OPS_ROLES},
        database=empty_ops_db.name, health_database=ops_cluster.health_database,
        research_database=ops_cluster.research_database,
    )
    sent = {}
    for step in steps:
        text = step.statement.as_string()
        for role in roles.OPS_ROLES:
            if text.startswith(f'ALTER ROLE "{role}"'):
                sent[role] = text.split("PASSWORD '", 1)[1].rstrip("'")
    with ops_cluster.server.connect(autocommit=True) as admin:
        roles.run_steps(admin, steps)
        stored = dict(admin.execute(
            "SELECT rolname, rolpassword FROM pg_authid WHERE rolname = ANY(%s)",
            (list(roles.OPS_ROLES),)).fetchall())
        attributes = admin.execute(
            "SELECT bool_and(rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT"
            " rolcreaterole AND NOT rolreplication AND NOT rolbypassrls) FROM pg_roles"
            " WHERE rolname = ANY(%s)", (list(roles.OPS_ROLES),)).fetchone()[0]
    assert stored == sent and attributes
    for role in roles.OPS_ROLES:
        conninfo = ops_cluster.conninfo(empty_ops_db.name, role)
        with psycopg.connect(conninfo, require_auth="scram-sha-256", connect_timeout=10) as c:
            assert c.execute("SELECT current_user").fetchone()[0] == role


@postgres
def test_provisioning_is_idempotent_and_owns_the_database(empty_ops_db, ops_cluster, ops_kit):
    ops_kit.provision(ops_cluster, empty_ops_db.name)
    ops_kit.provision(ops_cluster, empty_ops_db.name)
    with ops_cluster.server.connect(autocommit=True) as admin:
        owner = admin.execute(
            "SELECT datdba::regrole::text FROM pg_database WHERE datname = %s",
            (empty_ops_db.name,)).fetchone()[0]
        assert owner == MIGRATOR
        roles.check(admin, database=empty_ops_db.name,
                    health_database=ops_cluster.health_database,
                    research_database=ops_cluster.research_database)


@postgres
def test_provisioning_refuses_a_database_owned_by_another_role(empty_ops_db, ops_cluster,
                                                                ops_kit):
    ops_kit.give_to(ops_cluster.server, empty_ops_db.name, "phi_app")
    try:
        with ops_cluster.server.connect(autocommit=True) as admin, \
                pytest.raises(roles.ProvisioningError, match="not owned by phi_ops_migrator"):
            roles.provision(admin, {r: ops_cluster.passwords[r] for r in roles.OPS_ROLES},
                            database=empty_ops_db.name,
                            health_database=ops_cluster.health_database,
                            research_database=ops_cluster.research_database)
    finally:
        ops_kit.give_to(ops_cluster.server, empty_ops_db.name, MIGRATOR)


# --------------------------------------------------------------------------- separation


@postgres
def test_separation_in_every_direction(ops_db, ops_cluster):
    ops_cluster.reset()
    databases = {
        "ops": ops_db.name,
        "health": ops_cluster.health_database,
        "research": ops_cluster.research_database,
    }
    family = {**{r: "ops" for r in roles.OPS_ROLES}, **{r: "health" for r in roles.HEALTH_ROLES},
              **{r: "research" for r in roles.RESEARCH_ROLES}}
    with ops_cluster.server.connect(autocommit=True) as admin:
        for role, home in family.items():
            for name, database in databases.items():
                allowed = admin.execute("SELECT has_database_privilege(%s, %s, 'CONNECT')",
                                        (role, database)).fetchone()[0]
                assert allowed == (name == home), (role, name)
        assert not admin.execute("SELECT has_database_privilege('public', %s, 'CONNECT')",
                                 (ops_db.name,)).fetchone()[0]
    for role, home in family.items():
        for name, database in databases.items():
            conninfo = ops_cluster.conninfo(database, role)
            if name == home:
                psycopg.connect(conninfo, connect_timeout=10).close()
                continue
            with pytest.raises(psycopg.OperationalError) as refused:
                psycopg.connect(conninfo, connect_timeout=10)
            assert "permission denied for database" in str(refused.value), (role, name)


GAPS = [
    # (break it as the superuser, part of the fixed message, provision repairs it)
    ("GRANT CONNECT ON DATABASE {ops} TO phi_app", "phi_app can connect to the ops database",
     True),
    ("GRANT CONNECT ON DATABASE {ops} TO phi_research_job",
     "phi_research_job can connect to the ops database", True),
    ("GRANT CONNECT ON DATABASE {ops} TO PUBLIC", "PUBLIC can connect to the ops database", True),
    ("GRANT CONNECT ON DATABASE {health} TO phi_ops_research",
     "phi_ops_research can connect to the health database", True),
    ("GRANT CONNECT ON DATABASE {research} TO phi_ops_health",
     "phi_ops_health can connect to the research database", True),
    # phi_migrator inherits phi_app's rights (restore membership), so the check names it first.
    ("GRANT CONNECT ON DATABASE {research} TO phi_app",
     "phi_migrator can connect to the research database", False),
    ("GRANT CONNECT ON DATABASE {health} TO phi_research_ui",
     "phi_research_ui can connect to the health database", False),
    ("ALTER ROLE phi_ops_research BYPASSRLS", "phi_ops_research has more than a login", True),
    ("ALTER ROLE phi_ops_receiver CREATEDB", "phi_ops_receiver has more than a login", True),
    ("GRANT phi_ops_health TO phi_ops_research", "has a role membership", False),
    ("REVOKE CONNECT ON DATABASE {ops} FROM phi_ops_dashboard",
     "phi_ops_dashboard cannot connect to the ops database", True),
]


@postgres
@pytest.mark.parametrize(("breach", "message", "repaired"), GAPS,
                         ids=[g[0].split(" TO ")[-1].split(" FROM ")[-1] + f"-{i}"
                              for i, g in enumerate(GAPS)])
def test_check_refuses_each_gap(ops_db, ops_cluster, ops_kit, breach, message, repaired):
    names = {"database": ops_db.name, "health_database": ops_cluster.health_database,
             "research_database": ops_cluster.research_database}
    statement = breach.format(
        ops=sql.Identifier(ops_db.name).as_string(),
        health=sql.Identifier(ops_cluster.health_database).as_string(),
        research=sql.Identifier(ops_cluster.research_database).as_string(),
    )
    undo = (statement.replace("GRANT CONNECT", "REVOKE CONNECT").replace(" TO ", " FROM ")
            if statement.startswith("GRANT CONNECT") else
            statement.replace("GRANT phi_ops_health TO", "REVOKE phi_ops_health FROM")
            if statement.startswith("GRANT phi_") else None)
    with ops_cluster.server.connect(autocommit=True) as admin:
        admin.execute(statement)
        try:
            with pytest.raises(roles.ProvisioningError) as refused:
                roles.check(admin, **names)
            assert message in str(refused.value)
            if repaired:
                ops_kit.provision(ops_cluster, ops_db.name)
                roles.check(admin, **names)
        finally:
            if undo:
                admin.execute(undo)
            if statement.startswith("REVOKE CONNECT ON DATABASE"):
                admin.execute(statement.replace("REVOKE", "GRANT").replace(" FROM ", " TO "))
            ops_cluster.reset()
            ops_kit.provision(ops_cluster, ops_db.name)
        roles.check(admin, **names)


@postgres
def test_check_refuses_another_role_that_can_connect(ops_db, ops_cluster, ops_kit):
    stranger = f"phi_stranger_{ops_kit.token()}"
    names = {"database": ops_db.name, "health_database": ops_cluster.health_database,
             "research_database": ops_cluster.research_database}
    with ops_cluster.server.connect(autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(stranger)))
        try:
            admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(ops_db.name), sql.Identifier(stranger)))
            with pytest.raises(roles.ProvisioningError, match=f"{stranger} can connect"):
                roles.check(admin, **names)
        finally:
            admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(
                sql.Identifier(ops_db.name), sql.Identifier(stranger)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(stranger)))
        roles.check(admin, **names)


# --------------------------------------------------------------------------- restore membership

MEMBERSHIP_GAPS = [
    # (break it as the superuser, provision repairs it, undo)
    ("GRANT phi_app TO phi_migrator WITH SET TRUE", True, None),
    ("GRANT phi_app TO phi_migrator WITH ADMIN TRUE", True, None),
    ("GRANT phi_app TO phi_migrator WITH INHERIT FALSE", True, None),
    ("REVOKE phi_app FROM phi_migrator", True, None),
    ("GRANT pg_signal_backend TO phi_migrator", True, None),
    ("GRANT phi_app TO phi_ops_health", False, "REVOKE phi_app FROM phi_ops_health"),
    ("GRANT phi_research_job TO phi_app", False, "REVOKE phi_research_job FROM phi_app"),
    ("GRANT phi_migrator TO phi_research_ui", False, "REVOKE phi_migrator FROM phi_research_ui"),
]


def membership(admin) -> list[tuple]:
    return admin.execute(
        "SELECT g.rolname, u.rolname, m.admin_option, m.inherit_option, m.set_option"
        " FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid"
        " JOIN pg_roles u ON u.oid = m.member"
        " WHERE %s IN (g.rolname, u.rolname) OR %s IN (g.rolname, u.rolname)"
        " ORDER BY 1, 2", roles.HEALTH_ROLES).fetchall()


@postgres
def test_provisioning_lets_the_migrator_hold_phi_app_without_set(ops_db, ops_cluster):
    with ops_cluster.server.connect(autocommit=True) as admin:
        # Inherit (privileges of phi_app), no SET ROLE, no ADMIN; nothing else on either role.
        assert membership(admin) == [("phi_app", "phi_migrator", False, True, False)]
        assert not admin.execute(
            "SELECT pg_has_role('phi_migrator', 'pg_signal_backend', 'USAGE')").fetchone()[0]
        assert admin.execute("SELECT pg_has_role('phi_migrator', 'phi_app', 'USAGE')"
                             ).fetchone()[0]
        assert not admin.execute("SELECT pg_has_role('phi_migrator', 'phi_app', 'SET')"
                                 ).fetchone()[0]
        for role in (*roles.OPS_ROLES, *roles.RESEARCH_ROLES):
            assert not admin.execute("SELECT pg_has_role(%s, 'phi_app', 'MEMBER')",
                                     (role,)).fetchone()[0], role


@postgres
def test_migrator_terminates_phi_app_sessions_only(ops_db, ops_cluster):
    """Restore step 1 (7.3): phi_migrator ends phi_app sessions; it cannot end ops or research
    sessions, and it cannot become phi_app."""
    health, research = ops_cluster.health_database, ops_cluster.research_database
    homes = {"phi_app": health, **dict.fromkeys(roles.RESEARCH_ROLES, research),
             **dict.fromkeys(roles.OPS_ROLES, ops_db.name)}
    sessions = {}
    try:
        for role, database in homes.items():
            sessions[role] = psycopg.connect(ops_cluster.conninfo(database, role),
                                             autocommit=True, connect_timeout=10)
        pids = {role: conn.execute("SELECT pg_backend_pid()").fetchone()[0]
                for role, conn in sessions.items()}
        with psycopg.connect(ops_cluster.conninfo(health, "phi_migrator"), autocommit=True,
                             connect_timeout=10) as migrator:
            for role in (*roles.RESEARCH_ROLES, *roles.OPS_ROLES):
                with pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
                    migrator.execute("SELECT pg_terminate_backend(%s)", (pids[role],))
                assert "permission denied to terminate process" in str(refused.value), role
                assert sessions[role].execute("SELECT 1").fetchone() == (1,), role
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
                migrator.execute("SET ROLE phi_app")
            assert "permission denied to set role" in str(refused.value)
            assert migrator.execute("SELECT current_user").fetchone() == ("phi_migrator",)
            assert migrator.execute("SELECT pg_terminate_backend(%s, 5000)",
                                    (pids["phi_app"],)).fetchone() == (True,)
            assert not migrator.execute("SELECT count(*) FROM pg_stat_activity WHERE pid = %s",
                                        (pids["phi_app"],)).fetchone()[0]
        with pytest.raises(psycopg.OperationalError):
            sessions["phi_app"].execute("SELECT 1")
    finally:
        for conn in sessions.values():
            conn.close()


@postgres
@pytest.mark.parametrize(("breach", "repaired", "undo"), MEMBERSHIP_GAPS,
                         ids=[f"membership-{i}" for i in range(len(MEMBERSHIP_GAPS))])
def test_check_refuses_each_membership_gap(ops_db, ops_cluster, ops_kit, breach, repaired, undo):
    names = {"database": ops_db.name, "health_database": ops_cluster.health_database,
             "research_database": ops_cluster.research_database}
    with ops_cluster.server.connect(autocommit=True) as admin:
        admin.execute(breach)
        try:
            with pytest.raises(roles.ProvisioningError) as refused:
                roles.check(admin, **names)
            assert "phi_migrator must hold phi_app" in str(refused.value)
            if repaired:
                ops_kit.provision(ops_cluster, ops_db.name)
                roles.check(admin, **names)
            else:
                with pytest.raises(roles.ProvisioningError):
                    ops_kit.provision(ops_cluster, ops_db.name)
        finally:
            if undo:
                admin.execute(undo)
            ops_kit.provision(ops_cluster, ops_db.name)
        roles.check(admin, **names)
        assert membership(admin) == [("phi_app", "phi_migrator", False, True, False)]


# --------------------------------------------------------------------------- privileges

S, SI, SID = {"SELECT"}, {"SELECT", "INSERT"}, {"SELECT", "INSERT", "DELETE"}
TABLE_PRIVILEGES = {
    "schema_migrations": dict.fromkeys(READERS, S),
    "store_identity": dict.fromkeys(READERS, S),
    "count_key": dict.fromkeys(READERS, S),
    "job_kind": dict.fromkeys((DASHBOARD, RESEARCH, HEALTH), S),
    "job_schedule": dict.fromkeys((DASHBOARD, RESEARCH, HEALTH), S),
    "job_command": dict.fromkeys((DASHBOARD, RESEARCH, HEALTH), S),
    "job_run": dict.fromkeys((DASHBOARD, RESEARCH, HEALTH), S),
    "job_log": {DASHBOARD: S, RESEARCH: SI, HEALTH: SI},
    "service_heartbeat": dict.fromkeys(READERS, S),
    "service_command": dict.fromkeys(READERS, S),
    "secret_status": {DASHBOARD: S, HEALTH: S},
    "setup_step": {DASHBOARD: S},
    "update_finding": {DASHBOARD: S, RESEARCH: SID},
    "migration_step": {DASHBOARD: S, HEALTH: S},
    "oneshot_ack": {DASHBOARD: S, HEALTH: S},
}
CLAIM = {"claimed_at", "claimed_by", "outcome", "outcome_code"}
HEARTBEAT = {"instance_id", "started_at", "heartbeat_at", "image_revision", "state",
             "reason_codes", "counters"}
SECRET = {"set_at", "verified_at", "verify_code", "limit_remaining_usd"}
RUN_UPDATE = {"state", "heartbeat_at", "finished_at", "exit_code", "error_codes", "progress"}
COLUMN_PRIVILEGES = {  # (table, privilege) -> {role: columns}
    ("job_schedule", "UPDATE"): {
        DASHBOARD: {"enabled", "local_time", "weekdays", "months", "first_week_only",
                    "catch_up_hours", "paused", "revision", "updated_at"},
        RESEARCH: {"paused", "revision", "updated_at"},
        HEALTH: {"paused", "revision", "updated_at"},
    },
    ("job_command", "INSERT"): dict.fromkeys(
        (DASHBOARD, RESEARCH, HEALTH),
        frozenset({"kind", "worker", "action", "params", "source"})),
    ("job_command", "UPDATE"): {RESEARCH: CLAIM, HEALTH: CLAIM},
    ("job_run", "INSERT"): dict.fromkeys((RESEARCH, HEALTH), frozenset({
        "kind", "worker", "trigger", "command_id", "scheduled_for", "state", "started_at",
        "heartbeat_at", "finished_at", "exit_code", "error_codes", "progress",
        "worker_instance", "image_revision"})),
    ("job_run", "UPDATE"): {RESEARCH: RUN_UPDATE, HEALTH: RUN_UPDATE},
    ("service_heartbeat", "INSERT"): dict.fromkeys(READERS, HEARTBEAT | {"service"}),
    ("service_heartbeat", "UPDATE"): dict.fromkeys(READERS, HEARTBEAT),
    ("service_command", "INSERT"): dict.fromkeys(
        (DASHBOARD, HEALTH), frozenset({"service", "action", "source"})),
    ("service_command", "UPDATE"): dict.fromkeys(READERS, CLAIM),
    ("secret_status", "INSERT"): dict.fromkeys((DASHBOARD, HEALTH), SECRET | {"name"}),
    ("secret_status", "UPDATE"): dict.fromkeys((DASHBOARD, HEALTH), SECRET),
    ("setup_step", "INSERT"): {DASHBOARD: {"step", "state", "at", "code"}},
    ("setup_step", "UPDATE"): {DASHBOARD: {"state", "at", "code"}},
    ("migration_step", "INSERT"): {HEALTH: {"store", "phase", "state", "counts",
                                            "digest_matches", "digest_total", "at"}},
    ("migration_step", "UPDATE"): {HEALTH: {"state", "counts", "digest_matches",
                                            "digest_total", "at"}},
    ("oneshot_ack", "INSERT"): dict.fromkeys(
        (DASHBOARD, HEALTH), frozenset({"channel", "file_id", "code"})),
}
ALL_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@postgres
def test_table_and_column_privileges_are_exactly_the_design(ops_db):
    with ops_db.connect() as admin:
        tables = [row[0] for row in admin.execute(
            "SELECT relname FROM pg_class WHERE relnamespace = 'ops'::regnamespace"
            " AND relkind = 'r' ORDER BY relname")]
        assert set(tables) == set(TABLE_PRIVILEGES)
        for table in tables:
            qualified = f"ops.{table}"
            columns = [row[0] for row in admin.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass"
                " AND attnum > 0 AND NOT attisdropped", (qualified,))]
            for role in (*READERS, *OTHERS):
                held = {p for p in ALL_PRIVILEGES if admin.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, qualified, p)).fetchone()[0]}
                assert held == TABLE_PRIVILEGES[table].get(role, set()), (role, table)
                for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                    expected = (set(columns) if privilege in held else
                                COLUMN_PRIVILEGES.get((table, privilege), {}).get(role, set()))
                    granted = {c for c in columns if admin.execute(
                        "SELECT has_column_privilege(%s, %s, %s, %s)",
                        (role, qualified, c, privilege)).fetchone()[0]}
                    assert granted == expected, (role, table, privilege)
            owner = admin.execute("SELECT relowner::regrole::text FROM pg_class"
                                  " WHERE oid = %s::regclass", (qualified,)).fetchone()[0]
            assert owner == MIGRATOR, table


@postgres
def test_row_security_is_on_exactly_where_designed_and_never_forced(ops_db):
    with ops_db.connect() as admin:
        rows = {name: (on, forced) for name, on, forced in admin.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE relnamespace = 'ops'::regnamespace AND relkind = 'r'")}
    secured = {name for name, (on, _) in rows.items() if on}
    assert secured == {"job_schedule", "job_command", "job_run", "job_log", "service_heartbeat",
                       "service_command", "oneshot_ack"}
    assert not any(forced for _, forced in rows.values())


@postgres
def test_schema_and_function_rights(ops_db):
    with ops_db.connect() as admin:
        for role in (*READERS, *OTHERS, "public"):
            for schema_name in ("ops", "public"):
                assert not admin.execute("SELECT has_schema_privilege(%s, %s, 'CREATE')",
                                         (role, schema_name)).fetchone()[0], (role, schema_name)
            usage = admin.execute("SELECT has_schema_privilege(%s, 'ops', 'USAGE')",
                                  (role,)).fetchone()[0]
            assert usage == (role in READERS), role
        public_exec = admin.execute(
            "SELECT p.oid::regprocedure::text FROM pg_proc p"
            " WHERE p.pronamespace = 'ops'::regnamespace"
            " AND has_function_privilege('public', p.oid, 'EXECUTE')").fetchall()
        assert public_exec == []
        definers = admin.execute(
            "SELECT p.oid::regprocedure::text, p.proowner::regrole::text, p.proconfig"
            " FROM pg_proc p WHERE p.pronamespace = 'ops'::regnamespace AND p.prosecdef"
        ).fetchall()
        assert definers == [("ops.service_command_rate_limit()", MIGRATOR,
                             ["search_path=pg_catalog, pg_temp"])]
        unpinned = admin.execute(
            "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'ops'::regnamespace"
            " AND NOT ('search_path=pg_catalog, pg_temp' = ANY (coalesce(p.proconfig, '{}')))"
        ).fetchall()
        assert unpinned == []


# --------------------------------------------------------------------------- row security


@pytest.fixture
def seeded(ops_db):
    """The catalogue plus one research and one health run and command (as the migrator)."""
    with ops_db.connect(MIGRATOR) as conn:
        schema.seed(conn)
        ids = {
            "research_command": schema.insert(conn, "job_command", schema.command_row(),
                                              returning="id"),
            "health_command": schema.insert(
                conn, "job_command",
                schema.command_row(kind="backup.scheduled", worker="health", params={}),
                returning="id"),
            "research_run": schema.insert(conn, "job_run", schema.run_row(), returning="id"),
            "health_run": schema.insert(
                conn, "job_run",
                schema.run_row(kind="backup.scheduled", worker="health",
                               progress={"counts": {"bytes": 1}}), returning="id"),
        }
        for run in ("research_run", "health_run"):
            schema.insert(conn, "job_log", {"run_id": ids[run], "seq": 1, "at": schema.T0,
                                            "level": "info", "code": "run.start"})
    return ids


def rls_refused(conn, statement, params=()):
    with pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
        conn.execute(statement, params)
    return str(refused.value)


@postgres
@pytest.mark.parametrize(("role", "mine", "theirs"), [
    (RESEARCH, "research", "health"), (HEALTH, "health", "research")])
def test_each_worker_sees_and_changes_only_its_own_job_rows(ops_db, seeded, role, mine, theirs):
    my_kind = "research.daily" if mine == "research" else "backup.scheduled"
    their_kind = "backup.scheduled" if mine == "research" else "research.daily"
    with ops_db.connect(role) as conn:
        assert {r[0] for r in conn.execute("SELECT worker FROM ops.job_command")} == {mine}
        assert {r[0] for r in conn.execute("SELECT worker FROM ops.job_run")} == {mine}
        assert [r[0] for r in conn.execute("SELECT run_id FROM ops.job_log")] == [
            seeded[f"{mine}_run"]]
        assert {r[0] for r in conn.execute("SELECT kind FROM ops.job_schedule")} == {my_kind}
        assert len(conn.execute("SELECT kind FROM ops.job_kind").fetchall()) == len(schema.KINDS)
        # Claim the oldest command of this worker since the instance started, as CONT-04 will.
        with conn.transaction():
            claimed = conn.execute(
                "SELECT id FROM ops.job_command WHERE worker = %s AND claimed_at IS NULL"
                " AND requested_at >= now() - interval '1 hour' AND expires_at > now()"
                " ORDER BY requested_at, id LIMIT 1 FOR UPDATE SKIP LOCKED", (mine,)).fetchone()
            assert claimed == (seeded[f"{mine}_command"],)
            conn.execute("UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s,"
                         " outcome = 'accepted' WHERE id = %s", (uuid.uuid4(), claimed[0]))
        assert conn.execute("UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s"
                            " WHERE id = %s", (uuid.uuid4(), seeded[f"{theirs}_command"])
                            ).rowcount == 0
        assert conn.execute("UPDATE ops.job_run SET heartbeat_at = now() WHERE id = %s",
                            (seeded[f"{theirs}_run"],)).rowcount == 0
        assert conn.execute("UPDATE ops.job_run SET heartbeat_at = now() WHERE id = %s",
                            (seeded[f"{mine}_run"],)).rowcount == 1
        assert conn.execute("UPDATE ops.job_schedule SET paused = true WHERE kind = %s",
                            (their_kind,)).rowcount == 0
        assert conn.execute("UPDATE ops.job_schedule SET paused = true, revision = revision + 1"
                            " WHERE kind = %s", (my_kind,)).rowcount == 1
        theirs_run = schema.run_row(kind=their_kind, worker=theirs, progress={},
                                    scheduled_for=schema.T0 + timedelta(days=5))
        assert "row-level security" in rls_refused(conn, *_insert_sql(conn, "job_run", theirs_run))
        assert "row-level security" in rls_refused(
            conn, "INSERT INTO ops.job_log (run_id, seq, at, level, code)"
                  " VALUES (%s, 2, now(), 'info', 'x.y')", (seeded[f"{theirs}_run"],))
        conn.execute("INSERT INTO ops.job_log (run_id, seq, at, level, code)"
                     " VALUES (%s, 2, now(), 'info', 'x.y')", (seeded[f"{mine}_run"],))
        own_kind_command = {"kind": my_kind, "worker": mine, "action": "run_now",
                            "params": Jsonb({}), "source": "exec"}
        conn.execute("INSERT INTO ops.job_command (kind, worker, action, params, source)"
                     " VALUES (%(kind)s, %(worker)s, %(action)s, %(params)s, %(source)s)",
                     own_kind_command)
        for change in ({"source": "web"}, {"kind": their_kind, "worker": theirs}):
            assert "row-level security" in rls_refused(
                conn, "INSERT INTO ops.job_command (kind, worker, action, params, source)"
                      " VALUES (%(kind)s, %(worker)s, %(action)s, %(params)s, %(source)s)",
                {**own_kind_command, **change})
        rls_refused(conn, "UPDATE ops.job_command SET action = 'cancel' WHERE id = %s",
                    (seeded[f"{mine}_command"],))
        rls_refused(conn, "DELETE FROM ops.job_run")
        rls_refused(conn, "SELECT count(*) FROM ops.setup_step")


def _insert_sql(conn, table, row):
    types = schema.column_types(conn, table)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier("ops", table), sql.SQL(", ").join(map(sql.Identifier, row)),
        sql.SQL(", ").join(sql.SQL("%s::{}").format(sql.SQL(types[c])) for c in row))
    return statement, [Jsonb(v) if types[c] == "jsonb" else v for c, v in row.items()]


@postgres
def test_dashboard_reads_all_and_writes_only_web_commands_and_schedules(ops_db, seeded):
    with ops_db.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT count(*) FROM ops.job_run").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM ops.job_log").fetchone()[0] == 2
        conn.execute("INSERT INTO ops.job_command (kind, worker, action, params, source)"
                     " VALUES ('research.intervals', 'research', 'run_now', %s, 'web')",
                     (Jsonb({"mode": "dry_run"}),))
        assert "row-level security" in rls_refused(
            conn, "INSERT INTO ops.job_command (kind, worker, action, source)"
                  " VALUES ('research.intervals', 'research', 'run_now', 'exec')")
        rls_refused(conn, "INSERT INTO ops.job_command (kind, worker, action, source, claimed_at)"
                          " VALUES ('research.intervals', 'research', 'cancel', 'web', now())")
        rls_refused(conn, "UPDATE ops.job_command SET outcome = 'accepted'")
        rls_refused(conn, "UPDATE ops.job_run SET state = 'interrupted'")
        assert conn.execute("UPDATE ops.job_schedule SET local_time = '15:00', revision = 2"
                            " WHERE kind = 'research.daily' AND revision = 1").rowcount == 1
        conn.execute("INSERT INTO ops.setup_step (step, state, at) VALUES ('storage', 'done',"
                     " now())")
        conn.execute("INSERT INTO ops.secret_status (name, set_at) VALUES ('openrouter-ask',"
                     " now())")
        rls_refused(conn, "DELETE FROM ops.secret_status")
        rls_refused(conn, "INSERT INTO ops.update_finding (component, kind, current, available,"
                          " checked_at) VALUES ('qdrant', 'release', '1.20.3', '1.21.0', now())")
        rls_refused(conn, "INSERT INTO ops.migration_step (store, phase, state, at)"
                          " VALUES ('clinical', 'd', 'done', now())")
        rls_refused(conn, "INSERT INTO ops.count_key (scope, key) VALUES ('counters:init', 'x')")


@postgres
def test_heartbeats_are_per_service(ops_db, seeded):
    services = {DASHBOARD: "dashboard", RESEARCH: "research-worker", HEALTH: "health-worker",
                RECEIVER: "receiver"}
    upsert = ("INSERT INTO ops.service_heartbeat (service, instance_id, started_at, heartbeat_at,"
              " image_revision, state, counters) VALUES (%s, %s, now(), now(), %s, 'ok', %s)"
              " ON CONFLICT (service) DO UPDATE SET heartbeat_at = excluded.heartbeat_at,"
              " counters = excluded.counters")
    counters = {DASHBOARD: {"pool": 1}, RESEARCH: {"queue": 0}, HEALTH: {"queue": 1},
                RECEIVER: {"spool_depth": 0, "uploads_paused": 0}}
    for role, service in services.items():
        with ops_db.connect(role) as conn:
            for _ in range(2):
                conn.execute(upsert, (service, uuid.uuid4(), schema.REV, Jsonb(counters[role])))
            other = "receiver" if service != "receiver" else "dashboard"
            assert "row-level security" in rls_refused(
                conn, upsert, (other, uuid.uuid4(), schema.REV, Jsonb({})))
    for role, service in services.items():
        with ops_db.connect(role) as conn:
            seen = {r[0] for r in conn.execute("SELECT service FROM ops.service_heartbeat")}
            assert seen == (set(services.values()) if role == DASHBOARD else {service})
    with ops_db.connect(MIGRATOR) as conn:
        conn.execute("INSERT INTO ops.service_heartbeat (service, instance_id, started_at,"
                     " heartbeat_at, image_revision, state, reason_codes) VALUES ('init', %s,"
                     " now(), now(), %s, 'degraded', '{legacy_conflict}')",
                     (uuid.uuid4(), schema.REV))


@postgres
def test_service_commands_reach_only_their_service(ops_db, seeded):
    insert = schema.INSERT_SERVICE
    with ops_db.connect(DASHBOARD) as conn:
        assert "row-level security" in rls_refused(conn, insert, ("receiver", "restart", "worker"))
    with ops_db.connect(HEALTH) as conn:
        # 0005 lets health-worker pause and resume the receiver only (CONT-07, N-5).
        for values in (("dashboard", "pause_uploads", "worker"),
                       ("research-worker", "restart", "worker"),
                       ("receiver", "restart", "web")):
            assert "row-level security" in rls_refused(conn, insert, values)
    with ops_db.connect(DASHBOARD) as conn:
        for service, action in (("receiver", "pause_uploads"), ("research-worker", "restart"),
                                ("health-worker", "restart"), ("dashboard", "restart")):
            conn.execute(insert, (service, action, "web"))
    schema.age_service_commands(ops_db, 61)
    with ops_db.connect(HEALTH) as conn:
        conn.execute(insert, ("receiver", "restart", "worker"))
        conn.execute(insert, ("dashboard", "restart", "worker"))
        seen = sorted(conn.execute("SELECT service, source FROM ops.service_command"))
        assert seen == [("dashboard", "worker"), ("health-worker", "web"),
                        ("receiver", "worker")]
    for role, service in ((RECEIVER, "receiver"), (RESEARCH, "research-worker"),
                          (HEALTH, "health-worker"), (DASHBOARD, "dashboard")):
        with ops_db.connect(role) as conn:
            if role in (RECEIVER, RESEARCH):
                assert {r[0] for r in conn.execute(
                    "SELECT service FROM ops.service_command")} == {service}
            # Decide what this service may: claimed after expiry or before the instance
            # started, 'expired' or 'superseded'; otherwise 'accepted'.
            claimed = conn.execute(
                "UPDATE ops.service_command SET claimed_at = now(), claimed_by = %s,"
                " outcome = CASE WHEN expires_at < now() THEN 'expired' ELSE 'accepted' END"
                " WHERE claimed_at IS NULL AND service = %s", (uuid.uuid4(), service)).rowcount
            assert claimed == (2 if service in ("receiver", "dashboard") else 1), role
    with ops_db.connect(RECEIVER) as conn:
        rls_refused(conn, insert, ("receiver", "restart", "web"))
        for table in ("job_run", "job_command", "job_kind", "secret_status", "setup_step",
                      "update_finding", "migration_step", "job_log", "job_schedule",
                      "oneshot_ack"):
            rls_refused(conn, sql.SQL("SELECT 1 FROM {}").format(sql.Identifier("ops", table)))


@postgres
def test_dashboard_policy_alone_refuses_kinds_not_web_allowed(ops_db, seeded):
    """The row policy is a second line behind the trigger: switch the trigger off to see it."""
    statement = ("INSERT INTO ops.job_command (kind, worker, action, params, source)"
                 " VALUES (%s, %s, 'run_now', '{}', 'web')")
    with ops_db.connect(DASHBOARD) as conn:
        with pytest.raises(psycopg.errors.CheckViolation) as refused:
            conn.execute(statement, ("migration.sqlite_import", "health"))
        assert refused.value.diag.constraint_name == "job_command_web_allowed"
    with ops_db.connect(MIGRATOR) as conn:
        conn.execute("ALTER TABLE ops.job_command DISABLE TRIGGER job_command_rules")
    try:
        with ops_db.connect(DASHBOARD) as conn:
            assert "row-level security" in rls_refused(
                conn, statement, ("migration.sqlite_import", "health"))
            conn.execute(statement, ("restore.into_empty", "health"))
    finally:
        with ops_db.connect(MIGRATOR) as conn:
            conn.execute("ALTER TABLE ops.job_command ENABLE TRIGGER job_command_rules")


@postgres
def test_update_findings_are_replaced_by_the_research_worker_only(ops_db, seeded):
    finding = ("INSERT INTO ops.update_finding (component, kind, current, available,"
               " advisory_ids, severity, checked_at) VALUES (%s, %s, %s, %s, %s, %s, now())")
    with ops_db.connect(RESEARCH) as conn, conn.transaction():
        conn.execute("DELETE FROM ops.update_finding")
        conn.execute(finding, ("debian:tesseract-ocr", "advisory", "5.5.0-1", None,
                               ["DSA-5999-1"], "medium"))
        conn.execute(finding, ("qdrant", "release", "1.20.3", "1.21.0", [], None))
    with ops_db.connect(HEALTH) as conn:
        rls_refused(conn, "SELECT 1 FROM ops.update_finding")
        conn.execute("INSERT INTO ops.migration_step (store, phase, state, counts, at)"
                     " VALUES ('clinical', 'c', 'done', %s, now())",
                     (Jsonb({"documents": 2}),))
        conn.execute("INSERT INTO ops.secret_status (name, set_at) VALUES ('upload-token',"
                     " now())")
    with ops_db.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT count(*) FROM ops.update_finding").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM ops.migration_step").fetchone()[0] == 1


# --------------------------------------------------------------------------- one-shot channels

KEYIN = ("keyin_confirm", "keyin_rotate", "keyin_restore")
ACK = "INSERT INTO ops.oneshot_ack (channel, file_id, code) VALUES (%s, %s, %s)"


def file_id(n: int) -> str:
    return f"{n:032x}"


@postgres
def test_oneshot_acks_are_inserted_by_the_reader_and_read_by_the_writer(ops_db):
    # The dashboard reads handoff files (health worker writes them); the health worker reads
    # keyin files (the dashboard writes them).
    with ops_db.connect(DASHBOARD) as conn:
        conn.execute(ACK, ("handoff_reveal", file_id(1), "consumed"))
        conn.execute(ACK, ("handoff_reveal", file_id(2), "refused_link"))
        for n, channel in enumerate(KEYIN, start=10):
            assert "row-level security" in rls_refused(conn, ACK, (channel, file_id(n),
                                                                    "consumed"))
        # A reader cannot read back its own channel; a writer cannot forge the reader's row.
        assert conn.execute("SELECT count(*) FROM ops.oneshot_ack").fetchone()[0] == 0
        # The database sets the time; nobody changes or removes a row.
        assert "permission denied" in rls_refused(
            conn, "INSERT INTO ops.oneshot_ack (channel, file_id, code, at)"
                  " VALUES ('handoff_reveal', %s, 'consumed', now())", (file_id(3),))
        for statement in ("UPDATE ops.oneshot_ack SET code = 'consumed'",
                          "DELETE FROM ops.oneshot_ack"):
            assert "permission denied" in rls_refused(conn, statement)
    with ops_db.connect(HEALTH) as conn:
        for n, channel in enumerate(KEYIN, start=20):
            conn.execute(ACK, (channel, file_id(n), "consumed"))
        assert "row-level security" in rls_refused(conn, ACK, ("handoff_reveal", file_id(4),
                                                                "consumed"))
        seen = conn.execute("SELECT channel, file_id, code FROM ops.oneshot_ack"
                            " ORDER BY file_id").fetchall()
        assert seen == [("handoff_reveal", file_id(1), "consumed"),
                        ("handoff_reveal", file_id(2), "refused_link")]
        for statement in ("UPDATE ops.oneshot_ack SET code = 'consumed'",
                          "DELETE FROM ops.oneshot_ack"):
            assert "permission denied" in rls_refused(conn, statement)
    with ops_db.connect(DASHBOARD) as conn:
        seen = conn.execute("SELECT channel, file_id FROM ops.oneshot_ack"
                            " ORDER BY file_id").fetchall()
        assert seen == [(channel, file_id(n)) for n, channel in enumerate(KEYIN, start=20)]
        # The writer polls its file by the primary key.
        found = conn.execute("SELECT code FROM ops.oneshot_ack WHERE channel = %s"
                             " AND file_id = %s", ("keyin_rotate", file_id(21))).fetchone()
        assert found == ("consumed",)
    for role in (RESEARCH, RECEIVER):
        with ops_db.connect(role) as conn:
            rls_refused(conn, "SELECT 1 FROM ops.oneshot_ack")
            rls_refused(conn, ACK, ("handoff_reveal", file_id(5), "consumed"))
    with ops_db.connect(MIGRATOR) as conn:
        at = conn.execute("SELECT min(at), max(at) FROM ops.oneshot_ack").fetchone()
        assert at[0] is not None
        assert conn.execute("SELECT count(*) FROM ops.oneshot_ack").fetchone()[0] == 5


@postgres
def test_a_oneshot_file_is_acknowledged_once(ops_db):
    """The reader commits its row before acting; a second attempt fails, so the content is
    acted on (for a hand-off, the key revealed) at most once, even before the writer deletes."""
    with ops_db.connect(DASHBOARD) as conn:
        conn.execute(ACK, ("handoff_reveal", file_id(7), "consumed"))
        with pytest.raises(psycopg.errors.UniqueViolation) as refused:
            conn.execute(ACK, ("handoff_reveal", file_id(7), "refused_size"))
        assert refused.value.diag.constraint_name == "oneshot_ack_pkey"
    with ops_db.connect(HEALTH) as conn:
        conn.execute(ACK, ("keyin_restore", file_id(7), "consumed"))  # another channel
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(ACK, ("keyin_restore", file_id(7), "consumed"))
