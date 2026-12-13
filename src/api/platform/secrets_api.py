"""Write-only owner-entered secrets (CONTAINER_PLATFORM.md 5.3, 4.10, rev. 3 L7; CONT-09).

The owner pastes OpenRouter keys on the System page (``PUT /v1/system/secrets/{name}``) or, once,
through ``python -m api.platform.cli secret set <name>`` with the value on stdin (L7). Both use
this module, so the validation and the write path are the same.

* **Registry.** :data:`OWNER_SECRETS`: the page's name (``openrouter-job`` ...), the key file's
  registry name (``openrouter-job-key`` ..., the names ``research.config`` and
  ``openrouter_client`` read) and the key volume. A lookup accepts either name.
* **Values.** 20 to 256 printable ASCII characters without whitespace, and for OpenRouter
  ``sk-or-v1-[A-Za-z0-9]{32,128}``. Every refusal is a fixed code (``empty``, ``too_long``,
  ``invalid_format``); no message, exception or log line ever holds the value.
* **Write.** ``<volume>/<file name>/key``: a temporary file created ``O_CREAT | O_EXCL |
  O_NOFOLLOW`` with mode 0600 next to it, written, ``fsync``-ed, set to its final mode (0440; the
  volume's set-group-ID directory gives it the consumer's group), then ``rename``-d over ``key``,
  and the directory ``fsync``-ed. Every name is opened relative to a directory descriptor where
  the platform supports it (``openat``), and a symbolic link is refused.
* **Reads.** Nothing here returns a value, prefix, suffix, length or hash. The key status comes
  from ``GET /api/v1/key`` through :class:`KeyChecker`: at most once per key every 5 minutes
  (``model_client.KeyStatusCache``), in the background, and refreshed on a key write. The
  key's OpenRouter label is never read or shown (it can hold a fragment of the key).
* **Egress.** The check uses ``model_client.https_transport`` unless a test injects one; in
  container mode that tunnels through ``HTTPS_PROXY`` (``http://egress-proxy:3129``, H1) and
  refuses (``proxy-missing``, ``proxy-invalid``) without one.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets as _secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, BinaryIO, TextIO

DASHBOARD_KEYS = "keys-dashboard"
JOB_KEYS = "keys-research-job"
#: Where the key volumes are mounted in the dashboard container (2.4; Dockerfile).
DEFAULT_ROOTS: Mapping[str, Path] = {
    DASHBOARD_KEYS: Path("/run/phi/keys/keys-dashboard"),
    JOB_KEYS: Path("/run/phi/keys/keys-research-job"),
}
KEY_FILE = "key"
KEY_MODE = 0o440
STAGING_MODE = 0o600
SUBDIR_MODE = 0o750
MIN_CHARS = 20
MAX_CHARS = 256
#: The most a body or a stdin line may hold (5.3: 1 KiB).
MAX_BODY_BYTES = 1024
STATUS_SECONDS = 300.0

_PRINTABLE = re.compile(r"[\x21-\x7e]+")
_OPENROUTER = re.compile(r"sk-or-v1-[A-Za-z0-9]{32,128}")
_NAME = re.compile(r"[a-z0-9-]{3,48}")

#: ``verify_code`` values (the page maps each to fixed text).
VERIFY_CODES = ("ok", "pending", "invalid", "no_credit", "unreachable", "rate_limited")
#: Result codes of the CLI's ``GET /api/v1/key`` check (4.10 L7).
CHECK_CODES = ("verified", "unauthorised", "no_credit", "unreachable")


class SecretError(Exception):
    """A refusal with a fixed ``code``. ``status`` is the HTTP status the routes answer."""

    def __init__(self, code: str, status: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class SecretSpec:
    """One owner-entered secret: the page's ``name``, the key file's registry name and volume."""

    name: str
    file_name: str
    volume: str
    consumer: str
    pattern: re.Pattern[str] = _OPENROUTER


OWNER_SECRETS: tuple[SecretSpec, ...] = (
    SecretSpec("openrouter-job", "openrouter-job-key", JOB_KEYS, "research-worker"),
    SecretSpec("openrouter-ask", "openrouter-ask-key", DASHBOARD_KEYS, "dashboard"),
    SecretSpec("openrouter-lab", "openrouter-lab-key", DASHBOARD_KEYS, "dashboard"),
    SecretSpec("openrouter-askme", "openrouter-askme-key", DASHBOARD_KEYS, "dashboard"),
)


def lookup(name: object) -> SecretSpec | None:
    """The spec for a page name or a key file's registry name; ``None`` for anything else."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return None
    for spec in OWNER_SECRETS:
        if name in (spec.name, spec.file_name):
            return spec
    return None


# --------------------------------------------------------------------------- values


