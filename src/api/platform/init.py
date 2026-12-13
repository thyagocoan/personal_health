"""The one-shot ``init`` container: secrets, configuration, databases, backups, migrations (CONT-06).

Design: docs/architecture/CONTAINER_PLATFORM.md 5.1 steps 1 to 8, 2.4, 2.5, 4.2, 4.3 and 4.11;
ADR-021. Compose runs it on every ``up`` as UID 10005 with ``group_add: [10004]`` only::

    python -m api.platform.init                  # the whole run
    python -m api.platform.init --secrets-only   # steps 1 to 3 only (no database needed)

It is idempotent. Exit codes: **0** everything is in place (also with warnings, which the
``init`` heartbeat carries as reason codes), **3** refused (a fixed code on stdout; nothing that
was refused is half-written), **4** PostgreSQL or Qdrant did not answer within 5 minutes, **1** an
unexpected internal error. Every stdout line is one JSON object ``{"service": "init", "code":
..., "name"?: ..., "counts"?: {...}}``; no line holds a secret, a value, a path or server text.

Steps:

1. **Secrets** (``secrets_registry``). Creates any missing generated secret in each of its
   volumes (one value per secret; the primary copy wins when copies differ) and any missing core
   secret in ``secrets-core`` (create-only: an existing core file is never replaced). With
   ``PHI_IMPORT_LEGACY=1`` the registered legacy copies are imported instead
   (``legacy_secrets``); if a copy already in a volume differs, the run refuses
   ``legacy_conflict`` before anything is written. ``secrets-receiver`` and
   ``secrets-dashboard`` are never written here (L-9): ``health-worker`` seeds them.
2. **TLS.** Without ``server.pem``, ``server-key.pem`` and ``sync-ca.cer`` a new authority and
   receiver certificate for ``PHI_RECEIVER_IP`` are issued (``local_sync``'s code). An existing
   certificate must name ``PHI_RECEIVER_IP`` in its SAN (``cert_ip_mismatch``).
3. **Configuration.** ``config-system`` (``storage.json``, ``research-storage.json``,
   ``profile.json``) is rewritten whenever it differs from what is computed here (M2).
   ``config-ui`` (``research.json``, ``research-ui.json``) is written only when missing, through
   the 2.5 safe-open rules (``dir_fd``, ``O_NOFOLLOW | O_NONBLOCK``, an ``O_CREAT | O_EXCL``
   temporary file, then a no-replace link); an existing file is opened the same way, refused
   unread when it is a link, not a regular file, owned by another user or over 1 MiB
   (``config_ui_refused``), and otherwise validated with ``api.research.config`` (an invalid one
   is a warning, ``config_ui_invalid``; the consumers refuse it themselves). The host backup paths
   are checked (M3, ``backup_root_refused``) before anything is written. The recovery public key
   is only checked for presence (M7); nothing here writes ``recovery``.
4. **Databases and roles**, as ``postgres`` over TCP with ``require_auth=scram-sha-256`` (as
   every connection here): ``phi_local`` (``CONNECT`` revoked from ``PUBLIC``) with
   ``phi_migrator`` and ``phi_app``; ``phi_research`` with its three roles; ``roles.provision``
   for ``phi_ops``, which also grants ``phi_app`` to ``phi_migrator`` (INHERIT TRUE, SET FALSE)
   and runs the separation check. Every role's password is reset to its file (SCRAM verifiers
   computed here).
5. **Backups and migrations.** A store without any applied migration (no data) is initialised
   first (identity class from ``PHI_DATA_CLASS``), because a backup set needs every store's
   identity row. Then, if any store holds data: a ``pre-update`` set when the image revision
   differs from the one in ``ops.service_heartbeat('init')``, else a ``pre-migration`` set when a
   migration is pending; either is skipped when a complete set is under 60 minutes old. Then the
   pending migrations. The health store's ``key_check`` must open with ``store-key``.
6. **Qdrant**: ``/readyz``, version at least 1.20.3, only ``public_*`` collections and aliases.
7. **Job catalogue**: ``ops_store.seed_catalogue`` with the registry and the count keys of the
   receiver, ``init`` and the legacy migration.
8. **Set-up steps and heartbeat.** Missing ``ops.setup_step`` rows are added as ``todo``; after a
   migration of a store holding data, the ``backups`` step is set back to ``todo`` with the code
   ``drill_due_after_migration``. Then the ``init`` heartbeat with the image revision.

Commands queued by ``init`` would be superseded by the workers (they ignore commands requested
before their own start), so the restore drill and the model download are surfaced as set-up
steps instead (see the CONT-06 hand-back). The dashboard's ``GET /v1/system/overview`` acts on
the ``backups`` step (``system_routes.DrillTrigger``, CONT-06b): it queues one
``backup.restore_drill`` as ``phi_ops_dashboard`` once health-worker is reporting, then marks
the step ``done`` when a drill started after the step's ``at`` succeeds, or leaves it ``todo``
with ``drill_not_passed`` when the drills since then failed.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import http.client
import io
import ipaddress
import json
import os
import re
import secrets as _secrets
import stat
import sys
import time as _time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self, TextIO
from urllib.parse import urlsplit

from . import legacy_secrets
from . import secrets_registry as registry

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_REFUSED = 3
EXIT_UNAVAILABLE = 4

SERVICE = "init"
WAIT_SECONDS = 300.0
POLL_SECONDS = 2.0
RECENT_SET = timedelta(minutes=60)
QDRANT_MIN_VERSION = (1, 20, 3)
RECEIVER_PORT = 8743
MAX_CONFIG_BYTES = 1024 * 1024
MAX_SECRET_BYTES = legacy_secrets.MAX_SECRET_BYTES
MAX_RESPONSE_BYTES = 1024 * 1024
SECRET_MODE = 0o440
CONFIG_MODE = 0o644
#: Who may own a ``config-ui`` file: the dashboard (10001) or ``init`` (10005), M2 and 2.5.
CONFIG_UI_OWNERS = frozenset({10001, 10005})

# Container mode (M2): hosts and ports are code constants, never configuration.
POSTGRES_HOST = "postgres"
POSTGRES_PORT = 5432
QDRANT_URL = "http://qdrant:6333"
ADMIN_ROLE = "postgres"
HEALTH_ROLES = ("phi_migrator", "phi_app")
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")
STORES = ("health", "research", "ops")
MIGRATORS = {
    "health": "phi_migrator",
    "research": "phi_research_migrator",
    "ops": "phi_ops_migrator",
}
TLS_NAMES = ("server.pem", "server-key.pem", "sync-ca.cer")
RECOVERY_ACTIVE_FILE = "recovery-public-key.json"
STORAGE_FILE = "storage.json"
RESEARCH_STORAGE_FILE = "research-storage.json"
PROFILE_FILE = "profile.json"
RESEARCH_CONFIG_FILE = "research.json"
RESEARCH_UI_FILE = "research-ui.json"

#: ``counters:init`` heartbeat keys (integers only).
INIT_COUNTER_KEYS = (
    "secrets_created",
    "secrets_imported",
    "secrets_rewritten",
    "config_written",
    "migrations_applied",
    "backups_taken",
    "recovery_key_present",
    "qdrant_collections",
)
DRILL_DUE_CODE = "drill_due_after_migration"
AUTH_SQLSTATES = frozenset({"28P01", "28000"})

_PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(v)
    for v in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")
)
_OPS_DATABASE = re.compile(r"phi_ops|phi_test_[a-z0-9_]{1,54}")
_HEALTH_DATABASE = re.compile(r"phi_local|phi_test_[a-z0-9_]{1,54}")
_RESEARCH_DATABASE = re.compile(r"phi_research|phi_test_[a-z0-9_]{1,54}")
_ADMIN_DATABASE = re.compile(r"postgres")
_PUBLIC_NAME = re.compile(r"public_[a-z0-9_]{1,200}")
_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})")


class InitRefused(Exception):
    """A refusal (exit 3). ``code`` is fixed; ``name`` is a fixed file or registry name."""

    def __init__(self, code: str, name: str | None = None) -> None:
        self.code = code
        self.name = name
        super().__init__(code if name is None else f"{code}: {name}")


class InitUnavailable(Exception):
    """PostgreSQL or Qdrant did not answer in time (exit 4)."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# --------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class Layout:
    """Mount points (2.4, 2.5; Dockerfile ``runtime-core``). Tests pass temporary ones."""

    secrets: Path = Path(str(registry.SECRETS_ROOT))
    config_system: Path = Path("/var/lib/phi/config-system")
    config_ui: Path = Path("/var/lib/phi/config-ui")
    recovery: Path = Path("/var/lib/phi/recovery")
    legacy_profile: Path = Path(str(registry.LEGACY_ROOTS[registry.LEGACY_PROFILE]))
    legacy_research_home: Path = Path(str(registry.LEGACY_ROOTS[registry.LEGACY_RESEARCH_HOME]))
    #: Expected owners of ``config-ui`` files; ``None`` skips the check (Windows test runs).
    config_ui_owners: frozenset[int] | None = CONFIG_UI_OWNERS

    def volume(self, key: str) -> Path:
        if key not in registry.INIT_VOLUMES and key != "core":
            raise ValueError("init does not write this volume")
        return Path(self.secrets) / key

    def legacy_roots(self) -> dict[str, Path]:
        return {
            registry.LEGACY_PROFILE: Path(self.legacy_profile),
            registry.LEGACY_RESEARCH_HOME: Path(self.legacy_research_home),
        }


