"""Forward-only migration runner for the local companion's PostgreSQL store (ADR-015).

Design: docs/architecture/LOCAL_STORAGE.md, section 3.2, with L2, L3 and M1 of section 9.1.
Run it from the checkout root:

    uv run --locked python -m src.api.localdb.migrate status
    uv run --locked python -m src.api.localdb.migrate apply --dry-run --initialize-class real
    uv run --locked python -m src.api.localdb.migrate apply --initialize-class real   # first run
    uv run --locked python -m src.api.localdb.migrate apply      # later runs: backup first
    uv run --locked python -m src.api.localdb.migrate verify

Target: by default the profile's ``storage\\storage.json`` (``--home``, default
``%LOCALAPPDATA%\\PersonalHealthSync``) and its migrator password file. Another database is
named with ``--database-url-file FILE`` (a libpq conninfo or URI on one line) and
``--migrations-dir DIR``; then ``--expect-class`` defaults to ``real`` and ``--initialize-class``
needs ``--store-key-file``.

On a profile target, ``apply`` on a database that already has versions first takes a
pre-migration backup through ``maintenance`` (the encrypted dump of ``local_storage backup``,
kind ``pre-migration``) and refuses (exit 4) if it fails; ``--no-backup`` skips it. Other
targets have no automatic backup and need ``--no-backup``.

``--schema`` picks the store (default ``health``). ``--schema research`` (RESEARCH_LAYER.md
section 4, RESEARCH-03) migrates the separate ``phi_research`` database from
``src/api/research/migrations``: tracking table ``research.schema_migrations``, identity table
``research.store_identity`` (no key check, so no store key), classes ``research`` and ``test``
(default ``research``), migrator ``phi_research_migrator``, readers ``phi_research_job`` and
``phi_research_ui`` (``--app-role`` repeatable). It needs ``--database-url-file`` and refuses a
database that holds the health store (named ``phi_local`` or with a ``health`` schema):

    uv run --locked python -m src.api.localdb.migrate apply --schema research \\
        --database-url-file FILE --initialize-class research

``--schema ops`` (CONTAINER_PLATFORM.md sections 4.2 and 4.3, CONT-03) migrates the platform's
control database ``phi_ops`` from ``src/api/platform/migrations`` the same way: tracking table
``ops.schema_migrations``, identity table ``ops.store_identity`` (no key check), classes ``real``
and ``test`` (default ``real``), migrator ``phi_ops_migrator``, readers ``phi_ops_dashboard``,
``phi_ops_research``, ``phi_ops_health`` and ``phi_ops_receiver`` (``--app-role`` repeatable),
its own advisory lock. It needs ``--database-url-file`` and refuses a database that holds the
health or the research store (named ``phi_local`` or ``phi_research``, or with a ``health`` or
``research`` schema):

    uv run --locked python -m src.api.localdb.migrate apply --schema ops \\
        --database-url-file FILE --initialize-class real

Exit codes:
    0  done, or the schema is current
    1  a migration failed and was rolled back, or the database could not be reached or locked
    2  migrations are pending (status, verify)
    3  drift or gap: an applied file changed or is missing, files are not contiguous from 0001
       or are invalid; nothing was changed
    4  refused: wrong data class or role, identity row missing or already present, no backup,
       bad arguments; nothing was changed

Output names migration versions, file names and SQLSTATEs (plus a constraint name). It never
prints statement text, values, exception messages or server detail (M1).

Files are ``NNNN_snake_case.sql``, contiguous from 0001, forward-only. Their checksum is the
SHA-256 of the file with CRLF normalised to LF. Each file runs in its own transaction together
with its ``health.schema_migrations`` row. A file whose first line is ``-- phi:no-transaction``
runs statement by statement outside a transaction and must be idempotent; 0001 cannot be one.
Transaction control (BEGIN, COMMIT, ROLLBACK, SAVEPOINT ...) is not allowed in a file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TextIO

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus

from .identity import key_check_matches, make_key_check  # noqa: F401 (key_check_matches re-exported)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PENDING = 2
EXIT_DRIFT = 3
EXIT_REFUSED = 4

DATA_CLASSES = ("real", "test")
DEFAULT_MIGRATOR_ROLE = "phi_migrator"
DEFAULT_APP_ROLE = "phi_app"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
PROFILE_DIR_NAME = "PersonalHealthSync"
STORAGE_DIR = "storage"
SETTINGS_FILE = "storage.json"
STORE_KEY_FILE = "store-key"
APPLICATION_NAME = "phi-migrate"
# The owner's Compose project (scripts/local_storage.py): a pre-migration backup runs pg_dump
# inside its postgres container, as the scheduled backup does (LOCAL_STORAGE.md 6.1).
CHECKOUT = Path(__file__).resolve().parents[3]
COMPOSE_FILE = CHECKOUT / "compose.local-health.yaml"
COMPOSE_PROJECT = "personal-health-local"

# Fixed key for the session-level advisory lock. Advisory locks are scoped to one database.
ADVISORY_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"phi.localdb.migrate v1").digest()[:8], "big", signed=True
)
LOCK_TIMEOUT_S = 60

NO_TRANSACTION_PRAGMA = "-- phi:no-transaction"
_FILE_NAME = re.compile(r"(\d{4})_([a-z0-9]+(?:_[a-z0-9]+)*)\.sql")
_ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_ATOMIC = re.compile(r"\s+atomic\b", re.IGNORECASE)
_TRANSACTION_CONTROL = frozenset(
    {"abort", "begin", "commit", "end", "release", "rollback", "savepoint", "start"}
)

# The identity row's key_check comes from identity.make_key_check (STORAGE-04), the same
# function the applications use to verify it.
STORE_KEY_BYTES = 32

_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS {}.schema_migrations (
    version      integer PRIMARY KEY,
    name         text NOT NULL,
    checksum     bytea NOT NULL,
    applied_at   timestamptz NOT NULL DEFAULT now(),
    applied_by   text NOT NULL DEFAULT current_user,
    execution_ms integer NOT NULL
)
"""

