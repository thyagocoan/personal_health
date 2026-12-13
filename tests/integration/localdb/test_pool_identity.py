"""Pool, identity, key check, configuration and error mapping (STORAGE-04).

Acceptance (docs/architecture/LOCAL_STORAGE.md 1.3, 1.4, 4.3 and 9.1 L3, L4, M1): the pool opens
without a database and recovers on its own; every new connection uses SCRAM and is checked for
schema, instance, data class and key. A database that is not migrated yet (no schema, no tables,
or an empty identity table with nothing applied), pending migrations or drift is
``schema_behind``; a migrated database without an identity row, or of another class, is
``wrong_database``, and the row is never created. Any ``psycopg.Error`` leaves as a storage error
carrying the SQLSTATE and constraint name only.

Tests marked ``postgres`` need ``pytest --postgres`` and use the STORAGE-02 fixtures. Each builds
its own state with STORAGE-03's runner (``migrate.apply``) over two small migration files in a
temporary directory, so they do not depend on the product migrations. The rest need no database.
Synthetic data only.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import json
import logging
import secrets
import socket
import struct
import threading
import time
import traceback
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from api.localdb import config as config_module
from api.localdb import migrate
from api.localdb.config import (
    KEY_PURPOSES,
    PostgresSettings,
    StorageConfigError,
    derive_key,
    load_root_key,
    load_storage_config,
)
from api.localdb.contracts import (
    KEY_MISMATCH,
    SCHEMA_BEHIND,
    STARTING,
    STORE_CONTRACTS,
    WRONG_DATABASE,
    LocalStorageUnavailable,
    StorageFailure,
    StorageRejected,
)
from api.localdb.identity import (
    KEY_CHECK_MARKER,
    IdentityVerifier,
    key_check_matches,
    make_key_check,
    read_identity,
)
from api.localdb.pool import WRITE_LOCK_KEYS, LocalPool

CHECKOUT = Path(__file__).resolve().parents[3]
ROOT_KEY = bytes(range(32))
OTHER_KEY = bytes(range(100, 132))
CANARY = "synthetic_canary_c4f1"
IDENTITY_DDL = """
CREATE SCHEMA IF NOT EXISTS health;
CREATE TABLE health.local_store_identity (
    singleton   boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL CHECK (data_class IN ('real', 'test')),
    key_check   bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
"""
PROBE_DDL = """
CREATE TABLE health.canary_probe (
    id    integer PRIMARY KEY,
    label text NOT NULL CONSTRAINT canary_probe_label_short CHECK (char_length(label) < 8),
    code  text CONSTRAINT canary_probe_code_key UNIQUE
);
"""

postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- helpers


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Forwarder:
    """A loopback TCP forwarder that stands in for the database appearing and disappearing."""

    def __init__(self, port: int, target: tuple[str, int]):
        self.port = port
        self.target = target
        self._listener: socket.socket | None = None
        self._sockets: set[socket.socket] = set()
        self._lock = threading.Lock()

    def start(self) -> None:
        deadline = time.monotonic() + 10
        while True:
            listener = socket.socket()
            try:
                listener.bind(("127.0.0.1", self.port))
                break
            except OSError:
                listener.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        listener.listen(16)
        self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            listener, self._listener = self._listener, None
            open_sockets, self._sockets = self._sockets, set()
        if listener is not None:
            listener.close()
        for sock in open_sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(self.target, timeout=5)
                upstream.settimeout(None)
            except OSError:
                client.close()
                continue
            with self._lock:
                if self._listener is not listener:
                    client.close()
                    upstream.close()
                    return
                self._sockets.update({client, upstream})
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pipe(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)


def wait_until(predicate, timeout: float = 45.0, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
        except LocalStorageUnavailable as error:
            last = error
        else:
            if result:
                return result
        time.sleep(interval)
    raise AssertionError(f"condition not met in {timeout}s (last: {last})")


def write_identity(conn, *, data_class="test", root_key=ROOT_KEY, instance_id=None) -> uuid.UUID:
    instance_id = instance_id or uuid.uuid4()
    conn.execute("DELETE FROM health.local_store_identity")
    conn.execute(
        "INSERT INTO health.local_store_identity (instance_id, data_class, key_check)"
        " VALUES (%s, %s, %s)",
        (instance_id, data_class, make_key_check(root_key, instance_id)),
    )
    return instance_id


def identity_rows(database) -> int:
    with database.connect(autocommit=True) as conn:
        return conn.execute("SELECT count(*) FROM health.local_store_identity").fetchone()[0]


def stored_instance(database) -> uuid.UUID:
    with database.connect(autocommit=True) as conn:
        return conn.execute("SELECT instance_id FROM health.local_store_identity").fetchone()[0]


def refused(pool: LocalPool) -> str:
    """Borrow a connection that must fail verification; return the reason."""
    with pytest.raises(LocalStorageUnavailable) as caught, pool.connection():
        pass
    return caught.value.reason


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def app_db(postgres_server, postgres_database, tmp_path):
    """An empty test database, a SCRAM login role for the pool, and two migration files.

    ``run_migrations()`` applies them with STORAGE-03's runner and writes the identity row in
    the 0001 transaction, as ``migrate apply --initialize-class test`` does.
    """
    role = f"phi_test_app_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0001_foundation.sql").write_text(IDENTITY_DDL, encoding="utf-8")
    (migrations_dir / "0002_probe.sql").write_text(PROBE_DDL, encoding="utf-8")
    settings = PostgresSettings(
        host=postgres_server.host,
        port=postgres_server.port,
        database=postgres_database.name,
        role=role,
        password=password,
    )
    pools: list[LocalPool] = []

    def grant(conn) -> None:
        """What 0001's default privileges give phi_app in the product (L2), for this role."""
        name = sql.Identifier(role)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA health TO {}").format(name))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA health TO {}").format(name))
        if conn.execute("SELECT to_regclass('health.canary_probe') IS NOT NULL").fetchone()[0]:
            conn.execute(sql.SQL("GRANT INSERT ON health.canary_probe TO {}").format(name))

    def run_migrations(*, target=None, data_class="test", root_key=ROOT_KEY, initialize=True):
        identity = (
            migrate.InitializeIdentity(data_class, lambda iid: make_key_check(root_key, iid))
            if initialize
            else None
        )
        with postgres_database.connect(autocommit=True) as conn:
            code = migrate.apply(
                conn,
                migrations_dir,
                expect_class=data_class,
                migrator_role=None,
                app_role=role,
                initialize=identity,
                target=target,
                no_backup=True,
            )
            assert code == migrate.EXIT_OK
            grant(conn)

    def make_pool(*, root_key=ROOT_KEY, expected_class="test", settings=settings, **options):
        options.setdefault("timeout", 2.0)
        options.setdefault("reconnect_timeout", 3.0)
        options.setdefault("max_size", 3)
        options.setdefault("migrations_dir", migrations_dir)
        pool = LocalPool(
            settings,
            root_key=root_key,
            expected_class=expected_class,
            application_name="phi-test-pool",
            **options,
        )
        pools.append(pool)
        return pool

    yield type(
        "AppDb",
        (),
        {
            "database": postgres_database,
            "server": postgres_server,
            "role": role,
            "settings": settings,
            "migrations_dir": migrations_dir,
            "grant": staticmethod(grant),
            "run_migrations": staticmethod(run_migrations),
            "make_pool": staticmethod(make_pool),
        },
    )
    for pool in pools:
        with contextlib.suppress(Exception):
            pool.close()
    with postgres_database.connect(autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,)
        )
        conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