@dataclass(frozen=True)
class Databases:
    """Database names: the owner's, or disposable ``phi_test_*`` ones in tests."""

    health: str = "phi_local"
    research: str = "phi_research"
    ops: str = "phi_ops"
    admin: str = "postgres"

    def __post_init__(self) -> None:
        if (
            not _HEALTH_DATABASE.fullmatch(self.health)
            or not _RESEARCH_DATABASE.fullmatch(self.research)
            or not _OPS_DATABASE.fullmatch(self.ops)
            or not _ADMIN_DATABASE.fullmatch(self.admin)
            or len({self.health, self.research, self.ops, self.admin}) != 4
        ):
            raise ValueError("unexpected database names")

    def of(self, store: str) -> str:
        return {"health": self.health, "research": self.research, "ops": self.ops}[store]


@dataclass(frozen=True)
class Settings:
    """What ``init`` reads from its environment (Compose and ``platform.env``)."""

    data_class: str
    receiver_ip: ipaddress.IPv4Address
    import_legacy: bool
    revision: str
    revision_known: bool
    backup_root: str
    backup_copy_root: str | None
    checkout: str | None
    userprofile: str | None

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Settings:
        data_class = (environ.get("PHI_DATA_CLASS") or "real").strip()
        if data_class not in ("real", "test"):
            raise InitRefused("data_class_invalid")
        try:
            receiver_ip = ipaddress.IPv4Address((environ.get("PHI_RECEIVER_IP") or "").strip())
        except ValueError:
            raise InitRefused("receiver_ip_invalid") from None
        if receiver_ip.is_unspecified or not any(receiver_ip in n for n in _PRIVATE_NETWORKS):
            raise InitRefused("receiver_ip_invalid")
        legacy = (environ.get("PHI_IMPORT_LEGACY") or "").strip()
        if legacy not in ("", "0", "1"):
            raise InitRefused("import_legacy_invalid")
        from .worker import image_revision

        revision, known = image_revision(environ)
        copy = environ.get("PHI_BACKUP_COPY_ROOT")
        return cls(
            data_class=data_class,
            receiver_ip=receiver_ip,
            import_legacy=legacy == "1",
            revision=revision,
            revision_known=known,
            backup_root=environ.get("PHI_BACKUP_ROOT") or "",
            backup_copy_root=copy if copy and copy.strip() else None,
            checkout=environ.get("PHI_CHECKOUT") or None,
            userprofile=environ.get("PHI_USERPROFILE") or environ.get("USERPROFILE") or None,
        )

    def store_class(self, store: str) -> str:
        """The identity class of a store: research is ``research`` where the others are real."""
        if store == "research" and self.data_class == "real":
            return "research"
        return self.data_class


Connect = Callable[[str, str, str], Any]


def container_connect(database: str, role: str, password: str) -> Any:
    """A psycopg connection in autocommit mode to the constant host (M2), SCRAM only."""
    import psycopg

    return psycopg.connect(
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        dbname=database,
        user=role,
        password=password,
        require_auth="scram-sha-256",
        sslmode="disable",
        gssencmode="disable",
        connect_timeout=10,
        application_name="phi-init",
        options="-c timezone=UTC",
        autocommit=True,
    )


def _container_backup(environ: Mapping[str, str]) -> Callable[[str], None]:
    def backup(kind: str) -> None:
        from . import backup_jobs as bj

        bj.take_backup_set(bj.Runtime.container(environ), kind)

    return backup


def _container_newest_set_age(now: datetime) -> timedelta | None:
    from . import backup_jobs as bj

    return bj.newest_set_age(Path(bj.CONTAINER_PATHS["backups"]), now)


def _issue_certificates(address: ipaddress.IPv4Address) -> dict[str, bytes]:
    """The existing ``create_profile`` certificate code (5.1 step 2)."""
    from .. import local_sync

    return local_sync._certificate_files(address)


def _load_registry() -> Any:
    from . import jobs

    return jobs.load_registry()


