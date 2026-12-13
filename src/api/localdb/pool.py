"""One PostgreSQL connection pool per process, with typed errors (LOCAL_STORAGE.md 1.4, 4.3).

* Opening the pool never blocks and needs no database: ``open()`` returns at once and the pool
  connects in the background. When it cannot connect for ``reconnect_timeout`` seconds it starts
  a new round of attempts, so it recovers on its own whenever the database appears.
* Every new connection authenticates with ``require_auth=scram-sha-256`` and is then checked by
  :class:`~api.localdb.identity.IdentityVerifier` before any caller can use it (1.5, 9.1 L4):
  ``migrate.verify`` against ``migrations_dir`` (pending, drift or an unmigrated database is
  ``schema_behind``; no identity row or another class is ``wrong_database``), then
  ``key_check`` (``key_mismatch``) and the pinned instance. A connection that fails a check is
  discarded and the reason is remembered for the 503 body.
* Checked-out connections are tested on every checkout, so a database restart costs one retry
  rather than a failed request.
* Any ``psycopg.Error`` that leaves :meth:`LocalPool.connection` or
  :meth:`LocalPool.transaction` becomes a :mod:`~api.localdb.contracts` error carrying the
  SQLSTATE and constraint name only, raised ``from None`` (9.1 M1).
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from typing import Self

import psycopg
from psycopg import IsolationLevel
from psycopg_pool import ConnectionPool, PoolTimeout

from .config import (
    WRITE_STATEMENT_TIMEOUT_MS,
    PostgresSettings,
    load_root_key,
    load_storage_config,
)
from .contracts import (
    STARTING,
    LocalStorageError,
    LocalStorageUnavailable,
    map_error,
)
from .identity import Identity, IdentityVerifier

CHECKOUT_TIMEOUT_SECONDS = 5.0
#: After this long without a successful connection the pool starts a fresh round of attempts
#: (the back-off restarts at one second), so it never gives up.
RECONNECT_TIMEOUT_SECONDS = 30.0
#: The dashboard: 6 for the routes, plus 3 for Ask me (ASKME-13 M4): each of its at most 2
#: turns in flight (`askme.turn.MAX_IN_FLIGHT`) holds one pooled connection for its turn lock
#: for up to 150 seconds, and one more so a turn's own short transactions never wait behind
#: route traffic. Ask me's process lock is held on a :meth:`LocalPool.dedicated` connection,
#: outside the pool. A unit test keeps this in step with `MAX_IN_FLIGHT`.
DASHBOARD_ROUTES = 6
ASKME_HEADROOM = 3
DASHBOARD_SIZE = (1, DASHBOARD_ROUTES + ASKME_HEADROOM)
RECEIVER_SIZE = (1, 3)


def _lock_key(name: str) -> int:
    return int.from_bytes(sha256(name.encode("ascii")).digest()[:8], "big", signed=True)


#: ``pg_advisory_xact_lock`` keys that serialise each store's write methods (section 4.3).
WRITE_LOCK_KEYS = {
    store: _lock_key(f"phi.localdb.write.{store}") for store in ("sync", "clinical", "profile")
}


class LocalPool:
    """A lazily connecting, self-verifying pool for one role and one database."""

    def __init__(
        self,
        settings: PostgresSettings,
        *,
        root_key: bytes,
        expected_class: str,
        application_name: str,
        min_size: int = DASHBOARD_SIZE[0],
        max_size: int = DASHBOARD_SIZE[1],
        timeout: float = CHECKOUT_TIMEOUT_SECONDS,
        reconnect_timeout: float = RECONNECT_TIMEOUT_SECONDS,
        migrations_dir: Path | str | None = None,
    ):
        self._verifier = IdentityVerifier(root_key, expected_class, migrations_dir)
        self._kwargs = settings.connection_kwargs(application_name)
        self._state_lock = threading.Lock()
        self._reason: str | None = STARTING
        self._identity: Identity | None = None
        self._closed = False
        self._pool = ConnectionPool(
            kwargs=self._kwargs,
            connection_class=self._connection_class(),
            min_size=min_size,
            max_size=max_size,
            open=False,
            configure=self._configure,
            check=ConnectionPool.check_connection,
            reset=self._reset,
            name=application_name,
            timeout=timeout,
            reconnect_timeout=reconnect_timeout,
            reconnect_failed=self._reconnect_failed,
        )

    @classmethod
    def from_profile(
        cls,
        home: Path,
        *,
        application_name: str,
        role: str = "app",
        **options,
    ) -> LocalPool:
        """Build a pool from ``<home>/storage/storage.json`` and ``<home>/store-key``.

        The database must carry the ``data_class`` named in ``storage.json``.
        """
        config = load_storage_config(home)
        return cls(
            config.postgres(role),
            root_key=load_root_key(home),
            expected_class=config.data_class,
            application_name=application_name,
            **options,
        )

    # ----------------------------------------------------------------- lifecycle

    def open(self) -> LocalPool:
        """Start connecting in the background. Returns immediately, database or not."""
        self._pool.open(wait=False)
        return self

    def close(self, timeout: float = 5.0) -> None:
        self._closed = True
        self._pool.close(timeout=timeout)

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ----------------------------------------------------------------- state

    @property
    def reason(self) -> str | None:
        """``None`` once a verified connection was made, otherwise the reason code of 1.4."""
        with self._state_lock:
            return self._reason

    @property
    def identity(self) -> Identity | None:
        with self._state_lock:
            return self._identity

    def _note(self, reason: str | None, identity: Identity | None = None) -> None:
        with self._state_lock:
            self._reason = reason
            if identity is not None:
                self._identity = identity

    # ----------------------------------------------------------------- pool callbacks

    def _connection_class(self) -> type[psycopg.Connection]:
        pool = self

        class VerifiedConnection(psycopg.Connection):
            @classmethod
            def connect(cls, *args, **kwargs):
                try:
                    return super().connect(*args, **kwargs)
                except psycopg.Error as error:
                    # libpq's text names hosts and roles; replace it so the pool's log line
                    # holds the reason code only.
                    mapped = map_error(error)
                    reason = mapped.reason if isinstance(mapped, LocalStorageUnavailable) else None
                    pool._note(reason or STARTING)
                    raise mapped from None

        return VerifiedConnection

    def _configure(self, connection: psycopg.Connection) -> None:
        """Runs once on every new connection, before any caller can see it."""
        try:
            connection.autocommit = True
            identity = self._verifier(connection)
        except LocalStorageError as error:
            self._reject(connection, error)
            raise
        except psycopg.Error as error:
            mapped = map_error(error)
            self._reject(connection, mapped)
            raise mapped from None
        self._note(None, identity)

    def _reject(self, connection: psycopg.Connection, error: LocalStorageError) -> None:
        # The pool does not close a connection whose configure step failed; do it here.
        with suppress(Exception):
            connection.close()
        self._note(error.reason if isinstance(error, LocalStorageUnavailable) else STARTING)

    @staticmethod
    def _reset(connection: psycopg.Connection) -> None:
        # Leave no per-call transaction characteristics on a pooled connection.
        connection.read_only = None
        connection.isolation_level = None

    def _reconnect_failed(self, pool: ConnectionPool) -> None:
        if not self._closed:
            # Below min_size this schedules a new connection attempt with a fresh back-off.
            with suppress(Exception):
                pool.check()

    # ----------------------------------------------------------------- use

    def dedicated(self) -> psycopg.Connection:
        """A new autocommit connection outside the pool, verified as every pooled connection
        is (identity, schema, key, instance), for a session-level lock held for the life of
        the process (Ask me's process lock, ASKME-13 M4). It never counts against
        ``max_size``; the caller closes it. Errors leave as storage errors (``from None``)."""
        try:
            connection = psycopg.connect(**self._kwargs, autocommit=True)
        except psycopg.Error as error:
            raise map_error(error) from None
        try:
            self._verifier(connection)
        except LocalStorageError:
            with suppress(Exception):
                connection.close()
            raise
        except psycopg.Error as error:
            with suppress(Exception):
                connection.close()
            raise map_error(error) from None
        except BaseException:
            with suppress(Exception):
                connection.close()
            raise
        return connection

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[psycopg.Connection]:
        """Borrow a verified autocommit connection. Errors leave as storage errors."""
        try:
            with self._pool.connection(timeout=timeout) as connection:
                yield connection
        except PoolTimeout:
            raise LocalStorageUnavailable(self.reason or STARTING) from None
        except psycopg.Error as error:
            mapped = map_error(error)
            if isinstance(mapped, LocalStorageUnavailable):
                self._note(mapped.reason)
            raise mapped from None

    @contextmanager
    def transaction(
        self,
        *,
        write: bool = False,
        snapshot: bool = False,
        lock: str | None = None,
        timeout: float | None = None,
    ) -> Iterator[psycopg.Connection]:
        """One transaction per public store method (section 4.3).

        * Reads: ``READ ONLY``; with ``snapshot=True`` also ``REPEATABLE READ`` for one
          consistent view across several queries.
        * Writes: ``READ COMMITTED`` with a 30-second statement timeout. ``lock`` names the
          store (``sync``, ``clinical`` or ``profile``) whose advisory lock is taken first, which
          serialises that store's writers like SQLite's ``BEGIN IMMEDIATE``.
        """
        if lock is not None and (not write or lock not in WRITE_LOCK_KEYS):
            raise ValueError("lock needs write=True and one of: " + ", ".join(WRITE_LOCK_KEYS))
        if write and snapshot:
            raise ValueError("snapshot is for read transactions")
        with self.connection(timeout=timeout) as connection:
            connection.isolation_level = (
                IsolationLevel.REPEATABLE_READ if snapshot else IsolationLevel.READ_COMMITTED
            )
            connection.read_only = not write
            with connection.transaction():
                if write:
                    connection.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(WRITE_STATEMENT_TIMEOUT_MS),),
                    )
                if lock is not None:
                    connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK_KEYS[lock],))
                yield connection