# --------------------------------------------------------------------------- configuration


@pytest.fixture
def initialised_home(tmp_path, monkeypatch):
    """A profile whose storage/ was written by STORAGE-01's own `init`."""
    monkeypatch.syspath_prepend(str(CHECKOUT))
    tool = importlib.import_module("scripts.local_storage")
    home = tmp_path / "profile"
    home.mkdir()
    tool.initialise(home, pg_port=5543, qdrant_port=6443)
    (home / "store-key").write_bytes(ROOT_KEY)
    return home


def test_config_reads_what_init_writes(initialised_home):
    config = load_storage_config(initialised_home)
    storage = initialised_home / "storage"
    assert config.data_class == "real"
    assert (config.host, config.port, config.database) == ("127.0.0.1", 5543, "phi_local")
    assert config.app_role == "phi_app" and config.migrator_role == "phi_migrator"
    assert config.app_password_file == storage / "secrets" / "app-password"
    assert config.qdrant_url == "http://127.0.0.1:6443"
    app = config.postgres("app")
    migrator = config.postgres("migrator")
    assert app.role == "phi_app" and migrator.role == "phi_migrator"
    assert app.password == (storage / "secrets" / "app-password").read_text().strip()
    assert app.password not in repr(app) and app.password not in repr(config)
    assert load_root_key(initialised_home) == ROOT_KEY


