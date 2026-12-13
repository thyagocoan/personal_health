"""Set up the research layer's PostgreSQL database `phi_research` (ADR-016).

Design: docs/architecture/RESEARCH_LAYER.md sections 4 and 8 (RESEARCH-04). The research
database lives in the same PostgreSQL server as the health store (`phi_local`) but is a
separate database with its own three roles:

  phi_research_migrator  owns `phi_research` and schema `research`; runs migrations
  phi_research_job       the daily job (rights per table, granted by the migrations)
  phi_research_ui        the dashboard's research page (reads; writes owner marks; Ask AI log)

None of them can connect to `phi_local`, and neither `phi_app` nor `phi_migrator` can connect
to `phi_research`. `init` checks both directions on the server and fails if either is open.

Files, never inside the checkout:

  <research-home>\\research-storage.json          host, port, database, role names (no secret)
  <research-home>\\secrets\\research-migrator-password
  <research-home>\\secrets\\research-job-password
  <research-home>\\secrets\\research-migrator-url    libpq conninfo for `migrate --schema research`
  <profile>\\storage\\secrets\\research-ui-password
  <profile>\\storage\\research-ui.json            the dashboard's research page settings (no
                                                  secret; Ask AI off until the owner turns it on)

<research-home> defaults to %LOCALAPPDATA%\\PersonalHealthResearch and <profile> to
%LOCALAPPDATA%\\PersonalHealthSync, whose storage\\ must exist already
(`python -m scripts.local_storage init`).

First set-up, from the checkout root, with the storage containers running (PowerShell):

  1. uv run --locked python -m scripts.research_storage init
  2. uv run --locked python -m src.api.localdb.migrate apply --schema research `
         --database-url-file "$env:LOCALAPPDATA\\PersonalHealthResearch\\secrets\\research-migrator-url" `
         --initialize-class research

`init` creates the files once and never overwrites them. It then runs psql as the `postgres`
superuser inside the PostgreSQL container, over the container's local socket
(`docker compose ... exec -T postgres psql`), as the backup does. The SQL goes to psql's
standard input; no password is ever on a command line. The server receives only SCRAM-SHA-256
verifiers computed here, never a plaintext password. Running `init` again is safe: it keeps
the files, creates whatever is missing on the server, resets the three role passwords to the
files' values and re-checks the separation.

`--files-only` writes the files and stops. `--container ID` runs psql with `docker exec` in
that container instead of the Compose project (rehearsals and tests on a throwaway server).

Exit codes: 0 done, 1 refused or failed. Output names paths and fixed messages only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, NamedTuple

CHECKOUT = Path(__file__).resolve().parents[1]
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home())
DEFAULT_RESEARCH_HOME = _LOCAL / "PersonalHealthResearch"
DEFAULT_PROFILE = _LOCAL / "PersonalHealthSync"
COMPOSE_FILE = CHECKOUT / "compose.local-health.yaml"
COMPOSE_PROJECT = "personal-health-local"
COMPOSE_SERVICE = "postgres"

DATABASE = "phi_research"
HEALTH_DATABASE = "phi_local"
MIGRATOR_ROLE = "phi_research_migrator"
JOB_ROLE = "phi_research_job"
UI_ROLE = "phi_research_ui"
RESEARCH_ROLES = (MIGRATOR_ROLE, JOB_ROLE, UI_ROLE)
HEALTH_ROLES = ("phi_migrator", "phi_app")
SUPERUSER = "postgres"

SETTINGS_FILE = "research-storage.json"
SETTINGS_VERSION = 1
SECRET_DIR = "secrets"
MIGRATOR_PASSWORD_FILE = "research-migrator-password"
JOB_PASSWORD_FILE = "research-job-password"
MIGRATOR_URL_FILE = "research-migrator-url"
UI_PASSWORD_FILE = "research-ui-password"
UI_CONFIG_FILE = "research-ui.json"
UI_CONFIG_VERSION = 1
HOME_SECRET_FILES = (MIGRATOR_PASSWORD_FILE, JOB_PASSWORD_FILE, MIGRATOR_URL_FILE)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SCRAM_ITERATIONS = 4096
MESSAGE_PREFIX = "phi-research:"
PSQL_TIMEOUT_S = 120

# `phi_research` for the owner; disposable test databases only otherwise.
_DATABASE_NAME = re.compile(r"phi_research|phi_test_[a-z0-9_]{1,54}")
_HEALTH_DATABASE_NAME = re.compile(r"phi_local|phi_test_[a-z0-9_]{1,54}")
_CLOUD_SYNC = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "box sync")


class StorageError(Exception):
    """A refusal or failure with a message that is safe to print."""


# --------------------------------------------------------------------------- credentials


def scram_verifier(password: str, *, salt: bytes | None = None,
                   iterations: int = SCRAM_ITERATIONS) -> str:
    """The SCRAM-SHA-256 verifier PostgreSQL stores for ``password`` (RFC 5802, RFC 7677).

    ``ALTER ROLE ... PASSWORD '<verifier>'`` stores it as given, so the plaintext never reaches
    the server, its logs or its catalogue. Passwords here are ASCII, which SASLprep leaves as is.
    """
    if not password.isascii() or not password.isprintable():
        raise ValueError("password must be printable ASCII")
    salt = secrets.token_bytes(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


@dataclass(frozen=True)
class Settings:
    home: Path
    profile_storage: Path
    host: str
    port: int
    database: str
    passwords: Mapping[str, str] = field(repr=False)

    @property
    def migrator_url_file(self) -> Path:
        return self.home / SECRET_DIR / MIGRATOR_URL_FILE


def private_file(path: Path, data: bytes) -> None:
    """Create a new owner-only file; fails if it already exists."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _inside(path: Path, other: Path) -> bool:
    return path == other or path.is_relative_to(other)