@dataclass
class Deps:
    """Everything ``init`` touches. :meth:`container` gives the real one; tests inject theirs."""

    layout: Layout = field(default_factory=Layout)
    databases: Databases = field(default_factory=Databases)
    connect: Connect = container_connect
    qdrant_url: str = QDRANT_URL
    qdrant_connection: Callable[..., Any] = http.client.HTTPConnection
    backup: Callable[[str], None] | None = None
    newest_set_age: Callable[[datetime], timedelta | None] = _container_newest_set_age
    load_registry: Callable[[], Any] = _load_registry
    certificate_files: Callable[[ipaddress.IPv4Address], dict[str, bytes]] = _issue_certificates
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    monotonic: Callable[[], float] = _time.monotonic
    sleep: Callable[[float], None] = _time.sleep
    wait_seconds: float = WAIT_SECONDS
    out: TextIO | None = None

    @classmethod
    def container(cls, environ: Mapping[str, str]) -> Deps:
        return cls(backup=_container_backup(environ))


# --------------------------------------------------------------------------- output


class Report:
    """Codes and counts on stdout, one JSON object per line; never a value."""

    def __init__(self, out: TextIO | None) -> None:
        self.out = out if out is not None else sys.stdout
        self.counters = dict.fromkeys(INIT_COUNTER_KEYS, 0)
        self.warnings: list[str] = []

    def say(self, code: str, name: str | None = None, **counts: int) -> None:
        line: dict[str, Any] = {"service": SERVICE, "code": code}
        if name is not None:
            line["name"] = name
        if counts:
            line["counts"] = counts
        print(json.dumps(line, separators=(",", ":")), file=self.out, flush=True)

    def add(self, key: str, value: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + value

    def warn(self, code: str, name: str | None = None) -> None:
        if code not in self.warnings:
            self.warnings.append(code)
        self.say(code, name)


# --------------------------------------------------------------------------- safe files


class FileRefused(Exception):
    """An unsafe file: ``refused_link``, ``refused_type``, ``refused_owner`` or ``refused_size``."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _use_dir_fd() -> bool:
    return os.name != "nt" and os.open in os.supports_dir_fd


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)  # fmt: skip
_NEW_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
)  # fmt: skip


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


class Folder:
    """One directory, opened once as a descriptor where ``openat`` exists (2.5 safe-open).

    Every name is a fixed single component. Reads refuse a link, a non-regular file, an owner
    outside ``owners`` or a size over the cap without reading; writes go through an
    ``O_CREAT | O_EXCL`` temporary file, ``fsync`` and a link (create-only) or a rename.
    Windows test runs use paths with the same checks.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.fd: int | None = None

    def __enter__(self) -> Self:
        if self.fd is not None:
            return self
        if self.path.is_symlink() or not self.path.is_dir():
            raise FileNotFoundError("folder missing")
        if _use_dir_fd():
            self.fd = os.open(self.path, _DIR_FLAGS)
            if not stat.S_ISDIR(os.fstat(self.fd).st_mode):
                os.close(self.fd)
                self.fd = None
                raise FileNotFoundError("folder missing")
        return self

    def __exit__(self, *exc: object) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    @staticmethod
    def _name(name: str) -> str:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError("bad file name")
        return name

    def _open(self, name: str, flags: int, mode: int = 0o600) -> int:
        if self.fd is not None:
            return os.open(name, flags, mode, dir_fd=self.fd)
        return os.open(self.path / name, flags, mode)

    def exists(self, name: str) -> bool:
        try:
            if self.fd is not None:
                os.lstat(self._name(name), dir_fd=self.fd)
            else:
                os.lstat(self.path / self._name(name))
        except FileNotFoundError:
            return False
        return True

    def read(self, name: str, cap: int, owners: frozenset[int] | None = None) -> bytes | None:
        """The file's bytes; ``None`` when absent; :class:`FileRefused` when unsafe."""
        name = self._name(name)
        if self.fd is None and (self.path / name).is_symlink():
            raise FileRefused("refused_link")
        try:
            descriptor = self._open(name, _READ_FLAGS)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:  # O_NOFOLLOW on a symbolic link
                raise FileRefused("refused_link") from None
            raise FileRefused("refused_type") from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise FileRefused("refused_type")
            if owners is not None and info.st_uid not in owners:
                raise FileRefused("refused_owner")
            if info.st_size > cap:
                raise FileRefused("refused_size")
            chunks, size = [], 0
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > cap:
                    raise FileRefused("refused_size")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(descriptor)

    def _staged(self, data: bytes, mode: int) -> str:
        staging = f".init.{_secrets.token_hex(8)}.tmp"
        descriptor = self._open(staging, _NEW_FLAGS, 0o600)
        try:
            _write_all(descriptor, data)
            os.fsync(descriptor)
            if self.fd is not None:
                os.fchmod(descriptor, mode)
        finally:
            os.close(descriptor)
        if self.fd is None:
            os.chmod(self.path / staging, mode)
        return staging

    def _unlink(self, name: str) -> None:
        with contextlib.suppress(OSError):
            if self.fd is not None:
                os.unlink(name, dir_fd=self.fd)
            else:
                os.chmod(self.path / name, 0o600)
                os.unlink(self.path / name)

    def _sync(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.fsync(self.fd)

    def create(self, name: str, data: bytes, mode: int) -> bool:
        """Create ``name`` only if absent (no replace); ``False`` when it already exists."""
        name = self._name(name)
        staging = self._staged(data, mode)
        try:
            if self.fd is not None:
                os.link(staging, name, src_dir_fd=self.fd, dst_dir_fd=self.fd,
                        follow_symlinks=False)  # fmt: skip
            else:
                os.rename(self.path / staging, self.path / name)  # Windows: refuses an existing
        except FileExistsError:
            return False
        finally:
            if self.exists(staging):
                self._unlink(staging)
        self._sync()
        return True

    def replace(self, name: str, data: bytes, mode: int) -> None:
        """Replace ``name`` atomically (temporary file, ``fsync``, rename)."""
        name = self._name(name)
        staging = self._staged(data, mode)
        try:
            if self.fd is not None:
                os.replace(staging, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            else:
                target = self.path / name
                if os.name == "nt" and target.exists():
                    os.chmod(target, 0o600)  # a read-only file cannot be replaced on Windows
                os.replace(self.path / staging, target)
        except BaseException:
            self._unlink(staging)
            raise
        self._sync()


def _folder(path: Path, code: str) -> Folder:
    folder = Folder(path)
    try:
        return folder.__enter__()
    except OSError:
        raise InitRefused(code) from None


# --------------------------------------------------------------------------- step 1 and 2


@dataclass
class _Write:
    volume: str
    name: str
    data: bytes
    create_only: bool
    counter: str


def _generate(kind: str) -> bytes:
    if kind == "key32":
        return _secrets.token_bytes(32)
    if kind == "token":
        return _secrets.token_urlsafe(36).encode("ascii") + b"\n"  # as create_profile
    if kind == "password":
        return _secrets.token_urlsafe(32).encode("ascii")
    raise ValueError("no generator for this kind")


def _read_copy(folders: Mapping[str, Folder], volume: str, name: str) -> bytes | None:
    try:
        return folders[volume].read(name, MAX_SECRET_BYTES)
    except FileRefused:
        raise InitRefused("secret_unsafe", name) from None


def _san_matches(server_pem: bytes, address: ipaddress.IPv4Address) -> bool:
    from cryptography import x509

    try:
        certificate = x509.load_pem_x509_certificate(server_pem)
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except (ValueError, x509.ExtensionNotFound):
        return False
    return address in names.value.get_values_for_type(x509.IPAddress)


def plan_secrets(
    deps: Deps, settings: Settings, folders: Mapping[str, Folder]
) -> tuple[dict[str, bytes], list[_Write]]:
    """Read every copy, decide every value and every write; nothing is written here.

    A refusal (``legacy_conflict``, ``core_secret_invalid``, ``tls_incomplete``,
    ``cert_ip_mismatch`` ...) therefore leaves every volume as it was.
    """
    roots = deps.layout.legacy_roots()
    if settings.import_legacy:
        legacy_secrets.check_roots(roots)
    values: dict[str, bytes] = {}
    writes: list[_Write] = []

    def legacy_of(secret: registry.Secret) -> bytes | None:
        return legacy_secrets.read_secret(roots, secret) if settings.import_legacy else None

    # TLS trio (step 2): all present, all absent (issue or import), never a mix.
    tls = {name: _read_copy(folders, "core", name) for name in TLS_NAMES}
    tls_legacy = {name: legacy_of(registry.BY_NAME[name]) for name in TLS_NAMES}
    for name in TLS_NAMES:
        existing, legacy = tls[name], tls_legacy[name]
        secret = registry.BY_NAME[name]
        if existing is not None and not legacy_secrets.valid_value(secret.kind, existing):
            raise InitRefused("core_secret_invalid", name)
        if existing is not None and legacy is not None and existing != legacy:
            raise InitRefused("legacy_conflict", name)
    present = [name for name in TLS_NAMES if tls[name] is not None]
    if present and len(present) != len(TLS_NAMES):
        raise InitRefused("tls_incomplete")
    if not present:
        if settings.import_legacy:
            issued, counter = dict(tls_legacy), "secrets_imported"
        else:
            issued, counter = deps.certificate_files(settings.receiver_ip), "secrets_created"
        for name in TLS_NAMES:
            writes.append(_Write("core", name, issued[name], True, counter))
        tls = issued
    if not _san_matches(tls["server.pem"], settings.receiver_ip):
        raise InitRefused("cert_ip_mismatch")
    values.update(tls)

    for secret in registry.SECRETS:
        if secret.secret_class == registry.OWNER or secret.name in TLS_NAMES:
            continue
        copies = {v: _read_copy(folders, v, secret.name) for v in secret.volumes}
        legacy = legacy_of(secret)
        if secret.secret_class == registry.CORE:
            existing = copies["core"]
            if existing is not None and not legacy_secrets.valid_value(secret.kind, existing):
                raise InitRefused("core_secret_invalid", secret.name)
            if existing is not None:
                if legacy is not None and not legacy_secrets.same_value(
                    secret.kind, existing, legacy
                ):
                    raise InitRefused("legacy_conflict", secret.name)
                values[secret.name] = existing
                continue
            value = legacy if legacy is not None else _generate(secret.kind)
            counter = "secrets_imported" if legacy is not None else "secrets_created"
            writes.append(_Write("core", secret.name, value, True, counter))
            values[secret.name] = value
            continue
        # generated: one value for every copy (legacy, else the primary or first valid copy)
        if legacy is not None:
            for copy in copies.values():
                if copy is not None and not legacy_secrets.same_value(secret.kind, copy, legacy):
                    raise InitRefused("legacy_conflict", secret.name)
            value, counter = legacy, "secrets_imported"
        else:
            valid = [
                copy
                for copy in (copies[v] for v in secret.volumes)
                if copy is not None and legacy_secrets.valid_value(secret.kind, copy)
            ]
            if valid:
                value, counter = valid[0], "secrets_rewritten"
            else:
                value, counter = _generate(secret.kind), "secrets_created"
        for volume in secret.volumes:
            copy = copies[volume]
            if copy is None or not legacy_secrets.same_value(secret.kind, copy, value):
                writes.append(_Write(volume, secret.name, value, False, counter))
        values[secret.name] = value
    return values, writes


def apply_secrets(folders: Mapping[str, Folder], writes: Sequence[_Write], report: Report) -> None:
    for write in writes:
        folder = folders[write.volume]
        try:
            if write.create_only:
                if not folder.create(write.name, write.data, SECRET_MODE):
                    raise InitRefused("secret_race", write.name)
            else:
                folder.replace(write.name, write.data, SECRET_MODE)
        except OSError:
            raise InitRefused("secret_unwritable", write.name) from None
        report.add(write.counter)


def _secret_volumes() -> tuple[str, ...]:
    return (*registry.INIT_VOLUMES, "core")


def prepare_secrets(deps: Deps, settings: Settings, report: Report) -> dict[str, bytes]:
    """Steps 1 and 2. Returns every core and generated value (kept in memory only)."""
    folders: dict[str, Folder] = {}
    try:
        for volume in _secret_volumes():
            folders[volume] = _folder(deps.layout.volume(volume), "secret_volume_missing")
        values, writes = plan_secrets(deps, settings, folders)
        apply_secrets(folders, writes, report)
    except legacy_secrets.LegacyError as error:
        raise InitRefused(error.code, error.name) from None
    finally:
        for folder in folders.values():
            folder.__exit__()
    report.say(
        "secrets_ready",
        created=report.counters["secrets_created"],
        imported=report.counters["secrets_imported"],
        rewritten=report.counters["secrets_rewritten"],
    )
    return values


# --------------------------------------------------------------------------- step 3


def _document(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def storage_document(settings: Settings, databases: Databases) -> dict[str, Any]:
    """``config-system/storage.json`` as CONT-05 (``home_layout``) expects it in container mode."""
    return {
        "version": 1,
        "data_class": settings.data_class,
        "postgres": {
            "host": POSTGRES_HOST,
            "port": POSTGRES_PORT,
            "database": databases.health,
            "migrator_role": "phi_migrator",
            "migrator_password_file": "migrator-password",
            "app_role": "phi_app",
            "app_password_file": "app-password",
        },
        "qdrant": {
            "url": QDRANT_URL,
            "api_key_file": "qdrant-api-key",
            "read_key_file": "qdrant-read-key",
        },
        "backup": {"root": "/var/lib/phi/backups", "key_file": "backup-key"},
    }


def research_storage_document(settings: Settings, databases: Databases) -> dict[str, Any]:
    """``config-system/research-storage.json``: names only (no reader uses hosts from it, M2)."""
    return {
        "version": 1,
        "data_class": settings.store_class("research"),
        "postgres": {
            "host": POSTGRES_HOST,
            "port": POSTGRES_PORT,
            "database": databases.research,
            "migrator_role": "phi_research_migrator",
            "migrator_password_file": "research-migrator-password",
            "job_role": "phi_research_job",
            "job_password_file": "research-job-password",
            "ui_role": "phi_research_ui",
            "ui_password_file": "research-ui-password",
        },
    }


def _profile_network(
    settings: Settings, legacy: Mapping[str, Any] | None, current: bytes | None
) -> str:
    """The receiver's LAN network: the legacy profile's, else the current file's, else /24."""
    for candidate in (legacy, _json_or_none(current)):
        if not isinstance(candidate, Mapping) or candidate.get("bind") != str(settings.receiver_ip):
            continue
        try:
            network = ipaddress.IPv4Network(candidate.get("network"))
        except (TypeError, ValueError):
            continue
        if settings.receiver_ip in network:
            return str(network)
    return str(ipaddress.IPv4Interface(f"{settings.receiver_ip}/24").network)


def _json_or_none(raw: bytes | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def research_config_document() -> dict[str, Any]:
    """``config-ui/research.json`` defaults: the job's caps (``spend.Caps`` defaults)."""
    from ..research import spend

    caps = spend.Caps()
    return {
        "version": 1,
        "ai": {
            "daily_usd": f"{caps.daily_usd:.2f}",
            "monthly_usd": f"{caps.monthly_usd:.2f}",
            "ask_daily_usd": f"{caps.ask_daily_usd:.2f}",
        },
    }


def research_ui_document(settings: Settings) -> dict[str, Any]:
    """``config-ui/research-ui.json`` defaults: Ask AI and chat off (Ask me's switch lives in
    ``phi_local``)."""
    caps = research_config_document()["ai"]
    return {
        "version": 1,
        "enabled": True,
        "data_class": settings.store_class("research"),
        "ai": {"enabled": False, **caps},
        "chat": {"enabled": False, "owner_data_enabled": False},
    }


def _validate_ui_file(name: str, data: Any, layout: Layout) -> bool:
    from ..research import config as research_config

    if not isinstance(data, dict):
        return False
    try:
        if name == RESEARCH_CONFIG_FILE:
            stand_in = research_config.Database(
                research_config.CONTAINER_POSTGRES_HOST,
                research_config.CONTAINER_POSTGRES_PORT,
                research_config.CONTAINER_DATABASE,
                research_config.JOB_ROLE,
                Path("unused"),
            )
            research_config.parse_config(
                Path(research_config.CONTAINER.home).resolve(),  # as load_container resolves it
                {k: v for k, v in data.items() if k != "qdrant"},
                stand_in,
            )
        else:
            research_config.parse_ui(
                Path(layout.config_ui),
                data,
                container=research_config.ContainerLayout(ui_config=Path(layout.config_ui)),
                environ={},
            )
    except research_config.ConfigError:
        return False
    return True


def write_configuration(
    deps: Deps, settings: Settings, report: Report, legacy_profile: Mapping[str, Any] | None
) -> None:
    """Step 3 (M2): ``config-system`` rewritten when it differs; ``config-ui`` first write only."""
    layout = deps.layout
    with _folder(layout.config_system, "config_system_missing") as system:
        try:
            current_profile = system.read(PROFILE_FILE, MAX_CONFIG_BYTES)
        except FileRefused:
            current_profile = None
        documents = {
            STORAGE_FILE: storage_document(settings, deps.databases),
            RESEARCH_STORAGE_FILE: research_storage_document(settings, deps.databases),
            PROFILE_FILE: {
                "bind": str(settings.receiver_ip),
                "network": _profile_network(settings, legacy_profile, current_profile),
                "port": RECEIVER_PORT,
            },
        }
        for name, document in documents.items():
            data = _document(document)
            try:
                current = system.read(name, MAX_CONFIG_BYTES)
            except FileRefused:
                current = None  # init is the only writer: replace whatever is there
            if current != data:
                try:
                    system.replace(name, data, CONFIG_MODE)
                except OSError:
                    raise InitRefused("config_unwritable", name) from None
                report.add("config_written")
    with _folder(layout.config_ui, "config_ui_missing") as ui:
        defaults = {
            RESEARCH_CONFIG_FILE: research_config_document(),
            RESEARCH_UI_FILE: research_ui_document(settings),
        }
        for name, document in defaults.items():
            try:
                current = ui.read(name, MAX_CONFIG_BYTES, layout.config_ui_owners)
            except FileRefused as refused:
                report.say(refused.code, name)
                raise InitRefused("config_ui_refused", name) from None
            if current is None:
                try:
                    created = ui.create(name, _document(document), CONFIG_MODE)
                except OSError:
                    raise InitRefused("config_unwritable", name) from None
                if created:
                    report.add("config_written")
                    continue
                current = ui.read(name, MAX_CONFIG_BYTES, layout.config_ui_owners)
            if not _validate_ui_file(name, _json_or_none(current), layout):
                report.warn("config_ui_invalid", name)
    report.say("configuration_ready", written=report.counters["config_written"])


def check_host_paths(settings: Settings) -> None:
    """M3 (2.4): refuse a backup root inside the checkout or a cloud-sync folder."""
    from . import home_layout

    try:
        home_layout.check_backup_root(
            settings.backup_root, checkout=settings.checkout, userprofile=settings.userprofile
        )
        if settings.backup_copy_root is not None:
            home_layout.check_backup_root(
                settings.backup_copy_root,
                checkout=settings.checkout,
                userprofile=settings.userprofile,
            )
    except home_layout.HomeLayoutError as refused:
        raise InitRefused(refused.code) from None


def recovery_key_present(layout: Layout) -> bool:
    """M7: only whether the active public key file exists. Never opened, never written."""
    try:
        info = os.lstat(Path(layout.recovery) / RECOVERY_ACTIVE_FILE)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


# --------------------------------------------------------------------------- step 4


def _text(value: bytes) -> str:
    return value.rstrip(b"\r\n").decode("ascii")


def _wait_for_postgres(deps: Deps, password: str) -> Any:
    import psycopg

    deadline = deps.monotonic() + deps.wait_seconds
    while True:
        try:
            return deps.connect(deps.databases.admin, ADMIN_ROLE, password)
        except psycopg.OperationalError as exc:
            # The message is never printed; it only tells a refused login from a closed port.
            text = str(exc).lower()
            if (exc.sqlstate in AUTH_SQLSTATES) or "password authentication failed" in text:
                raise InitRefused("postgres_auth_failed") from None
            if deps.monotonic() >= deadline:
                raise InitUnavailable("postgres_unreachable") from None
            deps.sleep(POLL_SECONDS)


def _role_steps(roles: Sequence[str], passwords: Mapping[str, str]) -> list[Any]:
    from psycopg import sql

    from . import roles as ops_roles

    steps = []
    for role in roles:
        steps.append(
            sql.SQL(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = {}) "
                "THEN CREATE ROLE {}; END IF; END $$"
            ).format(sql.Literal(role), sql.Identifier(role))
        )
        steps.append(
            sql.SQL(
                "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                "NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(ops_roles.scram_verifier(passwords[role])))
        )
    return steps


def _owner_check(database: str, owner: str) -> Any:
    from psycopg import sql

    return sql.SQL(
        "DO $$ BEGIN IF (SELECT datdba::regrole::text FROM pg_catalog.pg_database "
        "WHERE datname = {}) IS DISTINCT FROM {} THEN RAISE EXCEPTION 'phi-init: owner'; "
        "END IF; END $$"
    ).format(sql.Literal(database), sql.Literal(owner))


def _ensure_database(conn: Any, database: str, owner: str) -> bool:
    from psycopg import sql

    exists = conn.execute(
        "SELECT EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = %s)", (database,)
    ).fetchone()[0]
    if exists:
        return False
    conn.execute(
        sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'UTF8'").format(
            sql.Identifier(database), sql.Identifier(owner)
        )
    )
    return True


def health_steps(databases: Databases, passwords: Mapping[str, str]) -> list[Any]:
    """``phi_local`` and its two roles (the former ``init-roles.sh``), idempotent."""
    from psycopg import sql

    db = sql.Identifier(databases.health)
    migrator, app = (sql.Identifier(r) for r in HEALTH_ROLES)
    return [
        _owner_check(databases.health, HEALTH_ROLES[0]),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db),
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(db, migrator, app),
        sql.SQL("GRANT TEMPORARY ON DATABASE {} TO {}").format(db, app),
        sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
            sql.Identifier(databases.admin)
        ),
        sql.SQL("REVOKE ALL ON SCHEMA public FROM PUBLIC"),
    ]


def research_steps(databases: Databases) -> list[Any]:
    """``phi_research`` and its rights (``scripts/research_storage`` provisioning), idempotent."""
    from psycopg import sql

    db = sql.Identifier(databases.research)
    health = sql.Identifier(databases.health)
    research_roles = sql.SQL(", ").join(map(sql.Identifier, RESEARCH_ROLES))
    health_roles = sql.SQL(", ").join(map(sql.Identifier, HEALTH_ROLES))
    return [
        _owner_check(databases.research, RESEARCH_ROLES[0]),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db),
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(db, research_roles),
        sql.SQL("GRANT TEMPORARY ON DATABASE {} TO {}").format(
            db, sql.Identifier("phi_research_job")
        ),
        sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM {}").format(
            db, sql.Identifier("phi_research_ui")
        ),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(db, health_roles),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(health, research_roles),
    ]