def test_connection_kwargs_require_scram_and_session_settings(initialised_home):
    kwargs = load_storage_config(initialised_home).postgres().connection_kwargs("phi-dashboard")
    assert kwargs["require_auth"] == "scram-sha-256"
    assert kwargs["sslmode"] == "disable" and kwargs["gssencmode"] == "disable"
    assert kwargs["application_name"] == "phi-dashboard"
    assert "-c timezone=UTC" in kwargs["options"]
    assert "-c statement_timeout=5000" in kwargs["options"]
    assert "-c lock_timeout=5000" in kwargs["options"]
    assert "-c idle_in_transaction_session_timeout=60000" in kwargs["options"]


def _rewrite(home: Path, change) -> None:
    path = home / "storage" / "storage.json"
    settings = json.loads(path.read_text())
    change(settings)
    path.write_text(json.dumps(settings))


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.update(version=2),
        lambda s: s.update(version=True),
        lambda s: s.update(data_class="prod"),
        lambda s: s["postgres"].update(host="192.0.2.1"),
        lambda s: s["postgres"].update(port="5442"),
        lambda s: s["postgres"].update(port=70000),
        lambda s: s["postgres"].update(database="phi local; drop"),
        lambda s: s["postgres"].update(app_password_file="../../store-key"),
        lambda s: s["postgres"].update(app_password_file="C:/Windows/win.ini"),
        lambda s: s["postgres"].update(app_password_file="/etc/passwd"),
        lambda s: s["qdrant"].update(url="http://192.0.2.1:6333"),
        lambda s: s["qdrant"].update(url="https://127.0.0.1:6333"),
        lambda s: s.pop("backup"),
    ],
)
def test_config_refuses_bad_settings(initialised_home, change):
    _rewrite(initialised_home, change)
    with pytest.raises(StorageConfigError):
        load_storage_config(initialised_home)


def test_config_errors_name_no_secret(initialised_home):
    secret = (initialised_home / "storage" / "secrets" / "app-password").read_text()
    (initialised_home / "storage" / "secrets" / "app-password").write_text(secret + " tail")
    with pytest.raises(StorageConfigError) as caught:
        load_storage_config(initialised_home).postgres()
    assert secret.strip() not in str(caught.value)


def test_missing_settings_point_at_init(tmp_path):
    with pytest.raises(StorageConfigError, match="local_storage init"):
        load_storage_config(tmp_path)


def test_root_key_must_be_32_bytes(tmp_path):
    (tmp_path / "store-key").write_bytes(b"short")
    with pytest.raises(StorageConfigError):
        load_root_key(tmp_path)