RESEARCH_DATA_CLASSES = ("research", "test")
RESEARCH_MIGRATOR_ROLE = "phi_research_migrator"
RESEARCH_READER_ROLES = ("phi_research_job", "phi_research_ui")
RESEARCH_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "research" / "migrations"
RESEARCH_ADVISORY_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"phi.research.migrate v1").digest()[:8], "big", signed=True
)

# The control store phi_ops (CONT-02, CONT-03). The role names equal api.platform.roles'
# MIGRATOR_ROLE and READER_ROLES (pinned by test_migrate_schema_option.py); they are spelled
# out here so the runner does not import the platform package.
OPS_DATA_CLASSES = ("real", "test")
OPS_MIGRATOR_ROLE = "phi_ops_migrator"
OPS_READER_ROLES = ("phi_ops_dashboard", "phi_ops_research", "phi_ops_health", "phi_ops_receiver")
OPS_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "platform" / "migrations"
OPS_ADVISORY_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"phi.ops.migrate v1").digest()[:8], "big", signed=True
)


@dataclass(frozen=True)
class SchemaProfile:
    """One migrated store: its schema, tables, classes, roles, files and lock (``--schema``)."""

    name: str
    identity_table: str
    data_classes: tuple[str, ...]
    default_class: str
    migrator_role: str
    reader_roles: tuple[str, ...]
    migrations_dir: Path
    lock_key: int
    key_check: bool
    # A database holding any of these schemas, or named one of these, is another store's.
    foreign_schemas: tuple[str, ...] = ()
    foreign_databases: tuple[str, ...] = ()
    # Revoke schema_migrations rights from every reader_roles entry, not only the chosen ones.
    strict_readers: bool = False

    @property
    def tracking(self) -> sql.Composed:
        return sql.Identifier(self.name, "schema_migrations")

    @property
    def identity(self) -> sql.Composed:
        return sql.Identifier(self.name, self.identity_table)


SCHEMAS = {
    "health": SchemaProfile(
        name="health",
        identity_table="local_store_identity",
        data_classes=DATA_CLASSES,
        default_class="real",
        migrator_role=DEFAULT_MIGRATOR_ROLE,
        reader_roles=(DEFAULT_APP_ROLE,),
        migrations_dir=MIGRATIONS_DIR,
        lock_key=ADVISORY_LOCK_KEY,
        key_check=True,
    ),
    "research": SchemaProfile(
        name="research",
        identity_table="store_identity",
        data_classes=RESEARCH_DATA_CLASSES,
        default_class="research",
        migrator_role=RESEARCH_MIGRATOR_ROLE,
        reader_roles=RESEARCH_READER_ROLES,
        migrations_dir=RESEARCH_MIGRATIONS_DIR,
        lock_key=RESEARCH_ADVISORY_LOCK_KEY,
        key_check=False,
        foreign_schemas=("health",),
        foreign_databases=("phi_local",),
        strict_readers=True,
    ),
    "ops": SchemaProfile(
        name="ops",
        identity_table="store_identity",
        data_classes=OPS_DATA_CLASSES,
        default_class="real",
        migrator_role=OPS_MIGRATOR_ROLE,
        reader_roles=OPS_READER_ROLES,
        migrations_dir=OPS_MIGRATIONS_DIR,
        lock_key=OPS_ADVISORY_LOCK_KEY,
        key_check=False,
        foreign_schemas=("health", "research"),
        foreign_databases=("phi_local", "phi_research"),
        strict_readers=True,
    ),
}
#: Every class of every schema, for the argparse choices; each schema checks its own.
ALL_DATA_CLASSES = tuple(sorted({c for profile in SCHEMAS.values() for c in profile.data_classes}))


class _ProfileDefault:
    def __repr__(self) -> str:
        return "PROFILE_DEFAULT"


#: Default for ``migrator_role`` and ``app_role``: the chosen schema's roles.
PROFILE_DEFAULT: Any = _ProfileDefault()


class MigrationError(Exception):
    """A refusal or failure. Every line is safe to print: no values and no server text."""

    def __init__(self, code: int, *lines: str) -> None:
        super().__init__(*lines)
        self.code = code
        self.lines = lines


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: bytes
    sql: str
    statements: tuple[str, ...]
    transactional: bool

    @property
    def label(self) -> str:
        return f"{self.version:04d}_{self.name}"


@dataclass(frozen=True)
class AppliedMigration:
    version: int
    name: str
    checksum: bytes


@dataclass(frozen=True)
class DatabaseState:
    applied: dict[int, AppliedMigration]
    identity_classes: tuple[str, ...]
    # The database holds another store (research and ops: the profile's foreign_* names).
    foreign_store: bool = False

    @property
    def newest(self) -> int:
        return max(self.applied, default=0)


@dataclass(frozen=True)
class Plan:
    pending: tuple[Migration, ...]
    problems: tuple[str, ...]
    head: int


@dataclass(frozen=True)
class InitializeIdentity:
    """Writes the identity row in the 0001 transaction (L3).

    ``health.local_store_identity`` needs ``key_check``; ``research.store_identity`` has no key
    check column, so ``key_check`` must be ``None`` there.
    """

    data_class: str
    key_check: Callable[[uuid.UUID], bytes] | None = None


def schema_profile(schema: str) -> SchemaProfile:
    """The profile for ``--schema``; an unknown name is refused (exit 4)."""
    profile = SCHEMAS.get(schema) if isinstance(schema, str) else None
    if profile is None:
        raise MigrationError(EXIT_REFUSED, "refused: unknown --schema")
    return profile


def _check_class(profile: SchemaProfile, data_class: str, option: str) -> None:
    if data_class not in profile.data_classes:
        raise MigrationError(
            EXIT_REFUSED,
            f"refused: {option} {data_class} is not a class of schema {profile.name}",
        )