def _cloud_synced(path: Path) -> bool:
    lowered = [part.lower() for part in path.parts]
    if any(marker in part for part in lowered for marker in _CLOUD_SYNC):
        return True
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(variable)
        if root and _inside(path, Path(root).resolve()):
            return True
    return False


def check_research_home(home: Path, profile: Path) -> Path:
    """Refuse a research home under the checkout, the profile or a cloud-sync folder."""
    home = home.expanduser().resolve()
    profile = profile.expanduser().resolve()
    if _inside(home, CHECKOUT) or _inside(CHECKOUT, home):
        raise StorageError("Choose a research home outside the checkout.")
    if _inside(home, profile) or _inside(profile, home):
        raise StorageError(
            "Choose a research home outside the private profile directory: the research job "
            "must not share a folder with health data."
        )
    if _cloud_synced(home):
        raise StorageError("Choose a research home that is not in a cloud-sync folder.")
    if any(character in home.as_posix() for character in ("\n", "\r", "'", '"', "$")):
        raise StorageError("Unsupported character in the research home path.")
    if home.exists() and not home.is_dir():
        raise StorageError(f"{home} exists and is not a directory. Nothing was changed.")
    return home


def read_profile_storage(profile: Path) -> tuple[Path, str, int]:
    """Host and port of the local PostgreSQL from ``<profile>/storage/storage.json``."""
    storage = profile.expanduser().resolve() / "storage"
    try:
        settings = json.loads((storage / "storage.json").read_text(encoding="utf-8"))
        host, port = settings["postgres"]["host"], int(settings["postgres"]["port"])
    except (OSError, ValueError, KeyError, TypeError):
        raise StorageError(
            f"Cannot read {storage / 'storage.json'}. Run `python -m scripts.local_storage "
            "init` first, or pass --profile."
        ) from None
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS or not 0 < port < 65536:
        raise StorageError("storage.json must name a loopback PostgreSQL host and a valid port.")
    if not (storage / SECRET_DIR).is_dir():
        raise StorageError(f"{storage / SECRET_DIR} does not exist. Nothing was changed.")
    return storage, host, port


def _conninfo(host: str, port: int, database: str, role: str, password: str) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(
        host=host,
        port=port,
        dbname=database,
        user=role,
        password=password,
        sslmode="disable",
        require_auth="scram-sha-256",
    )


def _settings_document(host: str, port: int, database: str) -> dict[str, Any]:
    return {
        "version": SETTINGS_VERSION,
        "data_class": "research",
        "postgres": {
            "host": host,
            "port": port,
            "database": database,
            "migrator_role": MIGRATOR_ROLE,
            "migrator_password_file": f"{SECRET_DIR}/{MIGRATOR_PASSWORD_FILE}",
            "migrator_url_file": f"{SECRET_DIR}/{MIGRATOR_URL_FILE}",
            "job_role": JOB_ROLE,
            "job_password_file": f"{SECRET_DIR}/{JOB_PASSWORD_FILE}",
            "ui_role": UI_ROLE,
            "ui_password_file": f"<profile>/storage/{SECRET_DIR}/{UI_PASSWORD_FILE}",
        },
    }