def test_key_derivation_follows_the_existing_pattern():
    from hmac import digest

    assert KEY_PURPOSES >= {"upload spool v1", "pg key check v1"}
    assert derive_key(ROOT_KEY, "pg key check v1") == digest(ROOT_KEY, b"pg key check v1", "sha256")
    assert len({derive_key(ROOT_KEY, purpose) for purpose in KEY_PURPOSES}) == len(KEY_PURPOSES)
    with pytest.raises(ValueError):
        derive_key(ROOT_KEY, "encryption")  # the SQLite store's label is not reusable here
    with pytest.raises(ValueError):
        derive_key(b"short", "pg key check v1")


# --------------------------------------------------------------------------- key check


def test_key_check_binds_key_and_instance():
    instance = uuid.uuid4()
    value = make_key_check(ROOT_KEY, instance)
    assert KEY_CHECK_MARKER not in value
    assert key_check_matches(ROOT_KEY, instance, value)
    assert not key_check_matches(OTHER_KEY, instance, value)
    assert not key_check_matches(ROOT_KEY, uuid.uuid4(), value)
    assert not key_check_matches(ROOT_KEY, instance, value[:-1])
    assert not key_check_matches(ROOT_KEY, instance, b"")


def test_key_check_matches_the_migration_runner():
    """STORAGE-03 writes the identity row; both sides must agree on the format."""
    migrate = pytest.importorskip("api.localdb.migrate")
    instance = uuid.uuid4()
    assert key_check_matches(ROOT_KEY, instance, migrate.make_key_check(ROOT_KEY, instance))
    assert migrate.key_check_matches(ROOT_KEY, instance, make_key_check(ROOT_KEY, instance))
    assert migrate.ADVISORY_LOCK_KEY not in WRITE_LOCK_KEYS.values()


# --------------------------------------------------------------------------- L4 without a database