def _reader_roles(profile: SchemaProfile, app_role: Any) -> tuple[str, ...]:
    if app_role is PROFILE_DEFAULT:
        return profile.reader_roles
    if app_role is None:
        return ()
    if isinstance(app_role, str):
        return (app_role,)
    return tuple(app_role)


# --------------------------------------------------------------------------- files


def checksum(data: bytes) -> bytes:
    """SHA-256 of the file with CRLF normalised to LF."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).digest()


def _ident_char(char: str) -> bool:
    return char.isalnum() or char in "_$"


def _skip_quoted(text: str, start: int, quote: str, *, backslash: bool) -> int:
    i = start + 1
    while i < len(text):
        char = text[i]
        if backslash and char == "\\":
            i += 2
            continue
        if char == quote:
            if text.startswith(quote, i + 1):
                i += 2
                continue
            return i + 1
        i += 1
    raise ValueError("unterminated quoted string or identifier")


def _skip_block_comment(text: str, start: int) -> int:
    depth, i = 0, start
    while i < len(text):
        if text.startswith("/*", i):
            depth += 1
            i += 2
        elif text.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise ValueError("unterminated block comment")


def split_statements(text: str) -> list[tuple[str | None, str]]:
    """Split SQL into ``(first keyword, statement)`` pairs, as psql would.

    Understands ``--`` and nested ``/* */`` comments, quoted strings and identifiers, ``E''``
    strings, dollar quoting and ``BEGIN ATOMIC ... END`` function bodies. Comment-only pieces
    are dropped. Raises ``ValueError`` on an unterminated quote or comment.
    """
    statements: list[tuple[str | None, str]] = []
    start = i = depth = 0
    first: str | None = None
    has_code = False
    while i < len(text):
        char = text[i]
        if text.startswith("--", i):
            newline = text.find("\n", i)
            i = len(text) if newline < 0 else newline + 1
            continue
        if text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        if char.isspace():
            i += 1
            continue
        if char == ";" and depth == 0:
            if has_code:
                statements.append((first, text[start:i].strip()))
            start, first, has_code = i + 1, None, False
            i += 1
            continue
        has_code = True
        if char == "'":
            escaped = i > 0 and text[i - 1] in "eE" and (i < 2 or not _ident_char(text[i - 2]))
            i = _skip_quoted(text, i, "'", backslash=escaped)
        elif char == '"':
            i = _skip_quoted(text, i, '"', backslash=False)
        elif char == "$" and (match := _DOLLAR_TAG.match(text, i)):
            end = text.find(match.group(0), match.end())
            if end < 0:
                raise ValueError("unterminated dollar quote")
            i = end + len(match.group(0))
        elif char.isalpha() or char == "_":
            j = i
            while j < len(text) and _ident_char(text[j]):
                j += 1
            word = text[i:j].lower()
            if first is None:
                first = word
            opens_body = word == "begin" and first == "create" and _ATOMIC.match(text, j)
            if opens_body or (word == "case" and depth):
                depth += 1
            elif word == "end" and depth:
                depth -= 1
            i = j
        else:
            i += 1
    if has_code:
        statements.append((first, text[start:].strip()))
    return statements


def _parse_file(path: Path, version: int, name: str) -> Migration:
    label = path.name
    raw = path.read_bytes()
    try:
        text = raw.replace(b"\r\n", b"\n").decode("utf-8")
    except UnicodeDecodeError:
        raise MigrationError(EXIT_DRIFT, f"invalid: {label} is not UTF-8") from None
    if text.startswith("﻿"):
        raise MigrationError(EXIT_DRIFT, f"invalid: {label} starts with a byte-order mark")
    transactional = text.split("\n", 1)[0].rstrip() != NO_TRANSACTION_PRAGMA
    try:
        statements = split_statements(text)
    except ValueError as exc:
        raise MigrationError(EXIT_DRIFT, f"invalid: {label}: {exc}") from None
    if not statements:
        raise MigrationError(EXIT_DRIFT, f"invalid: {label} contains no statement")
    for first, statement in statements:
        prepared = first == "prepare" and re.search(
            r"\bprepare\s+transaction\b", statement, re.IGNORECASE
        )
        if first in _TRANSACTION_CONTROL or prepared:
            raise MigrationError(
                EXIT_DRIFT, f"invalid: {label} contains transaction control ({first.upper()})"
            )
    if version == 1 and not transactional:
        raise MigrationError(EXIT_DRIFT, f"invalid: {label} must run in a transaction")
    return Migration(
        version=version,
        name=name,
        checksum=checksum(raw),
        sql=text,
        statements=tuple(statement for _, statement in statements),
        transactional=transactional,
    )


def load_migrations(directory: Path | str) -> list[Migration]:
    """Read and validate every ``*.sql`` file. Other files are ignored."""
    directory = Path(directory)
    if not directory.is_dir():
        raise MigrationError(EXIT_REFUSED, "refused: the migrations directory does not exist")
    migrations: dict[int, Migration] = {}
    for path in sorted(directory.iterdir(), key=lambda entry: entry.name):
        if path.suffix.lower() != ".sql" or not path.is_file():
            continue
        match = _FILE_NAME.fullmatch(path.name)
        if match is None or int(match.group(1)) == 0:
            raise MigrationError(EXIT_DRIFT, f"invalid: file name {path.name}")
        version = int(match.group(1))
        if version in migrations:
            raise MigrationError(EXIT_DRIFT, f"invalid: two files for version {version:04d}")
        migrations[version] = _parse_file(path, version, match.group(2))
    versions = sorted(migrations)
    for expected, version in enumerate(versions, start=1):
        if version != expected:
            raise MigrationError(
                EXIT_DRIFT, f"gap: migration files are not contiguous, {expected:04d} is missing"
            )
    return [migrations[version] for version in versions]


# --------------------------------------------------------------------------- database state


def read_state(conn: psycopg.Connection, *, schema: str = "health") -> DatabaseState:
    """Applied migrations and identity classes of ``schema``. Missing tables read as empty.

    Existence comes from the catalogue, which needs no privilege on the schema, so a database
    that is not migrated yet reads as empty (pending) for any role.
    """
    profile = schema_profile(schema)
    present = {
        row[0]
        for row in conn.execute(
            "SELECT c.relname FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = %s AND c.relkind IN ('r', 'p')"
            " AND c.relname IN ('schema_migrations', %s)",
            (profile.name, profile.identity_table),
        )
    }
    has_migrations = "schema_migrations" in present
    has_identity = profile.identity_table in present
    applied: dict[int, AppliedMigration] = {}
    if has_migrations:
        for version, name, digest in conn.execute(
            sql.SQL("SELECT version, name, checksum FROM {} ORDER BY version").format(
                profile.tracking
            )
        ):
            applied[version] = AppliedMigration(version, name, bytes(digest))
    classes: tuple[str, ...] = ()
    if has_identity:
        classes = tuple(
            row[0]
            for row in conn.execute(
                sql.SQL("SELECT data_class FROM {} ORDER BY data_class").format(profile.identity)
            )
        )
    foreign = False
    if profile.foreign_schemas or profile.foreign_databases:
        foreign = conn.execute(
            "SELECT current_database() = ANY(%s) OR EXISTS (SELECT 1"
            " FROM pg_catalog.pg_namespace WHERE nspname = ANY(%s))",
            (list(profile.foreign_databases), list(profile.foreign_schemas)),
        ).fetchone()[0]
    return DatabaseState(applied=applied, identity_classes=classes, foreign_store=foreign)


def _read_state_snapshot(conn: psycopg.Connection, schema: str = "health") -> DatabaseState:
    top_level = conn.info.transaction_status == TransactionStatus.IDLE
    with conn.transaction():
        if top_level:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        return read_state(conn, schema=schema)


def check_identity(state: DatabaseState, expect_class: str, *, schema: str = "research") -> None:
    """Guard: refuse another store's database, a database of another class, or a migrated one
    without identity. ``schema`` only words the foreign-store refusal."""
    if state.foreign_store:
        if schema == "research":
            raise MigrationError(
                EXIT_REFUSED,
                "refused: this database holds the health store; "
                "research migrations need their own database",
            )
        raise MigrationError(
            EXIT_REFUSED,
            "refused: this database holds another store; "
            f"{schema} migrations need their own database",
        )
    if any(data_class != expect_class for data_class in state.identity_classes):
        raise MigrationError(
            EXIT_REFUSED, f"refused: this database is not of class '{expect_class}'"
        )
    if state.applied and not state.identity_classes:
        raise MigrationError(
            EXIT_REFUSED,
            "refused: this database has no identity row; it was not initialised by "
            "'migrate apply --initialize-class'",
        )


def make_plan(migrations: Sequence[Migration], state: DatabaseState) -> Plan:
    on_disk = {migration.version: migration for migration in migrations}
    problems: list[str] = []
    for version, row in sorted(state.applied.items()):
        migration = on_disk.get(version)
        if migration is None:
            problems.append(f"drift: {version:04d} is applied but has no file")
        elif migration.name != row.name:
            problems.append(f"drift: {version:04d} was applied under another name")
        elif migration.checksum != row.checksum:
            problems.append(f"drift: {migration.label} differs from the applied file")
    pending = tuple(m for m in migrations if m.version not in state.applied)
    for migration in pending:
        if migration.version < state.newest:
            problems.append(
                f"gap: {migration.label} is pending below applied version {state.newest:04d}"
            )
    head = migrations[-1].version if migrations else 0
    return Plan(pending=pending, problems=tuple(problems), head=head)


def _say(out: TextIO | None, line: str) -> None:
    if out is not None:
        print(line, file=out, flush=True)


def describe_error(exc: psycopg.Error) -> str:
    """SQLSTATE and constraint name only (M1)."""
    text = f"SQLSTATE {exc.sqlstate or 'unknown'}"
    constraint = exc.diag.constraint_name if exc.sqlstate else None
    if constraint:
        text += f", constraint {constraint}"
    return text


# --------------------------------------------------------------------------- commands


def _resolve(
    schema: str, directory: Path | str | None, expect_class: str | None
) -> tuple[SchemaProfile, Path | str, str]:
    profile = schema_profile(schema)
    expect = profile.default_class if expect_class is None else expect_class
    _check_class(profile, expect, "--expect-class")
    return profile, profile.migrations_dir if directory is None else directory, expect


def status(
    conn: psycopg.Connection,
    directory: Path | str | None = None,
    *,
    expect_class: str | None = None,
    schema: str = "health",
    out: TextIO | None = None,
) -> int:
    """List applied and pending versions. 0 current, 2 pending, 3 drift or gap, 4 refused.

    ``directory`` and ``expect_class`` default to the schema's (health: the checkout's
    ``localdb/migrations`` and ``real``).
    """
    profile, directory, expect_class = _resolve(schema, directory, expect_class)
    migrations = load_migrations(directory)
    state = _read_state_snapshot(conn, profile.name)
    check_identity(state, expect_class, schema=profile.name)
    plan = make_plan(migrations, state)
    names = {migration.version: migration.label for migration in migrations}
    for version in sorted(state.applied):
        _say(out, f"applied {names.get(version, f'{version:04d}')}")
    for migration in plan.pending:
        _say(out, f"pending {migration.label}")
    if plan.problems:
        raise MigrationError(EXIT_DRIFT, *plan.problems)
    if plan.pending:
        _say(out, f"schema at {state.newest:04d}, {len(plan.pending)} pending to {plan.head:04d}")
        return EXIT_PENDING
    _say(out, f"schema current at {state.newest:04d}")
    return EXIT_OK


def verify(
    conn: psycopg.Connection,
    directory: Path | str | None = None,
    *,
    expect_class: str | None = None,
    schema: str = "health",
) -> int:
    """Read-only start-up check: schema at head and checksums equal.

    Returns 0 current, 2 pending, 3 drift, gap or invalid files, 4 wrong class or no identity
    row (research and ops: also another store's database). Raises ``psycopg.Error`` when the
    database cannot be read. Works as ``phi_app`` (health), a research or an ops reader role.
    """
    try:
        profile, directory, expect_class = _resolve(schema, directory, expect_class)
        migrations = load_migrations(directory)
        state = _read_state_snapshot(conn, profile.name)
        check_identity(state, expect_class, schema=profile.name)
    except MigrationError as exc:
        return exc.code
    plan = make_plan(migrations, state)
    if plan.problems:
        return EXIT_DRIFT
    return EXIT_PENDING if plan.pending else EXIT_OK


def _role_exists(conn: psycopg.Connection, role: str) -> bool:
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
    ).fetchone()[0]


def _record(
    conn: psycopg.Connection,
    migration: Migration,
    elapsed_ms: int,
    *,
    profile: SchemaProfile,
    app_roles: tuple[str, ...],
    initialize: InitializeIdentity | None,
) -> None:
    """Inside the file's transaction: schema_migrations (L2), identity row (L3), version row."""
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(profile.name)))
    conn.execute(sql.SQL(_SCHEMA_MIGRATIONS_DDL).format(sql.Identifier(profile.name)))
    table = profile.tracking
    conn.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM PUBLIC").format(table))
    # Research and ops also strip their design reader roles that were not chosen, so a
    # default-privilege grant in their 0001 cannot leave one of them with DML here. Health keeps
    # STORAGE-03's loop.
    revoke = (*profile.reader_roles, *app_roles) if profile.strict_readers else app_roles
    for app_role in dict.fromkeys(revoke):
        if app_role and _role_exists(conn, app_role):
            role = sql.Identifier(app_role)
            conn.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(table, role))
            if app_role in app_roles:
                conn.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(table, role))
    if initialize is not None:
        present = conn.execute(
            "SELECT to_regclass(%s) IS NOT NULL", (f"{profile.name}.{profile.identity_table}",)
        ).fetchone()[0]
        if not present:
            raise MigrationError(
                EXIT_REFUSED, f"refused: {migration.label} did not create the identity table"
            )
        identity = profile.identity
        if conn.execute(sql.SQL("SELECT count(*) FROM {}").format(identity)).fetchone()[0]:
            raise MigrationError(EXIT_REFUSED, "refused: an identity row already exists")
        instance_id = uuid.uuid4()
        if profile.key_check:
            conn.execute(
                sql.SQL(
                    "INSERT INTO {} (instance_id, data_class, key_check) VALUES (%s, %s, %s)"
                ).format(identity),
                (instance_id, initialize.data_class, initialize.key_check(instance_id)),
            )
        else:
            conn.execute(
                sql.SQL("INSERT INTO {} (instance_id, data_class) VALUES (%s, %s)").format(
                    identity
                ),
                (instance_id, initialize.data_class),
            )
    conn.execute(
        sql.SQL(
            "INSERT INTO {} (version, name, checksum, execution_ms) VALUES (%s, %s, %s, %s)"
        ).format(table),
        (migration.version, migration.name, migration.checksum, elapsed_ms),
    )


