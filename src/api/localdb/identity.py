"""The database identity row and the key check (LOCAL_STORAGE.md 2.1, 1.5, 9.1 L3 and L4).

``health.local_store_identity`` holds one row: ``instance_id``, ``data_class`` and ``key_check``.
The row is written once by ``migrate apply --initialize-class ...`` and only read here: the
applications never create it.

Start-up verification of each new connection (:class:`IdentityVerifier`) runs
``migrate.verify`` first and maps its result, then checks the key:

=====================================================  ===================  ==================
Database                                               ``migrate.verify``   Reason
=====================================================  ===================  ==================
No ``health`` schema, a schema without the tables, or  2 (pending)          ``schema_behind``
an empty identity table with nothing applied
Migrations pending                                     2                    ``schema_behind``
Drift, gap or invalid migration files                  3                    ``schema_behind``
Migrated but no identity row, or another data class    4 (refused)          ``wrong_database``
At head, but ``key_check`` fails for ``store-key``     0                    ``key_mismatch``
At head, a different instance than first seen          0                    ``wrong_database``
=====================================================  ===================  ==================

Table existence is read from ``pg_catalog``, which needs no privilege on schema ``health``
(``to_regclass`` would raise ``InsufficientPrivilege`` for a role without ``USAGE``).

``key_check`` is ``nonce (12 bytes) || AES-256-GCM(marker)`` with the key derived from
``store-key`` under the purpose ``pg key check v1`` and the associated data
``instance_id.bytes``. A server that is not ours cannot produce it without the owner's key, which
is what makes the check useful against a program squatting on the port (L4).
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import DATA_CLASSES, derive_key
from .contracts import (
    KEY_MISMATCH,
    SCHEMA_BEHIND,
    WRONG_DATABASE,
    LocalStorageUnavailable,
    map_error,
)

KEY_CHECK_PURPOSE = "pg key check v1"
# migrate.py writes the row with make_key_check below, so both sides share this format.
KEY_CHECK_MARKER = b"phi local store key check v1"
_NONCE_BYTES = 12

IDENTITY_QUERY = (
    "SELECT instance_id, data_class, key_check FROM health.local_store_identity WHERE singleton"
)
IDENTITY_TABLE_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c"
    " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname = 'health' AND c.relname = 'local_store_identity'"
    " AND c.relkind IN ('r', 'p'))"
)

# migrate.verify exit codes (STORAGE-03) and the reason each one reports.
_VERIFY_REASONS = {2: SCHEMA_BEHIND, 3: SCHEMA_BEHIND, 4: WRONG_DATABASE}


@dataclass(frozen=True)
class Identity:
    instance_id: UUID
    data_class: str


def make_key_check(root_key: bytes, instance_id: UUID) -> bytes:
    """Build the ``key_check`` value for a new identity row (used by the migration runner)."""
    nonce = secrets.token_bytes(_NONCE_BYTES)
    cipher = AESGCM(derive_key(root_key, KEY_CHECK_PURPOSE))
    return nonce + cipher.encrypt(nonce, KEY_CHECK_MARKER, instance_id.bytes)


def key_check_matches(root_key: bytes, instance_id: UUID, key_check: bytes) -> bool:
    if not isinstance(key_check, bytes | bytearray | memoryview):
        return False
    value = bytes(key_check)
    if len(value) <= _NONCE_BYTES:
        return False
    cipher = AESGCM(derive_key(root_key, KEY_CHECK_PURPOSE))
    try:
        marker = cipher.decrypt(value[:_NONCE_BYTES], value[_NONCE_BYTES:], instance_id.bytes)
    except InvalidTag:
        return False
    return secrets.compare_digest(marker, KEY_CHECK_MARKER)


def read_identity(connection, root_key: bytes, expected_class: str) -> Identity:
    """Read and check the identity row on an open connection. Never writes.

    Raises :class:`LocalStorageUnavailable` with ``schema_behind`` (no ``health`` schema or no
    identity table, found through ``pg_catalog``), ``wrong_database`` (no row, more than one
    row, or another ``data_class``) or ``key_mismatch`` (``key_check`` does not decrypt).
    On its own it cannot tell an empty identity table on an unmigrated database from a migrated
    one without a row; :class:`IdentityVerifier` asks ``migrate.verify`` first for that.
    Leaves the connection idle: the read runs in its own transaction.
    """
    if expected_class not in DATA_CLASSES:
        raise ValueError(f"unknown data class {expected_class!r}")
    import psycopg

    try:
        with connection.transaction():
            present = connection.execute(IDENTITY_TABLE_QUERY).fetchone()[0]
            rows = connection.execute(IDENTITY_QUERY).fetchall() if present else None
    except psycopg.Error as error:
        raise map_error(error) from None
    if rows is None:
        raise LocalStorageUnavailable(SCHEMA_BEHIND)
    if len(rows) != 1:
        raise LocalStorageUnavailable(WRONG_DATABASE)
    instance_id, data_class, key_check = rows[0]
    if not isinstance(instance_id, UUID) or data_class != expected_class:
        raise LocalStorageUnavailable(WRONG_DATABASE)
    if not key_check_matches(root_key, instance_id, key_check):
        raise LocalStorageUnavailable(KEY_MISMATCH)
    return Identity(instance_id=instance_id, data_class=data_class)


def verify_schema(connection, expected_class: str, migrations_dir: Path) -> None:
    """Run ``migrate.verify`` (read-only) and raise its outcome as a storage reason."""
    import psycopg

    from . import migrate  # imported here: migrate imports this module at load time

    try:
        code = migrate.verify(connection, migrations_dir, expect_class=expected_class)
    except psycopg.Error as error:
        raise map_error(error) from None
    if code != migrate.EXIT_OK:
        raise LocalStorageUnavailable(_VERIFY_REASONS.get(code, SCHEMA_BEHIND))


class IdentityVerifier:
    """Checks every new connection: schema at head, identity row, key, and pinned instance.

    ``migrations_dir`` is the directory ``migrate.verify`` compares the database with; by
    default the checkout's ``src/api/localdb/migrations``. The first successful check pins
    ``instance_id``. A later connection to a different instance,
    even one with a valid key check for the same key, is ``wrong_database``: the database was
    replaced underneath a running process, which should be restarted deliberately.
    """

    def __init__(
        self, root_key: bytes, expected_class: str, migrations_dir: Path | str | None = None
    ):
        if expected_class not in DATA_CLASSES:
            raise ValueError(f"unknown data class {expected_class!r}")
        derive_key(root_key, KEY_CHECK_PURPOSE)  # validates the key length up front
        if migrations_dir is None:
            from . import migrate

            migrations_dir = migrate.MIGRATIONS_DIR
        migrations_dir = Path(migrations_dir)
        if not migrations_dir.is_dir():
            # A broken checkout, not a database problem: refuse rather than report a reason.
            raise ValueError("the migrations directory does not exist")
        self._root_key = root_key
        self._expected_class = expected_class
        self._migrations_dir = migrations_dir
        self._instance_id: UUID | None = None
        self._lock = threading.Lock()

    @property
    def instance_id(self) -> UUID | None:
        return self._instance_id

    def __call__(self, connection) -> Identity:
        verify_schema(connection, self._expected_class, self._migrations_dir)
        identity = read_identity(connection, self._root_key, self._expected_class)
        with self._lock:
            if self._instance_id is None:
                self._instance_id = identity.instance_id
            elif identity.instance_id != self._instance_id:
                raise LocalStorageUnavailable(WRONG_DATABASE)
        return identity

    def __repr__(self) -> str:
        return f"IdentityVerifier(expected_class={self._expected_class!r})"