class FakeServer:
    """Speaks just enough of the PostgreSQL protocol to ask for a chosen authentication."""

    def __init__(self, auth_code: int):
        self.auth_code = auth_code
        self.received = b""
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._listener.settimeout(10)
        try:
            client, _ = self._listener.accept()
        except OSError:
            return
        with client:
            client.settimeout(3)
            try:
                length = struct.unpack(">I", self._read(client, 4))[0]
                self._read(client, length - 4)  # startup packet
                body = struct.pack(">I", self.auth_code)
                if self.auth_code == 5:  # MD5 also carries a salt
                    body += b"salt"
                client.sendall(b"R" + struct.pack(">I", 4 + len(body)) + body)
                while chunk := client.recv(4096):
                    self.received += chunk
            except OSError:
                pass

    @staticmethod
    def _read(client, size) -> bytes:
        data = b""
        while len(data) < size:
            chunk = client.recv(size - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def close(self):
        self._listener.close()
        self._thread.join(5)


@pytest.mark.parametrize("auth_code", [0, 3, 5], ids=["trust", "cleartext", "md5"])
def test_require_auth_never_sends_the_password_to_a_squatter(auth_code):
    password = "synthetic-" + secrets.token_hex(8)
    server = FakeServer(auth_code)
    settings = PostgresSettings("127.0.0.1", server.port, "phi_local", "phi_app", password)
    try:
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(**settings.connection_kwargs("phi-test"))
    finally:
        server.close()
    assert password.encode() not in server.received


def test_the_squatter_check_would_see_a_cleartext_password():
    """Control: without require_auth libpq hands the password over, so the test above can fail."""
    password = "synthetic-" + secrets.token_hex(8)
    server = FakeServer(3)
    kwargs = PostgresSettings(
        "127.0.0.1", server.port, "phi_local", "phi_app", password
    ).connection_kwargs("phi-test")
    del kwargs["require_auth"]
    try:
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(**kwargs)
    finally:
        server.close()
    assert password.encode() in server.received


def test_pool_opens_immediately_without_a_database():
    settings = PostgresSettings("127.0.0.1", free_port(), "phi_test_none", "phi_app", "x")
    pool = LocalPool(
        settings,
        root_key=ROOT_KEY,
        expected_class="test",
        application_name="phi-test-pool",
        timeout=0.5,
    )
    started = time.monotonic()
    pool.open()
    try:
        assert time.monotonic() - started < 1.0
        with pytest.raises(LocalStorageUnavailable) as caught, pool.connection():
            pass
        assert caught.value.reason == STARTING
        assert caught.value.__cause__ is None and caught.value.__suppress_context__
        assert pool.reason == STARTING
    finally:
        pool.close()


# --------------------------------------------------------------------------- store contracts


@pytest.mark.parametrize("store", sorted(STORE_CONTRACTS))
def test_sqlite_stores_satisfy_the_contracts(store):
    """Every protocol parameter exists on the SQLite store with the same kind and default-ness;
    extra parameters there must be optional. STORAGE-06/07/08 add their PostgreSQL classes."""
    from api.journal import JournalStore
    from api.medicines import MedicineStore
    from api.personal_clinical import ClinicalStore
    from api.personal_profile import ProfileStore
    from api.planning_store import PlanningStore
    from api.sync_store import SyncStore

    implementation = {
        "sync": SyncStore,
        "clinical": ClinicalStore,
        "profile": ProfileStore,
        "planning": PlanningStore,
        "medicine": MedicineStore,
        "journal": JournalStore,
    }[store]
    contract = STORE_CONTRACTS[store]
    for name, member in vars(contract).items():
        if name.startswith("_") or not callable(member):
            continue
        assert hasattr(implementation, name), f"{implementation.__name__}.{name} is missing"
        wanted = inspect.signature(member).parameters
        actual = inspect.signature(getattr(implementation, name)).parameters
        for parameter in wanted.values():
            assert parameter.name in actual, f"{name}: no parameter {parameter.name}"
            other = actual[parameter.name]
            assert other.kind == parameter.kind, f"{name}.{parameter.name}: kind differs"
            has_default = parameter.default is not inspect.Parameter.empty
            assert (other.default is not inspect.Parameter.empty) == has_default, (
                f"{name}.{parameter.name}: default differs"
            )
        for extra in set(actual) - set(wanted):
            assert actual[extra].default is not inspect.Parameter.empty, (
                f"{name}.{extra} is not in the contract and has no default"
            )


# --------------------------------------------------------------------------- identity (database)


def test_verifier_refuses_a_missing_migrations_directory(tmp_path):
    with pytest.raises(ValueError):
        IdentityVerifier(ROOT_KEY, "test", tmp_path / "absent")


@postgres
def test_no_schema_is_schema_behind(app_db):
    with app_db.database.connect(autocommit=True) as conn:
        with pytest.raises(LocalStorageUnavailable) as caught:
            read_identity(conn, ROOT_KEY, "test")
        assert caught.value.reason == SCHEMA_BEHIND
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    assert refused(app_db.make_pool().open()) == SCHEMA_BEHIND


@postgres
def test_schema_without_tables_is_schema_behind_even_without_usage(app_db):
    """The role has no USAGE on ``health``; the catalogue lookup still works (no 42501)."""
    with app_db.database.connect(autocommit=True) as conn:
        conn.execute("CREATE SCHEMA health")
    with (
        psycopg.connect(**app_db.settings.connection_kwargs("phi-test")) as conn,
        pytest.raises(LocalStorageUnavailable) as caught,
    ):
        read_identity(conn, ROOT_KEY, "test")
    assert caught.value.reason == SCHEMA_BEHIND
    assert refused(app_db.make_pool().open()) == SCHEMA_BEHIND


@postgres
def test_empty_identity_table_with_nothing_applied_is_schema_behind(app_db):
    with app_db.database.connect(autocommit=True) as conn:
        conn.execute(IDENTITY_DDL)
        app_db.grant(conn)
    assert refused(app_db.make_pool().open()) == SCHEMA_BEHIND
    assert identity_rows(app_db.database) == 0


@postgres
def test_pending_migration_is_schema_behind(app_db):
    app_db.run_migrations(target=1)
    assert refused(app_db.make_pool().open()) == SCHEMA_BEHIND


@postgres
def test_drift_is_schema_behind(app_db):
    app_db.run_migrations()
    probe = app_db.migrations_dir / "0002_probe.sql"
    probe.write_text(PROBE_DDL + "-- edited after it was applied\n", encoding="utf-8")
    assert refused(app_db.make_pool().open()) == SCHEMA_BEHIND


@postgres
def test_migrated_without_identity_row_is_wrong_database_and_is_never_created(app_db):
    app_db.run_migrations()
    with app_db.database.connect(autocommit=True) as conn:
        conn.execute("DELETE FROM health.local_store_identity")
        with pytest.raises(LocalStorageUnavailable) as caught:
            read_identity(conn, ROOT_KEY, "test")
    assert caught.value.reason == WRONG_DATABASE
    assert refused(app_db.make_pool().open()) == WRONG_DATABASE
    assert identity_rows(app_db.database) == 0


@postgres
def test_data_class_must_match(app_db):
    app_db.run_migrations(data_class="test")
    with (
        app_db.database.connect(autocommit=True) as conn,
        pytest.raises(LocalStorageUnavailable) as caught,
    ):
        read_identity(conn, ROOT_KEY, "real")
    assert caught.value.reason == WRONG_DATABASE
    pool = app_db.make_pool(expected_class="real").open()
    with pytest.raises(LocalStorageUnavailable) as caught, pool.connection():
        pass
    assert caught.value.reason == WRONG_DATABASE
    assert caught.value.public_body() == {
        "detail": "Local storage unavailable",
        "storage": "wrong_database",
    }


@postgres
def test_other_store_key_is_key_mismatch(app_db):
    app_db.run_migrations(root_key=OTHER_KEY)
    pool = app_db.make_pool().open()
    assert refused(pool) == KEY_MISMATCH
    assert pool.reason == KEY_MISMATCH


@postgres
def test_verified_pool_reports_its_identity(app_db):
    app_db.run_migrations()
    pool = app_db.make_pool().open()
    with pool.connection() as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
        assert conn.autocommit
    assert pool.reason is None
    assert pool.identity.instance_id == stored_instance(app_db.database)
    assert pool.identity.data_class == "test"


@postgres
def test_pool_connections_authenticate_with_scram(app_db):
    app_db.run_migrations()
    with app_db.database.connect(autocommit=True) as conn:
        method = conn.execute(
            "SELECT rolpassword LIKE 'SCRAM-SHA-256$%%' FROM pg_authid WHERE rolname = %s",
            (app_db.role,),
        ).fetchone()[0]
    assert method
    pool = app_db.make_pool().open()
    with pool.connection() as conn:
        assert conn.pgconn.used_password
        assert conn.info.parameter_status("application_name") == "phi-test-pool"


@postgres
def test_every_new_connection_is_verified_and_the_instance_is_pinned(app_db):
    app_db.run_migrations()
    pool = app_db.make_pool().open()
    with pool.connection():
        pass
    # The database is replaced underneath the process: valid key, different instance.
    with app_db.database.connect(autocommit=True) as conn:
        write_identity(conn)
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s",
            (app_db.role,),
        )
    assert refused(pool) == WRONG_DATABASE