def _run_sql(conn: Any, statements: Sequence[Any]) -> None:
    import psycopg

    try:
        for statement in statements:
            conn.execute(statement, prepare=False)
    except psycopg.Error as exc:
        primary = (exc.diag.message_primary or "") if exc.diag else ""
        if primary.startswith("phi-init:"):
            raise InitRefused("database_owner_wrong") from None
        raise InitRefused("provisioning_failed") from None


def _passwords(values: Mapping[str, bytes], roles: Sequence[str]) -> dict[str, str]:
    return {role: _text(values[registry.ROLE_SECRETS[role]]) for role in roles}


def provision(deps: Deps, conn: Any, values: Mapping[str, bytes], report: Report) -> None:
    """Step 4: databases, roles, passwords, rights and the separation check."""
    from . import roles as ops_roles

    databases = deps.databases
    health_pw = _passwords(values, HEALTH_ROLES)
    research_pw = _passwords(values, RESEARCH_ROLES)
    ops_pw = _passwords(values, ops_roles.OPS_ROLES)
    created = 0
    _run_sql(conn, _role_steps(HEALTH_ROLES, health_pw))
    created += _ensure_database(conn, databases.health, HEALTH_ROLES[0])
    _run_sql(conn, health_steps(databases, health_pw))
    _run_sql(conn, _role_steps(RESEARCH_ROLES, research_pw))
    created += _ensure_database(conn, databases.research, RESEARCH_ROLES[0])
    _run_sql(conn, research_steps(databases))
    try:
        ops_roles.provision(
            conn,
            ops_pw,
            database=databases.ops,
            health_database=databases.health,
            research_database=databases.research,
        )
    except ops_roles.ProvisioningError as error:
        prefixed = str(error).startswith(ops_roles.MESSAGE_PREFIX)
        code = "separation_open" if prefixed else "provisioning_failed"
        raise InitRefused(code) from None
    for database in (databases.health, databases.research, databases.ops):
        public = conn.execute(
            "SELECT has_database_privilege('public', %s, 'CONNECT')", (database,)
        ).fetchone()[0]
        if public:
            raise InitRefused("separation_open")
    report.say("databases_ready", created=int(created))