def _execute(conn: psycopg.Connection, migration: Migration) -> int:
    started = time.perf_counter()
    if migration.transactional:
        conn.execute(migration.sql, prepare=False)
    else:
        for statement in migration.statements:
            conn.execute(statement, prepare=False)
    return round((time.perf_counter() - started) * 1000)


def _check_role(conn: psycopg.Connection, migrator_role: str | None) -> None:
    if migrator_role is None:
        return
    current = conn.execute("SELECT current_user").fetchone()[0]
    if current != migrator_role:
        raise MigrationError(
            EXIT_REFUSED, f"refused: apply must connect as {migrator_role}, not another role"
        )


def apply(
    conn: psycopg.Connection,
    directory: Path | str | None = None,
    *,
    expect_class: str | None = None,
    schema: str = "health",
    migrator_role: str | None = PROFILE_DEFAULT,
    app_role: str | Sequence[str] | None = PROFILE_DEFAULT,
    initialize: InitializeIdentity | None = None,
    target: int | None = None,
    dry_run: bool = False,
    no_backup: bool = False,
    backup: Callable[[], None] | None = None,
    lock_timeout_s: float = LOCK_TIMEOUT_S,
    out: TextIO | None = None,
) -> int:
    """Apply pending files, one transaction each, under a session advisory lock.

    ``conn`` must be in autocommit mode. ``backup`` runs under the lock before the first file
    when the database already has applied versions; without it, a non-empty database is
    refused unless ``no_backup``. Returns an exit code; raises ``MigrationError`` for
    refusals, drift and gaps (nothing changed) and ``psycopg.Error`` for connection or lock
    failures.

    ``schema`` picks the store (``SCHEMAS``). ``directory``, ``expect_class``,
    ``migrator_role`` and ``app_role`` default to that schema's; ``migrator_role=None`` skips
    the role check and ``app_role`` may name several reader roles (``None``: grant none).
    """
    if not conn.autocommit:
        raise ValueError("apply needs a connection in autocommit mode")
    profile, directory, expect_class = _resolve(schema, directory, expect_class)
    if initialize is not None and initialize.data_class != expect_class:
        raise MigrationError(
            EXIT_REFUSED,
            f"refused: --initialize-class {initialize.data_class} on a '{expect_class}' target",
        )
    if initialize is not None and profile.key_check != (initialize.key_check is not None):
        needs = "needs a" if profile.key_check else "takes no"
        raise MigrationError(
            EXIT_REFUSED, f"refused: the {profile.name} identity row {needs} store key check"
        )
    if migrator_role is PROFILE_DEFAULT:
        migrator_role = profile.migrator_role
    app_roles = _reader_roles(profile, app_role)
    migrations = load_migrations(directory)
    _check_role(conn, migrator_role)
    conn.execute(
        "SELECT set_config('lock_timeout', %s, false)", (f"{int(lock_timeout_s * 1000)}ms",)
    )
    try:
        conn.execute("SELECT pg_advisory_lock(%s)", (profile.lock_key,))
    except psycopg.errors.LockNotAvailable as exc:
        raise MigrationError(
            EXIT_FAILED,
            f"another migration run holds the lock ({describe_error(exc)}); nothing was changed",
        ) from None
    try:
        return _apply_locked(
            conn,
            migrations,
            profile=profile,
            expect_class=expect_class,
            app_roles=app_roles,
            initialize=initialize,
            target=target,
            dry_run=dry_run,
            no_backup=no_backup,
            backup=backup,
            out=out,
        )
    finally:
        if not conn.broken and conn.info.transaction_status == TransactionStatus.IDLE:
            try:
                conn.execute("SELECT pg_advisory_unlock(%s)", (profile.lock_key,))
            except psycopg.Error:
                pass  # closing the session releases the lock


