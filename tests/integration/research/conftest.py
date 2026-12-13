"""Fixtures for the research store's PostgreSQL tests (RESEARCH-04). Run with ``--postgres``.

Builds on the disposable server of ``tests/conftest.py`` (STORAGE-02): only ``phi_test_*``
databases on a throwaway server, never port 5442 and never a server holding ``phi_local``.

``research_roles`` (session)
    ``phi_research_migrator``, ``phi_research_job`` and ``phi_research_ui`` with random
    passwords, beside the harness's ``phi_migrator`` and ``phi_app``.
``health_standin`` (session)
    A ``phi_test_*`` database standing in for ``phi_local``: owned by ``phi_migrator``, CONNECT
    for ``phi_migrator`` and ``phi_app`` only, as ``init-roles.sh`` sets up the real one.
``research_template`` (session)
    A ``phi_test_tpl_*`` database with every real research migration applied and a ``test``
    identity row.
``research_db`` (function)
    A fresh clone of the template, given to the migrator and secured with the same server-side
    steps ``scripts/research_storage.py init`` runs (database grants and the separation check).
``empty_research_db`` (function)
    The same, without any migration.
``research_kit`` (session)
    ``ResearchDb``, ``give_to`` and ``new_research_db`` for tests that build their own databases
    (test modules should not import ``conftest``).

Role passwords are cluster-wide. ``research_storage init`` tests set new ones, so every
database fixture resets them to the session's.
"""

from __future__ import annotations

import contextlib
import io
import secrets
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")
MIGRATOR, JOB, UI = RESEARCH_ROLES
HEALTH_ROLES = ("phi_migrator", "phi_app")

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))  # `scripts` is a package of the checkout root


def pytest_configure(config: pytest.Config) -> None:
    # tests/ has no __init__.py, so pytest imports this file as module "conftest" and it
    # replaces the root harness (tests/conftest.py) in sys.modules. test_harness.py finds the
    # harness there by its classes' __module__, so put the root module back.
    root = (REPO_ROOT / "tests" / "conftest.py").resolve()
    for plugin in config.pluginmanager.get_plugins():
        path = getattr(plugin, "__file__", None)
        if path and Path(path).resolve() == root:
            sys.modules["conftest"] = plugin
            return


@dataclass(frozen=True)
class ResearchRoles:
    passwords: Mapping[str, str] = field(repr=False)


@dataclass
class ResearchDb:
    name: str
    conninfo: str = field(repr=False)
    passwords: Mapping[str, str] = field(repr=False)

    def role_conninfo(self, role: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(self.conninfo, user=role, password=self.passwords[role])

    def connect(self, role: str | None = None, **kwargs):
        import psycopg

        kwargs.setdefault("autocommit", True)
        target = self.conninfo if role is None else self.role_conninfo(role)
        return psycopg.connect(target, connect_timeout=10, **kwargs)

    def url_file(self, directory: Path, role: str = MIGRATOR) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{role}-url"
        path.write_text(self.role_conninfo(role), encoding="utf-8")
        return path


def _set_role(conn, role: str, password: str) -> None:
    from psycopg import sql

    exists = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
    ).fetchone()[0]
    conn.execute(
        sql.SQL(
            "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
            "PASSWORD {}"
        ).format(
            sql.SQL("ALTER" if exists else "CREATE"), sql.Identifier(role), sql.Literal(password)
        )
    )


@pytest.fixture(scope="session")
def research_roles(postgres_server, postgres_roles) -> Iterator[ResearchRoles]:
    import psycopg
    from psycopg import sql

    passwords = {role: secrets.token_urlsafe(24) for role in RESEARCH_ROLES}
    created: list[str] = []
    with postgres_server.connect(autocommit=True) as conn:
        for role, password in passwords.items():
            existed = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
            ).fetchone()[0]
            _set_role(conn, role, password)
            if not existed:
                created.append(role)
    try:
        yield ResearchRoles(passwords)
    finally:
        if created and postgres_server.container_id is None:
            with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
                for role in reversed(created):
                    c.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def give_to(server, name: str, owner: str = MIGRATOR) -> None:
    from psycopg import sql

    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )


@pytest.fixture(scope="session")
def health_standin(postgres_server, postgres_roles) -> Iterator[str]:
    """A stand-in for ``phi_local`` with init-roles.sh's database grants."""
    from psycopg import sql

    database = postgres_server.create_database()
    give_to(postgres_server, database.name, "phi_migrator")
    with postgres_server.connect(autocommit=True) as conn:
        name = sql.Identifier(database.name)
        conn.execute(sql.SQL("REVOKE CONNECT, TEMPORARY ON DATABASE {} FROM PUBLIC").format(name))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO phi_migrator, phi_app").format(name))
    yield database.name
    postgres_server.drop_database(database.name)


def secure(server, name: str, roles: ResearchRoles, health_database: str) -> None:
    """research_storage's server-side steps on an existing ``phi_test_*`` database."""
    from scripts import research_storage

    with server.connect(autocommit=True) as conn:
        research_storage.PsycopgAdmin(conn).run(
            research_storage.provisioning_steps(
                roles.passwords, database=name, health_database=health_database
            )
        )


def apply_all(db: ResearchDb, directory: Path = MIGRATIONS) -> str:
    from api.localdb import migrate

    out = io.StringIO()
    with db.connect(MIGRATOR) as conn:
        code = migrate.apply(
            conn,
            directory,
            schema="research",
            expect_class="test",
            initialize=migrate.InitializeIdentity("test"),
            out=out,
        )
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


@pytest.fixture(scope="session")
def research_template(postgres_server, research_roles, health_standin) -> Iterator[str]:
    def init(database) -> None:
        give_to(postgres_server, database.name)
        secure(postgres_server, database.name, research_roles, health_standin)
        apply_all(ResearchDb(database.name, database.conninfo, research_roles.passwords))

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


def new_research_db(server, roles, health_database: str, template: str | None) -> ResearchDb:
    database = server.create_database(template=template)
    try:
        give_to(server, database.name)
        secure(server, database.name, roles, health_database)
    except BaseException:
        server.drop_database(database.name)
        raise
    return ResearchDb(database.name, database.conninfo, roles.passwords)


@pytest.fixture
def research_db(postgres_server, research_roles, research_template, health_standin):
    db = new_research_db(postgres_server, research_roles, health_standin, research_template)
    yield db
    postgres_server.drop_database(db.name)


@pytest.fixture
def empty_research_db(postgres_server, research_roles, health_standin):
    db = new_research_db(postgres_server, research_roles, health_standin, None)
    yield db
    postgres_server.drop_database(db.name)


@pytest.fixture(scope="session")
def research_kit() -> SimpleNamespace:
    return SimpleNamespace(
        ResearchDb=ResearchDb, give_to=give_to, new_research_db=new_research_db, secure=secure
    )
