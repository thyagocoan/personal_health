"""Manage the local companion's PostgreSQL and Qdrant storage (ADR-015).

The storage runs as the Docker Compose project `personal-health-local` from
compose.local-health.yaml. Its settings and credentials live only in the private
profile directory, never in the checkout:

  <profile>\\storage\\compose.env     ports and paths read by Compose (--env-file)
  <profile>\\storage\\storage.json    host, ports, database and role names for the apps
  <profile>\\storage\\secrets\\        postgres-admin-password, migrator-password,
                                     app-password, qdrant-api-key, qdrant-read-key,
                                     backup-key (32 random bytes)

First set-up, from the checkout root (PowerShell):

  1. uv run --locked python -m scripts.local_storage init
  2. docker compose --env-file "$env:LOCALAPPDATA\\PersonalHealthSync\\storage\\compose.env" `
         -p personal-health-local -f compose.local-health.yaml up -d --wait
  3. docker compose ... ps   (expect 127.0.0.1:5442 and 127.0.0.1:6343 only, both healthy)

Docker Desktop must be running for step 2. The PostgreSQL roles are created from
these credentials the first time the volume is initialised; changing the files
afterwards does not change the passwords inside an existing volume.

`init` creates storage\\ once. It never prints a secret and never overwrites existing
credentials. Run again with the same settings, it reports that nothing changed and
exits 0; with different settings, or over an incomplete storage\\ directory, it
refuses and exits 1. To start again from nothing, take a backup, run
`docker compose ... down -v` (this deletes every stored record), remove storage\\ by
hand, then run `init` again.

Commands (docs/architecture/LOCAL_STORAGE.md sections 1.4, 1.5 and 6; STORAGE-12):

  init             create storage\\ settings and credentials once
  start            wait for Docker, `compose up -d --wait`, check bindings and image
                   digests, and `down` (never -v) on a mismatch (the Storage task, L5).
                   Refuses, changing nothing, once the container platform owns the
                   project (CONT-20): it would recreate PostgreSQL and Qdrant with the
                   old settings
  status           connection, schema, key check, row counts, spool, newest backup,
                   leftover restore project. Counts and ages only
  backup           encrypted dump of phi_local and, when set up, phi_research, each
                   with a signed manifest. --kind scheduled (the Backup task) also
                   applies retention (7 daily, 4 weekly) and prunes research rows
  verify           authenticate backup files and manifests offline (no database)
  restore --drill  restore a backup set into the scratch project
                   personal-health-local-restore on 127.0.0.1:5443, check it, remove it
  retention        show (or --apply) the scheduled-backup retention
  prune-research   show (or --apply) research rows past retention (as the research
                   migrator)
  reset            empty the database (dry run by default; section 6.3)

A live restore (replacing the database the dashboard uses) is not a command: it needs
the owner's go-ahead and follows the runbook in LOCAL_STORAGE.md 6.2.

Exit codes: 0 done (or dry run), 1 refused or failed (nothing changed unless said),
2 status found warnings only, 3 finished with problems that the output lists.
No command prints a secret, a stored value or PostgreSQL's error text.
"""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from typing import Any

CHECKOUT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalHealthSync"
DEFAULT_PG_PORT = 5442
DEFAULT_QDRANT_PORT = 6343
# Ports the companion already uses: dashboard, receiver, paused mobile container.
RESERVED_PORTS = frozenset({3110, 8743, 8745})
DATABASE = "phi_local"
MIGRATOR_ROLE = "phi_migrator"
APP_ROLE = "phi_app"
STORAGE_DIR = "storage"
SECRET_DIR = "secrets"
SETTINGS_VERSION = 1
PASSWORD_FILES = (
    "postgres-admin-password",
    "migrator-password",
    "app-password",
    "qdrant-api-key",
    "qdrant-read-key",
)
KEY_FILES = ("backup-key",)
SECRET_FILES = PASSWORD_FILES + KEY_FILES
SETTINGS_FILES = ("compose.env", "storage.json")


class StorageError(Exception):
    """A refusal or failure with a message that is safe to print."""