def _apply_locked(
    conn: psycopg.Connection,
    migrations: list[Migration],
    *,
    profile: SchemaProfile,
    expect_class: str,
    app_roles: tuple[str, ...],
    initialize: InitializeIdentity | None,
    target: int | None,
    dry_run: bool,
    no_backup: bool,
    backup: Callable[[], None] | None,
    out: TextIO | None,
) -> int:
    state = read_state(conn, schema=profile.name)
    check_identity(state, expect_class, schema=profile.name)
    if initialize is not None and state.identity_classes:
        raise MigrationError(EXIT_REFUSED, "refused: an identity row already exists")
    plan = make_plan(migrations, state)
    if plan.problems:
        raise MigrationError(EXIT_DRIFT, *plan.problems, "nothing was changed")
    pending = list(plan.pending)
    if target is not None:
        if target < state.newest or target > plan.head:
            raise MigrationError(
                EXIT_REFUSED,
                f"refused: --target {target} is outside {state.newest:04d}..{plan.head:04d}",
            )
        pending = [migration for migration in pending if migration.version <= target]
    if not pending:
        if initialize is not None:
            raise MigrationError(EXIT_REFUSED, "refused: 0001 is already applied")
        _say(out, f"nothing pending; schema at {state.newest:04d}")
        return EXIT_OK
    first = pending[0]
    if first.version == 1 and initialize is None:
        raise MigrationError(
            EXIT_REFUSED,
            "refused: the first apply must write the identity row; pass "
            + " or ".join(f"--initialize-class {name}" for name in profile.data_classes),
        )
    if first.version != 1 and initialize is not None:
        raise MigrationError(EXIT_REFUSED, "refused: 0001 is already applied")
    if dry_run:
        return _rehearse(
            conn,
            pending,
            state,
            profile=profile,
            app_roles=app_roles,
            initialize=initialize,
            out=out,
        )
    if state.applied:
        if backup is not None:
            backup()
        elif not no_backup:
            raise MigrationError(
                EXIT_REFUSED,
                "refused: this target has no automatic backup; take a backup, "
                "then re-run with --no-backup",
            )
    version = state.newest
    for migration in pending:
        identity = initialize if migration.version == 1 else None
        try:
            if migration.transactional:
                with conn.transaction():
                    elapsed = _execute(conn, migration)
                    _record(
                        conn,
                        migration,
                        elapsed,
                        profile=profile,
                        app_roles=app_roles,
                        initialize=identity,
                    )
            else:
                elapsed = _execute(conn, migration)
                with conn.transaction():
                    _record(
                        conn,
                        migration,
                        elapsed,
                        profile=profile,
                        app_roles=app_roles,
                        initialize=None,
                    )
        except psycopg.Error as exc:
            lines = [f"failed {migration.version:04d}: {describe_error(exc)}"]
            if migration.transactional:
                lines.append(f"rolled back; schema remains at {version:04d}")
            else:
                lines.append(
                    f"{migration.version:04d} is not transactional and may be partly applied; "
                    f"schema_migrations remains at {version:04d}; fix it and re-run"
                )
            raise MigrationError(EXIT_FAILED, *lines) from None
        except MigrationError as exc:
            raise MigrationError(
                exc.code, *exc.lines, f"rolled back; schema remains at {version:04d}"
            ) from None
        version = migration.version
        _say(out, f"applied {migration.label} ({elapsed} ms)")
    _say(out, f"schema at {version:04d}")
    return EXIT_OK


