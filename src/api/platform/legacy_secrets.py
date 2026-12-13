"""Secrets and receiver settings from the legacy host profile, for ``init`` (CONT-06).

Design: docs/architecture/CONTAINER_PLATFORM.md 5.1 step 1 and 9.1. The migration overlay
(``compose.platform.migrate.yaml``) mounts, read-only:

* ``/var/lib/phi/legacy/profile``: the host profile (``%LOCALAPPDATA%\\PersonalHealthSync``):
  ``store-key``, ``upload-token``, ``server.pem``, ``server-key.pem``, ``sync-ca.cer``,
  ``profile.json`` and ``storage/secrets/*`` (``scripts/local_storage.py``);
* ``/var/lib/phi/legacy/research-home``: ``secrets/research-*-password``
  (``scripts/research_storage.py``).

and sets ``PHI_IMPORT_LEGACY=1``. :func:`read_secret` reads one registered secret's legacy copy;
:func:`read_profile` the receiver's ``{bind, network, port}``. Files are opened without following
a symbolic link and must be regular files within a size cap. Every refusal is
:class:`LegacyError` with a fixed code and, at most, the registry name; no value, path or
exception text is ever carried.

:func:`valid_value` and :func:`same_value` are the format and comparison rules ``init`` applies
to every copy, legacy or not.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from . import secrets_registry as registry

MAX_SECRET_BYTES = 64 * 1024
MAX_PROFILE_BYTES = 64 * 1024

LEGACY_MISSING = "legacy_missing"
LEGACY_INVALID = "legacy_invalid"
LEGACY_UNAVAILABLE = "legacy_unavailable"

_PASSWORD = re.compile(r"[\x21-\x7e]{20,256}")
_TOKEN = re.compile(r"[\x21-\x7e]{16,256}")
_NEWLINE = b"\r\n"


class LegacyError(Exception):
    """A refused legacy file. ``code`` is fixed; ``name`` is a registry or fixed file name."""

    def __init__(self, code: str, name: str | None = None) -> None:
        self.code = code
        self.name = name
        super().__init__(code if name is None else f"{code}: {name}")


# --------------------------------------------------------------------------- value formats


def _text_line(data: bytes) -> str | None:
    """One line of ASCII with at most one trailing newline (LF or CRLF), else ``None``."""
    body = data[:-2] if data.endswith(b"\r\n") else data[:-1] if data.endswith(b"\n") else data
    if b"\n" in body or b"\r" in body:
        return None
    try:
        return body.decode("ascii")
    except UnicodeDecodeError:
        return None


def valid_value(kind: str, data: bytes) -> bool:
    """Whether ``data`` has the shape of a ``kind`` secret (``secrets_registry.KINDS``)."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_SECRET_BYTES:
        return False
    if kind == "key32":
        return len(data) == 32
    if kind in ("password", "token"):
        text = _text_line(data)
        pattern = _PASSWORD if kind == "password" else _TOKEN
        return text is not None and pattern.fullmatch(text) is not None
    if kind in ("pem_certificate", "der_certificate"):
        from cryptography import x509

        try:
            if kind == "pem_certificate":
                x509.load_pem_x509_certificate(data)
            else:
                x509.load_der_x509_certificate(data)
        except ValueError:
            return False
        return True
    if kind == "pem_private_key":
        from cryptography.hazmat.primitives import serialization

        try:
            serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError):
            return False
        return True
    return False


def same_value(kind: str, first: bytes, second: bytes) -> bool:
    """Equal secrets. Passwords and tokens ignore one trailing newline (every reader strips it)."""
    if kind in ("password", "token"):
        return first.rstrip(_NEWLINE) == second.rstrip(_NEWLINE)
    return first == second


# --------------------------------------------------------------------------- reading


def _read_regular(path: Path, cap: int, name: str) -> bytes | None:
    """The file's bytes, ``None`` when absent; :class:`LegacyError` for anything unsafe."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        if path.is_symlink():
            raise LegacyError(LEGACY_INVALID, name)
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None
    except OSError:
        raise LegacyError(LEGACY_INVALID, name) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > cap:
            raise LegacyError(LEGACY_INVALID, name)
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > cap:
                raise LegacyError(LEGACY_INVALID, name)
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise LegacyError(LEGACY_INVALID, name) from None
    finally:
        os.close(descriptor)


def check_roots(roots: Mapping[str, Path]) -> None:
    """The legacy profile mount must be a real directory (the research home is optional)."""
    profile = roots.get(registry.LEGACY_PROFILE)
    if profile is None or Path(profile).is_symlink() or not Path(profile).is_dir():
        raise LegacyError(LEGACY_UNAVAILABLE)


def read_secret(roots: Mapping[str, Path], secret: registry.Secret) -> bytes | None:
    """The legacy copy of ``secret``: its bytes, or ``None`` when it has no legacy source or an
    optional one is absent. Refuses ``legacy_missing`` (a required file is absent) and
    ``legacy_invalid`` (unsafe file or a value of the wrong shape)."""
    if secret.legacy is None:
        return None
    root_name, relative = secret.legacy
    root = roots.get(root_name)
    data = None
    if root is not None and Path(root).is_dir() and not Path(root).is_symlink():
        data = _read_regular(Path(root).joinpath(*relative.split("/")), MAX_SECRET_BYTES,
                             secret.name)  # fmt: skip
    if data is None:
        if secret.legacy_required:
            raise LegacyError(LEGACY_MISSING, secret.name)
        return None
    if not valid_value(secret.kind, data):
        raise LegacyError(LEGACY_INVALID, secret.name)
    return data


PROFILE_FILE = "profile.json"


def read_profile(roots: Mapping[str, Path]) -> dict | None:
    """The legacy ``profile.json`` as ``{"bind", "network", "port"}``, ``None`` when absent."""
    root = roots.get(registry.LEGACY_PROFILE)
    if root is None:
        return None
    raw = _read_regular(Path(root) / PROFILE_FILE, MAX_PROFILE_BYTES, PROFILE_FILE)
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
        bind = ipaddress.IPv4Address(value["bind"])
        network = ipaddress.IPv4Network(value["network"])
        port = value["port"]
    except (UnicodeDecodeError, ValueError, RecursionError, KeyError, TypeError):
        raise LegacyError(LEGACY_INVALID, PROFILE_FILE) from None
    if bind not in network or type(port) is not int or not 1024 <= port <= 65535:
        raise LegacyError(LEGACY_INVALID, PROFILE_FILE)
    return {"bind": str(bind), "network": str(network), "port": port}


__all__ = [
    "LEGACY_INVALID",
    "LEGACY_MISSING",
    "LEGACY_UNAVAILABLE",
    "LegacyError",
    "check_roots",
    "read_profile",
    "read_secret",
    "same_value",
    "valid_value",
]
