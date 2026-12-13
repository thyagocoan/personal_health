"""Shared pytest configuration: the opt-in disposable PostgreSQL harness (STORAGE-02).

``pytest -q`` is unchanged: nothing here touches Docker, the network or ``psycopg`` unless
``--postgres`` is given. Tests marked ``postgres`` are skipped without it, and so is any test
that asks for one of the fixtures below.

With ``--postgres`` the session uses ``PHI_TEST_DATABASE_URL`` when it is set (CI). Otherwise
it starts the pinned PostgreSQL 17 image with a random password, a Docker-chosen loopback port
and ``--tmpfs`` data, and removes that container at the end of the session, including after
failures and ``KeyboardInterrupt``. If neither works, the requesting tests fail; they do not
skip. ``PHI_TEST_DOCKER`` overrides the Docker CLI (default: ``docker`` on ``PATH``).

Guards (docs/architecture/LOCAL_STORAGE.md, section 7): the harness refuses port 5442 (the real
store), refuses a server that holds the real database ``phi_local``, refuses any database whose
``health.local_store_identity`` row says ``real``, and only creates and drops databases named
``phi_test_*`` that it created itself in this session.

Fixtures:

``postgres_server`` (session)
    A :class:`PostgresServer`: ``mode`` (``"docker"`` or ``"url"``), ``host``, ``port``,
    ``container_id``, ``conninfo`` (superuser, maintenance database), ``connect()``,
    ``create_database()``, ``create_template()`` and ``drop_database()``.
``postgres_template_init`` (session)
    Override point: ``None`` or a callable ``init(db: PostgresTestDatabase) -> None`` that
    builds the session template (later: apply migrations, write a ``test`` identity row).
``postgres_template`` (session)
    Name of the ``phi_test_tpl_*`` database every test database is cloned from.
``postgres_database`` (function)
    A fresh :class:`PostgresTestDatabase` (``name``, ``conninfo``, ``connect()``) cloned from
    the template with ``CREATE DATABASE ... TEMPLATE ...`` and dropped after the test.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

POSTGRES_IMAGE = (
    "postgres:17-alpine@sha256:742f40ea20b9ff2ff31db5458d127452988a2164df9e17441e191f3b72252193"
)
TEST_DATABASE_URL_ENV = "PHI_TEST_DATABASE_URL"
DOCKER_CLI_ENV = "PHI_TEST_DOCKER"
REAL_STORE_PORT = 5442
REAL_DATABASE_NAME = "phi_local"
HARNESS_LABEL = "phi.test-harness"
CONTAINER_PGDATA = "/var/lib/postgresql/data"
READY_TIMEOUT_S = 90.0
DOCKER_RUN_TIMEOUT_S = 600.0

_TEST_DATABASE_NAME = re.compile(r"phi_test_[a-z0-9_]{1,54}")
_LIVE_CONTAINERS: dict[str, str] = {}


class PostgresHarnessError(RuntimeError):
    """The harness could not provide a safe disposable database."""


# --------------------------------------------------------------------------- pytest hooks


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--postgres",
        action="store_true",
        default=False,
        help=(
            "Run tests that need PostgreSQL. Uses PHI_TEST_DATABASE_URL when set, otherwise "
            "starts a disposable PostgreSQL 17 container. Fails if neither is available."
        ),
    )
    parser.addoption(
        "--qdrant",
        action="store_true",
        default=False,
        help=(
            "Run tests that need Qdrant. Starts a disposable container of the image pinned in "
            "compose.local-health.yaml, with tmpfs storage, and removes it at the end."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "postgres: needs a disposable PostgreSQL database; skipped without --postgres"
    )
    config.addinivalue_line(
        "markers", "qdrant: needs a disposable Qdrant container; skipped without --qdrant"
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for option, marker in (("--postgres", "postgres"), ("--qdrant", "qdrant")):
        if config.getoption(option):
            continue
        skip = pytest.mark.skip(reason=f"needs {option}")
        for item in items:
            if item.get_closest_marker(marker) is not None:
                item.add_marker(skip)


# --------------------------------------------------------------------------- guards


def require_test_database_name(name: str) -> str:
    if not isinstance(name, str) or not _TEST_DATABASE_NAME.fullmatch(name):
        raise PostgresHarnessError(
            f"refusing database name {name!r}: the harness only uses phi_test_* names"
        )
    return name


def refuse_real_store_port(params: Mapping[str, Any]) -> None:
    ports = str(params.get("port") or os.environ.get("PGPORT") or "5432")
    if any(part.strip() == str(REAL_STORE_PORT) for part in ports.split(",")):
        raise PostgresHarnessError(
            f"refusing port {REAL_STORE_PORT}: it belongs to the real local store"
        )


def assert_not_real(conn: Any) -> None:
    """Fail closed if the connected database carries a ``real`` identity row."""
    import psycopg

    try:
        present = conn.execute(
            "SELECT to_regclass('health.local_store_identity') IS NOT NULL"
        ).fetchone()[0]
        classes = (
            {row[0] for row in conn.execute("SELECT data_class FROM health.local_store_identity")}
            if present
            else set()
        )
    except psycopg.Error as exc:
        raise PostgresHarnessError(
            f"cannot verify the database identity ({type(exc).__name__}); refusing it"
        ) from None
    if "real" in classes:
        raise PostgresHarnessError("refusing a database whose identity row says 'real'")


def _refuse_real_server(conn: Any) -> None:
    holds_real = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)", (REAL_DATABASE_NAME,)
    ).fetchone()[0]
    if holds_real or conn.info.dbname == REAL_DATABASE_NAME:
        raise PostgresHarnessError(
            f"refusing a server that holds the real database {REAL_DATABASE_NAME!r}"
        )
    assert_not_real(conn)


# --------------------------------------------------------------------------- objects


@dataclass(frozen=True)
class PostgresTestDatabase:
    name: str
    conninfo: str = field(repr=False)

    def connect(self, **kwargs: Any) -> Any:
        import psycopg

        kwargs.setdefault("connect_timeout", 10)
        return psycopg.connect(self.conninfo, **kwargs)


@dataclass
class PostgresServer:
    mode: str
    host: str
    port: int
    conninfo: str = field(repr=False)
    session_tag: str
    container_id: str | None = None
    docker_cli: str | None = field(default=None, repr=False)
    _created: set[str] = field(default_factory=set, repr=False)
    _closed: bool = field(default=False, repr=False)

    def conninfo_for(self, dbname: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(self.conninfo, dbname=dbname)

    def connect(self, dbname: str | None = None, **kwargs: Any) -> Any:
        import psycopg

        kwargs.setdefault("connect_timeout", 10)
        target = self.conninfo if dbname is None else self.conninfo_for(dbname)
        return psycopg.connect(target, **kwargs)

    def database_exists(self, name: str) -> bool:
        with self.connect(autocommit=True) as conn:
            return conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)", (name,)
            ).fetchone()[0]

    def create_database(
        self, *, template: str | None = None, name: str | None = None
    ) -> PostgresTestDatabase:
        from psycopg import sql

        name = require_test_database_name(name or f"phi_test_{secrets.token_hex(6)}")
        statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
        if template is not None:
            statement += sql.SQL(" TEMPLATE {}").format(
                sql.Identifier(require_test_database_name(template))
            )
        with self.connect(autocommit=True) as conn:
            conn.execute(statement)
        self._created.add(name)
        database = PostgresTestDatabase(name=name, conninfo=self.conninfo_for(name))
        try:
            with database.connect(autocommit=True) as conn:
                assert_not_real(conn)
        except BaseException:
            self.drop_database(name)
            raise
        return database

    def create_template(self, init: Callable[[PostgresTestDatabase], None] | None = None) -> str:
        name = f"phi_test_tpl_{self.session_tag}_{secrets.token_hex(3)}"
        database = self.create_database(name=name)
        try:
            if init is not None:
                init(database)
            with database.connect(autocommit=True) as conn:
                assert_not_real(conn)
        except BaseException:
            self.drop_database(name)
            raise
        return name

    def drop_database(self, name: str) -> None:
        from psycopg import sql

        require_test_database_name(name)
        if name not in self._created:
            raise PostgresHarnessError(f"refusing to drop {name!r}: this session did not create it")
        with self.connect(autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
        self._created.discard(name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.container_id is not None:
            _remove_container(self.docker_cli or "docker", self.container_id)
            return
        import psycopg

        errors = []
        for name in sorted(self._created):
            try:
                self.drop_database(name)
            except (PostgresHarnessError, psycopg.Error) as exc:
                errors.append(f"{name}: {type(exc).__name__}")
        if errors:
            raise PostgresHarnessError("could not drop test databases: " + ", ".join(errors))


# --------------------------------------------------------------------------- provisioning


def _docker(cli: str, *args: str, timeout: float = 60.0, env: Mapping[str, str] | None = None):
    try:
        return subprocess.run(
            [cli, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=dict(env) if env is not None else None,
            check=False,
        )
    except FileNotFoundError:
        raise PostgresHarnessError(f"Docker CLI not found ({cli!r})") from None
    except subprocess.TimeoutExpired:
        raise PostgresHarnessError(f"'docker {args[0]}' timed out after {timeout:.0f}s") from None


def _remove_container(cli: str, ref: str) -> None:
    """Remove one container this harness started, by its full ID or its unique name."""
    by = "id" if re.fullmatch(r"[0-9a-f]{64}", ref) else "name"
    _docker(cli, "rm", "--force", "--volumes", ref, timeout=60.0)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        listed = _docker(cli, "ps", "--all", "--quiet", "--no-trunc", "--filter", f"{by}={ref}")
        if listed.returncode == 0 and not listed.stdout.strip():
            _LIVE_CONTAINERS.pop(ref, None)
            return
        time.sleep(0.5)
    raise PostgresHarnessError(f"disposable container {ref[:12]} is still present")


@atexit.register
def _remove_leftover_containers() -> None:
    for ref, cli in list(_LIVE_CONTAINERS.items()):
        with contextlib.suppress(PostgresHarnessError):
            _remove_container(cli, ref)


def _server_from_url(value: str, tag: str) -> PostgresServer:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    try:
        params = conninfo_to_dict(value)
    except psycopg.Error:
        raise PostgresHarnessError(f"{TEST_DATABASE_URL_ENV} is not a valid conninfo") from None
    refuse_real_store_port(params)
    dbname = str(params.get("dbname") or "")
    if dbname == REAL_DATABASE_NAME:
        raise PostgresHarnessError(f"refusing {TEST_DATABASE_URL_ENV} on {REAL_DATABASE_NAME!r}")
    try:
        with psycopg.connect(value, autocommit=True, connect_timeout=10) as conn:
            _refuse_real_server(conn)
            host, port = conn.info.host, conn.info.port
    except psycopg.Error as exc:
        raise PostgresHarnessError(
            f"cannot use {TEST_DATABASE_URL_ENV} ({type(exc).__name__})"
        ) from None
    return PostgresServer(mode="url", host=host, port=int(port), conninfo=value, session_tag=tag)


def _published_port(cli: str, ref: str) -> tuple[str, int]:
    shown = _docker(cli, "port", ref, "5432/tcp")
    if shown.returncode != 0 or not shown.stdout.strip():
        raise PostgresHarnessError("disposable container published no port")
    host, _, port = shown.stdout.strip().splitlines()[0].rpartition(":")
    if host != "127.0.0.1":
        raise PostgresHarnessError(f"disposable container is published on {host!r}, not loopback")
    return host, int(port)


def _wait_until_ready(cli: str, ref: str, conninfo: str) -> None:
    import psycopg

    deadline = time.monotonic() + READY_TIMEOUT_S
    last = "no attempt"
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(conninfo, autocommit=True, connect_timeout=3) as conn:
                conn.execute("SELECT 1").fetchone()
                return
        except psycopg.OperationalError as exc:
            last = type(exc).__name__
        running = _docker(cli, "inspect", "--format", "{{.State.Running}}", ref)
        if running.returncode != 0 or running.stdout.strip() != "true":
            raise PostgresHarnessError("disposable PostgreSQL container exited during start-up")
        time.sleep(0.5)
    raise PostgresHarnessError(
        f"disposable PostgreSQL was not ready after {READY_TIMEOUT_S:.0f}s ({last})"
    )


def _server_from_docker(environ: Mapping[str, str], tag: str) -> PostgresServer:
    from psycopg.conninfo import make_conninfo

    requested = environ.get(DOCKER_CLI_ENV) or "docker"
    cli = shutil.which(requested)
    if cli is None:
        raise PostgresHarnessError(
            f"--postgres needs {TEST_DATABASE_URL_ENV} or a Docker CLI; "
            f"{TEST_DATABASE_URL_ENV} is not set and {requested!r} was not found"
        )
    if _docker(cli, "info", "--format", "{{.ServerVersion}}").returncode != 0:
        raise PostgresHarnessError("--postgres: the Docker daemon is not reachable")

    password = secrets.token_urlsafe(24)
    name = f"phi-test-pg-{tag}"
    ref = name
    _LIVE_CONTAINERS[name] = cli
    try:
        started = _docker(
            cli,
            "run",
            "--detach",
            "--rm",
            "--name",
            name,
            "--label",
            f"{HARNESS_LABEL}=storage-02",
            "--label",
            f"{HARNESS_LABEL}.session={tag}",
            "--env",
            "POSTGRES_PASSWORD",
            "--tmpfs",
            CONTAINER_PGDATA,
            "--publish",
            "127.0.0.1::5432",
            POSTGRES_IMAGE,
            "-c",
            "fsync=off",
            "-c",
            "synchronous_commit=off",
            "-c",
            "full_page_writes=off",
            timeout=DOCKER_RUN_TIMEOUT_S,
            env={**environ, "POSTGRES_PASSWORD": password},
        )
        if started.returncode != 0:
            raise PostgresHarnessError(
                "could not start the disposable PostgreSQL container: "
                + (started.stderr.strip().splitlines() or ["no detail"])[-1]
            )
        container_id = (started.stdout.strip().splitlines() or [""])[-1]
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise PostgresHarnessError("docker run did not report a container ID")
        _LIVE_CONTAINERS[container_id] = cli
        _LIVE_CONTAINERS.pop(name, None)
        ref = container_id
        host, port = _published_port(cli, ref)
        if port == REAL_STORE_PORT:
            raise PostgresHarnessError(f"Docker chose port {REAL_STORE_PORT}; refusing it")
        conninfo = make_conninfo(
            host=host, port=port, user="postgres", password=password, dbname="postgres"
        )
        _wait_until_ready(cli, ref, conninfo)
        server = PostgresServer(
            mode="docker",
            host=host,
            port=port,
            conninfo=conninfo,
            session_tag=tag,
            container_id=ref,
            docker_cli=cli,
        )
        with server.connect(autocommit=True) as conn:
            _refuse_real_server(conn)
        return server
    except BaseException:
        # On failure the entry stays registered, so the atexit hook retries the removal.
        with contextlib.suppress(PostgresHarnessError):
            _remove_container(cli, ref)
        raise


def provision_postgres_server(environ: Mapping[str, str] | None = None) -> PostgresServer:
    environ = os.environ if environ is None else environ
    tag = secrets.token_hex(4)
    url = environ.get(TEST_DATABASE_URL_ENV)
    if url:
        return _server_from_url(url, tag)
    return _server_from_docker(environ, tag)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="session")
def postgres_server(request: pytest.FixtureRequest) -> Iterator[PostgresServer]:
    if not request.config.getoption("--postgres"):
        pytest.skip("needs --postgres")
    try:
        server = provision_postgres_server()
    except PostgresHarnessError as exc:
        pytest.fail(f"--postgres: {exc}", pytrace=False)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture(scope="session")
def postgres_template_init() -> Callable[[PostgresTestDatabase], None] | None:
    return None


@pytest.fixture(scope="session")
def postgres_template(
    postgres_server: PostgresServer,
    postgres_template_init: Callable[[PostgresTestDatabase], None] | None,
) -> Iterator[str]:
    try:
        name = postgres_server.create_template(postgres_template_init)
    except PostgresHarnessError as exc:
        pytest.fail(f"--postgres: {exc}", pytrace=False)
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def postgres_database(
    postgres_server: PostgresServer, postgres_template: str
) -> Iterator[PostgresTestDatabase]:
    database = postgres_server.create_database(template=postgres_template)
    yield database
    postgres_server.drop_database(database.name)


# --------------------------------------------------------------------------- roles (STORAGE-03)

STORE_ROLES = ("phi_migrator", "phi_app")


@dataclass(frozen=True)
class PostgresRoles:
    """The login roles of LOCAL_STORAGE.md section 1.2, with passwords for this session."""

    migrator: str
    app: str
    passwords: Mapping[str, str] = field(repr=False)

    def conninfo(self, database: PostgresTestDatabase, role: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(database.conninfo, user=role, password=self.passwords[role])


@pytest.fixture(scope="session")
def postgres_roles(postgres_server: PostgresServer) -> Iterator[PostgresRoles]:
    """``phi_migrator`` and ``phi_app`` as in init-roles.sh (no superuser, no CREATEDB).

    Roles are cluster-wide, so this is one session fixture. A missing role is created and dropped
    at the end; an existing one (a reused ``PHI_TEST_DATABASE_URL`` server, which the harness has
    already checked holds no real database) gets a new random password for this session. Give a
    test database to the migrator with ``ALTER DATABASE ... OWNER TO phi_migrator``.
    """
    import psycopg
    from psycopg import sql

    passwords = {role: secrets.token_urlsafe(24) for role in STORE_ROLES}
    created: list[str] = []
    with postgres_server.connect(autocommit=True) as conn:
        for role, password in passwords.items():
            exists = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
            ).fetchone()[0]
            verb = "ALTER" if exists else "CREATE"
            conn.execute(
                sql.SQL(
                    "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                    "NOBYPASSRLS PASSWORD {}"
                ).format(sql.SQL(verb), sql.Identifier(role), sql.Literal(password))
            )
            if not exists:
                created.append(role)
    try:
        yield PostgresRoles(migrator=STORE_ROLES[0], app=STORE_ROLES[1], passwords=passwords)
    finally:
        if created and postgres_server.container_id is None:
            with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
                for role in reversed(created):
                    c.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


# --------------------------------------------------------------------------- Qdrant (RESEARCH-10)

QDRANT_COMPOSE_FILE = "compose.local-health.yaml"
QDRANT_CONTAINER_PORT = "6333/tcp"


@dataclass(frozen=True)
class QdrantServer:
    """A disposable Qdrant: ``url`` (loopback), the write ``api_key`` and the ``read_key``."""

    url: str
    container_id: str
    api_key: str = field(repr=False)
    read_key: str = field(repr=False)


def _qdrant_image() -> str:
    """The digest-pinned image of the owner's compose file, so tests use the same build."""
    from pathlib import Path

    compose = Path(__file__).resolve().parents[1] / QDRANT_COMPOSE_FILE
    found = re.search(
        r"image:\s*(qdrant/qdrant:[\w.-]+@sha256:[0-9a-f]{64})", compose.read_text("utf-8")
    )
    if found is None:
        raise PostgresHarnessError(f"no pinned Qdrant image in {QDRANT_COMPOSE_FILE}")
    return found[1]