# --------------------------------------------------------------------------- step 5


@dataclass
class _Store:
    name: str
    database: str
    role: str
    password: str
    expect_class: str
    state: Any = None
    plan: Any = None


def _store_targets(deps: Deps, settings: Settings, values: Mapping[str, bytes]) -> list[_Store]:
    return [
        _Store(
            store,
            deps.databases.of(store),
            MIGRATORS[store],
            _text(values[registry.ROLE_SECRETS[MIGRATORS[store]]]),
            settings.store_class(store),
        )
        for store in STORES
    ]


def _store_connect(deps: Deps, store: _Store) -> Any:
    import psycopg

    try:
        return deps.connect(store.database, store.role, store.password)
    except psycopg.Error:
        raise InitRefused("login_failed", store.role) from None


def _read_store(deps: Deps, store: _Store) -> None:
    import psycopg

    from ..localdb import migrate

    profile = migrate.SCHEMAS[store.name]
    try:
        with _store_connect(deps, store) as conn:
            store.state = migrate.read_state(conn, schema=store.name)
    except psycopg.Error:
        raise InitRefused("store_unreadable", store.name) from None
    try:
        migrations = migrate.load_migrations(profile.migrations_dir)
    except migrate.MigrationError:
        raise InitRefused("migrations_invalid", store.name) from None
    store.plan = migrate.make_plan(migrations, store.state)
    if store.state.foreign_store:
        raise InitRefused("foreign_store", store.name)
    if any(c != store.expect_class for c in store.state.identity_classes):
        raise InitRefused("wrong_class", store.name)
    if store.state.applied and not store.state.identity_classes:
        raise InitRefused("identity_missing", store.name)
    if store.plan.problems:
        raise InitRefused("schema_drift", store.name)