def validate_value(spec: SecretSpec, value: object) -> str:
    """The value, or :class:`SecretError` with a fixed code. The value is never in the error."""
    if not isinstance(value, str) or not value:
        raise SecretError("empty")
    if len(value) > MAX_CHARS:
        raise SecretError("too_long")
    if len(value) < MIN_CHARS or not _PRINTABLE.fullmatch(value):
        raise SecretError("invalid_format")
    if not spec.pattern.fullmatch(value):
        raise SecretError("invalid_format")
    return value


def read_line(stream: BinaryIO, *, limit: int = MAX_BODY_BYTES) -> str:
    """Exactly one line from ``stream`` (L7): a UTF-8 byte order mark, the trailing LF or CRLF
    and nothing else are removed. Refuses ``empty``, ``too_long`` (over ``limit`` bytes before
    the line break), ``multiple_lines`` (more text after the first line) and ``not_ascii``."""
    data = stream.read(limit + 3)
    if not isinstance(data, bytes):
        raise SecretError("not_ascii")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    line, newline, rest = data.partition(b"\n")
    if not newline and len(line) > limit:
        raise SecretError("too_long")
    if newline:
        tail = rest + stream.read(limit)
        if tail.strip(b"\r\n\t "):
            raise SecretError("multiple_lines")
    line = line.removesuffix(b"\r")
    if len(line) > limit:
        raise SecretError("too_long")
    if not line:
        raise SecretError("empty")
    try:
        return line.decode("ascii")
    except UnicodeDecodeError:
        raise SecretError("not_ascii") from None


# --------------------------------------------------------------------------- files


def _use_dir_fd() -> bool:
    return os.name != "nt" and os.open in os.supports_dir_fd


class SecretFiles:
    """The key files of :data:`OWNER_SECRETS` under ``roots`` (a volume name to a directory)."""

    def __init__(self, roots: Mapping[str, Path] | None = None) -> None:
        self.roots = {name: Path(path) for name, path in (roots or DEFAULT_ROOTS).items()}

    def path(self, spec: SecretSpec) -> Path:
        return self.roots[spec.volume] / spec.file_name / KEY_FILE

    def _root(self, spec: SecretSpec) -> Path:
        root = self.roots.get(spec.volume)
        if root is None or not root.is_dir() or root.is_symlink():
            raise SecretError("store_unavailable", 503)
        return root

    def write(self, spec: SecretSpec, value: str) -> None:
        """Replace the key file atomically (see the module doc). Refuses with fixed codes."""
        data = (validate_value(spec, value) + "\n").encode("ascii")
        root = self._root(spec)
        try:
            if _use_dir_fd():
                _write_at(root, spec.file_name, data)
            else:
                _write_path(root / spec.file_name, data)
        except SecretError:
            raise
        except OSError:
            raise SecretError("store_unavailable", 503) from None

    def delete(self, spec: SecretSpec) -> bool:
        """Remove the key file (the "revoke locally" rollback of ADR-016); ``False`` if absent."""
        root = self._root(spec)
        try:
            if _use_dir_fd():
                return _delete_at(root, spec.file_name)
            path = root / spec.file_name / KEY_FILE
            if path.is_symlink():
                raise SecretError("store_unavailable", 503)
            if os.name == "nt" and path.exists():
                os.chmod(path, 0o600)  # Windows test runs: a read-only file cannot be removed
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except SecretError:
            raise
        except OSError:
            raise SecretError("store_unavailable", 503) from None

    def stamp(self, spec: SecretSpec) -> tuple[int, int] | None:
        """``(mtime_ns, size)`` of a present key file, else ``None``. Never opens it."""
        try:
            info = os.lstat(self.path(spec))
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return info.st_mtime_ns, info.st_size

    def set_at(self, spec: SecretSpec) -> datetime | None:
        found = self.stamp(spec)
        return None if found is None else datetime.fromtimestamp(found[0] / 1e9, UTC)

    def read_key(self, spec: SecretSpec) -> Any:
        """The key as ``model_client.ApiKey`` (raises ``ModelClientError``)."""
        from ..research import model_client

        return model_client.read_key_file(self.path(spec))


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _staging_name() -> str:
    return f".{KEY_FILE}.{_secrets.token_hex(8)}.tmp"


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_NEW_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def _open_subdir(root_fd: int, name: str, *, create: bool) -> int:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, SUBDIR_MODE, dir_fd=root_fd)
    descriptor = os.open(name, _DIR_FLAGS, dir_fd=root_fd)  # O_NOFOLLOW: no symlinked folder
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise SecretError("store_unavailable", 503)
    return descriptor


