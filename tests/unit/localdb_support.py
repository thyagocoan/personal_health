"""A disposable PostgreSQL local store for the wiring tests (STORAGE-10). Synthetic data only.

Import the fixtures into a test module that needs them::

    from localdb_support import local_store, local_store_template  # noqa: F401

They need ``pytest --postgres`` (``tests/conftest.py``); without it the requesting tests skip.
Each test gets its own database cloned from a session template that the migration runner built
from the checkout's migrations, with a ``test`` identity row for :data:`STORE_KEY`.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

STORE_KEY = bytes(range(21, 53))
APPLICATION = "phi-test-wiring"


def _give_to_migrator(server, name: str, roles) -> None:
    from psycopg import sql

    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(roles.migrator)
            )
        )


@dataclass
class LocalStore:
    server: object = field(repr=False)
    roles: object = field(repr=False)
    database: object = field(repr=False)

    def settings(self, role: str = "app"):
        from api.localdb.config import PostgresSettings

        name = self.roles.app if role == "app" else self.roles.migrator
        return PostgresSettings(
            host=self.server.host,
            port=self.server.port,
            database=self.database.name,
            role=name,
            password=self.roles.passwords[name],
        )

    def pool(self, *, root_key: bytes = STORE_KEY, expected_class: str = "test", **options):
        """A pool for this database; not opened."""
        from api.localdb.pool import LocalPool

        options.setdefault("max_size", 3)
        options.setdefault("timeout", 5.0)
        options.setdefault("reconnect_timeout", 2.0)
        return LocalPool(
            self.settings(),
            root_key=root_key,
            expected_class=expected_class,
            application_name=APPLICATION,
            **options,
        )

    def admin(self):
        return self.database.connect(autocommit=True)

    def rows(self, query: str, *params) -> list[tuple]:
        with self.admin() as conn:
            return conn.execute(query, params).fetchall()

    def write_profile(self, home: Path) -> None:
        """Point a synthetic sync profile at this database, as `local_storage init` would."""
        (home / "store-key").write_bytes(STORE_KEY)
        storage = home / "storage"
        (storage / "secrets").mkdir(parents=True, exist_ok=True)
        for name in ("app", "migrator"):
            role = self.roles.app if name == "app" else self.roles.migrator
            (storage / "secrets" / f"{name}-password").write_text(self.roles.passwords[role])
        settings = {
            "version": 1,
            "data_class": "test",
            "postgres": {
                "host": self.server.host,
                "port": self.server.port,
                "database": self.database.name,
                "migrator_role": self.roles.migrator,
                "migrator_password_file": "secrets/migrator-password",
                "app_role": self.roles.app,
                "app_password_file": "secrets/app-password",
            },
            "qdrant": {
                "url": "http://127.0.0.1:1",
                "api_key_file": "secrets/qdrant-api-key",
                "read_key_file": "secrets/qdrant-read-key",
            },
            "backup": {"root": str(home.parent / "backups"), "key_file": "secrets/backup-key"},
        }
        (storage / "storage.json").write_text(json.dumps(settings), encoding="utf-8")


@pytest.fixture(scope="session")
def local_store_template(postgres_server, postgres_roles) -> Iterator[str]:
    import psycopg
    from psycopg.conninfo import make_conninfo

    from api.localdb import migrate
    from api.localdb.identity import make_key_check

    def init(database) -> None:
        _give_to_migrator(postgres_server, database.name, postgres_roles)
        target = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                migrate.MIGRATIONS_DIR,
                expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)
                ),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def local_store(postgres_server, postgres_roles, local_store_template) -> Iterator[LocalStore]:
    database = postgres_server.create_database(template=local_store_template)
    _give_to_migrator(postgres_server, database.name, postgres_roles)
    try:
        yield LocalStore(postgres_server, postgres_roles, database)
    finally:
        postgres_server.drop_database(database.name)