def _check_health_key(deps: Deps, store: _Store, store_key: bytes) -> None:
    """The health identity's ``key_check`` must open with ``secrets-core/store-key``."""
    from ..localdb import contracts
    from ..localdb.identity import read_identity

    if not store.state.identity_classes:
        return
    with _store_connect(deps, store) as conn:
        try:
            read_identity(conn, store_key, store.expect_class)
        except contracts.LocalStorageUnavailable as error:
            if error.reason == contracts.KEY_MISMATCH:
                raise InitRefused("key_mismatch", "health") from None
            if error.reason == contracts.WRONG_DATABASE:
                raise InitRefused("wrong_class", "health") from None
            raise InitRefused("store_unreadable", "health") from None


def _apply(deps: Deps, store: _Store, store_key: bytes) -> int:
    import psycopg

    from ..localdb import migrate
    from ..localdb.identity import make_key_check

    initialize = None
    if not store.state.applied:
        if store.name == "health":
            initialize = migrate.InitializeIdentity(
                store.expect_class, lambda instance: make_key_check(store_key, instance)
            )
        else:
            initialize = migrate.InitializeIdentity(store.expect_class)
    pending = len(store.plan.pending)
    if not pending:
        return 0
    try:
        with _store_connect(deps, store) as conn:
            migrate.apply(
                conn,
                schema=store.name,
                expect_class=store.expect_class,
                initialize=initialize,
                no_backup=True,  # init took the set itself (5.1 step 5)
                out=io.StringIO(),
            )
    except migrate.MigrationError as error:
        code = {migrate.EXIT_DRIFT: "schema_drift", migrate.EXIT_FAILED: "migration_failed"}.get(
            error.code, "migration_refused"
        )
        raise InitRefused(code, store.name) from None
    except psycopg.Error:
        raise InitRefused("migration_failed", store.name) from None
    return pending