def _rehearse(
    conn: psycopg.Connection,
    pending: list[Migration],
    state: DatabaseState,
    *,
    profile: SchemaProfile,
    app_roles: tuple[str, ...],
    initialize: InitializeIdentity | None,
    out: TextIO | None,
) -> int:
    """Run every pending file in one transaction and roll it back (``apply --dry-run``)."""
    stopped: Migration | None = None
    current = pending[0]
    try:
        with conn.transaction() as transaction:
            for current in pending:
                if not current.transactional:
                    stopped = current
                    break
                elapsed = _execute(conn, current)
                identity = initialize if current.version == 1 else None
                _record(
                    conn,
                    current,
                    elapsed,
                    profile=profile,
                    app_roles=app_roles,
                    initialize=identity,
                )
                _say(out, f"rehearsed {current.label} ({elapsed} ms)")
            raise psycopg.Rollback(transaction)
    except psycopg.Error as exc:
        raise MigrationError(
            EXIT_FAILED,
            f"failed {current.version:04d}: {describe_error(exc)}",
            f"dry run rolled back; schema remains at {state.newest:04d}",
        ) from None
    except MigrationError as exc:
        raise MigrationError(
            exc.code, *exc.lines, f"dry run rolled back; schema remains at {state.newest:04d}"
        ) from None
    if stopped is not None:
        raise MigrationError(
            EXIT_REFUSED,
            f"dry run stopped before {stopped.label}: a phi:no-transaction file cannot be "
            "rehearsed; everything was rolled back",
        )
    _say(out, f"dry run rolled back; schema remains at {state.newest:04d}")
    return EXIT_OK


# --------------------------------------------------------------------------- command line


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