def _read_secret(path: Path) -> str:
    try:
        value = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise StorageError(f"Cannot read {path}. Nothing was changed.") from None
    if not value:
        raise StorageError(f"{path} is empty. Nothing was changed.")
    return value


def _existing(home: Path, profile_storage: Path, host: str, port: int, database: str) -> Settings:
    expected = [home / SETTINGS_FILE]
    expected += [home / SECRET_DIR / name for name in HOME_SECRET_FILES]
    expected.append(profile_storage / SECRET_DIR / UI_PASSWORD_FILE)
    missing = [str(path) for path in expected if not path.is_file() or path.stat().st_size == 0]
    if missing:
        raise StorageError(
            "Research storage is incomplete (missing or empty: " + ", ".join(missing) + "). "
            "Nothing was changed. If phi_research was never created with these files, remove "
            "them by hand and run init again; otherwise restore them from a copy."
        )
    try:
        settings = json.loads((home / SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise StorageError(f"Cannot read {home / SETTINGS_FILE}. Nothing was changed.") from None
    if settings != _settings_document(host, port, database):
        raise StorageError(
            f"{home / SETTINGS_FILE} names another host, port or database than requested. "
            "Nothing was changed; existing credentials are never overwritten."
        )
    passwords = {
        MIGRATOR_ROLE: _read_secret(home / SECRET_DIR / MIGRATOR_PASSWORD_FILE),
        JOB_ROLE: _read_secret(home / SECRET_DIR / JOB_PASSWORD_FILE),
        UI_ROLE: _read_secret(profile_storage / SECRET_DIR / UI_PASSWORD_FILE),
    }
    return Settings(home, profile_storage, host, port, database, passwords)


def create_files(
    home: Path, profile: Path, *, database: str = DATABASE
) -> tuple[Settings, bool]:
    """Create the research settings and credentials once. Returns (settings, created)."""
    if not _DATABASE_NAME.fullmatch(database):
        raise StorageError("The research database must be phi_research.")
    home = check_research_home(home, profile)
    profile_storage, host, port = read_profile_storage(profile)
    ui_password = profile_storage / SECRET_DIR / UI_PASSWORD_FILE
    present = [home / SETTINGS_FILE, home / SECRET_DIR, ui_password]
    if any(path.exists() or path.is_symlink() for path in present):
        return _existing(home, profile_storage, host, port, database), False

    home.mkdir(parents=True, exist_ok=True)
    passwords = {role: secrets.token_urlsafe(36) for role in RESEARCH_ROLES}
    # Build beside the destination and rename on success, so a failure leaves nothing that
    # the next run would refuse as incomplete.
    staging = Path(mkdtemp(prefix=".research-storage-", dir=home))
    moved: list[Path] = []
    try:
        staged_secrets = staging / SECRET_DIR
        staged_secrets.mkdir(mode=0o700)
        private_file(
            staged_secrets / MIGRATOR_PASSWORD_FILE, passwords[MIGRATOR_ROLE].encode("ascii")
        )
        private_file(staged_secrets / JOB_PASSWORD_FILE, passwords[JOB_ROLE].encode("ascii"))
        private_file(
            staged_secrets / MIGRATOR_URL_FILE,
            (_conninfo(host, port, database, MIGRATOR_ROLE, passwords[MIGRATOR_ROLE]) + "\n")
            .encode("utf-8"),
        )
        private_file(
            staging / SETTINGS_FILE,
            (json.dumps(_settings_document(host, port, database), indent=2) + "\n").encode(),
        )
        os.rename(staged_secrets, home / SECRET_DIR)
        moved.append(home / SECRET_DIR)
        os.rename(staging / SETTINGS_FILE, home / SETTINGS_FILE)
        moved.append(home / SETTINGS_FILE)
        private_file(ui_password, passwords[UI_ROLE].encode("ascii"))
    except BaseException:
        for path in reversed(moved):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return Settings(home, profile_storage, host, port, database, passwords), True


def ui_config_document(settings: Settings) -> dict[str, Any]:
    """`<profile>\\storage\\research-ui.json` as `api.research.config.parse_ui` reads it.

    Qdrant comes from storage.json when it names one (url and the read-only key file); without
    it the page searches with PostgreSQL full text only. Ask AI starts off (`ai.enabled`).
    """
    document: dict[str, Any] = {
        "version": UI_CONFIG_VERSION,
        "enabled": True,
        "data_class": "research" if settings.database == DATABASE else "test",
        "postgres": {
            "host": settings.host,
            "port": settings.port,
            "database": settings.database,
            "role": UI_ROLE,
            "password_file": f"{SECRET_DIR}/{UI_PASSWORD_FILE}",
        },
        "research_home": str(settings.home),
        "ai": {"enabled": False},
    }
    try:
        storage = json.loads((settings.profile_storage / "storage.json").read_text("utf-8"))
        qdrant = storage.get("qdrant") if isinstance(storage, dict) else None
    except (OSError, ValueError):
        qdrant = None
    if isinstance(qdrant, dict) and isinstance(qdrant.get("url"), str):
        document["qdrant"] = {
            "url": qdrant["url"],
            "read_key_file": qdrant.get("read_key_file", f"{SECRET_DIR}/qdrant-read-key"),
        }
    return document


def write_ui_config(settings: Settings) -> bool:
    """Write research-ui.json once; an existing file is the owner's and is kept. True if new."""
    path = settings.profile_storage / UI_CONFIG_FILE
    if path.exists() or path.is_symlink():
        return False
    data = json.dumps(ui_config_document(settings), indent=2) + "\n"
    private_file(path, data.encode("utf-8"))
    return True


# --------------------------------------------------------------------------- server set-up


class Step(NamedTuple):
    """One statement. ``gexec``: run every value the statement returns as SQL (psql \\gexec)."""

    sql: str
    gexec: bool = False


def _literal(value: str) -> str:
    if "'" in value or "\\" in value or not value.isprintable():
        raise ValueError("unsafe literal")
    return f"'{value}'"


def _array(values: Sequence[str]) -> str:
    return "ARRAY[" + ", ".join(_literal(value) for value in values) + "]::text[]"


def provisioning_steps(
    passwords: Mapping[str, str],
    *,
    database: str = DATABASE,
    health_database: str = HEALTH_DATABASE,
) -> list[Step]:
    """Idempotent SQL that creates the roles and database and checks the separation.

    Run as a superuser connected to any database other than ``database``. Every name is a
    repository constant (or a validated test name); passwords arrive as SCRAM verifiers.
    """
    if not _DATABASE_NAME.fullmatch(database) or not _HEALTH_DATABASE_NAME.fullmatch(
        health_database
    ) or database == health_database:
        raise StorageError("Refusing an unexpected database name.")
    if set(passwords) != set(RESEARCH_ROLES):
        raise StorageError("A password is needed for each research role.")
    db = _literal(database)
    health = _literal(health_database)
    steps: list[Step] = []
    for role in RESEARCH_ROLES:
        steps.append(Step(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = "
            f"{_literal(role)}) THEN CREATE ROLE {role}; END IF; END $$"
        ))
        steps.append(Step(
            f"ALTER ROLE {role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            f"NOBYPASSRLS PASSWORD {_literal(scram_verifier(passwords[role]))}"
        ))
    steps.append(Step(
        f"SELECT format('CREATE DATABASE %I OWNER {MIGRATOR_ROLE} TEMPLATE template0 "
        f"ENCODING ''UTF8''', {db}) WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_database "
        f"WHERE datname = {db})",
        gexec=True,
    ))
    steps.append(Step(
        "DO $$ BEGIN IF (SELECT datdba::regrole::text FROM pg_catalog.pg_database WHERE datname = "
        f"{db}) IS DISTINCT FROM {_literal(MIGRATOR_ROLE)} THEN RAISE EXCEPTION "
        f"'{MESSAGE_PREFIX} the research database is not owned by {MIGRATOR_ROLE}'; "
        "END IF; END $$"
    ))
    steps.append(Step(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC"))
    steps.append(Step(f"GRANT CONNECT ON DATABASE {database} TO {', '.join(RESEARCH_ROLES)}"))
    # The job may batch upserts through temporary tables (LOCAL_STORAGE §4.4 pattern).
    steps.append(Step(f"GRANT TEMPORARY ON DATABASE {database} TO {JOB_ROLE}"))
    steps.append(Step(f"REVOKE TEMPORARY ON DATABASE {database} FROM {UI_ROLE}"))
    # The health store's roles get nothing here, even if someone granted it by hand.
    steps.append(Step(
        "DO $$ DECLARE r text; BEGIN FOREACH r IN ARRAY "
        f"{_array(HEALTH_ROLES)} LOOP IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE "
        f"rolname = r) THEN EXECUTE format('REVOKE ALL ON DATABASE %I FROM %I', {db}, r); "
        "END IF; END LOOP; END $$"
    ))
    # ... and the research roles get nothing on the health store.
    steps.append(Step(
        "DO $$ BEGIN IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = "
        f"{health}) THEN EXECUTE format('REVOKE ALL ON DATABASE %I FROM "
        f"{', '.join(RESEARCH_ROLES)}', {health}); END IF; END $$"
    ))
    steps.append(Step(verification_sql(database=database, health_database=health_database)))
    return steps


def verification_sql(*, database: str = DATABASE, health_database: str = HEALTH_DATABASE) -> str:
    """A DO block that raises a fixed ``phi-research:`` message if the separation is open."""
    db, health = _literal(database), _literal(health_database)
    research, others = _array(RESEARCH_ROLES), _array(HEALTH_ROLES)
    return (
        "DO $$ DECLARE r text; BEGIN "
        f"FOREACH r IN ARRAY {others} LOOP "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r) "
        f"AND has_database_privilege(r, {db}, 'CONNECT') THEN "
        f"RAISE EXCEPTION '{MESSAGE_PREFIX} % can connect to the research database', r; "
        "END IF; END LOOP; "
        f"IF has_database_privilege('public', {db}, 'CONNECT') THEN "
        f"RAISE EXCEPTION '{MESSAGE_PREFIX} PUBLIC can connect to the research database'; END IF; "
        f"FOREACH r IN ARRAY {research} LOOP "
        "IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = r AND (rolsuper OR "
        "rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR NOT rolcanlogin)) "
        f"THEN RAISE EXCEPTION '{MESSAGE_PREFIX} % has more than a login', r; END IF; "
        "IF EXISTS (SELECT FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles u "
        "ON u.oid = m.member WHERE u.rolname = r) "
        f"THEN RAISE EXCEPTION '{MESSAGE_PREFIX} % is a member of another role', r; END IF; "
        f"IF NOT has_database_privilege(r, {db}, 'CONNECT') THEN "
        f"RAISE EXCEPTION '{MESSAGE_PREFIX} % cannot connect to the research database', r; "
        "END IF; "
        f"IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = {health}) "
        f"AND has_database_privilege(r, {health}, 'CONNECT') THEN "
        f"RAISE EXCEPTION '{MESSAGE_PREFIX} % can connect to the health database', r; "
        "END IF; END LOOP; END $$"
    )


class PsycopgAdmin:
    """Runs the steps over a superuser psycopg connection in autocommit mode (tests, CI)."""

    def __init__(self, conn: Any) -> None:
        if not conn.autocommit:
            raise ValueError("PsycopgAdmin needs an autocommit connection")
        self.conn = conn

    def run(self, steps: Sequence[Step]) -> None:
        import psycopg

        try:
            for step in steps:
                cursor = self.conn.execute(step.sql, prepare=False)
                if step.gexec:
                    for row in cursor.fetchall():
                        for value in row:
                            if value is not None:
                                self.conn.execute(value, prepare=False)
        except psycopg.Error as exc:
            primary = exc.diag.message_primary or ""
            if primary.startswith(MESSAGE_PREFIX):
                raise StorageError(primary) from None
            raise StorageError(
                f"Setting up the research database failed (SQLSTATE {exc.sqlstate or 'unknown'})."
            ) from None


def render_psql(steps: Sequence[Step]) -> str:
    """The steps as a psql script: ``;`` ends a statement, ``\\gexec`` a generating one."""
    return "".join(f"{step.sql}\n\\gexec\n" if step.gexec else f"{step.sql};\n" for step in steps)


Runner = Callable[..., subprocess.CompletedProcess]


class DockerPsqlAdmin:
    """Runs the steps with psql as ``postgres`` inside the container, SQL on standard input."""

    def __init__(self, prefix: Sequence[str], *, runner: Runner = subprocess.run) -> None:
        self.prefix = list(prefix)
        self.runner = runner

    def command(self) -> list[str]:
        return [
            *self.prefix,
            "psql",
            "--no-psqlrc",
            "--quiet",
            "--set=ON_ERROR_STOP=1",
            "--set=VERBOSITY=terse",
            "--username",
            SUPERUSER,
            "--dbname",
            "postgres",
        ]

    def run(self, steps: Sequence[Step]) -> None:
        try:
            result = self.runner(
                self.command(),
                input=render_psql(steps),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PSQL_TIMEOUT_S,
                check=False,
            )
        except FileNotFoundError:
            raise StorageError("The Docker CLI was not found.") from None
        except subprocess.TimeoutExpired:
            raise StorageError("psql in the PostgreSQL container timed out.") from None
        if result.returncode != 0:
            # Only our own fixed messages are repeated; psql's text may quote a statement.
            for line in (result.stderr or "").splitlines():
                at = line.find(MESSAGE_PREFIX)
                if at >= 0:
                    raise StorageError(line[at:].strip())
            raise StorageError(
                f"Setting up the research database failed (psql exit {result.returncode}). "
                "Is the PostgreSQL container running?"
            )


def compose_prefix(profile_storage: Path, docker: str = "docker") -> list[str]:
    return [
        docker,
        "compose",
        "--env-file",
        str(profile_storage / "compose.env"),
        "-p",
        COMPOSE_PROJECT,
        "-f",
        str(COMPOSE_FILE),
        "exec",
        "-T",
        COMPOSE_SERVICE,
    ]


def container_prefix(container: str, docker: str = "docker") -> list[str]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container):
        raise StorageError("Unsupported container name.")
    return [docker, "exec", "-i", container]


def provision(
    admin: PsycopgAdmin | DockerPsqlAdmin,
    settings: Settings,
    *,
    health_database: str = HEALTH_DATABASE,
) -> None:
    admin.run(
        provisioning_steps(
            settings.passwords, database=settings.database, health_database=health_database
        )
    )


# --------------------------------------------------------------------------- command line


def _command_init(args: argparse.Namespace, runner: Runner) -> int:
    settings, created = create_files(args.home, args.profile, database=args.database)
    if created:
        print(f"Research storage settings created at {settings.home}")
    else:
        print(f"Research storage settings already exist at {settings.home}; kept as they are.")
    print(f"UI password file: {settings.profile_storage / SECRET_DIR / UI_PASSWORD_FILE}")
    ui_config = settings.profile_storage / UI_CONFIG_FILE
    if write_ui_config(settings):
        print(f"Dashboard research settings created at {ui_config} (Ask AI off)")
    else:
        print(f"Dashboard research settings already exist at {ui_config}; kept as they are.")
    if args.files_only:
        print("--files-only: the database was not touched.")
    else:
        docker = shutil.which("docker") or "docker"
        prefix = (
            container_prefix(args.container, docker)
            if args.container
            else compose_prefix(settings.profile_storage, docker)
        )
        provision(
            DockerPsqlAdmin(prefix, runner=runner), settings, health_database=args.health_database
        )
        print(
            f"Database {settings.database} and roles {', '.join(RESEARCH_ROLES)} are ready; "
            "the separation from the health store was checked."
        )
    print("No secret was printed. Next:")
    print(
        "  uv run --locked python -m src.api.localdb.migrate apply --schema research "
        f'--database-url-file "{settings.migrator_url_file}" --initialize-class research'
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.research_storage",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    init = commands.add_parser(
        "init",
        help="Create research credentials once, then the database and roles",
        description="Create the research settings and credentials once, then create "
        "phi_research and its roles inside the PostgreSQL container and check the separation "
        "from phi_local. Prints paths only.",
    )
    init.add_argument(
        "--home",
        type=Path,
        default=DEFAULT_RESEARCH_HOME,
        help="Research home (default: %%LOCALAPPDATA%%\\PersonalHealthResearch)",
    )
    init.add_argument(
        "--profile",
        type=Path,
        default=DEFAULT_PROFILE,
        help="Private profile directory holding storage\\ (default: "
        "%%LOCALAPPDATA%%\\PersonalHealthSync)",
    )
    init.add_argument(
        "--files-only", action="store_true", help="write the files and do not touch the database"
    )
    init.add_argument(
        "--container",
        help="run psql in this container with `docker exec` instead of the Compose project",
    )
    # Test and rehearsal targets only; the validated names cannot reach other databases.
    init.add_argument("--database", default=DATABASE, help=argparse.SUPPRESS)
    init.add_argument("--health-database", default=HEALTH_DATABASE, help=argparse.SUPPRESS)
    init.set_defaults(handler=_command_init)
    return parser


def main(argv: Sequence[str] | None = None, *, runner: Runner = subprocess.run) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args, runner)
    except (OSError, StorageError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