@postgres
def test_verifier_reads_only(app_db):
    app_db.run_migrations()
    verifier = IdentityVerifier(ROOT_KEY, "test", app_db.migrations_dir)
    with app_db.database.connect(autocommit=True) as conn:
        query = "SELECT xmin::text, count(*) OVER () FROM health.local_store_identity"
        before = conn.execute(query).fetchall()
        migrations_before = conn.execute("SELECT count(*) FROM health.schema_migrations").fetchone()
    with psycopg.connect(**app_db.settings.connection_kwargs("phi-test"), autocommit=True) as conn:
        verifier(conn)
        verifier(conn)
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with app_db.database.connect(autocommit=True) as conn:
        assert conn.execute(query).fetchall() == before
        assert (
            conn.execute("SELECT count(*) FROM health.schema_migrations").fetchone()
            == migrations_before
        )


# --------------------------------------------------------------------------- recovery (database)


@postgres
def test_pool_opens_without_the_database_and_recovers_on_its_own(app_db):
    app_db.run_migrations()
    port = free_port()
    forwarder = Forwarder(port, (app_db.server.host, app_db.server.port))
    settings = PostgresSettings(
        "127.0.0.1", port, app_db.database.name, app_db.role, app_db.settings.password
    )
    pool = app_db.make_pool(settings=settings, timeout=1.0, reconnect_timeout=2.0)
    started = time.monotonic()
    pool.open()
    assert time.monotonic() - started < 1.0
    try:
        with pytest.raises(LocalStorageUnavailable) as caught, pool.connection():
            pass
        assert caught.value.reason == STARTING
        # Let every reconnection round give up at least once before the database appears.
        time.sleep(3.0)

        forwarder.start()

        def usable():
            with pool.connection() as conn:
                return conn.execute("SELECT 1").fetchone() == (1,)

        wait_until(usable)
        assert pool.reason is None

        # The database goes away and comes back (a container restart).
        forwarder.stop()
        with pytest.raises(LocalStorageUnavailable) as caught, pool.connection():
            pass
        assert caught.value.reason == STARTING
        forwarder.start()
        wait_until(usable)
    finally:
        forwarder.stop()