def _write_at(root: Path, name: str, data: bytes) -> None:
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        sub_fd = _open_subdir(root_fd, name, create=True)
        try:
            staging = _staging_name()
            descriptor = os.open(staging, _NEW_FLAGS, STAGING_MODE, dir_fd=sub_fd)
            try:
                try:
                    _write_all(descriptor, data)
                    os.fsync(descriptor)
                    os.fchmod(descriptor, KEY_MODE)
                finally:
                    os.close(descriptor)
                os.replace(staging, KEY_FILE, src_dir_fd=sub_fd, dst_dir_fd=sub_fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(staging, dir_fd=sub_fd)
                raise
            with contextlib.suppress(OSError):
                os.fsync(sub_fd)
        finally:
            os.close(sub_fd)
    finally:
        os.close(root_fd)


def _delete_at(root: Path, name: str) -> bool:
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        try:
            sub_fd = _open_subdir(root_fd, name, create=False)
        except FileNotFoundError:
            return False
        try:
            info = os.lstat(KEY_FILE, dir_fd=sub_fd)
            if stat.S_ISLNK(info.st_mode):
                raise SecretError("store_unavailable", 503)
            os.unlink(KEY_FILE, dir_fd=sub_fd)
            with contextlib.suppress(OSError):
                os.fsync(sub_fd)
            return True
        finally:
            os.close(sub_fd)
    finally:
        os.close(root_fd)


def _write_path(folder: Path, data: bytes) -> None:
    """The same steps by path, for platforms without ``dir_fd`` (the Windows test runs)."""
    if folder.is_symlink():
        raise SecretError("store_unavailable", 503)
    folder.mkdir(mode=SUBDIR_MODE, exist_ok=True)
    staging = folder / _staging_name()
    target = folder / KEY_FILE
    if target.is_symlink():
        raise SecretError("store_unavailable", 503)
    descriptor = os.open(staging, _NEW_FLAGS, STAGING_MODE)
    try:
        try:
            _write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.chmod(staging, KEY_MODE)
        if os.name == "nt" and target.exists():
            os.chmod(target, 0o600)  # a read-only target cannot be replaced on Windows
        os.replace(staging, target)
    except BaseException:
        if os.name == "nt":
            with contextlib.suppress(OSError):
                os.chmod(staging, 0o600)
        staging.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- key status


def _amount(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def status_fields(status: Any) -> dict[str, Any]:
    """``model_client.KeyStatus`` as the page's fields: ``verify_code``, ``limit_remaining_usd``
    (decimal text or ``None``) and ``unlimited``. The label is never part of it."""
    state = getattr(status, "state", None)
    remaining = getattr(status, "limit_remaining_usd", None)
    if state == "no_limit":
        return {"verify_code": "ok", "limit_remaining_usd": None, "unlimited": True}
    if state == "limited":
        amount = _amount(remaining)
        code = "no_credit" if amount is not None and amount <= 0 else "ok"
        return {"verify_code": code, "limit_remaining_usd": remaining, "unlimited": False}
    failure = getattr(status, "code", None)
    code = {
        "key-rejected": "invalid",
        "forbidden": "invalid",
        "key-invalid": "invalid",
        "key-unreadable": "invalid",
        "key-missing": "invalid",
        "credits-exhausted": "no_credit",
        "rate-limited": "rate_limited",
    }.get(failure, "unreachable")
    return {"verify_code": code, "limit_remaining_usd": None, "unlimited": False}


def check_code(fields: Mapping[str, Any]) -> str:
    """The CLI's result code for :func:`status_fields` (``verified``, ``unauthorised``,
    ``no_credit`` or ``unreachable``)."""
    return {"ok": "verified", "invalid": "unauthorised", "no_credit": "no_credit"}.get(
        fields.get("verify_code"), "unreachable"
    )


class KeyChecker:
    """The key status of each owner-entered key, checked in the background (4.10 L5).

    :meth:`status` never waits for the network: it answers ``pending`` while a check runs.
    A check runs when a key file changed (its ``mtime`` and size), or after 5 minutes.
    ``run`` starts a check (a daemon thread by default; tests run it inline). ``on_result``
    receives ``(spec, fields, checked_at)`` after each check, for ``ops.secret_status``.
    """

    def __init__(
        self,
        files: SecretFiles,
        *,
        transport: Callable[[Any], Any] | None = None,
        run: Callable[[Callable[[], None]], None] | None = None,
        on_result: Callable[[SecretSpec, Mapping[str, Any], datetime], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        seconds: float = STATUS_SECONDS,
    ) -> None:
        self.files = files
        self._sleep = sleep
        self._transport = transport
        self._run = run or _start_thread
        self._on_result = on_result
        self._clock = clock
        self._now = now
        self._seconds = seconds
        self._lock = threading.Lock()
        self._results: dict[str, tuple[tuple[int, int], float, dict[str, Any], datetime]] = {}
        self._running: set[str] = set()
        self._cache: Any = None

    def _key_cache(self) -> Any:
        from ..research import model_client

        if self._cache is None:
            self._cache = model_client.KeyStatusCache(
                transport=self._transport, clock=self._clock, sleep=self._sleep,
                now=self._now, seconds=self._seconds,
            )  # fmt: skip
        return self._cache

    def invalidate(self, spec: SecretSpec) -> None:
        with self._lock:
            self._results.pop(spec.name, None)
            if self._cache is not None:
                self._cache.invalidate(spec.name)

    def status(self, spec: SecretSpec) -> dict[str, Any] | None:
        """``None`` without a key file; otherwise ``verify_code``, ``verified_at`` (ISO or
        ``None``), ``limit_remaining_usd`` and ``unlimited``."""
        stamp = self.files.stamp(spec)
        if stamp is None:
            return None
        with self._lock:
            found = self._results.get(spec.name)
            fresh = (
                found is not None
                and found[0] == stamp
                and 0 <= self._clock() - found[1] < self._seconds
            )
            start = not fresh and spec.name not in self._running
            if start:
                self._running.add(spec.name)
        if start:
            self._run(lambda: self._check(spec, stamp))
            with self._lock:
                found = self._results.get(spec.name)
        if found is None or found[0] != stamp:
            return {"verify_code": "pending", "verified_at": None,
                    "limit_remaining_usd": None, "unlimited": False}  # fmt: skip
        return {**found[2], "verified_at": found[3].isoformat()}

    def check_now(self, spec: SecretSpec) -> dict[str, Any]:
        """One check, waited for (the CLI). Returns :func:`status_fields`."""
        from ..research import model_client

        try:
            key = self.files.read_key(spec)
        except model_client.ModelClientError as error:
            return status_fields(model_client.KeyStatus(spec.name, "unverified", code=error.code))
        selection = model_client.KeySelection(key, spec.name)
        self._key_cache().invalidate(spec.name)
        return status_fields(self._key_cache().status(selection))

    def _check(self, spec: SecretSpec, stamp: tuple[int, int]) -> None:
        try:
            fields = self.check_now(spec)
        except Exception:  # noqa: BLE001 - any failure is "unreachable"; nothing else is kept
            fields = {"verify_code": "unreachable", "limit_remaining_usd": None,
                      "unlimited": False}  # fmt: skip
        checked = self._now().astimezone(UTC)
        with self._lock:
            self._results[spec.name] = (stamp, self._clock(), fields, checked)
            self._running.discard(spec.name)
        if self._on_result is not None:
            with contextlib.suppress(Exception):
                self._on_result(spec, fields, checked)


def _start_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="phi-key-check", daemon=True).start()


# --------------------------------------------------------------------------- CLI (L7)


def cli_secret_set(
    arguments: Sequence[str],
    *,
    stdin: BinaryIO | None = None,
    out: TextIO | None = None,
    files: SecretFiles | None = None,
    checker: KeyChecker | None = None,
    record: Callable[[SecretSpec], None] | None = None,
) -> int:
    """``secret set <name>``: one line from stdin, stored, then checked (4.10 L7).

    Prints exactly one result code per line and nothing else: the store code (``stored`` or a
    refusal), then, after ``stored``, the ``GET /api/v1/key`` code (:data:`CHECK_CODES`). A
    value given on the command line is refused unread (``argv_value_refused``). Exit codes: 0
    stored and verified; 2 stored but not verified; 3 refused; 4 the key volume is unavailable.
    ``record`` updates ``ops.secret_status`` (its failure does not change the outcome).
    """
    out = out if out is not None else sys.stdout
    stdin = stdin if stdin is not None else sys.stdin.buffer

    def say(code: str) -> None:
        print(code, file=out, flush=True)

    if len(arguments) > 1:
        say("argv_value_refused")
        return 3
    if len(arguments) != 1:
        say("usage")
        return 3
    spec = lookup(arguments[0])
    if spec is None:
        say("unknown_secret")
        return 3
    files = files or SecretFiles()
    try:
        value = read_line(stdin)
        files.write(spec, value)
    except SecretError as error:
        say(error.code)
        return 4 if error.status == 503 else 3
    del value
    say("stored")
    if record is not None:
        with contextlib.suppress(Exception):
            record(spec)
    if checker is None:
        checker = KeyChecker(files)
    try:
        code = check_code(checker.check_now(spec))
    except Exception:  # noqa: BLE001 - the transport or proxy refused; never the value
        code = "unreachable"
    say(code)
    return 0 if code == "verified" else 2


__all__ = [
    "CHECK_CODES",
    "OWNER_SECRETS",
    "VERIFY_CODES",
    "KeyChecker",
    "SecretError",
    "SecretFiles",
    "SecretSpec",
    "check_code",
    "cli_secret_set",
    "lookup",
    "read_line",
    "status_fields",
    "validate_value",
]