def private_file(path: Path, data: bytes) -> None:
    """Create a new owner-only file; fails if it already exists."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _check_port(name: str, port: int) -> None:
    # Below 49152 keeps clear of the Windows dynamic range that Hyper-V reserves.
    if not 1024 <= port <= 49151 or port in RESERVED_PORTS:
        raise StorageError(
            f"Choose a {name} port from 1024 through 49151 that is not 3110, 8743 or 8745."
        )


def _check_home(home: Path) -> Path:
    home = home.resolve()
    if home.is_relative_to(CHECKOUT):
        raise StorageError("Choose a private profile directory outside the checkout.")
    if any(character in home.as_posix() for character in ("\n", "\r", "'", '"', "$")):
        raise StorageError("Unsupported character in the profile directory path.")
    if not home.is_dir():
        raise StorageError(
            f"The profile directory does not exist: {home}. Set up the sync profile first "
            "(scripts/run_local_sync.py setup) or pass --home an existing directory."
        )
    return home


def _read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'")
    return values


def _existing(storage: Path, pg_port: int | None, qdrant_port: int | None, backup_root):
    """Accept a complete storage directory whose settings match any explicit request."""
    missing = [name for name in SETTINGS_FILES if not (storage / name).is_file()]
    missing += [
        f"{SECRET_DIR}/{name}"
        for name in SECRET_FILES
        if not (storage / SECRET_DIR / name).is_file()
        or (storage / SECRET_DIR / name).stat().st_size == 0
    ]
    if missing:
        raise StorageError(
            f"{storage} exists but is incomplete (missing or empty: {', '.join(missing)}). "
            "Nothing was changed. If no database was ever started with it, remove the "
            "directory by hand and run init again; otherwise restore it from a copy."
        )
    try:
        values = _read_env(storage / "compose.env")
    except (OSError, UnicodeDecodeError) as error:
        raise StorageError(f"Cannot read {storage / 'compose.env'}: {error}") from None
    requested = {
        "PHI_LOCAL_PG_PORT": None if pg_port is None else str(pg_port),
        "PHI_LOCAL_QDRANT_PORT": None if qdrant_port is None else str(qdrant_port),
        "PHI_LOCAL_BACKUP_ROOT": None if backup_root is None else backup_root.as_posix(),
    }
    different = [
        key for key, value in requested.items() if value is not None and values.get(key) != value
    ]
    if different:
        raise StorageError(
            f"Local storage is already initialised at {storage} with different settings "
            f"({', '.join(different)}). Nothing was changed; existing credentials are "
            "never overwritten."
        )


def initialise(
    home: Path,
    pg_port: int | None = None,
    qdrant_port: int | None = None,
    backup_root: Path | None = None,
) -> tuple[Path, bool]:
    """Create `<home>/storage` with fresh credentials. Returns (path, created)."""
    home = _check_home(home)
    for name, port in (("PostgreSQL", pg_port), ("Qdrant", qdrant_port)):
        if port is not None:
            _check_port(name, port)
    if pg_port is not None and pg_port == qdrant_port:
        raise StorageError("PostgreSQL and Qdrant need different ports.")
    if backup_root is not None:
        backup_root = backup_root.resolve()
        if backup_root.is_relative_to(CHECKOUT):
            raise StorageError("Choose a backup directory outside the checkout.")
        if any(character in backup_root.as_posix() for character in ("\n", "\r", "'", '"')):
            raise StorageError("Unsupported character in the backup directory path.")

    storage = home / STORAGE_DIR
    if storage.exists() or storage.is_symlink():
        if not storage.is_dir() or storage.is_symlink():
            raise StorageError(f"{storage} exists and is not a directory. Nothing was changed.")
        _existing(storage, pg_port, qdrant_port, backup_root)
        return storage, False

    pg_port = DEFAULT_PG_PORT if pg_port is None else pg_port
    qdrant_port = DEFAULT_QDRANT_PORT if qdrant_port is None else qdrant_port
    if pg_port == qdrant_port:
        raise StorageError("PostgreSQL and Qdrant need different ports.")
    backup_root = home / "backups" if backup_root is None else backup_root

    # Build beside the destination and rename on success, so a failure leaves no
    # partial directory for the next run to refuse.
    staging = Path(mkdtemp(prefix=".storage-", dir=home))
    try:
        secret_dir = staging / SECRET_DIR
        secret_dir.mkdir(mode=0o700)
        for name in PASSWORD_FILES:
            # URL-safe text: no quoting is needed in connection strings or env files.
            private_file(secret_dir / name, secrets.token_urlsafe(36).encode("ascii"))
        private_file(secret_dir / "backup-key", secrets.token_bytes(32))
        final_secrets = storage / SECRET_DIR
        env = {
            "PHI_LOCAL_PG_PORT": str(pg_port),
            "PHI_LOCAL_QDRANT_PORT": str(qdrant_port),
            "PHI_LOCAL_SECRET_ROOT": final_secrets.as_posix(),
            "PHI_LOCAL_BACKUP_ROOT": backup_root.as_posix(),
        }
        private_file(
            staging / "compose.env",
            "".join(f"{key}='{value}'\n" for key, value in env.items()).encode("utf-8"),
        )
        settings = {
            "version": SETTINGS_VERSION,
            "data_class": "real",
            "postgres": {
                "host": "127.0.0.1",
                "port": pg_port,
                "database": DATABASE,
                "migrator_role": MIGRATOR_ROLE,
                "migrator_password_file": "secrets/migrator-password",
                "app_role": APP_ROLE,
                "app_password_file": "secrets/app-password",
            },
            "qdrant": {
                "url": f"http://127.0.0.1:{qdrant_port}",
                "api_key_file": "secrets/qdrant-api-key",
                "read_key_file": "secrets/qdrant-read-key",
            },
            "backup": {"root": backup_root.as_posix(), "key_file": "secrets/backup-key"},
        }
        private_file(staging / "storage.json", (json.dumps(settings, indent=2) + "\n").encode())
        os.rename(staging, storage)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return storage, True


def _command_init(args) -> int:
    storage, created = initialise(args.home, args.pg_port, args.qdrant_port, args.backup_root)
    if not created:
        print(f"Local storage is already initialised at {storage}. Nothing was changed.")
        return 0
    print(f"Local storage settings created at {storage}")
    print("No secret was printed. Next, with Docker Desktop running:")
    print(
        f'  docker compose --env-file "{storage / "compose.env"}" -p personal-health-local '
        "-f compose.local-health.yaml up -d --wait"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.local_storage",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=DEFAULT_PROFILE,
        help="Private profile directory (default: %%LOCALAPPDATA%%\\PersonalHealthSync)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    init = commands.add_parser(
        "init",
        help="Create storage settings and credentials once",
        description=(
            "Create <home>\\storage\\ with random credentials, compose.env and storage.json. "
            "Prints paths only. Never overwrites: a second run with the same settings "
            "reports that nothing changed; different settings are refused."
        ),
    )
    init.add_argument(
        "--pg-port", type=int, help=f"Loopback PostgreSQL port (default {DEFAULT_PG_PORT})"
    )
    init.add_argument(
        "--qdrant-port",
        type=int,
        help=f"Loopback Qdrant HTTP port (default {DEFAULT_QDRANT_PORT})",
    )
    init.add_argument(
        "--backup-root",
        type=Path,
        help="Where encrypted backups will go (default <home>\\backups; not created here)",
    )
    init.set_defaults(handler=_command_init)
    _add_commands(commands)
    return parser


# =========================================================================== STORAGE-12
# Everything below runs against an initialised storage\ directory. The database work lives in
# src/api/localdb/maintenance.py; this part wires Docker Compose, the profile and the output.

COMPOSE_FILE = CHECKOUT / "compose.local-health.yaml"
COMPOSE_PROJECT = "personal-health-local"
RESTORE_PROJECT = "personal-health-local-restore"
RESTORE_PORT = 5443
DEFAULT_RESEARCH_HOME = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "PersonalHealthResearch"
)
RESEARCH_SETTINGS_FILE = "research-storage.json"
RESEARCH_URL_FILE = "research-migrator-url"
RESEARCH_DATABASE = "phi_research"
RESEARCH_MIGRATOR_ROLE = "phi_research_migrator"
DASHBOARD_PORT = 3110
#: The images compose.local-health.yaml pins. `start` refuses containers running anything else
#: (L5); a test keeps these equal to the Compose file, so a digest bump changes both.
EXPECTED_IMAGES = {
    "postgres": "postgres:17-alpine@sha256:"
    "742f40ea20b9ff2ff31db5458d127452988a2164df9e17441e191f3b72252193",
    "qdrant": "qdrant/qdrant:v1.20.3-unprivileged@sha256:"
    "0a1e0b01002a7d5d4f5f4d8a6e04ab2df7ae42f796ff1483e2dfc4b8c2aa0dc3",
}
SERVICE_PORTS = {
    "postgres": ("5432/tcp", "PHI_LOCAL_PG_PORT"),
    "qdrant": ("6333/tcp", "PHI_LOCAL_QDRANT_PORT"),
}
PHRASE = "erase my local health data"
PURGE_ALL_PHRASE = "delete all my local health backups"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_WARNINGS = 2
EXIT_INCOMPLETE = 3
DOCKER_POLL_SECONDS = 5
DOCKER_WAIT_SECONDS = 600
COMPOSE_TIMEOUT_SECONDS = 900
BACKUP_WARN_HOURS = 36
#: Maintenance sessions: counts and dumps may run long, and the backup holds a snapshot open.
SESSION_OPTIONS = (
    "-c timezone=UTC -c statement_timeout=0 -c idle_in_transaction_session_timeout=0"
)
_TEST_PROJECT = re.compile(r"phi-test-[a-z0-9][a-z0-9-]{0,40}")
_TEST_DATABASE = re.compile(r"phi_test_[a-z0-9_]{1,54}")
_ENV_KEYS = ("PHI_LOCAL_PG_PORT", "PHI_LOCAL_QDRANT_PORT", "PHI_LOCAL_SECRET_ROOT")


def _lib():
    """The storage modules, imported on first use so `init` stays light."""
    from src.api.localdb import config, maintenance, migrate

    return config, maintenance, migrate


@dataclass
class Context:
    home: Path
    storage: Path
    config: Any = field(repr=False)
    project: str
    docker: str

    def compose(self, *args: str, env_file: Path | None = None) -> list[str]:
        return [
            self.docker,
            "compose",
            "--env-file",
            str(env_file or self.storage / "compose.env"),
            "-p",
            self.project,
            "-f",
            str(COMPOSE_FILE),
            *args,
        ]

    def exec_prefix(self) -> tuple[str, ...]:
        return tuple(self.compose("exec", "-T", "postgres"))


def _docker_cli() -> str:
    found = shutil.which("docker")
    if found is None:
        raise StorageError("The Docker CLI was not found. Install or start Docker Desktop.")
    return found


def _project(value: str | None, default: str) -> str:
    """The Compose project: the default, or a disposable `phi-test-*` one (tests)."""
    if value is None or value == default:
        return default
    if not _TEST_PROJECT.fullmatch(value):
        raise StorageError("--project only accepts phi-test-* names.")
    return value


def _context(args, *, need_docker: bool = True) -> Context:
    config, _, _ = _lib()
    home = args.home.expanduser().resolve()
    if home.is_relative_to(CHECKOUT):
        raise StorageError("Choose a private profile directory outside the checkout.")
    try:
        loaded = config.load_storage_config(home)
    except config.StorageConfigError as error:
        raise StorageError(str(error)) from None
    docker = _docker_cli() if need_docker else "docker"
    project = _project(getattr(args, "project", None), COMPOSE_PROJECT)
    return Context(home, home / STORAGE_DIR, loaded, project, docker)


def _run(command: list[str], *, timeout: float = 120, stdin: str | None = None):
    try:
        return subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise StorageError("The Docker CLI was not found.") from None
    except subprocess.TimeoutExpired:
        raise StorageError(f"'{' '.join(command[1:3])}' timed out after {timeout:.0f} s.") from None


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no detail"


def _size(count: int) -> str:
    value = float(count)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{count} bytes"


def _age(moment: datetime) -> str:
    seconds = max(0, (datetime.now(UTC) - moment).total_seconds())
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} days"


def _app_connect(ctx: Context, role: str = "app", application: str = "phi-maintenance"):
    import psycopg

    config, _, _ = _lib()
    try:
        settings = ctx.config.postgres(role)
    except config.StorageConfigError as error:
        raise StorageError(str(error)) from None
    kwargs = settings.connection_kwargs(application)
    kwargs["options"] = SESSION_OPTIONS
    return lambda autocommit=False: psycopg.connect(**kwargs, autocommit=autocommit)


# --------------------------------------------------------------------------- start (L5)


def _wait_for_docker(docker: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if _run([docker, "info", "--format", "{{.ServerVersion}}"], timeout=30).returncode == 0:
                return True
        except StorageError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(DOCKER_POLL_SECONDS)


def check_runtime(ctx: Context, services: tuple[str, ...] = ("postgres", "qdrant")) -> list[str]:
    """L5: every container of the project runs the pinned image, published on loopback only."""
    env = _read_env(ctx.storage / "compose.env")
    listed = _run(ctx.compose("ps", "--all", "--quiet"))
    ids = listed.stdout.split() if listed.returncode == 0 else []
    if not ids:
        return ["No containers were found for the project."]
    inspected = _run([ctx.docker, "inspect", *ids])
    try:
        containers = json.loads(inspected.stdout) if inspected.returncode == 0 else None
    except ValueError:
        containers = None
    if not isinstance(containers, list):
        return ["The containers could not be inspected."]
    problems = []
    seen = set()
    for container in containers:
        labels = (container.get("Config") or {}).get("Labels") or {}
        service = labels.get("com.docker.compose.service")
        if service not in EXPECTED_IMAGES:
            problems.append(f"Unexpected service in the project: {service}.")
            continue
        seen.add(service)
        if (container.get("Config") or {}).get("Image") != EXPECTED_IMAGES[service]:
            problems.append(f"{service} does not run the pinned image digest.")
        bindings = (container.get("HostConfig") or {}).get("PortBindings") or {}
        port, key = SERVICE_PORTS[service]
        if set(bindings) != {port} or not bindings.get(port):
            problems.append(f"{service} publishes other ports than {port}.")
            continue
        for binding in bindings[port]:
            if binding.get("HostIp") != "127.0.0.1" or binding.get("HostPort") != env.get(key):
                problems.append(
                    f"{service} is published on {binding.get('HostIp') or 'all addresses'}:"
                    f"{binding.get('HostPort')}, not 127.0.0.1:{env.get(key)}."
                )
    for service in services:
        if service not in seen:
            problems.append(f"{service} has no container.")
    return problems


#: What compose.local-health.yaml creates in its project. compose.platform.yaml uses the same
#: project name, so anything else there means the container platform owns it (CONT-20).
LEGACY_SERVICES = frozenset(EXPECTED_IMAGES)
LEGACY_VOLUMES = frozenset({"pgdata", "qdrant", "qdrant-snapshots"})
PLATFORM_URL = "http://127.0.0.1:3110/system"


def platform_markers(docker: str, project: str) -> list[str] | None:
    """Containers and volumes of ``project`` that compose.local-health.yaml does not define.

    Any entry means the container platform owns the project. None when Docker cannot list
    them, which callers treat as a refusal too. The templates use a Go raw string (backticks)
    for the dotted label name, which no shell or argv quoting changes.
    """
    label = f"label=com.docker.compose.project={project}"
    containers = _run(
        [docker, "ps", "--all", "--filter", label,
         "--format", "{{.Label `com.docker.compose.service`}}"]
    )
    volumes = _run([docker, "volume", "ls", "--filter", label, "--format", "{{.Name}}"])
    if containers.returncode != 0 or volumes.returncode != 0:
        return None
    found = {
        f"service {name}" for name in containers.stdout.split() if name not in LEGACY_SERVICES
    }
    prefix = f"{project}_"
    for name in volumes.stdout.split():
        key = name.removeprefix(prefix)
        if key not in LEGACY_VOLUMES:
            found.add(f"volume {key}")
    return sorted(found)


def _command_start(args) -> int:
    ctx = _context(args)
    if not _wait_for_docker(ctx.docker, args.wait_seconds):
        print(
            f"Docker did not answer within {args.wait_seconds:.0f} s. Start Docker Desktop "
            "and run this again.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    markers = platform_markers(ctx.docker, ctx.project)
    if markers is None:
        print(
            f"Refused: Docker could not list the project {ctx.project}, so this cannot check "
            "whether the container platform owns it. Nothing was changed.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    if markers:
        shown = ", ".join(markers[:6]) + (", ..." if len(markers) > 6 else "")
        print(
            f"Refused: the Compose project {ctx.project} is the container platform now "
            f"({shown}). Starting compose.local-health.yaml there would recreate PostgreSQL and "
            f"Qdrant with the old settings. Nothing was changed. Control the system from "
            f"{PLATFORM_URL} (CONTAINER_PLATFORM.md, CONT-20).",
            file=sys.stderr,
        )
        return EXIT_FAILED
    up = _run(ctx.compose("up", "--detach", "--wait"), timeout=COMPOSE_TIMEOUT_SECONDS)
    if up.returncode != 0:
        print(
            f"docker compose up failed (exit {up.returncode}): {_last_line(up.stderr)}",
            file=sys.stderr,
        )
        return EXIT_FAILED
    problems = check_runtime(ctx)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        down = _run(ctx.compose("down"), timeout=COMPOSE_TIMEOUT_SECONDS)
        print(
            f"Stopped the project (docker compose down, exit {down.returncode}); the volumes "
            "were kept. Check compose.local-health.yaml against the checkout's history.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    env = _read_env(ctx.storage / "compose.env")
    print(
        f"PostgreSQL on 127.0.0.1:{env.get('PHI_LOCAL_PG_PORT')} and Qdrant on "
        f"127.0.0.1:{env.get('PHI_LOCAL_QDRANT_PORT')} are healthy; images and bindings "
        "match the pinned ones."
    )
    return EXIT_OK


# --------------------------------------------------------------------------- research settings


@dataclass(frozen=True)
class ResearchTarget:
    database: str
    conninfo: str = field(repr=False)


def _research_target(research_home: Path, ctx: Context) -> ResearchTarget | None:
    """The research store as research_storage.py init wrote it, or None when not set up."""
    home = research_home.expanduser().resolve()
    settings_path = home / RESEARCH_SETTINGS_FILE
    if not settings_path.is_file():
        return None
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        postgres = settings["postgres"]
        host, port, database = postgres["host"], int(postgres["port"]), postgres["database"]
        conninfo = (home / "secrets" / RESEARCH_URL_FILE).read_text(encoding="utf-8").strip()
    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise StorageError(f"Cannot read the research settings in {home}.") from None
    if host != ctx.config.host or port != ctx.config.port:
        raise StorageError(
            "The research settings name another PostgreSQL server than storage.json."
        )
    if not isinstance(database, str) or not (
        database == RESEARCH_DATABASE or _TEST_DATABASE.fullmatch(database)
    ):
        raise StorageError("The research settings name an unexpected database.")
    if not conninfo:
        raise StorageError("The research migrator URL file is empty.")
    return ResearchTarget(database, conninfo)


def _research_connect(target: ResearchTarget):
    import psycopg

    return lambda autocommit=False: psycopg.connect(
        target.conninfo,
        connect_timeout=10,
        application_name="phi-maintenance",
        options=SESSION_OPTIONS,
        autocommit=autocommit,
    )


# --------------------------------------------------------------------------- backup


def _backup_root(ctx: Context, *, create: bool) -> Path:
    _, maintenance, _ = _lib()
    return maintenance.check_backup_root(ctx.config.backup_root, CHECKOUT, create=create)


def run_backup(ctx: Context, kind: str, research_home: Path | None) -> tuple[int, list]:
    """Back up phi_local and, when set up, phi_research. Returns (exit code, results)."""
    _, maintenance, _ = _lib()
    key = maintenance.read_backup_key(ctx.config.backup_key_file)
    root = _backup_root(ctx, create=True)
    sources = [
        maintenance.DumpSource(
            "health", ctx.config.database, _app_connect(ctx, "migrator"), ctx.exec_prefix()
        )
    ]
    research = _research_target(research_home, ctx) if research_home is not None else None
    if research is not None:
        sources.append(
            maintenance.DumpSource(
                "research", research.database, _research_connect(research), ctx.exec_prefix()
            )
        )
    stamp = datetime.now(UTC)
    results, failures = [], []
    for source in sources:
        try:
            result = maintenance.backup_database(
                source, backup_key=key, root=root, kind=kind, stamp=stamp
            )
        except maintenance.MaintenanceError as error:
            print(error, file=sys.stderr)
            failures.append(source.store)
            continue
        results.append(result)
        tables = result.manifest["tables"]
        print(
            f"Wrote {result.path.name} ({_size(result.manifest['size'])}; "
            f"{len(tables)} tables, {sum(tables.values())} rows) and its manifest."
        )
    if research_home is not None and research is None:
        print("phi_research is not set up (no research-storage.json); it was not backed up.")
    if not results:
        return EXIT_FAILED, results
    return (EXIT_INCOMPLETE if failures else EXIT_OK), results


def _apply_retention(root: Path) -> int:
    _, maintenance, _ = _lib()
    _, delete = maintenance.retention_plan(maintenance.list_backups(root))
    deleted, failed = maintenance.delete_backups(delete)
    maintenance.remove_stale_partials(root)
    print(f"Retention: removed {deleted} older scheduled backup files.")
    if failed:
        print(f"Retention: {failed} files could not be removed.", file=sys.stderr)
    return failed


def _prune_research(target: ResearchTarget, apply: bool) -> dict:
    _, maintenance, _ = _lib()
    import psycopg

    try:
        with _research_connect(target)(autocommit=True) as conn:
            return maintenance.prune_research(conn, apply=apply)
    except psycopg.Error as error:
        raise StorageError(
            f"Cannot reach the research database (SQLSTATE {error.sqlstate or 'unknown'})."
        ) from None


def _command_backup(args) -> int:
    ctx = _context(args)
    research_home = None if args.no_research else args.research_home
    code, _ = run_backup(ctx, args.kind, research_home)
    if args.kind == "scheduled" and code != EXIT_FAILED:
        if _apply_retention(_backup_root(ctx, create=False)):
            code = EXIT_INCOMPLETE
        research = _research_target(research_home, ctx) if research_home is not None else None
        if research is not None:
            try:
                removed = _prune_research(research, apply=True)
            except (StorageError, _lib()[1].MaintenanceError) as error:
                print(error, file=sys.stderr)
                return EXIT_INCOMPLETE
            print(
                "Research retention: removed "
                + ", ".join(f"{count} {table}" for table, count in removed.items())
                + " rows."
            )
    return code


# --------------------------------------------------------------------------- verify, restore


def _select_files(ctx: Context, names: list[Path]) -> list[Path]:
    _, maintenance, _ = _lib()
    if names:
        return [Path(name).expanduser().resolve() for name in names]
    root = _backup_root(ctx, create=False)
    files = maintenance.list_backups(root)
    if not files:
        raise StorageError(f"No backup files in {root}.")
    newest = max(files, key=lambda item: item.stamp)
    chosen = [
        item.path for item in files if item.stamp == newest.stamp and item.kind == newest.kind
    ]
    return sorted(chosen, key=lambda path: (not path.name.count("phi-local"), path.name))


def _command_verify(args) -> int:
    ctx = _context(args, need_docker=False)
    _, maintenance, _ = _lib()
    key = maintenance.read_backup_key(ctx.config.backup_key_file)
    failed = 0
    for path in _select_files(ctx, args.files):
        try:
            manifest = maintenance.verify_backup(path, key)
        except maintenance.MaintenanceError as error:
            print(f"{path.name}: FAILED. {error}", file=sys.stderr)
            failed += 1
            continue
        tables = manifest["tables"]
        print(
            f"{path.name}: verified ({manifest['store']} store, schema "
            f"{manifest['schema_version']:04d}, {len(tables)} tables, {sum(tables.values())} "
            "rows; manifest signature, size, SHA-256 and every chunk checked)."
        )
    return EXIT_FAILED if failed else EXIT_OK


def _scratch_env(directory: Path, port: int) -> Path:
    secret_dir = directory / SECRET_DIR
    secret_dir.mkdir(mode=0o700)
    for name in PASSWORD_FILES:
        private_file(secret_dir / name, secrets.token_urlsafe(36).encode("ascii"))
    env = {
        "PHI_LOCAL_PG_PORT": str(port),
        # Qdrant is never started in the scratch project; Compose still needs a value.
        "PHI_LOCAL_QDRANT_PORT": str(port + 1),
        "PHI_LOCAL_SECRET_ROOT": secret_dir.as_posix(),
        "PHI_LOCAL_BACKUP_ROOT": directory.as_posix(),
    }
    path = directory / "compose.env"
    private_file(path, "".join(f"{k}='{v}'\n" for k, v in env.items()).encode("utf-8"))
    return path


def _project_leftovers(docker: str, project: str) -> tuple[int, int]:
    label = f"label=com.docker.compose.project={project}"
    containers = _run([docker, "ps", "--all", "--quiet", "--filter", label])
    volumes = _run([docker, "volume", "ls", "--quiet", "--filter", label])
    return (
        len(containers.stdout.split()) if containers.returncode == 0 else 0,
        len(volumes.stdout.split()) if volumes.returncode == 0 else 0,
    )


def _command_restore(args) -> int:
    if not args.drill:
        print(
            "Only --drill is available. A live restore replaces the database the dashboard "
            "uses; it needs the owner's go-ahead and follows LOCAL_STORAGE.md 6.2.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    import psycopg

    from scripts import research_storage

    config, maintenance, _ = _lib()
    ctx = _context(args)
    scratch_project = _project(args.scratch_project, RESTORE_PROJECT)
    _check_port("scratch PostgreSQL", args.port)
    if args.port == ctx.config.port:
        raise StorageError("The scratch port must differ from the live PostgreSQL port.")
    key = maintenance.read_backup_key(ctx.config.backup_key_file)
    try:
        root_key = config.load_root_key(ctx.home)
    except config.StorageConfigError as error:
        raise StorageError(str(error)) from None
    files = _select_files(ctx, args.files)
    manifests = []
    for path in files:
        try:
            manifests.append((path, maintenance.verify_backup(path, key)))
        except maintenance.MaintenanceError as error:
            print(f"{path.name}: FAILED before restore. {error}", file=sys.stderr)
            return EXIT_FAILED
        print(f"{path.name}: verified; nothing has been sent to PostgreSQL yet.")
    stores = [manifest["store"] for _, manifest in manifests]
    if len(set(stores)) != len(stores) or "health" not in stores:
        raise StorageError("Choose one phi_local backup and at most one phi_research backup.")
    for _, manifest in manifests:
        expected = ctx.config.database if manifest["store"] == "health" else RESEARCH_DATABASE
        if manifest["database"] != expected:
            raise StorageError(f"A manifest names database {manifest['database']}, not {expected}.")

    scratch = Path(mkdtemp(prefix="phi-restore-"))
    scratch_ctx = Context(ctx.home, scratch, ctx.config, scratch_project, ctx.docker)
    env_file = _scratch_env(scratch, args.port)

    def compose(*arguments: str) -> list[str]:
        return scratch_ctx.compose(*arguments, env_file=env_file)

    prefix = tuple(compose("exec", "-T", "postgres"))
    secret_dir = scratch / SECRET_DIR
    passwords = {
        "phi_migrator": (secret_dir / "migrator-password").read_text(encoding="ascii"),
    }
    failed = False
    try:
        containers, volumes = _project_leftovers(ctx.docker, scratch_project)
        if containers or volumes:
            print(f"Removing a leftover scratch project {scratch_project} first.")
            _run(compose("down", "--volumes", "--remove-orphans"), timeout=COMPOSE_TIMEOUT_SECONDS)
        up = _run(compose("up", "--detach", "--wait", "postgres"), timeout=COMPOSE_TIMEOUT_SECONDS)
        if up.returncode != 0:
            raise StorageError(
                f"The scratch project did not start (exit {up.returncode}): {_last_line(up.stderr)}"
            )
        print(f"Scratch project {scratch_project} is up on 127.0.0.1:{args.port}.")
        if "research" in stores:
            research_passwords = {
                role: secrets.token_urlsafe(36) for role in research_storage.RESEARCH_ROLES
            }
            research_storage.DockerPsqlAdmin(prefix).run(
                research_storage.provisioning_steps(
                    research_passwords,
                    database=RESEARCH_DATABASE,
                    health_database=ctx.config.database,
                )
            )
            passwords[RESEARCH_MIGRATOR_ROLE] = research_passwords[RESEARCH_MIGRATOR_ROLE]
        for path, manifest in manifests:
            maintenance.restore_backup(
                path, key, exec_prefix=prefix, database=manifest["database"]
            )
            print(f"{path.name}: restored into the scratch database {manifest['database']}.")
            role = "phi_migrator" if manifest["store"] == "health" else RESEARCH_MIGRATOR_ROLE
            try:
                with psycopg.connect(
                    host="127.0.0.1",
                    port=args.port,
                    dbname=manifest["database"],
                    user=role,
                    password=passwords[role],
                    sslmode="disable",
                    require_auth="scram-sha-256",
                    connect_timeout=10,
                    application_name="phi-restore-drill",
                    autocommit=True,
                ) as conn:
                    lines = maintenance.check_restored(conn, manifest, root_key=root_key)
            except psycopg.Error as error:
                raise StorageError(
                    f"Cannot check the scratch database (SQLSTATE {error.sqlstate or 'unknown'})."
                ) from None
            for line in lines:
                print(f"  {manifest['database']}: {line}")
    except (StorageError, maintenance.MaintenanceError, research_storage.StorageError) as error:
        print(f"Restore drill FAILED: {error}", file=sys.stderr)
        failed = True
    finally:
        down = _run(
            compose("down", "--volumes", "--remove-orphans"), timeout=COMPOSE_TIMEOUT_SECONDS
        )
        containers, volumes = _project_leftovers(ctx.docker, scratch_project)
        shutil.rmtree(scratch, ignore_errors=True)
        if down.returncode != 0 or containers or volumes:
            print(
                f"The scratch project {scratch_project} could not be removed completely "
                f"({containers} containers, {volumes} volumes left). Remove it with: docker "
                f"compose -p {scratch_project} -f compose.local-health.yaml down --volumes",
                file=sys.stderr,
            )
            failed = True
        else:
            print(f"Removed the scratch project {scratch_project} and its volume.")
    if failed:
        return EXIT_FAILED
    print("Restore drill passed.")
    return EXIT_OK


# --------------------------------------------------------------------------- retention, prune


def _command_retention(args) -> int:
    ctx = _context(args, need_docker=False)
    _, maintenance, _ = _lib()
    root = _backup_root(ctx, create=False)
    files = maintenance.list_backups(root)
    keep, delete = maintenance.retention_plan(files)
    print(
        f"Backups in {root}: {len(files)} files; scheduled: keep {len(keep)}, "
        f"past retention {len(delete)}. Manual, pre-migration and reset backups are never "
        "removed by retention."
    )
    for item in delete:
        print(f"  {'remove' if args.apply else 'would remove'} {item.path.name}")
    if not args.apply:
        print("Dry run: nothing was changed. Add --apply to remove them.")
        return EXIT_OK
    deleted, failed = maintenance.delete_backups(delete)
    print(f"Removed {deleted} backup files with their manifests.")
    return EXIT_INCOMPLETE if failed else EXIT_OK


def _command_prune_research(args) -> int:
    ctx = _context(args, need_docker=False)
    target = _research_target(args.research_home, ctx)
    if target is None:
        raise StorageError("The research store is not set up (no research-storage.json).")
    counts = _prune_research(target, apply=args.apply)
    verb = "Removed" if args.apply else "Past retention (dry run, nothing changed)"
    print(f"{verb}: " + ", ".join(f"{table} {count}" for table, count in counts.items()))
    return EXIT_OK


# --------------------------------------------------------------------------- status


def _command_status(args) -> int:
    import psycopg

    config, maintenance, migrate = _lib()
    ctx = _context(args, need_docker=False)
    problems, warnings = [], []
    print(f"Storage settings: {ctx.storage} (class {ctx.config.data_class})")
    where = f"{ctx.config.host}:{ctx.config.port}/{ctx.config.database}"
    try:
        root_key = config.load_root_key(ctx.home)
    except config.StorageConfigError as error:
        root_key = None
        problems.append(str(error))
    try:
        with _app_connect(ctx, "app", "phi-status")(autocommit=True) as conn:
            print(f"PostgreSQL {where}: connected as {ctx.config.app_role}")
            code = migrate.verify(conn, expect_class=ctx.config.data_class)
            labels = {0: "current", 2: "migrations pending", 3: "drift, gap or invalid files",
                      4: "wrong data class or no identity row"}
            version = conn.execute(
                "SELECT coalesce(max(version), 0) FROM health.schema_migrations"
            ).fetchone()[0] if code != 4 else 0
            print(f"Schema: {labels.get(code, code)} (at {version:04d})")
            if code != 0:
                problems.append(
                    "The schema is not current; see "
                    "`python -m src.api.localdb.migrate status`."
                )
            if root_key is not None and code in (0, 2):
                from src.api.localdb.contracts import LocalStorageUnavailable
                from src.api.localdb.identity import read_identity

                try:
                    identity = read_identity(conn, root_key, ctx.config.data_class)
                    print(f"Identity: class {identity.data_class}; key check passed")
                except LocalStorageUnavailable as error:
                    print(f"Identity: {error.reason}")
                    problems.append(f"Identity or key check failed ({error.reason}).")
            if code in (0, 2):
                try:
                    counts = maintenance.table_counts(conn, "health")
                except psycopg.Error as error:
                    counts = {}
                    warnings.append(f"Row counts unavailable (SQLSTATE {error.sqlstate}).")
                for table, count in counts.items():
                    print(f"  {table:<40} {count:>12}")
    except psycopg.Error as error:
        print(f"PostgreSQL {where}: not reachable (SQLSTATE {error.sqlstate or 'none'})")
        problems.append("PostgreSQL is not reachable. Is Docker Desktop running? Run `start`.")
    waiting, quarantined = maintenance.spool_depth(ctx.home)
    print(f"Spool: {waiting} uploads waiting, {quarantined} quarantined")
    if quarantined:
        warnings.append("Quarantined uploads need attention.")
    try:
        root = _backup_root(ctx, create=False)
        files = maintenance.list_backups(root)
    except maintenance.MaintenanceError as error:
        files, root = [], ctx.config.backup_root
        warnings.append(str(error))
    health = [item for item in files if item.store == "health"]
    if health:
        newest = max(health, key=lambda item: item.stamp)
        print(
            f"Backups in {root}: {len(files)} files; newest {newest.path.name} "
            f"({_age(newest.stamp)} old)"
        )
        hours = (datetime.now(UTC) - newest.stamp).total_seconds() / 3600
        if hours > BACKUP_WARN_HOURS:
            warnings.append(f"The newest backup is older than {BACKUP_WARN_HOURS} hours.")
    else:
        print(f"Backups in {root}: none")
        warnings.append("No backup of phi_local exists yet.")
    docker = shutil.which("docker")
    if docker is None:
        warnings.append("The Docker CLI was not found; the restore project was not checked.")
    else:
        try:
            containers, volumes = _project_leftovers(docker, RESTORE_PROJECT)
        except StorageError:
            containers = volumes = 0
        if containers or volumes:
            warnings.append(
                f"A restore project or volume exists ({RESTORE_PROJECT}: {containers} "
                f"containers, {volumes} volumes). It holds a copy of the data; remove it with "
                f"docker compose -p {RESTORE_PROJECT} -f compose.local-health.yaml down --volumes"
            )
    for line in problems:
        print(f"PROBLEM: {line}")
    for line in warnings:
        print(f"WARNING: {line}")
    if problems:
        return EXIT_FAILED
    return EXIT_WARNINGS if warnings else EXIT_OK


# --------------------------------------------------------------------------- reset


def _listening(address: str, port: int) -> bool:
    """Whether a service holds this address and port. Anything unclear counts as running."""
    import errno
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((address, port))
        except OSError as error:
            return error.errno != errno.EADDRNOTAVAIL
    return False


def _receiver(home: Path) -> tuple[str, int] | None:
    try:
        settings = json.loads((home / "profile.json").read_text(encoding="utf-8"))
        address, port = settings["bind"], settings["port"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(address) is not str or type(port) is not int or not 0 < port < 65536:
        return None
    return address, port


def _confirmed(args, phrase: str) -> bool:
    if args.confirm is not None:
        return args.confirm.strip() == phrase
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    try:
        return input(f'Type "{phrase}" to continue: ').strip() == phrase
    except EOFError:
        return False


def _retained_lines(home: Path, files: list) -> list[str]:
    """M3: every copy class a reset does not remove, with count and age."""
    lines = ["Copies this reset does not remove:"]
    for kind, label in (
        ("scheduled", "scheduled backups"),
        ("manual", "manual backups"),
        ("pre-migration", "pre-migration backups"),
        ("reset", "reset backups"),
    ):
        mine = [item for item in files if item.kind == kind]
        if mine:
            oldest = min(mine, key=lambda item: item.stamp)
            lines.append(f"  {label}: {len(mine)} files, oldest {_age(oldest.stamp)} old")
        else:
            lines.append(f"  {label}: none")
    cold = [
        path for path in home.parent.glob(f"{home.name}.pre-postgres-*") if path.is_dir()
    ]
    if cold:
        oldest = min(path.stat().st_mtime for path in cold)
        age = _age(datetime.fromtimestamp(oldest, UTC))
        lines.append(f"  SQLite cold copies of the profile: {len(cold)} folders, oldest {age} old")
    else:
        lines.append("  SQLite cold copies of the profile: none")
    sqlite = list(home.glob("*.sqlite3"))
    lines.append(f"  SQLite store files in the profile directory: {len(sqlite)}")
    lines.append("  A second-drive copy, if you keep one: not known to this tool, never touched")
    lines.append(
        "  Docker Desktop's virtual disk: freed space may still hold old blocks until the "
        "disk is compacted"
    )
    return lines


def _purge(args, ctx: Context, *, all_kinds: bool) -> int:
    _, maintenance, _ = _lib()
    root = _backup_root(ctx, create=False)
    files = maintenance.list_backups(root)
    chosen = files if all_kinds else [item for item in files if item.kind == "reset"]
    phrase = PURGE_ALL_PHRASE if all_kinds else PHRASE
    what = (
        "all backups (scheduled, manual, pre-migration and reset)"
        if all_kinds
        else "reset backups"
    )
    print(f"Backup directory {root}: {len(chosen)} {what} files.")
    print("A second-drive copy is never touched.")
    if not args.apply:
        print(f'Dry run: nothing was changed. Add --apply and type "{phrase}" to delete them.')
        return EXIT_OK
    if not chosen:
        print("There is nothing to delete.")
        return EXIT_OK
    if not _confirmed(args, phrase):
        print(f'Refused: the confirmation phrase "{phrase}" was not given. Nothing was changed.',
              file=sys.stderr)
        return EXIT_FAILED
    deleted, failed = maintenance.delete_backups(chosen)
    print(f"Deleted {deleted} backup files from {root}.")
    if failed:
        print(f"{failed} files could not be deleted and are still there.", file=sys.stderr)
        return EXIT_INCOMPLETE
    return EXIT_OK


# --only choices. Medicines, journal notes and nutrition planning are entered by the owner and
# cannot be imported again, so only --only clears them (EXT-27); the default keeps them.
RESET_ONLY = ("apple", "clinical", "medicines", "journal", "planning")
ENTERED_SCOPES = {
    "medicines": "medicines and supplements",
    "journal": "journal notes",
    "planning": "nutrition planning",
}


def _command_reset(args) -> int:
    import psycopg

    _, maintenance, _ = _lib()
    if args.purge_backups and args.purge_all_backups:
        raise StorageError("Use --purge-backups or --purge-all-backups, not both.")
    purging = args.purge_backups or args.purge_all_backups
    if purging and (args.only or args.include_profile or args.delete):
        raise StorageError("Use the purge options on their own, with --apply to delete.")
    if args.only and args.include_profile:
        raise StorageError("Use --include-profile without --only.")
    ctx = _context(args, need_docker=not purging and not args.delete)
    if purging:
        return _purge(args, ctx, all_kinds=args.purge_all_backups)
    scopes = {args.only} if args.only else {"apple", "clinical"}
    if args.include_profile:
        scopes.add("profile")
    connect = _app_connect(ctx, "migrator", "phi-reset")
    try:
        conn = connect(autocommit=True)
    except psycopg.Error as error:
        raise StorageError(
            f"Cannot connect as the migrator (SQLSTATE {error.sqlstate or 'none'}). Is the "
            "database running?"
        ) from None
    with conn:
        maintenance.check_identity_present(conn, ctx.config.data_class)
        sizes = maintenance.reset_inventory(conn, scopes)
        sends, titled = maintenance.egress_titles(conn)
        print(f"Database {ctx.config.database} on {ctx.config.host}:{ctx.config.port}")
        heading = "Would be removed from the database:" if not args.apply else "To remove:"
        print(heading)
        for size in sizes:
            print(
                f"  {maintenance.RESET_LABELS[size.scope]}: {size.tables} tables, "
                f"{size.rows} rows, {_size(size.bytes)}"
            )
        kept = "Kept: identity, migration history, credentials, store key, certificates, "
        kept += f"upload token, profile.json; the record of {sends} sends to the hosted model"
        print(kept + (f" ({titled} titles blanked)" if "clinical" in scopes else "") + ".")
        if "profile" not in scopes:
            print("Kept: the personal profile (add --include-profile to clear it).")
        kept_entered = [label for scope, label in ENTERED_SCOPES.items() if scope not in scopes]
        if kept_entered:
            print(f"Kept: {', '.join(kept_entered)} (use --only to clear one).")
        try:
            files = maintenance.list_backups(_backup_root(ctx, create=False))
        except maintenance.MaintenanceError:
            files = []
        print("\n".join(_retained_lines(ctx.home, files)))
        blockers = []
        running = []
        if _listening("127.0.0.1", DASHBOARD_PORT):
            running.append("the dashboard")
        receiver = _receiver(ctx.home)
        if receiver is not None and _listening(*receiver):
            running.append("the receiver")
        if running:
            blockers.append(
                f"Running now: {' and '.join(running)}. Stop the Windows tasks 'Personal "
                "Health Dashboard' and 'Personal Health Receiver' first."
            )
        sessions = maintenance.application_sessions(conn, ctx.config.app_role)
        if sessions:
            blockers.append(f"{sessions} application sessions are connected to the database.")
        if not args.apply:
            for blocker in blockers:
                print(f"--apply would refuse at the moment. {blocker}")
            print(f'Dry run: nothing was changed. Add --apply and type "{PHRASE}" to do it.')
            return EXIT_OK
        if blockers:
            print("Refused. " + " ".join(blockers) + " Nothing was changed.", file=sys.stderr)
            return EXIT_FAILED
        if not _confirmed(args, PHRASE):
            print(f'Refused: the confirmation phrase "{PHRASE}" was not given. Nothing was '
                  "changed.", file=sys.stderr)
            return EXIT_FAILED
        if not args.delete:
            code, _ = run_backup(ctx, "reset", None)
            if code != EXIT_OK:
                print("Refused: the reset backup failed. Nothing was changed.", file=sys.stderr)
                return EXIT_FAILED
        blanked = maintenance.clear_scopes(conn, scopes)
        print("Removed from the database:")
        for size in sizes:
            print(f"  {maintenance.RESET_LABELS[size.scope]}: {size.rows} rows")
        if "clinical" in scopes:
            print(f"Kept the record of {sends} sends; blanked {blanked} document titles.")
        problems = []
        if "apple" in scopes:
            deleted, undeleted = maintenance.empty_spool(ctx.home)
            print(f"Spool: removed {deleted} waiting or quarantined uploads.")
            if undeleted:
                problems.append(f"{undeleted} spool files could not be removed.")
        try:
            maintenance.vacuum_scopes(conn, scopes)
        except psycopg.Error as error:
            problems.append(f"VACUUM failed (SQLSTATE {error.sqlstate or 'unknown'}).")
        left = maintenance.remaining_rows(conn, scopes)
        if left:
            problems.append(f"{left} rows are still present in the cleared tables.")
        else:
            print("Verified: the cleared tables are empty.")
    if args.delete:
        print("No reset backup was taken (--delete).")
    else:
        print(
            "A reset backup was written to the backup directory. To delete reset backups use "
            "--purge-backups --apply; scheduled and pre-migration backups need "
            "--purge-all-backups."
        )
    if problems:
        print("The reset finished with problems:\n  " + "\n  ".join(problems), file=sys.stderr)
        return EXIT_INCOMPLETE
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def _add_commands(commands) -> None:
    project_help = argparse.SUPPRESS  # disposable phi-test-* projects for tests only

    start = commands.add_parser(
        "start",
        help="Wait for Docker, start both services and check their bindings (Storage task); "
        "refuses once the container platform owns the project",
    )
    start.add_argument("--wait-seconds", type=float, default=DOCKER_WAIT_SECONDS,
                       help=f"How long to wait for Docker (default {DOCKER_WAIT_SECONDS})")
    start.add_argument("--project", help=project_help)
    start.set_defaults(handler=_command_start)

    status = commands.add_parser("status", help="Connection, schema, key check, counts, backups")
    status.set_defaults(handler=_command_status)

    backup = commands.add_parser("backup", help="Encrypted backup of phi_local and phi_research")
    backup.add_argument(
        "--kind",
        choices=("manual", "scheduled", "pre-migration"),
        default="manual",
        help="scheduled also applies retention and prunes research rows (default manual)",
    )
    backup.add_argument("--research-home", type=Path, default=DEFAULT_RESEARCH_HOME,
                        help="Research home (default %%LOCALAPPDATA%%\\PersonalHealthResearch)")
    backup.add_argument("--no-research", action="store_true", help="Back up phi_local only")
    backup.add_argument("--project", help=project_help)
    backup.set_defaults(handler=_command_backup)

    verify = commands.add_parser("verify", help="Authenticate backup files offline")
    verify.add_argument("files", nargs="*", type=Path, help="Default: the newest backup set")
    verify.set_defaults(handler=_command_verify)

    restore = commands.add_parser("restore", help="Restore drill into a scratch project")
    restore.add_argument("--drill", action="store_true", help="Required: restore into scratch")
    restore.add_argument("files", nargs="*", type=Path, help="Default: the newest backup set")
    restore.add_argument("--port", type=int, default=RESTORE_PORT,
                         help=f"Scratch loopback port (default {RESTORE_PORT})")
    restore.add_argument("--project", help=project_help)
    restore.add_argument("--scratch-project", help=project_help)
    restore.set_defaults(handler=_command_restore)

    retention = commands.add_parser("retention", help="Thin scheduled backups (7 daily, 4 weekly)")
    retention.add_argument("--apply", action="store_true", help="Remove; default is a dry run")
    retention.set_defaults(handler=_command_retention)

    prune = commands.add_parser("prune-research", help="Research rows past retention")
    prune.add_argument("--apply", action="store_true", help="Delete; default is a dry run")
    prune.add_argument("--research-home", type=Path, default=DEFAULT_RESEARCH_HOME)
    prune.set_defaults(handler=_command_prune_research)

    reset = commands.add_parser(
        "reset",
        help="Empty the database so everything can be imported again (dry run by default)",
        description=f'Confirmation phrase: "{PHRASE}". --purge-all-backups needs '
        f'"{PURGE_ALL_PHRASE}". Exit 0 done or dry run, 1 refused, 3 incomplete.',
    )
    reset.add_argument("--apply", action="store_true", help="Make the change")
    reset.add_argument("--confirm", metavar="PHRASE", help="Give the phrase without a prompt")
    reset.add_argument("--only", choices=RESET_ONLY, help="Clear one scope")
    reset.add_argument("--include-profile", action="store_true",
                       help="Also clear the personal profile and training settings")
    reset.add_argument("--delete", action="store_true",
                       help="Take no reset backup first. Removed rows cannot be recovered")
    reset.add_argument("--purge-backups", action="store_true",
                       help="Delete reset-backup-* files only, and clear nothing else")
    reset.add_argument("--purge-all-backups", action="store_true",
                       help="Delete every backup in the backup directory (own phrase)")
    reset.add_argument("--project", help=project_help)
    reset.set_defaults(handler=_command_reset)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, StorageError) as error:
        print(error, file=sys.stderr)
        return EXIT_FAILED
    except Exception as error:  # the library's own refusals carry safe messages
        _, maintenance, _ = _lib()
        if isinstance(error, maintenance.MaintenanceError):
            print(error, file=sys.stderr)
            return EXIT_FAILED
        raise


if __name__ == "__main__":
    sys.exit(main())