@dataclass(frozen=True)
class _Target:
    connect: Callable[[], psycopg.Connection]
    migrator_role: str
    app_roles: tuple[str, ...]
    expect_class: str
    store_key_file: Path | None
    #: Takes the pre-migration backup (profile targets only); gets the output stream.
    backup: Callable[[TextIO | None], None] | None = None


def _profile_backup(home: Path, connect: Callable[[], psycopg.Connection]):
    """The pre-migration backup of a profile's database through ``maintenance`` (6.1, 6.4).

    The same encrypted dump and manifest as ``local_storage backup --kind pre-migration``,
    taken under the migration lock before the first pending file. Any failure refuses the run
    (exit 4) before a file is applied. Messages carry paths and fixed text only.
    """

    def backup(out: TextIO | None) -> None:
        from datetime import UTC, datetime

        from . import maintenance
        from .config import StorageConfigError, load_storage_config

        try:
            settings = load_storage_config(home)
            key = maintenance.read_backup_key(settings.backup_key_file)
            root = maintenance.check_backup_root(settings.backup_root, CHECKOUT, create=True)
        except (StorageConfigError, maintenance.MaintenanceError) as error:
            raise MigrationError(
                EXIT_REFUSED,
                f"refused: the pre-migration backup cannot start ({error}); nothing was changed",
            ) from None
        docker = shutil.which("docker")
        if docker is None:
            raise MigrationError(
                EXIT_REFUSED,
                "refused: the pre-migration backup needs the Docker CLI; nothing was changed",
            )
        prefix = (
            docker, "compose", "--env-file", str(settings.storage_dir / "compose.env"),
            "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE), "exec", "-T", "postgres",
        )
        source = maintenance.DumpSource("health", settings.database, connect, prefix)
        try:
            result = maintenance.backup_database(
                source, backup_key=key, root=root, kind="pre-migration", stamp=datetime.now(UTC)
            )
        except maintenance.MaintenanceError as error:
            raise MigrationError(
                EXIT_REFUSED,
                f"refused: the pre-migration backup failed ({error}); nothing was changed",
            ) from None
        _say(out, f"pre-migration backup {result.path.name}")

    return backup


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    where = common.add_mutually_exclusive_group()
    where.add_argument("--home", type=Path, help="profile directory holding storage\\")
    where.add_argument(
        "--database-url-file", type=Path, help="file with a libpq conninfo for another target"
    )
    common.add_argument(
        "--schema",
        choices=tuple(SCHEMAS),
        default="health",
        help="store to migrate (default health; research and ops need --database-url-file)",
    )
    common.add_argument(
        "--migrations-dir",
        type=Path,
        help="default: the schema's directory (src/api/localdb/migrations for health, "
        "src/api/research/migrations for research, src/api/platform/migrations for ops)",
    )
    common.add_argument(
        "--expect-class",
        choices=ALL_DATA_CLASSES,
        help="identity class the database must have (health: real or test, default "
        "storage.json, else real; research: research or test, default research; ops: real "
        "or test, default real)",
    )
    common.add_argument(
        "--migrator-role",
        help="with --database-url-file (default phi_migrator; research phi_research_migrator; "
        "ops phi_ops_migrator)",
    )
    common.add_argument(
        "--app-role",
        action="append",
        help="with --database-url-file: role given SELECT on schema_migrations (default "
        "phi_app; research: phi_research_job and phi_research_ui; ops: phi_ops_dashboard, "
        "phi_ops_research, phi_ops_health and phi_ops_receiver; repeatable for research and "
        "ops, where the list replaces the default)",
    )

    parser = _Parser(
        prog="python -m src.api.localdb.migrate",
        description="Forward-only migrations for the local companion's PostgreSQL store.",
    )
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser(
        "status", parents=[common], help="list applied and pending versions (exit 0, 2, 3)"
    )
    commands.add_parser(
        "verify", parents=[common], help="read-only: schema at head, checksums equal"
    )
    apply_parser = commands.add_parser(
        "apply", parents=[common], help="apply pending migrations"
    )
    apply_parser.add_argument("--dry-run", action="store_true", help="rehearse and roll back")
    apply_parser.add_argument("--target", type=int, help="stop after this version")
    apply_parser.add_argument(
        "--no-backup", action="store_true", help="skip the backup before changing a database"
    )
    apply_parser.add_argument(
        "--initialize-class",
        choices=ALL_DATA_CLASSES,
        help="first apply only: write the identity row in the 0001 transaction",
    )
    apply_parser.add_argument(
        "--store-key-file", type=Path, help="store key for the identity key check (health only)"
    )
    return parser


def _default_home() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / PROFILE_DIR_NAME