def _qdrant_ready(url: str) -> bool:
    import http.client
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
    try:
        connection.request("GET", "/readyz")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


@pytest.fixture(scope="session")
def qdrant_server(request: pytest.FixtureRequest) -> Iterator[QdrantServer]:
    """A labelled throwaway Qdrant with tmpfs storage, published on a Docker-chosen loopback
    port, with random write and read-only keys and telemetry off. Removed at session end."""
    if not request.config.getoption("--qdrant"):
        pytest.skip("needs --qdrant")
    cli = shutil.which(os.environ.get(DOCKER_CLI_ENV) or "docker")
    if cli is None:
        pytest.fail("--qdrant: Docker CLI not found", pytrace=False)
    tag = secrets.token_hex(4)
    name = f"phi-test-qdrant-{tag}"
    keys = {"api": secrets.token_urlsafe(32), "read": secrets.token_urlsafe(32)}
    _LIVE_CONTAINERS[name] = cli
    ref = name
    try:
        started = _docker(
            cli, "run", "--detach", "--rm", "--name", name,
            "--label", f"{HARNESS_LABEL}=research-10",
            "--label", f"{HARNESS_LABEL}.session={tag}",
            "--env", "QDRANT__SERVICE__API_KEY", "--env", "QDRANT__SERVICE__READ_ONLY_API_KEY",
            "--env", "QDRANT__TELEMETRY_DISABLED=true",
            "--env", "QDRANT__SERVICE__ENABLE_CORS=false",
            "--tmpfs", "/qdrant/storage:mode=1777", "--tmpfs", "/qdrant/snapshots:mode=1777",
            "--publish", "127.0.0.1::6333",
            _qdrant_image(),
            timeout=DOCKER_RUN_TIMEOUT_S,
            env={
                **os.environ,
                "QDRANT__SERVICE__API_KEY": keys["api"],
                "QDRANT__SERVICE__READ_ONLY_API_KEY": keys["read"],
            },
        )  # fmt: skip
        if started.returncode != 0:
            raise PostgresHarnessError(
                "could not start the disposable Qdrant container: "
                + (started.stderr.strip().splitlines() or ["no detail"])[-1]
            )
        container_id = (started.stdout.strip().splitlines() or [""])[-1]
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise PostgresHarnessError("docker run did not report a container ID")
        _LIVE_CONTAINERS[container_id] = cli
        _LIVE_CONTAINERS.pop(name, None)
        ref = container_id
        shown = _docker(cli, "port", ref, QDRANT_CONTAINER_PORT)
        host, _, port = (shown.stdout.strip().splitlines() or [""])[0].rpartition(":")
        if shown.returncode != 0 or host != "127.0.0.1" or not port.isdigit():
            raise PostgresHarnessError("disposable Qdrant is not published on loopback")
        url = f"http://127.0.0.1:{int(port)}"
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not _qdrant_ready(url):
            if time.monotonic() > deadline:
                raise PostgresHarnessError("disposable Qdrant was not ready in time")
            time.sleep(0.5)
        server = QdrantServer(url, container_id, keys["api"], keys["read"])
    except PostgresHarnessError as exc:
        with contextlib.suppress(PostgresHarnessError):
            _remove_container(cli, ref)
        pytest.fail(f"--qdrant: {exc}", pytrace=False)
    except BaseException:
        with contextlib.suppress(PostgresHarnessError):
            _remove_container(cli, ref)
        raise
    try:
        yield server
    finally:
        _remove_container(cli, ref)


@pytest.fixture(autouse=True)
def _reset_sharing_latch() -> Iterator[None]:
    """Leave the process-wide sharing stop as each test found it.

    Some tests stop sharing on `share_switch.LATCH` (the dashboard's shared latch). Without
    this reset a later test in the same process, such as the PostgreSQL clinical store tests
    that run after the unit tests in CI, sees sharing stopped and fails with `sharing-stopped`.
    """
    from api.research import share_switch

    latch = share_switch.LATCH
    was_stopped = latch.stopped
    hook = latch._persist
    yield
    latch.set_persistence(hook)
    if was_stopped:
        latch._event.set()
    else:
        latch._event.clear()
