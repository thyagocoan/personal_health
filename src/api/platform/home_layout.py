"""The private home of the dashboard and the receiver in container mode, and host-path checks.

CONTAINER_PLATFORM.md 2.4, 2.5, 3.2, 4.11 (M2) and M3; CONT-05.

**Home layout.** The application code (``api.local_sync.create_app``, ``LocalPool.from_profile``,
``UploadSpool``) reads one profile directory laid out as on the Windows host. In a container
that directory is assembled at every start by :func:`build_home` inside the ``/run/phi`` tmpfs,
mode 0700, from the read-only volumes the service mounts:

=============================  ===================================  =====================
home entry                     dashboard                            receiver
=============================  ===================================  =====================
``profile.json``               ``config-system/profile.json``       same
``store-key``                  ``secrets/dashboard/store-key``      ``secrets/receiver/``
``upload-token``               ``secrets/dashboard/upload-token``   ``secrets/receiver/``
``sync-ca.cer``                ``secrets/dashboard/sync-ca.cer``    --
``server.pem``, ``...-key``    --                                   ``secrets/receiver/``
``storage/storage.json``       ``config-system/storage.json``       same
``storage/<name>``             each ``*_file`` named in it that     from
                               exists in ``secrets/dashboard-gen``  ``secrets/receiver-gen``
``spool``                      --                                   symlink to the ``spool``
                                                                    volume
=============================  ===================================  =====================

Files are copied, not linked (3.2: the TLS files are "copied into a 0700 tmpfs home at start"):
a rotated token or certificate takes effect when ``health-worker`` restarts the service. Every
source is opened without following a link and must be a regular file within a size cap.

The ``*_file`` values in ``config-system/storage.json`` are bare secret names (for example
``"app_password_file": "app-password"``): ``init`` writes them, and a name that is not a single
path component is refused. A name the service does not mount (the migrator password, the
backup key) is left out, so only the role the service holds can be loaded. The copied
``storage.json`` must pass ``api.localdb.config`` in container mode, where the database host
``postgres``, port 5432 and Qdrant ``http://qdrant:6333`` are the only values accepted (M2).

**Host paths (M3).** :func:`check_backup_root` refuses a backup root inside the checkout, under
``%USERPROFILE%\\OneDrive*`` or with a cloud-sync marker in any folder name, with
``backup_root_refused``. ``init`` and ``health-worker`` call it (CONT-06, CONT-07).

Errors are :class:`HomeLayoutError` with a fixed code and, at most, the fixed file name.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from ..localdb import config as storage_config

SERVICES = ("dashboard", "receiver")
#: Restorable secrets each consumer volume holds (2.5, seeded by ``health-worker``).
CORE_FILES = {
    "dashboard": ("store-key", "upload-token", "sync-ca.cer"),
    "receiver": ("store-key", "upload-token", "server.pem", "server-key.pem"),
}
#: The ``storage.json`` keys naming a credential file, by section.
STORAGE_FILE_KEYS = (
    ("postgres", "app_password_file"),
    ("postgres", "migrator_password_file"),
    ("qdrant", "api_key_file"),
    ("qdrant", "read_key_file"),
    ("backup", "key_file"),
)
#: The application role's password must be there; the others only when mounted.
REQUIRED_STORAGE_FILES = (("postgres", "app_password_file"),)
PROFILE_FILE = "profile.json"
SPOOL_LINK = "spool"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_SECRET_BYTES = 64 * 1024
_SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,47}")

HOME_INVALID = "home_invalid"
CONFIG_MISSING = "config_missing"
CONFIG_INVALID = "config_invalid"
SECRET_MISSING = "secret_missing"  # noqa: S105, RUF100 - a code, not a secret
SECRET_INVALID = "secret_invalid"  # noqa: S105, RUF100 - a code, not a secret
SPOOL_MISSING = "spool_missing"
BACKUP_ROOT_REFUSED = "backup_root_refused"

#: Folder-name markers of cloud-sync clients (2.4, M3), compared case-insensitively.
CLOUD_MARKERS = ("onedrive", "dropbox", "google drive", "googledrive", "icloud")
#: "box" alone would match "Inbox" or "Xbox": only a folder named Box or "Box ..." counts.
_BOX = re.compile(r"box(?:[ _-].*)?")


class HomeLayoutError(Exception):
    """Refused. ``code`` is fixed; ``name`` is the fixed file name involved, if any."""

    def __init__(self, code: str, name: str | None = None) -> None:
        self.code = code
        self.name = name
        super().__init__(code if name is None else f"{code}: {name}")


@dataclass(frozen=True)
class Layout:
    """Mount points in the platform image (2.4, 2.5; Dockerfile). Tests pass a temporary one."""

    home: Path = Path("/run/phi/home")
    config_system: Path = Path("/var/lib/phi/config-system")
    secrets: Path = Path("/run/phi/secrets")
    spool: Path = Path("/var/lib/phi/spool")

    def core(self, service: str) -> Path:
        return Path(self.secrets) / service

    def generated(self, service: str) -> Path:
        return Path(self.secrets) / f"{service}-gen"


CONTAINER = Layout()


# --------------------------------------------------------------------------- safe file access


def _read_regular(path: Path, limit: int, name: str, missing: str, invalid: str) -> bytes:
    """Read a regular file without following a final symlink, refusing anything over ``limit``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        if path.is_symlink():
            raise HomeLayoutError(invalid, name)
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise HomeLayoutError(missing, name) from None
    except OSError:
        raise HomeLayoutError(invalid, name) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise HomeLayoutError(invalid, name)
        chunks = []
        size = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise HomeLayoutError(invalid, name)
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise HomeLayoutError(invalid, name) from None
    finally:
        os.close(descriptor)


