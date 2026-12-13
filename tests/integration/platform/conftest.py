"""Fixtures for the ``phi_ops`` control store's PostgreSQL tests (CONT-02). Run with ``--postgres``.

Builds on the disposable server of ``tests/conftest.py`` (STORAGE-02): only ``phi_test_*``
databases on a throwaway server, never port 5442 and never a server holding ``phi_local``.

``OPS_PROFILE``
    The ``migrate.SchemaProfile`` CONT-03 adds as ``--schema ops``. Until it exists in
    ``api.localdb.migrate.SCHEMAS``, ``ops_schema`` registers this one for the session, so the
    real runner (file checks, one transaction per file, identity row, advisory lock,
    ``schema_migrations`` grants) applies the real files. Once CONT-03 lands, its entry is used
    and ``test_runner_profile_matches`` compares the two.
``ops_cluster`` (session)
    Every role of the three stores with session passwords: the five ``phi_ops_*`` roles, the
    harness's ``phi_migrator`` and ``phi_app``, and the three research roles; plus two
    ``phi_test_*`` stand-ins for ``phi_local`` and ``phi_research`` with their own CONNECT
    grants, as ``init-roles.sh`` and ``research_storage init`` set them up.
``ops_template`` (session)
    A ``phi_test_tpl_*`` database provisioned by ``api.platform.roles`` with every real ops
    migration applied and a ``test`` identity row.
``ops_db`` (function)
    A fresh clone of the template, given to ``phi_ops_migrator`` and provisioned again (the
    database-level grants and the separation check do not travel with ``TEMPLATE``).
``empty_ops_db`` (function)
    The same, without any migration.

Role passwords are cluster-wide; ``ops_cluster.reset()`` sets them back to the session's before a
test logs in as a health or research role (other suites in the same session may change them).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import secrets
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "platform" / "migrations"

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


def ops_profile():
    from api.localdb import migrate
    from api.platform import roles

    return migrate.SchemaProfile(
        name="ops",
        identity_table="store_identity",
        data_classes=("real", "test"),
        default_class="real",
        migrator_role=roles.MIGRATOR_ROLE,
        reader_roles=roles.READER_ROLES,
        migrations_dir=MIGRATIONS,
        lock_key=int.from_bytes(
            hashlib.sha256(b"phi.ops.migrate v1").digest()[:8], "big", signed=True
        ),
        key_check=False,
        foreign_schemas=("health", "research"),
        foreign_databases=("phi_local", "phi_research"),
        strict_readers=True,
    )


@pytest.fixture(scope="session")
def ops_schema() -> Iterator[str]:
    """``"ops"``, registered in the runner for the session unless CONT-03 already did."""
    from api.localdb import migrate

    added = "ops" not in migrate.SCHEMAS
    if added:
        migrate.SCHEMAS["ops"] = ops_profile()
    try:
        yield "ops"
    finally:
        if added:
            migrate.SCHEMAS.pop("ops", None)


@dataclass
class OpsCluster:
    server: object
    passwords: Mapping[str, str] = field(repr=False)
    health_database: str
    research_database: str

    def reset(self) -> None:
        """Set every role's password (and plain login attributes) back to the session's."""
        with self.server.connect(autocommit=True) as conn:
            for role, password in self.passwords.items():
                _set_role(conn, role, password)

    def conninfo(self, database: str, role: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            self.server.conninfo_for(database), user=role, password=self.passwords[role]
        )


@dataclass
class OpsDb:
    name: str
    cluster: OpsCluster = field(repr=False)

    @property
    def conninfo(self) -> str:
        return self.cluster.server.conninfo_for(self.name)

    def connect(self, role: str | None = None, **kwargs):
        import psycopg

        kwargs.setdefault("autocommit", True)
        target = self.conninfo if role is None else self.cluster.conninfo(self.name, role)
        return psycopg.connect(target, connect_timeout=10, **kwargs)


def _set_role(conn, role: str, password: str) -> None:
    from psycopg import sql

    from api.platform import roles

    exists = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
    ).fetchone()[0]
    conn.execute(
        sql.SQL(
            "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
            "PASSWORD {}"
        ).format(
            sql.SQL("ALTER" if exists else "CREATE"),
            sql.Identifier(role),
            sql.Literal(roles.scram_verifier(password)),
        )
    )


def give_to(server, name: str, owner: str) -> None:
    from psycopg import sql

    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )


def _standin(server, owner: str, connectors: tuple[str, ...]) -> str:
    from psycopg import sql

    database = server.create_database()
    give_to(server, database.name, owner)
    with server.connect(autocommit=True) as conn:
        name = sql.Identifier(database.name)
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(name))
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                name, sql.SQL(", ").join(map(sql.Identifier, connectors))
            )
        )
    return database.name


@pytest.fixture(scope="session")
def ops_cluster(postgres_server, postgres_roles) -> Iterator[OpsCluster]:
    import psycopg
    from psycopg import sql

    from api.platform import roles

    passwords = {
        **{role: roles.new_password() for role in (*roles.OPS_ROLES, *roles.RESEARCH_ROLES)},
        **dict(postgres_roles.passwords),
    }
    created: list[str] = []
    with postgres_server.connect(autocommit=True) as conn:
        for role in (*roles.OPS_ROLES, *roles.RESEARCH_ROLES):
            existed = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (role,)
            ).fetchone()[0]
            _set_role(conn, role, passwords[role])
            if not existed:
                created.append(role)
    health = _standin(postgres_server, "phi_migrator", roles.HEALTH_ROLES)
    research = _standin(postgres_server, roles.RESEARCH_ROLES[0], roles.RESEARCH_ROLES)
    cluster = OpsCluster(postgres_server, passwords, health, research)
    try:
        yield cluster
    finally:
        postgres_server.drop_database(health)
        postgres_server.drop_database(research)
        # Leave the shared session server's health roles as the harness made them.
        with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
            c.execute(sql.SQL("REVOKE {} FROM {}").format(
                sql.Identifier(roles.TERMINATED_ROLE), sql.Identifier(roles.TERMINATING_ROLE)))
        if created and postgres_server.container_id is None:
            with contextlib.suppress(psycopg.Error), postgres_server.connect(autocommit=True) as c:
                for role in reversed(created):
                    c.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def provision(cluster: OpsCluster, name: str) -> None:
    """``roles.provision`` for a ``phi_test_*`` database, as ``init`` does for ``phi_ops``."""
    from api.platform import roles

    give_to(cluster.server, name, roles.MIGRATOR_ROLE)
    with cluster.server.connect(autocommit=True) as conn:
        roles.provision(
            conn,
            {role: cluster.passwords[role] for role in roles.OPS_ROLES},
            database=name,
            health_database=cluster.health_database,
            research_database=cluster.research_database,
        )


def apply_all(db: OpsDb, directory: Path = MIGRATIONS, *, schema: str = "ops") -> str:
    from api.localdb import migrate
    from api.platform import roles

    out = io.StringIO()
    with db.connect(roles.MIGRATOR_ROLE) as conn:
        code = migrate.apply(
            conn,
            directory,
            schema=schema,
            expect_class="test",
            initialize=migrate.InitializeIdentity("test"),
            out=out,
        )
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


def new_ops_db(cluster: OpsCluster, template: str | None) -> OpsDb:
    database = cluster.server.create_database(template=template)
    try:
        provision(cluster, database.name)
    except BaseException:
        cluster.server.drop_database(database.name)
        raise
    return OpsDb(database.name, cluster)


@pytest.fixture(scope="session")
def ops_template(postgres_server, ops_cluster, ops_schema) -> Iterator[str]:
    def init(database) -> None:
        provision(ops_cluster, database.name)
        apply_all(OpsDb(database.name, ops_cluster), schema=ops_schema)

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def ops_db(ops_cluster, ops_template) -> Iterator[OpsDb]:
    db = new_ops_db(ops_cluster, ops_template)
    yield db
    ops_cluster.server.drop_database(db.name)


@pytest.fixture
def empty_ops_db(ops_cluster, ops_schema) -> Iterator[OpsDb]:
    db = new_ops_db(ops_cluster, None)
    yield db
    ops_cluster.server.drop_database(db.name)


@pytest.fixture(scope="session")
def ops_kit():
    """Helpers for tests that build their own databases (test modules do not import conftest)."""
    from types import SimpleNamespace

    return SimpleNamespace(
        OpsDb=OpsDb,
        new_ops_db=new_ops_db,
        provision=provision,
        apply_all=apply_all,
        give_to=give_to,
        ops_profile=ops_profile,
        token=lambda: secrets.token_hex(4),
    )