def _previous_revision(deps: Deps, ops: _Store) -> str | None:
    """The revision of the last successful ``init`` run (``None`` before the first one)."""
    with _store_connect(deps, ops) as conn:
        if not conn.execute("SELECT to_regclass('ops.service_heartbeat') IS NOT NULL").fetchone()[
            0
        ]:
            return None
        row = conn.execute(
            "SELECT image_revision FROM ops.service_heartbeat WHERE service = 'init'"
        ).fetchone()
    return None if row is None else row[0]


def _backup(deps: Deps, kind: str, report: Report) -> bool:
    """Take one set unless a complete set is under 60 minutes old. True when taken."""
    age = deps.newest_set_age(deps.clock())
    if age is not None and timedelta(0) <= age < RECENT_SET:
        report.say(f"{kind}_skipped_recent")
        return False
    if deps.backup is None:
        raise InitRefused("backup_unavailable")
    try:
        deps.backup(kind)
    except InitRefused:
        raise
    except Exception as error:  # noqa: BLE001 - mapped to a fixed code; nothing else is kept
        code = getattr(error, "code", None)
        report.say("backup_failed", code if isinstance(code, str) and len(code) < 64 else None)
        raise InitRefused("backup_failed", kind) from None
    report.add("backups_taken")
    report.say(f"{kind}_backup_taken")
    return True


def migrate_stores(
    deps: Deps, settings: Settings, values: Mapping[str, bytes], report: Report
) -> bool:
    """Step 5. Returns whether a store holding data was migrated (a restore drill is due)."""
    stores = {s.name: s for s in _store_targets(deps, settings, values)}
    for store in stores.values():
        _read_store(deps, store)
    store_key = values["store-key"]
    _check_health_key(deps, stores["health"], store_key)
    holding = [s for s in stores.values() if s.state.applied]
    for store in stores.values():
        if not store.state.applied:
            report.add("migrations_applied", _apply(deps, store, store_key))
    pending = [s for s in holding if s.plan.pending]
    taken = False
    if holding:
        previous = _previous_revision(deps, stores["ops"])
        if not settings.revision_known or previous != settings.revision:
            taken = _backup(deps, "pre-update", report)
        if pending and not taken:
            _backup(deps, "pre-migration", report)
    for store in pending:
        report.add("migrations_applied", _apply(deps, store, store_key))
    report.say("migrations_ready", applied=report.counters["migrations_applied"])
    return bool(pending)


# --------------------------------------------------------------------------- step 6


class QdrantProbe:
    """Plain HTTP to the constant Qdrant URL (or a loopback one in tests); no redirects."""

    def __init__(self, url: str, key: str | None, connection: Callable[..., Any]) -> None:
        parts = urlsplit(url)
        if (
            parts.scheme != "http"
            or parts.hostname is None
            or parts.port is None
            or url.rstrip("/") not in (QDRANT_URL, f"http://127.0.0.1:{parts.port}")
        ):
            raise ValueError("unexpected Qdrant URL")
        self.host, self.port = parts.hostname, parts.port
        self._key = key
        self._connection = connection

    def get(self, path: str, *, keyed: bool = True) -> tuple[int, bytes]:
        headers = {"Accept": "application/json"}
        if keyed and self._key is not None:
            headers["api-key"] = self._key
        connection = self._connection(self.host, self.port, timeout=10)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read(MAX_RESPONSE_BYTES + 1)
            return response.status, body
        except (OSError, http.client.HTTPException):
            return 0, b""
        finally:
            connection.close()

    def result(self, path: str) -> Any:
        status, body = self.get(path)
        if status in (401, 403):
            raise InitRefused("qdrant_auth_failed")
        document = (
            _json_or_none(body) if status == 200 and len(body) <= MAX_RESPONSE_BYTES else None
        )
        if not isinstance(document, dict):
            raise InitRefused("qdrant_invalid_response")
        return document


def check_qdrant(deps: Deps, values: Mapping[str, bytes], report: Report) -> None:
    """Step 6: ready, version, ``public_*`` collections and aliases only. Never creates any."""
    probe = QdrantProbe(deps.qdrant_url, _text(values["qdrant-api-key"]), deps.qdrant_connection)
    deadline = deps.monotonic() + deps.wait_seconds
    while probe.get("/readyz", keyed=False)[0] != 200:
        if deps.monotonic() >= deadline:
            raise InitUnavailable("qdrant_unreachable")
        deps.sleep(POLL_SECONDS)
    version = probe.result("/").get("version")
    found = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if found is None or tuple(int(p) for p in found.groups()) < QDRANT_MIN_VERSION:
        raise InitRefused("qdrant_version_unsupported")
    result = probe.result("/collections").get("result")
    collections = result.get("collections") if isinstance(result, dict) else None
    if not isinstance(collections, list):
        raise InitRefused("qdrant_invalid_response")
    names = [c.get("name") if isinstance(c, dict) else None for c in collections]
    if any(not isinstance(n, str) or not _PUBLIC_NAME.fullmatch(n) for n in names):
        raise InitRefused("qdrant_collection_unexpected")
    result = probe.result("/aliases").get("result")
    aliases = result.get("aliases") if isinstance(result, dict) else None
    if not isinstance(aliases, list):
        raise InitRefused("qdrant_invalid_response")
    for alias in aliases:
        pair = (
            (alias.get("alias_name"), alias.get("collection_name"))
            if isinstance(alias, dict)
            else (None, None)
        )
        if not all(isinstance(v, str) and _PUBLIC_NAME.fullmatch(v) for v in pair):
            raise InitRefused("qdrant_alias_unexpected")
    report.counters["qdrant_collections"] = len(names)
    report.say("qdrant_ready", collections=len(names), aliases=len(aliases))