# --------------------------------------------------------------------------- transactions (database)


@pytest.fixture
def ready_pool(app_db):
    app_db.run_migrations()
    return app_db.make_pool().open()


@postgres
def test_read_transaction_settings(ready_pool):
    with ready_pool.transaction() as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SHOW transaction_isolation").fetchone() == ("read committed",)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert conn.execute("SHOW TimeZone").fetchone() == ("UTC",)
        assert conn.execute("SHOW lock_timeout").fetchone() == ("5s",)
        assert conn.execute("SHOW idle_in_transaction_session_timeout").fetchone() == ("1min",)
    with ready_pool.transaction(snapshot=True) as conn:
        assert conn.execute("SHOW transaction_isolation").fetchone() == ("repeatable read",)
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
    with pytest.raises(StorageFailure) as caught, ready_pool.transaction() as conn:
        conn.execute("INSERT INTO health.canary_probe VALUES (1, 'x', 'y')")
    assert caught.value.sqlstate == "25006"


@postgres
def test_write_transaction_takes_the_store_lock_and_longer_timeout(ready_pool):
    with ready_pool.transaction(write=True, lock="clinical") as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("off",)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("30s",)
        held = conn.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        ).fetchone()[0]
        assert held == 1
        conn.execute("INSERT INTO health.canary_probe VALUES (1, 'ok', 'a')")
    # Committed, and the connection went back to the pool with no leftover settings.
    with ready_pool.connection() as conn:
        assert conn.read_only is None and conn.isolation_level is None
        assert conn.execute("SELECT count(*) FROM health.canary_probe").fetchone() == (1,)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
    with pytest.raises(ValueError), ready_pool.transaction(lock="sync"):
        pass
    with pytest.raises(ValueError), ready_pool.transaction(write=True, lock="other"):
        pass


@postgres
def test_writers_of_one_store_are_serialised(ready_pool):
    entered = threading.Event()
    release = threading.Event()
    order = []

    def first():
        with ready_pool.transaction(write=True, lock="sync"):
            order.append("first-in")
            entered.set()
            release.wait(10)
            order.append("first-out")

    thread = threading.Thread(target=first)
    thread.start()
    assert entered.wait(10)

    def second_writer():
        with ready_pool.transaction(write=True, lock="sync"):
            order.append("second-in")

    second = threading.Thread(target=second_writer)
    second.start()
    time.sleep(0.5)
    assert order == ["first-in"]
    release.set()
    thread.join(10)
    second.join(10)
    assert order == ["first-in", "first-out", "second-in"]