def _write_private(directory: Path, name: str, data: bytes) -> None:
    """Write ``directory/name`` as 0600 through an exclusive temporary file and a rename."""
    temporary = directory / f".{name}.tmp"
    temporary.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / name)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise


def _private_directory(path: Path) -> None:
    """Create ``path`` as 0700, or accept an existing real directory of this user."""
    if path.is_symlink():
        raise HomeLayoutError(HOME_INVALID)
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        raise HomeLayoutError(HOME_INVALID) from None
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise HomeLayoutError(HOME_INVALID)
    if hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise HomeLayoutError(HOME_INVALID)
        os.chmod(path, 0o700)


# --------------------------------------------------------------------------- the home


def _json_object(raw: bytes, name: str) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HomeLayoutError(CONFIG_INVALID, name) from None
    if not isinstance(value, dict):
        raise HomeLayoutError(CONFIG_INVALID, name)
    return value


def _profile(raw: bytes) -> bytes:
    """``profile.json``: the receiver's LAN ``bind`` address, its ``network`` and ``port``."""
    profile = _json_object(raw, PROFILE_FILE)
    try:
        bind = ipaddress.IPv4Address(profile["bind"])
        network = ipaddress.IPv4Network(profile["network"])
        port = profile["port"]
    except (KeyError, TypeError, ValueError):
        raise HomeLayoutError(CONFIG_INVALID, PROFILE_FILE) from None
    if bind not in network or type(port) is not int or not 1024 <= port <= 65535:
        raise HomeLayoutError(CONFIG_INVALID, PROFILE_FILE)
    return raw


def _storage_secret_names(settings: dict) -> list[tuple[tuple[str, str], str]]:
    names = []
    for section, key in STORAGE_FILE_KEYS:
        part = settings.get(section)
        value = part.get(key) if isinstance(part, dict) else None
        if not isinstance(value, str) or not _SECRET_NAME.fullmatch(value):
            raise HomeLayoutError(CONFIG_INVALID, storage_config.SETTINGS_FILE)
        names.append(((section, key), value))
    return names


def build_home(service: str, layout: Layout = CONTAINER) -> Path:
    """Assemble the service's private home (see the module doc) and return its path.

    Idempotent: each file is rewritten atomically. Raises :class:`HomeLayoutError`.
    """
    if service not in SERVICES:
        raise ValueError("unknown service")
    home = Path(layout.home)
    _private_directory(home)
    storage = home / storage_config.STORAGE_DIR
    _private_directory(storage)

    profile = _read_regular(
        Path(layout.config_system) / PROFILE_FILE,
        MAX_CONFIG_BYTES,
        PROFILE_FILE,
        CONFIG_MISSING,
        CONFIG_INVALID,
    )
    _write_private(home, PROFILE_FILE, _profile(profile))

    for name in CORE_FILES[service]:
        data = _read_regular(
            layout.core(service) / name, MAX_SECRET_BYTES, name, SECRET_MISSING, SECRET_INVALID
        )
        if not data:
            raise HomeLayoutError(SECRET_INVALID, name)
        _write_private(home, name, data)

    settings_name = storage_config.SETTINGS_FILE
    raw = _read_regular(
        Path(layout.config_system) / settings_name,
        MAX_CONFIG_BYTES,
        settings_name,
        CONFIG_MISSING,
        CONFIG_INVALID,
    )
    settings = _json_object(raw, settings_name)
    for entry, name in _storage_secret_names(settings):
        try:
            data = _read_regular(
                layout.generated(service) / name,
                MAX_SECRET_BYTES,
                name,
                SECRET_MISSING,
                SECRET_INVALID,
            )
        except HomeLayoutError as error:
            if error.code == SECRET_MISSING and entry not in REQUIRED_STORAGE_FILES:
                (storage / name).unlink(missing_ok=True)
                continue  # not mounted for this service
            raise
        _write_private(storage, name, data)
    _write_private(storage, settings_name, raw)

    if service == "receiver":
        _link_spool(home, Path(layout.spool))

    container = {storage_config.RUNTIME_VARIABLE: "container"}
    try:
        loaded = storage_config.load_storage_config(home, environ=container)
        loaded.postgres("app")
        storage_config.load_root_key(home)
    except storage_config.StorageConfigError:
        raise HomeLayoutError(CONFIG_INVALID, settings_name) from None
    return home