def _role(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ROLE_NAME.fullmatch(value):
        raise MigrationError(EXIT_REFUSED, f"refused: {what} is not a valid role name")
    return value


def _secret_path(storage: Path, value: Any, what: str) -> Path:
    if not isinstance(value, str) or not value:
        raise MigrationError(EXIT_REFUSED, f"refused: storage.json has no {what}")
    path = (storage / value).resolve()
    if not path.is_relative_to(storage.resolve()):
        raise MigrationError(EXIT_REFUSED, f"refused: storage.json {what} leaves storage\\")
    return path


def _read_text(path: Path, what: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise MigrationError(EXIT_REFUSED, f"refused: cannot read the {what}") from None
    if not value:
        raise MigrationError(EXIT_REFUSED, f"refused: the {what} is empty")
    return value


def _target_from_profile(args: argparse.Namespace) -> _Target:
    home = (args.home or _default_home()).expanduser()
    storage = home / STORAGE_DIR
    try:
        settings = json.loads((storage / SETTINGS_FILE).read_text(encoding="utf-8"))
        postgres = settings["postgres"]
        host, port, database = postgres["host"], int(postgres["port"]), postgres["database"]
        settings_class = settings["data_class"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise MigrationError(
            EXIT_REFUSED, "refused: cannot read storage\\storage.json; run local_storage init"
        ) from None
    if (
        settings_class not in DATA_CLASSES
        or not isinstance(host, str)
        or not isinstance(database, str)
        or not 0 < port < 65536
    ):
        raise MigrationError(EXIT_REFUSED, "refused: storage.json is not valid")
    migrator = _role(postgres.get("migrator_role"), "migrator_role")
    app = _role(postgres.get("app_role"), "app_role")
    password = _read_text(
        _secret_path(storage, postgres.get("migrator_password_file"), "migrator_password_file"),
        "migrator password file",
    )

    def connect() -> psycopg.Connection:
        return psycopg.connect(
            host=host,
            port=port,
            dbname=database,
            user=migrator,
            password=password,
            sslmode="disable",
            require_auth="scram-sha-256",
            connect_timeout=10,
            application_name=APPLICATION_NAME,
            autocommit=True,
        )

    def connect_for_dump() -> psycopg.Connection:
        # maintenance.backup_database exports a snapshot, so it needs a transaction.
        return psycopg.connect(
            host=host,
            port=port,
            dbname=database,
            user=migrator,
            password=password,
            sslmode="disable",
            require_auth="scram-sha-256",
            connect_timeout=10,
            application_name=APPLICATION_NAME,
        )

    expect = args.expect_class or settings_class
    key_file = getattr(args, "store_key_file", None) or home / STORE_KEY_FILE
    return _Target(
        connect, migrator, (app,), expect, key_file, _profile_backup(home, connect_for_dump)
    )


def _target_from_url_file(args: argparse.Namespace, profile: SchemaProfile) -> _Target:
    conninfo = _read_text(args.database_url_file, "database URL file")
    try:
        conninfo_to_dict(conninfo)
    except psycopg.Error:
        raise MigrationError(EXIT_REFUSED, "refused: the database URL file is not valid") from None

    def connect() -> psycopg.Connection:
        return psycopg.connect(
            conninfo, connect_timeout=10, application_name=APPLICATION_NAME, autocommit=True
        )

    if not args.app_role:
        app_roles = profile.reader_roles
    elif profile.name == "health":
        app_roles = (_role(args.app_role[-1], "--app-role"),)  # last one wins, as before
    else:
        app_roles = tuple(dict.fromkeys(_role(role, "--app-role") for role in args.app_role))
    return _Target(
        connect,
        _role(args.migrator_role or profile.migrator_role, "--migrator-role"),
        app_roles,
        args.expect_class or profile.default_class,
        getattr(args, "store_key_file", None),
    )


def _initialize(
    args: argparse.Namespace, target: _Target, profile: SchemaProfile
) -> InitializeIdentity | None:
    if getattr(args, "initialize_class", None) is None:
        return None
    if not profile.key_check:
        if target.store_key_file is not None:
            raise MigrationError(
                EXIT_REFUSED, f"refused: --store-key-file is not used with --schema {profile.name}"
            )
        return InitializeIdentity(args.initialize_class)
    if target.store_key_file is None:
        raise MigrationError(EXIT_REFUSED, "refused: --initialize-class needs --store-key-file")
    try:
        store_key = target.store_key_file.read_bytes()
    except OSError:
        raise MigrationError(EXIT_REFUSED, "refused: cannot read the store key") from None
    if len(store_key) != STORE_KEY_BYTES:
        raise MigrationError(EXIT_REFUSED, "refused: the store key is not 32 bytes")
    return InitializeIdentity(
        args.initialize_class, lambda instance_id: make_key_check(store_key, instance_id)
    )


def _run(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    profile = schema_profile(args.schema)
    if args.expect_class is not None:
        _check_class(profile, args.expect_class, "--expect-class")
    if getattr(args, "initialize_class", None) is not None:
        _check_class(profile, args.initialize_class, "--initialize-class")
    directory = profile.migrations_dir if args.migrations_dir is None else args.migrations_dir
    if args.database_url_file is not None:
        target = _target_from_url_file(args, profile)
    elif profile.name != "health":
        # storage.json names the health store; research and ops are never reached from it.
        raise MigrationError(
            EXIT_REFUSED, f"refused: --schema {profile.name} needs --database-url-file"
        )
    else:
        if args.migrator_role or args.app_role:
            raise MigrationError(
                EXIT_REFUSED, "refused: role options need --database-url-file"
            )
        target = _target_from_profile(args)
    initialize = _initialize(args, target, profile) if args.command == "apply" else None
    try:
        conn = target.connect()
    except psycopg.Error as exc:
        print(f"cannot connect to the database ({describe_error(exc)})", file=err)
        return EXIT_FAILED
    with conn:
        if args.command == "status":
            return status(
                conn,
                directory,
                expect_class=target.expect_class,
                schema=profile.name,
                out=out,
            )
        if args.command == "verify":
            code = verify(conn, directory, expect_class=target.expect_class, schema=profile.name)
            refused = "refused: wrong data class or no identity row"
            if profile.foreign_schemas or profile.foreign_databases:
                refused += ", or the database holds another store"
            labels = {
                EXIT_OK: "current",
                EXIT_PENDING: "pending",
                EXIT_DRIFT: "drift, gap or invalid files",
                EXIT_REFUSED: refused,
            }
            print(f"verify: {labels[code]}", file=out if code in (0, 2) else err)
            return code
        return apply(
            conn,
            directory,
            expect_class=target.expect_class,
            schema=profile.name,
            migrator_role=target.migrator_role,
            app_role=target.app_roles,
            initialize=initialize,
            target=args.target,
            dry_run=args.dry_run,
            no_backup=args.no_backup,
            backup=(
                None
                if args.no_backup or target.backup is None
                else lambda: target.backup(out)
            ),
            out=out,
        )


def main(
    argv: Sequence[str] | None = None, *, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        args = _parser().parse_args(argv)
    except _UsageError as exc:
        print(f"refused: {exc}", file=err)
        return EXIT_REFUSED
    try:
        return _run(args, out, err)
    except MigrationError as exc:
        for line in exc.lines:
            print(line, file=err)
        return exc.code
    except psycopg.Error as exc:
        print(f"database error ({describe_error(exc)})", file=err)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
