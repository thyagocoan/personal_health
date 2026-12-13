"""Read the companion's storage settings from the private profile (LOCAL_STORAGE.md 1.3, 9.2).

``scripts.local_storage init`` writes ``<profile>/storage/storage.json``::

    {version, data_class,
     postgres: {host, port, database, migrator_role, migrator_password_file,
                app_role, app_password_file},
     qdrant: {url, api_key_file, read_key_file},
     backup: {root, key_file}}

File paths in it are relative to ``storage/`` and must stay inside it. Nothing here opens a
connection, and no secret appears in a ``repr``, an error message or a log line.

Hosts. On the Windows host (``PHI_RUNTIME`` unset) PostgreSQL and Qdrant must be on a loopback
address. In the platform's containers (``PHI_RUNTIME=container``, CONTAINER_PLATFORM.md 4.11 M2
and 3.2 L6) the only accepted values are the code constants ``postgres``, port 5432 and
``http://qdrant:6333``; a service name is therefore accepted only there, and only for these
outbound connections (never for TrustedHost or Origin, ``api.platform.trust``).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from hmac import digest
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

STORAGE_DIR = "storage"
SETTINGS_FILE = "storage.json"
SETTINGS_VERSION = 1
DATA_CLASSES = frozenset({"real", "test"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
ROLES = ("app", "migrator")
#: Container mode (CONT-05): the platform image sets ``PHI_RUNTIME=container``.
RUNTIME_VARIABLE = "PHI_RUNTIME"
CONTAINER_POSTGRES_HOST = "postgres"
CONTAINER_POSTGRES_PORT = 5432
CONTAINER_QDRANT_URL = "http://qdrant:6333"

#: Purpose labels for keys derived from ``store-key`` (section 1.3). A new label means a new,
#: unrelated key, so no key is shared with the SQLite stores or between uses.
KEY_PURPOSES = frozenset(
    {
        "pg archive encryption v1",
        "pg archive identity v1",
        "pg clinical content v1",
        "pg clinical identity v1",
        "pg workout detail v1",
        "pg workout preference v1",
        "pg medicine v1",
        "pg journal v1",
        "pg planning v1",
        # NUTRITION_AND_CALENDAR.md 6.3 (L4): the one purpose deliberately shared across
        # backends. Calendar UIDs are HMACs under this key on SQLite and PostgreSQL alike, so a
        # backend switch does not duplicate calendar events.
        "calendar uid v1",
        "upload spool v1",
        "pg key check v1",
        # ASK_ME.md 7.2 (ASKME-01): sealed conversations, turns and settings; the derived owner
        # index; and the deletion ledger's MAC key (C10 condition a, security re-check item 2).
        "pg askme v1",
        "pg askme index v1",
        "askme ledger v1",
    }
)
ROOT_KEY_FILE = "store-key"
ROOT_KEY_BYTES = 32

CONNECT_TIMEOUT_SECONDS = 5
READ_STATEMENT_TIMEOUT_MS = 5_000
WRITE_STATEMENT_TIMEOUT_MS = 30_000
LOCK_TIMEOUT_MS = 5_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 60_000

_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_APPLICATION_NAME = re.compile(r"[a-z][a-z0-9_-]{0,47}")


class StorageConfigError(ValueError):
    """The storage settings are missing or invalid. The message is safe to print."""


def derive_key(root_key: bytes, purpose: str) -> bytes:
    """Derive a 32-byte key with the existing ``hmac.digest(root, purpose, "sha256")`` pattern."""
    if purpose not in KEY_PURPOSES:
        raise ValueError(f"unknown key purpose {purpose!r}")
    if not isinstance(root_key, bytes) or len(root_key) != ROOT_KEY_BYTES:
        raise ValueError("the root key must be 32 bytes")
    return digest(root_key, purpose.encode("ascii"), "sha256")


def load_root_key(home: Path) -> bytes:
    """Read ``<profile>/store-key``, the root of every derived key."""
    path = Path(home) / ROOT_KEY_FILE
    try:
        key = path.read_bytes()
    except OSError:
        raise StorageConfigError(f"Cannot read the store key at {path}.") from None
    if len(key) != ROOT_KEY_BYTES:
        raise StorageConfigError(f"The store key at {path} is not 32 bytes.")
    return key


@dataclass(frozen=True)
class PostgresSettings:
    """Where and as whom to connect. The password is not part of ``repr``."""

    host: str
    port: int
    database: str
    role: str
    password: str = field(repr=False)

    def connection_kwargs(self, application_name: str) -> dict[str, Any]:
        """Keyword arguments for ``psycopg.connect`` (section 4.3 and 9.1 L4).

        ``require_auth=scram-sha-256`` makes libpq refuse a server that asks for a cleartext or
        MD5 password, or skips authentication, so a program squatting on the port never
        receives the password. ``sslmode`` and ``gssencmode`` are off on loopback.
        """
        if not _APPLICATION_NAME.fullmatch(application_name):
            raise ValueError("application_name must be short lower-case text")
        options = " ".join(
            (
                "-c timezone=UTC",
                f"-c statement_timeout={READ_STATEMENT_TIMEOUT_MS}",
                f"-c lock_timeout={LOCK_TIMEOUT_MS}",
                f"-c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT_MS}",
            )
        )
        return {
            "host": self.host,
            "port": self.port,
            "dbname": self.database,
            "user": self.role,
            "password": self.password,
            "require_auth": "scram-sha-256",
            "sslmode": "disable",
            "gssencmode": "disable",
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": application_name,
            "options": options,
        }


@dataclass(frozen=True)
class StorageConfig:
    """The parsed ``storage.json``. Secrets stay in their files until asked for."""

    storage_dir: Path
    data_class: str
    host: str
    port: int
    database: str
    app_role: str
    app_password_file: Path
    migrator_role: str
    migrator_password_file: Path
    qdrant_url: str
    qdrant_api_key_file: Path
    qdrant_read_key_file: Path
    backup_root: Path
    backup_key_file: Path

    def postgres(self, role: str = "app") -> PostgresSettings:
        """Connection settings for ``app`` (stores, scripts) or ``migrator`` (runner, reset)."""
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        name, password_file = (
            (self.app_role, self.app_password_file)
            if role == "app"
            else (self.migrator_role, self.migrator_password_file)
        )
        return PostgresSettings(
            host=self.host,
            port=self.port,
            database=self.database,
            role=name,
            password=_read_password(password_file),
        )


def container_mode(environ: Mapping[str, str] | None = None) -> bool:
    """``PHI_RUNTIME=container``: the database and Qdrant hosts are the container constants."""
    environ = os.environ if environ is None else environ
    return (environ.get(RUNTIME_VARIABLE) or "").strip().lower() == "container"


def load_storage_config(home: Path, *, environ: Mapping[str, str] | None = None) -> StorageConfig:
    """Parse ``<home>/storage/storage.json``. Raises :class:`StorageConfigError`.

    ``environ`` (default ``os.environ``) decides host or container mode (module doc).
    """
    storage = Path(home) / STORAGE_DIR
    path = storage / SETTINGS_FILE
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise StorageConfigError(
            f"Local storage is not set up ({path} is missing). "
            "Run: python -m scripts.local_storage init"
        ) from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise StorageConfigError(f"Cannot read {path}.") from None
    try:
        return _parse(storage, settings, container=container_mode(environ))
    except StorageConfigError as error:
        raise StorageConfigError(f"{path}: {error}") from None


def _parse(storage: Path, settings: Any, *, container: bool = False) -> StorageConfig:
    if not isinstance(settings, dict):
        raise StorageConfigError("expected a JSON object")
    if settings.get("version") != SETTINGS_VERSION or isinstance(settings.get("version"), bool):
        raise StorageConfigError(f"unsupported settings version (expected {SETTINGS_VERSION})")
    data_class = settings.get("data_class")
    if data_class not in DATA_CLASSES:
        raise StorageConfigError("data_class must be 'real' or 'test'")
    postgres = _section(settings, "postgres")
    qdrant = _section(settings, "qdrant")
    backup = _section(settings, "backup")

    host = postgres.get("host")
    port = postgres.get("port")
    qdrant_url = qdrant.get("url")
    if container:
        # Constants only (M2): a tampered file cannot point a service elsewhere.
        if (
            host != CONTAINER_POSTGRES_HOST
            or type(port) is not int
            or (port != CONTAINER_POSTGRES_PORT)
        ):
            raise StorageConfigError(
                f"postgres must be {CONTAINER_POSTGRES_HOST}:{CONTAINER_POSTGRES_PORT} "
                "in container mode"
            )
        if qdrant_url != CONTAINER_QDRANT_URL:
            raise StorageConfigError(f"qdrant.url must be {CONTAINER_QDRANT_URL} in container mode")
    else:
        if host not in LOOPBACK_HOSTS:
            raise StorageConfigError("postgres.host must be a loopback address")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise StorageConfigError("postgres.port must be a TCP port number")
        parts = urlsplit(qdrant_url) if isinstance(qdrant_url, str) else None
        if parts is None or parts.scheme != "http" or parts.hostname not in LOOPBACK_HOSTS:
            raise StorageConfigError("qdrant.url must be an http:// URL on a loopback address")

    backup_root = backup.get("root")
    if not isinstance(backup_root, str) or not backup_root:
        raise StorageConfigError("backup.root must be a path")

    return StorageConfig(
        storage_dir=storage,
        data_class=data_class,
        host=host,
        port=port,
        database=_name(postgres, "database"),
        app_role=_name(postgres, "app_role"),
        app_password_file=_inside(storage, postgres, "app_password_file"),
        migrator_role=_name(postgres, "migrator_role"),
        migrator_password_file=_inside(storage, postgres, "migrator_password_file"),
        qdrant_url=qdrant_url,
        qdrant_api_key_file=_inside(storage, qdrant, "api_key_file"),
        qdrant_read_key_file=_inside(storage, qdrant, "read_key_file"),
        backup_root=Path(backup_root),
        backup_key_file=_inside(storage, backup, "key_file"),
    )


def _section(settings: dict, name: str) -> dict:
    value = settings.get(name)
    if not isinstance(value, dict):
        raise StorageConfigError(f"missing section {name!r}")
    return value


def _name(section: dict, key: str) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise StorageConfigError(f"{key} must be a lower-case PostgreSQL name")
    return value


def _inside(storage: Path, section: dict, key: str) -> Path:
    """A relative file path that cannot leave ``storage/``."""
    value = section.get(key)
    if not isinstance(value, str) or not value:
        raise StorageConfigError(f"{key} must be a relative path")
    for flavour in (PurePosixPath(value), PureWindowsPath(value)):
        if flavour.is_absolute() or flavour.drive or ".." in flavour.parts:
            raise StorageConfigError(f"{key} must be a relative path inside storage/")
    return storage.joinpath(*PureWindowsPath(value).parts)


def _read_password(path: Path) -> str:
    try:
        text = path.read_bytes().decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise StorageConfigError(f"Cannot read the credential file {path}.") from None
    if not text or any(character.isspace() or not character.isprintable() for character in text):
        raise StorageConfigError(f"The credential file {path} is empty or malformed.")
    return text