def _link_spool(home: Path, spool: Path) -> None:
    if spool.is_symlink() or not spool.is_dir():
        raise HomeLayoutError(SPOOL_MISSING)
    link = home / SPOOL_LINK
    if link.is_symlink():
        if Path(os.readlink(link)) == spool:
            return
        link.unlink()
    elif link.exists():
        raise HomeLayoutError(HOME_INVALID, SPOOL_LINK)
    try:
        link.symlink_to(spool, target_is_directory=True)
    except OSError:
        raise HomeLayoutError(HOME_INVALID, SPOOL_LINK) from None


# --------------------------------------------------------------------------- host paths (M3)


def _parts(value: object) -> tuple[str, ...] | None:
    """Case-folded components of an absolute Windows or POSIX path; ``None`` when unusable.

    Windows paths need a drive letter (``C:/...`` or ``C:\\...``); a UNC share is not "on this
    PC" and is refused. POSIX paths (Linux rehearsals) start with ``/``.
    """
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    if re.fullmatch(r"[A-Za-z]:[\\/].*", value):
        path = PureWindowsPath(value)
        if not path.drive or path.drive.startswith("\\\\"):
            return None
    elif value.startswith("/") and not value.startswith("//") and "\\" not in value:
        path = PurePosixPath(value)
    else:
        return None
    parts = tuple(part.casefold() for part in path.parts)
    if ".." in parts or "." in parts:
        return None
    return tuple(part.rstrip("\\/") for part in parts)


def _inside(parts: tuple[str, ...], base: tuple[str, ...]) -> bool:
    return len(parts) >= len(base) and parts[: len(base)] == base


def _cloud_folder(part: str) -> bool:
    return any(marker in part for marker in CLOUD_MARKERS) or _BOX.fullmatch(part) is not None


def check_backup_root(value: str, *, checkout: str | None, userprofile: str | None) -> None:
    """Refuse a host backup path with ``backup_root_refused`` (2.4, M3).

    Refused: not an absolute local path; inside ``checkout`` (also refused when the checkout is
    unknown, so the check cannot be skipped); under ``<userprofile>\\OneDrive*``; any folder
    whose name holds a cloud-sync marker. Paths are compared case-insensitively.
    """
    parts = _parts(value)
    base = _parts(checkout)
    if parts is None or base is None or len(parts) < 2 or _inside(parts, base):
        raise HomeLayoutError(BACKUP_ROOT_REFUSED)
    profile = _parts(userprofile) if userprofile else None
    if (
        profile is not None
        and _inside(parts, profile)
        and len(parts) > len(profile)
        and parts[len(profile)].startswith("onedrive")
    ):
        raise HomeLayoutError(BACKUP_ROOT_REFUSED)
    if any(_cloud_folder(part) for part in parts[1:]):
        raise HomeLayoutError(BACKUP_ROOT_REFUSED)


def check_backup_roots(environ: Mapping[str, str] | None = None) -> None:
    """``PHI_BACKUP_ROOT`` (required) and ``PHI_BACKUP_COPY_ROOT`` (optional), as Compose passes
    them with ``PHI_CHECKOUT`` and ``PHI_USERPROFILE`` (2.4; the names ``backup_jobs`` reads).
    ``USERPROFILE`` is read only when ``PHI_USERPROFILE`` is unset (a host-side call)."""
    environ = os.environ if environ is None else environ
    checkout = environ.get("PHI_CHECKOUT")
    userprofile = environ.get("PHI_USERPROFILE") or environ.get("USERPROFILE")
    check_backup_root(
        environ.get("PHI_BACKUP_ROOT", ""), checkout=checkout, userprofile=userprofile
    )
    copy = environ.get("PHI_BACKUP_COPY_ROOT")
    if copy is not None and copy.strip():
        check_backup_root(copy, checkout=checkout, userprofile=userprofile)
