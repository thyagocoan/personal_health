"""Roles and database of the control store ``phi_ops`` (CONTAINER_PLATFORM.md 4.2, 4.3; CONT-02).

``phi_ops`` holds the job and service control tables of schema ``ops`` (no personal data). It is
a separate database in the same PostgreSQL server as ``phi_local`` and ``phi_research``, with
five roles of its own:

  phi_ops_migrator   owns ``phi_ops`` and schema ``ops``; init (migrations), health-worker (backup)
  phi_ops_dashboard  dashboard: reads everything, writes commands, schedules, secrets, set-up
  phi_ops_research   research-worker: its own job rows (row-level security), update findings
  phi_ops_health     health-worker: its own job rows, migration steps, secret status
  phi_ops_receiver   receiver: its own heartbeat and service commands

Table rights and row policies come from the migrations in ``migrations/``. This module does the
server-side part, run by ``init`` (CONT-06) as the ``postgres`` superuser over an autocommit
psycopg connection to a database other than ``phi_ops`` (normally ``postgres``):

    from api.platform import roles
    roles.provision(admin_conn, passwords)          # passwords: {role: plaintext}, from 2.5 files

It creates any missing role and the database, resets each role's password, grants CONNECT on
``phi_ops`` to the five roles only, takes every right on ``phi_ops`` away from the health and
research roles and every right on ``phi_local`` and ``phi_research`` away from the ops roles,
lets ``phi_migrator`` terminate ``phi_app`` sessions for a restore (``restore_membership``), then
checks the separation in every direction (``separation_check``) and raises
``ProvisioningError`` on any gap. Running it again is safe.

Passwords never reach the server or any command line: each statement carries a SCRAM-SHA-256
verifier computed here (``scram_verifier``) and travels over the psycopg connection. Nothing in
this module starts a process. Error messages are fixed text, a role name or a SQLSTATE; they
never carry a password, a verifier or server text.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from psycopg import sql

DATABASE = "phi_ops"
HEALTH_DATABASE = "phi_local"
RESEARCH_DATABASE = "phi_research"

MIGRATOR_ROLE = "phi_ops_migrator"
DASHBOARD_ROLE = "phi_ops_dashboard"
RESEARCH_WORKER_ROLE = "phi_ops_research"
HEALTH_WORKER_ROLE = "phi_ops_health"
RECEIVER_ROLE = "phi_ops_receiver"
OPS_ROLES = (MIGRATOR_ROLE, DASHBOARD_ROLE, RESEARCH_WORKER_ROLE, HEALTH_WORKER_ROLE, RECEIVER_ROLE)
#: Roles given SELECT on ``ops.schema_migrations`` by the runner (``migrate --schema ops``).
READER_ROLES = OPS_ROLES[1:]
HEALTH_ROLES = ("phi_migrator", "phi_app")
#: Restore closes the door on ``phi_app`` and terminates its sessions (7.3 step 1). Security
#: re-check CONT-00S3, lead decision: ``phi_migrator`` gets that right as a member of ``phi_app``
#: WITH INHERIT TRUE (``pg_terminate_backend`` needs the privileges of the session's role), SET
#: FALSE (it can never act as ``phi_app``) and ADMIN FALSE; never ``pg_signal_backend``, which
#: would reach every non-superuser session on the server, ops and research included.
TERMINATING_ROLE, TERMINATED_ROLE = HEALTH_ROLES
MIN_SERVER_VERSION = 160000  # GRANT ... WITH INHERIT/SET options
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")

#: Secret file per role (CONTAINER_PLATFORM.md 2.5, "ops-*-password"), one consumer each.
PASSWORD_FILES = {
    MIGRATOR_ROLE: "ops-migrator-password",
    DASHBOARD_ROLE: "ops-dashboard-password",
    RESEARCH_WORKER_ROLE: "ops-research-password",
    HEALTH_WORKER_ROLE: "ops-health-password",
    RECEIVER_ROLE: "ops-receiver-password",
}

SCRAM_ITERATIONS = 4096
MESSAGE_PREFIX = "phi-ops:"
PASSWORD_BYTES = 32

# The owner's names, or disposable test databases (tests/conftest.py harness) only.
_OPS_DATABASE = re.compile(r"phi_ops|phi_test_[a-z0-9_]{1,54}")
_HEALTH_DATABASE = re.compile(r"phi_local|phi_test_[a-z0-9_]{1,54}")
_RESEARCH_DATABASE = re.compile(r"phi_research|phi_test_[a-z0-9_]{1,54}")


class ProvisioningError(Exception):
    """A refusal or failure. The message is fixed text plus at most a role name or SQLSTATE."""


class Step(NamedTuple):
    """One statement. ``gexec``: run every value the statement returns as a statement."""

    statement: sql.Composable
    gexec: bool = False


# --------------------------------------------------------------------------- credentials


def new_password() -> str:
    """A generated role password: 43 URL-safe characters (printable ASCII, SASLprep-neutral)."""
    return secrets.token_urlsafe(PASSWORD_BYTES)


def scram_verifier(
    password: str, *, salt: bytes | None = None, iterations: int = SCRAM_ITERATIONS
) -> str:
    """The SCRAM-SHA-256 verifier PostgreSQL stores for ``password`` (RFC 5802, RFC 7677).

    ``ALTER ROLE ... PASSWORD '<verifier>'`` stores it as given, so the plaintext never reaches
    the server, its logs or its catalogue. The same computation as ``scripts/research_storage``,
    kept here because the platform image carries ``src/api`` only.
    """
    if not isinstance(password, str) or not password.isascii() or not password.isprintable():
        raise ValueError("password must be printable ASCII")
    if not 20 <= len(password) <= 256:
        raise ValueError("password must be 20 to 256 characters")
    salt = secrets.token_bytes(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


# --------------------------------------------------------------------------- statements


def _names(database: str, health_database: str, research_database: str) -> None:
    if (
        not _OPS_DATABASE.fullmatch(database)
        or not _HEALTH_DATABASE.fullmatch(health_database)
        or not _RESEARCH_DATABASE.fullmatch(research_database)
        or len({database, health_database, research_database}) != 3
    ):
        raise ProvisioningError("Refusing an unexpected database name.")


def _array(values: Sequence[str]) -> sql.Composable:
    return sql.SQL("ARRAY[{}]::text[]").format(sql.SQL(", ").join(map(sql.Literal, values)))


def _idents(values: Sequence[str]) -> sql.Composable:
    return sql.SQL(", ").join(map(sql.Identifier, values))


def provisioning_steps(
    passwords: Mapping[str, str],
    *,
    database: str = DATABASE,
    health_database: str = HEALTH_DATABASE,
    research_database: str = RESEARCH_DATABASE,
) -> list[Step]:
    """Idempotent statements that create the roles and the database and check the separation.

    Run as a superuser connected to any database other than ``database``. Every name is a
    repository constant or a validated test name; passwords arrive as SCRAM verifiers.
    """
    _names(database, health_database, research_database)
    if set(passwords) != set(OPS_ROLES):
        raise ProvisioningError("A password is needed for each ops role.")
    db, db_ident = sql.Literal(database), sql.Identifier(database)
    steps: list[Step] = []
    for role in OPS_ROLES:
        steps.append(Step(sql.SQL(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {}) "
            "THEN CREATE ROLE {}; END IF; END $$"
        ).format(sql.Literal(role), sql.Identifier(role))))
        steps.append(Step(sql.SQL(
            "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            "NOBYPASSRLS PASSWORD {}"
        ).format(sql.Identifier(role), sql.Literal(scram_verifier(passwords[role])))))
    steps.append(Step(sql.SQL(
        "SELECT format('CREATE DATABASE %I OWNER {} TEMPLATE template0 ENCODING ''UTF8''', {}) "
        "WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {})"
    ).format(sql.Identifier(MIGRATOR_ROLE), db, db), gexec=True))
    steps.append(Step(sql.SQL(
        "DO $$ BEGIN IF (SELECT datdba::regrole::text FROM pg_catalog.pg_database "
        "WHERE datname = {}) IS DISTINCT FROM {} THEN RAISE EXCEPTION {}; END IF; END $$"
    ).format(
        db,
        sql.Literal(MIGRATOR_ROLE),
        sql.Literal(f"{MESSAGE_PREFIX} the ops database is not owned by {MIGRATOR_ROLE}"),
    )))
    # Only the five ops roles connect; none of them may create temporary tables.
    steps.append(Step(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db_ident)))
    steps.append(Step(sql.SQL("REVOKE TEMPORARY, CREATE ON DATABASE {} FROM {}").format(
        db_ident, _idents(OPS_ROLES[1:]))))
    steps.append(Step(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
        db_ident, _idents(OPS_ROLES))))
    # The health and research roles get nothing here, even if someone granted it by hand ...
    steps.append(Step(sql.SQL(
        "DO $$ DECLARE r text; BEGIN FOREACH r IN ARRAY {} LOOP "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r) THEN "
        "EXECUTE format('REVOKE ALL ON DATABASE %I FROM %I', {}, r); END IF; END LOOP; END $$"
    ).format(_array((*HEALTH_ROLES, *RESEARCH_ROLES)), db)))
    # ... and the ops roles get nothing on the health and research databases.
    for other in (health_database, research_database):
        steps.append(Step(sql.SQL(
            "DO $$ BEGIN IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {}) THEN "
            "EXECUTE format('REVOKE ALL ON DATABASE %I FROM {}', {}); END IF; END $$"
        ).format(sql.Literal(other), sql.SQL(", ").join(map(sql.Identifier, OPS_ROLES)),
                 sql.Literal(other))))
    steps.append(Step(restore_membership()))
    steps.append(Step(separation_check(
        database=database, health_database=health_database, research_database=research_database
    )))
    return steps


def restore_membership() -> sql.Composable:
    """A DO block: ``GRANT phi_app TO phi_migrator WITH ADMIN FALSE, INHERIT TRUE, SET FALSE``.

    Run when both health roles exist (``init`` creates them first; running ``provision`` again
    later is safe). The GRANT resets the options of an existing grant by the same grantor, and a
    ``pg_signal_backend`` membership of ``phi_migrator`` is revoked. ``separation_check`` then
    refuses any other shape.
    """
    member, target = sql.Identifier(TERMINATING_ROLE), sql.Identifier(TERMINATED_ROLE)
    return sql.SQL(
        "DO $$ BEGIN "
        "IF current_setting('server_version_num')::int < {version} THEN "
        "RAISE EXCEPTION 'phi-ops: PostgreSQL 16 or later is needed'; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {member_name}) "
        "AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {target_name}) THEN "
        "GRANT {target} TO {member} WITH ADMIN FALSE, INHERIT TRUE, SET FALSE; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_auth_members m "
        "WHERE m.member = {member_name}::regrole AND m.roleid = 'pg_signal_backend'::regrole) "
        "THEN REVOKE pg_signal_backend FROM {member}; END IF; "
        "END IF; END $$"
    ).format(
        version=sql.Literal(MIN_SERVER_VERSION),
        member_name=sql.Literal(TERMINATING_ROLE),
        target_name=sql.Literal(TERMINATED_ROLE),
        member=member,
        target=target,
    )


def separation_check(
    *,
    database: str = DATABASE,
    health_database: str = HEALTH_DATABASE,
    research_database: str = RESEARCH_DATABASE,
) -> sql.Composable:
    """A DO block that raises a fixed ``phi-ops:`` message when the separation is open.

    Checks, on the whole server: each ops role exists with a bare login (no superuser,
    CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS) and no role membership either way; each can
    connect to ``database`` and none to the health or research database; PUBLIC and every other
    non-superuser role cannot connect to ``database``; no health role can connect to the
    research database and no research role to the health database. A database that does not
    exist yet is skipped. Superusers can connect anywhere and are not checked.

    Health roles: the only role membership is ``phi_migrator`` in ``phi_app`` with INHERIT TRUE,
    SET FALSE and ADMIN FALSE (present whenever both roles exist); ``phi_app`` is a member of
    nothing and nobody is a member of ``phi_migrator``. The server must be PostgreSQL 16 or later.
    """
    _names(database, health_database, research_database)
    db, health, research = (
        sql.Literal(database), sql.Literal(health_database), sql.Literal(research_database)
    )
    return sql.SQL(
        "DO $$ DECLARE r text; BEGIN "
        "IF current_setting('server_version_num')::int < {version} THEN "
        "RAISE EXCEPTION 'phi-ops: PostgreSQL 16 or later is needed'; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_auth_members m "
        "JOIN pg_catalog.pg_roles u ON u.oid = m.member "
        "JOIN pg_catalog.pg_roles g ON g.oid = m.roleid "
        "WHERE (u.rolname = {member_name} AND (g.rolname <> {target_name} OR m.admin_option "
        "OR NOT m.inherit_option OR m.set_option)) "
        "OR (g.rolname = {target_name} AND u.rolname <> {member_name}) "
        "OR u.rolname = {target_name} OR g.rolname = {member_name}) "
        "OR (EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {member_name}) "
        "AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {target_name}) "
        "AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m "
        "WHERE m.member = {member_name}::regrole AND m.roleid = {target_name}::regrole)) THEN "
        "RAISE EXCEPTION 'phi-ops: phi_migrator must hold phi_app with INHERIT TRUE and "
        "SET FALSE, and no other health role membership may exist'; END IF; "
        "FOREACH r IN ARRAY {ops} LOOP "
        "IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r) THEN "
        "RAISE EXCEPTION 'phi-ops: % does not exist', r; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r AND (rolsuper OR "
        "rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR NOT rolcanlogin)) "
        "THEN RAISE EXCEPTION 'phi-ops: % has more than a login', r; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles u "
        "ON u.oid IN (m.member, m.roleid) WHERE u.rolname = r) THEN "
        "RAISE EXCEPTION 'phi-ops: % has a role membership', r; END IF; "
        "IF NOT has_database_privilege(r, {db}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % cannot connect to the ops database', r; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {health}) "
        "AND has_database_privilege(r, {health}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % can connect to the health database', r; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {research}) "
        "AND has_database_privilege(r, {research}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % can connect to the research database', r; END IF; "
        "END LOOP; "
        "IF has_database_privilege('public', {db}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: PUBLIC can connect to the ops database'; END IF; "
        "FOR r IN SELECT rolname FROM pg_catalog.pg_roles WHERE NOT rolsuper "
        "AND rolname !~ '^pg_' AND rolname <> ALL ({ops}) ORDER BY rolname LOOP "
        "IF has_database_privilege(r, {db}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % can connect to the ops database', r; END IF; END LOOP; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {research}) THEN "
        "FOREACH r IN ARRAY {health_roles} LOOP "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r) "
        "AND has_database_privilege(r, {research}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % can connect to the research database', r; END IF; "
        "END LOOP; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {health}) THEN "
        "FOREACH r IN ARRAY {research_roles} LOOP "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r) "
        "AND has_database_privilege(r, {health}, 'CONNECT') THEN "
        "RAISE EXCEPTION 'phi-ops: % can connect to the health database', r; END IF; "
        "END LOOP; END IF; "
        "END $$"
    ).format(
        version=sql.Literal(MIN_SERVER_VERSION),
        member_name=sql.Literal(TERMINATING_ROLE),
        target_name=sql.Literal(TERMINATED_ROLE),
        ops=_array(OPS_ROLES),
        health_roles=_array(HEALTH_ROLES),
        research_roles=_array(RESEARCH_ROLES),
        db=db,
        health=health,
        research=research,
    )


# --------------------------------------------------------------------------- execution


def run_steps(conn: Any, steps: Sequence[Step]) -> None:
    """Run ``steps`` over a superuser psycopg connection in autocommit mode."""
    import psycopg

    if not conn.autocommit:
        raise ValueError("provisioning needs an autocommit connection")
    try:
        for step in steps:
            cursor = conn.execute(step.statement, prepare=False)
            if step.gexec:
                for row in cursor.fetchall():
                    for value in row:
                        if value is not None:
                            conn.execute(sql.SQL(value), prepare=False)
    except psycopg.Error as exc:
        primary = exc.diag.message_primary or ""
        if primary.startswith(MESSAGE_PREFIX):
            raise ProvisioningError(primary) from None
        raise ProvisioningError(
            f"Setting up the ops database failed (SQLSTATE {exc.sqlstate or 'unknown'})."
        ) from None


def provision(
    conn: Any,
    passwords: Mapping[str, str],
    *,
    database: str = DATABASE,
    health_database: str = HEALTH_DATABASE,
    research_database: str = RESEARCH_DATABASE,
) -> None:
    """Create or reset the ops roles and database, then check the separation (idempotent)."""
    run_steps(
        conn,
        provisioning_steps(
            passwords,
            database=database,
            health_database=health_database,
            research_database=research_database,
        ),
    )


def check(
    conn: Any,
    *,
    database: str = DATABASE,
    health_database: str = HEALTH_DATABASE,
    research_database: str = RESEARCH_DATABASE,
) -> None:
    """Only the separation check (read-only), for ``init`` on every start."""
    run_steps(
        conn,
        [Step(separation_check(
            database=database, health_database=health_database,
            research_database=research_database,
        ))],
    )