# --------------------------------------------------------------------------- steps 7 and 8


def count_keys() -> dict[str, tuple[str, ...]]:
    """``extra_count_keys`` for ``seed_catalogue``: the receiver's and the dashboard's heartbeat
    counters (CONT-05), ``init``'s own, and the legacy migration's (CONT-13). The workers'
    keys, including ``backup_jobs``' ``COUNTER_SOURCES``, come with the registry itself."""
    from . import legacy_import, serve

    keys: dict[str, tuple[str, ...]] = {
        "counters:receiver": tuple(serve.COUNTER_KEYS["receiver"]),
        "counters:dashboard": tuple(serve.COUNTER_KEYS["dashboard"]),
        "counters:init": INIT_COUNTER_KEYS,
    }
    for scope, values in legacy_import.MIGRATION_COUNT_KEYS.items():
        keys[scope] = tuple(values)
    return {scope: values for scope, values in keys.items() if values}


def setup_steps() -> tuple[str, ...]:
    from .system_routes import SETUP_STEPS

    return tuple(SETUP_STEPS)


def finish(
    deps: Deps,
    settings: Settings,
    values: Mapping[str, bytes],
    report: Report,
    *,
    drill_due: bool,
    started: datetime,
) -> None:
    """Steps 7 and 8: catalogue, set-up steps, then the heartbeat with the revision."""
    from psycopg.types.json import Jsonb

    from . import ops_store

    ops = _store_targets(deps, settings, values)[2]
    registry_ = deps.load_registry()
    with _store_connect(deps, ops) as conn:
        written = ops_store.seed_catalogue(conn, registry_, extra_count_keys=count_keys())
        report.say("catalogue_ready", **{k: int(v) for k, v in written.items()})
        with conn.transaction():
            for step in setup_steps():
                conn.execute(
                    "INSERT INTO ops.setup_step (step, state) VALUES (%s, 'todo') "
                    "ON CONFLICT (step) DO NOTHING",
                    (step,),
                )
            if drill_due:
                conn.execute(
                    "UPDATE ops.setup_step SET state = 'todo', at = %s, code = %s "
                    "WHERE step = 'backups'",
                    (deps.clock(), DRILL_DUE_CODE),
                )
        report.counters["recovery_key_present"] = int(recovery_key_present(deps.layout))
        now = max(deps.clock(), started)
        reasons = list(report.warnings)
        if not settings.revision_known:
            reasons.append("revision_unknown")
        conn.execute(
            "INSERT INTO ops.service_heartbeat (service, instance_id, started_at, heartbeat_at, "
            "image_revision, state, reason_codes, counters) "
            "VALUES ('init', %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (service) DO UPDATE SET "
            "instance_id = EXCLUDED.instance_id, started_at = EXCLUDED.started_at, "
            "heartbeat_at = EXCLUDED.heartbeat_at, image_revision = EXCLUDED.image_revision, "
            "state = EXCLUDED.state, reason_codes = EXCLUDED.reason_codes, "
            "counters = EXCLUDED.counters",
            (
                uuid.uuid4(),
                started,
                now,
                settings.revision,
                "degraded" if reasons else "ok",
                reasons,
                Jsonb({k: int(v) for k, v in report.counters.items()}),
            ),
        )
    report.say("heartbeat_written")


def _mark_degraded(deps: Deps, values: Mapping[str, bytes] | None, code: str) -> None:
    """Best effort after a refusal: show it on ``/system`` without recording a new revision."""
    if not values or "ops-migrator-password" not in values:
        return
    with contextlib.suppress(Exception):
        ops = _Store("ops", deps.databases.ops, MIGRATORS["ops"],
                     _text(values["ops-migrator-password"]), "real")  # fmt: skip
        with deps.connect(ops.database, ops.role, ops.password) as conn:
            if conn.execute("SELECT to_regclass('ops.service_heartbeat') IS NOT NULL").fetchone()[
                0
            ]:
                conn.execute(
                    "UPDATE ops.service_heartbeat SET state = 'degraded', reason_codes = %s, "
                    "heartbeat_at = greatest(heartbeat_at, now()) WHERE service = 'init'",
                    ([code],),
                )


# --------------------------------------------------------------------------- run


def run(deps: Deps, environ: Mapping[str, str], *, secrets_only: bool = False) -> int:
    """The whole ``init`` run (module doc). Returns the exit code."""
    report = Report(deps.out)
    started = deps.clock()
    values: dict[str, bytes] | None = None
    try:
        settings = Settings.from_env(environ)
        check_host_paths(settings)
        legacy_profile = None
        if settings.import_legacy:
            try:
                legacy_secrets.check_roots(deps.layout.legacy_roots())
                legacy_profile = legacy_secrets.read_profile(deps.layout.legacy_roots())
            except legacy_secrets.LegacyError as error:
                raise InitRefused(error.code, error.name) from None
        values = prepare_secrets(deps, settings, report)
        write_configuration(deps, settings, report, legacy_profile)
        if not recovery_key_present(deps.layout):
            report.say("recovery_key_absent")
        if secrets_only:
            report.say("done", secrets_only=1)
            return EXIT_OK
        admin = _wait_for_postgres(deps, _text(values["postgres-admin-password"]))
        with admin:
            provision(deps, admin, values, report)
        drill_due = migrate_stores(deps, settings, values, report)
        check_qdrant(deps, values, report)
        finish(deps, settings, values, report, drill_due=drill_due, started=started)
    except InitRefused as refused:
        report.say(refused.code, refused.name)
        _mark_degraded(deps, values, refused.code)
        return EXIT_REFUSED
    except InitUnavailable as unavailable:
        report.say(unavailable.code)
        return EXIT_UNAVAILABLE
    except Exception:  # noqa: BLE001 - the text may hold server detail; only a code is shown
        report.say("internal_error")
        return EXIT_INTERNAL
    report.say("done", warnings=len(report.warnings))
    return EXIT_OK


def main(
    argv: Sequence[str] | None = None,
    *,
    deps: Deps | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m api.platform.init", add_help=True)
    parser.add_argument(
        "--secrets-only",
        action="store_true",
        help="steps 1 to 3 only: secrets, TLS and configuration (no database needed)",
    )
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    return run(deps or Deps.container(environ), environ, secrets_only=args.secrets_only)


if __name__ == "__main__":  # pragma: no cover - the container's command
    sys.exit(main())