@postgres
@pytest.mark.parametrize(
    ("statement", "sqlstate", "constraint"),
    [
        (
            f"INSERT INTO health.canary_probe VALUES (1, '{CANARY}', 'a')",
            "23514",
            "canary_probe_label_short",
        ),
        (
            f"INSERT INTO health.canary_probe VALUES (1, 'a', '{CANARY}'), (2, 'b', '{CANARY}')",
            "23505",
            "canary_probe_code_key",
        ),
    ],
    ids=["check", "unique"],
)
def test_constraint_errors_carry_sqlstate_and_constraint_only(
    ready_pool, statement, sqlstate, constraint, caplog, capsys
):
    caplog.set_level(logging.DEBUG)
    with (
        pytest.raises(StorageRejected) as caught,
        ready_pool.transaction(write=True, lock="sync") as conn,
    ):
        conn.execute(statement)
    error = caught.value
    assert (error.sqlstate, error.constraint) == (sqlstate, constraint)
    assert error.__cause__ is None and error.__suppress_context__
    rendered = "".join(traceback.format_exception(error))
    for text in (
        str(error),
        repr(error),
        rendered,
        json.dumps(error.public_body()),
        caplog.text,
        *capsys.readouterr(),
    ):
        assert CANARY not in text
    assert error.public_body() == {
        "detail": "Local storage rejected the data",
        "sqlstate": sqlstate,
    }
    # The failed transaction rolled back and the pool is still usable.
    with ready_pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM health.canary_probe").fetchone() == (0,)


@postgres
def test_nul_in_text_is_rejected_before_the_server(ready_pool):
    with pytest.raises(StorageRejected), ready_pool.transaction(write=True) as conn:
        conn.execute("INSERT INTO health.canary_probe VALUES (1, %s, 'a')", ("a\x00b",))


@postgres
def test_missing_table_is_schema_behind(ready_pool):
    with pytest.raises(LocalStorageUnavailable) as caught, ready_pool.transaction() as conn:
        conn.execute("SELECT * FROM health.not_yet_migrated")
    assert caught.value.reason == SCHEMA_BEHIND


@postgres
def test_from_profile_uses_storage_json_and_its_data_class(app_db, tmp_path):
    if app_db.server.host not in config_module.LOOPBACK_HOSTS:
        pytest.skip("storage.json accepts loopback hosts only")
    home = tmp_path / "profile"
    (home / "storage" / "secrets").mkdir(parents=True)
    (home / "store-key").write_bytes(ROOT_KEY)
    (home / "storage" / "secrets" / "app-password").write_text(app_db.settings.password)
    (home / "storage" / "secrets" / "migrator-password").write_text("unused-synthetic")
    (home / "storage" / "storage.json").write_text(
        json.dumps(
            {
                "version": 1,
                "data_class": "test",
                "postgres": {
                    "host": app_db.server.host,
                    "port": app_db.server.port,
                    "database": app_db.database.name,
                    "migrator_role": "phi_migrator",
                    "migrator_password_file": "secrets/migrator-password",
                    "app_role": app_db.role,
                    "app_password_file": "secrets/app-password",
                },
                "qdrant": {
                    "url": "http://127.0.0.1:6443",
                    "api_key_file": "secrets/qdrant-api-key",
                    "read_key_file": "secrets/qdrant-read-key",
                },
                "backup": {"root": str(tmp_path / "backups"), "key_file": "secrets/backup-key"},
            }
        )
    )
    app_db.run_migrations()
    pool = LocalPool.from_profile(
        home,
        application_name="phi-test-pool",
        timeout=2.0,
        migrations_dir=app_db.migrations_dir,
    )
    try:
        pool.open()
        with pool.connection():
            pass
        assert pool.identity.instance_id == stored_instance(app_db.database)
    finally:
        pool.close()
