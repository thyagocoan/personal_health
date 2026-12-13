"""Ask me switches, the sharing gate and the single-process guard (ASK_ME C1, C8, M2, N3, L3).

Design: docs/architecture/ASK_ME.md §2.2 step 1, C8, §8.1 (`PUT /v1/askme/switches`,
`POST /v1/askme/resume-sharing`), ADR-022. ASKME-08.

**Switches (C8).** `askme.enabled` and `askme.owner_data_enabled` live in the `askme` section of
`research-ui.json` (`config-ui/research-ui.json` in container mode). :class:`SwitchFile` re-reads
them on every request through `config.load_ui`, cached by the file's modification time and
size; a missing, unreadable or invalid file means **off** (`readable` False). They are written
only by :meth:`SwitchFile.write` (the switch route): the whole file is read, the `askme`
section changed and its `revision` raised, the new document is validated as `load_ui` would
validate it, and the file is replaced atomically (temporary file, fsync, `os.replace`) under
:data:`CONFIG_WRITE_LOCK`, the one lock of every writer of `research-ui.json` in this process
(the System page's spend caps, `platform.system_routes._rewrite_config`, take it too), so the
whole file is re-read under it and a concurrent caps write cannot put back an older `askme`
section (ASKME-13 L5). A stale revision raises `RevisionConflict`. The consent checks and the
share-log row are the route's.

**Sharing gate (M2, N3).** :class:`SharingGate` is stopped when the process's
`share_switch.StopLatch` is set **or** a fresh read of `health.sharing_state`
(`AskMeStore.sharing_state`) says stopped or fails. It is read on every owner-data request, so
a stop written by another process holds on the next request; a persisted stop seen there is also
loaded into the latch, so the in-memory latch the other features check agrees with the store.
:func:`bind_latch` gives the latch its persistence hook (`AskMeStore.set_sharing`) and loads the
persisted state; an unreadable row loads as stopped. :func:`stop_sharing` and
:func:`resume_sharing` are the one stop and resume path of the Ask me and System routes
(ASKME-09): both go through the latch and its hook, so the latch and the store never disagree
except in the fail-closed direction (a stop that could not be saved still holds in memory).

**Single process (L3, C1).** Preview IDs and the velocity counter live in process memory, so
Ask me runs in one dashboard process only. :class:`ProcessGuard` holds a session-level
PostgreSQL advisory lock on its own connection for the life of the process and refuses when
another process holds it, or when the environment asks uvicorn for more than one worker
(`WEB_CONCURRENCY`). The routes answer 503 `askme_multi_process` while it is not held. At most
every `RECHECK_SECONDS` a request asks the held session whether it still holds the lock
(`pg_locks`); a dropped session (and so a lost lock) is closed and the lock taken again, and the
routes refuse until that succeeds.

**Lifecycle (ASKME-09).** :class:`AskMeLifecycle` is what the dashboard starts and stops: the
latch binding (retried while the database is not reachable, so a database that is starting is
never mistaken for an unreadable row), the process lock, the start-up recovery of pending
turns, the deletion ledger file, the owner index thread and the periodic price refresh.

Nothing here logs, and no exception carries a value from a file or the database.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..localdb.contracts import LocalStorageUnavailable, RevisionConflict
from ..research import config, share_switch

MAX_FILE_BYTES = 64 * 1024
WORKERS_VARIABLE = "WEB_CONCURRENCY"
#: The process lock name, derived as the store's advisory lock keys are (`askme_store`).
PROCESS_LOCK_NAME = "phi.localdb.askme.process"
#: L3: how often (seconds, at most) a request re-checks that the held session keeps the lock.
RECHECK_SECONDS = 5.0
#: Start-up: waits between attempts to load the persisted latch while the database is not
#: reachable; the last one repeats.
BIND_RETRY_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)
#: The periodic price refresh: how often the dashboard's price table is checked (it is fetched
#: again only when due, `model_client.DashboardPrices`).
PRICE_REFRESH_SECONDS = 900.0
#: D3 (Windows): another handle on `research-ui.json` (a reader, an editor, the indexer)
#: briefly refuses a read or `os.replace` with PermissionError; such a failure is tried again
#: after these waits (seconds) before it counts.
TRANSIENT_RETRY_SECONDS = (0.02, 0.05, 0.1, 0.2, 0.4)
#: L5: held by every writer of `research.json` / `research-ui.json` in this process
#: (`SwitchFile.write` and `platform.system_routes._rewrite_config`) from its read of the file
#: to its replace, so no writer replaces the file from a copy read before another's write.
CONFIG_WRITE_LOCK = threading.Lock()


def _lock_key(name: str) -> int:
    return int.from_bytes(sha256(name.encode("ascii")).digest()[:8], "big", signed=True)


PROCESS_LOCK_KEY = _lock_key(PROCESS_LOCK_NAME)


def _lock_parts(key: int) -> tuple[int, int]:
    """A bigint advisory key as `pg_locks` shows it: (classid, objid), objsubid 1."""
    unsigned = key & 0xFFFF_FFFF_FFFF_FFFF
    return unsigned >> 32, unsigned & 0xFFFF_FFFF


# This session still holds the process lock (a dropped session has released it).
_LOCK_STILL_HELD = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks WHERE locktype = 'advisory'"
    " AND pid = pg_catalog.pg_backend_pid() AND granted AND objsubid = 1"
    " AND classid = %s::oid AND objid = %s::oid)"
)


class SwitchesUnavailable(Exception):
    """The switch file cannot be read or written; ``code`` is fixed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Switches:
    enabled: bool = False
    owner_data_enabled: bool = False
    revision: int | None = None
    readable: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "owner_data_enabled": self.owner_data_enabled,
            "revision": self.revision,
        }


OFF = Switches()


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


class SwitchFile:
    """`askme.enabled` and `askme.owner_data_enabled`, re-read per request (C8)."""

    def __init__(
        self,
        profile: Path,
        *,
        checkout: Path = config.CHECKOUT,
        environ: Mapping[str, str] | None = None,
        layout: config.ContainerLayout | None = None,
    ):
        self.profile = Path(profile)
        self._checkout = checkout
        self._environ = environ
        self._layout = layout
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._value = OFF

    def _container(self) -> bool:
        return config.container_mode(self._environ)

    def path(self) -> Path:
        if self._container():
            return Path((self._layout or config.CONTAINER).ui_config) / config.UI_CONFIG_FILE
        return config.ui_config_path(self.profile)

    def _load(self) -> Switches:
        loaded = config.load_ui(
            self.profile,
            checkout=self._checkout,
            environ=self._environ,
            layout=self._layout,
        )
        return Switches(
            loaded.askme.enabled is True,
            loaded.askme.owner_data_enabled is True,
            loaded.askme.revision,
            True,
        )

    def read(self) -> Switches:
        """The switches as the file says now; anything unreadable is off (`readable` False).

        A failed read is tried again briefly (`TRANSIENT_RETRY_SECONDS`: on Windows a writer's
        replace can refuse a reader for a moment) and is never cached, so the next request
        reads the file again (D3)."""
        stamp = _stamp(self.path())
        with self._lock:
            if stamp is None:
                self._stamp, self._value = None, OFF
                return OFF
            if stamp == self._stamp:
                return self._value
            for wait in (*TRANSIENT_RETRY_SECONDS, None):
                try:
                    value = self._load()
                except Exception:  # noqa: BLE001 - read or parse error: off, the cause dropped
                    if wait is None:
                        self._stamp, self._value = None, OFF
                        return OFF
                    time.sleep(wait)
                    stamp = _stamp(self.path())
                    continue
                self._stamp, self._value = stamp, value
                return value
            return OFF  # pragma: no cover - the loop returns

    def _parse(self, data: Mapping[str, Any]) -> config.UiConfig:
        if self._container():
            layout = self._layout or config.CONTAINER
            return config.parse_ui(
                Path(layout.ui_config),
                data,
                checkout=self._checkout,
                container=layout,
                environ=self._environ,
            )
        storage = self.profile.expanduser().resolve() / "storage"
        return config.parse_ui(storage, data, checkout=self._checkout)

    def write(self, changes: Mapping[str, bool], revision: int) -> Switches:
        """Change `enabled` and/or `owner_data_enabled` at `revision` (the one last read).

        Raises `RevisionConflict` for a stale revision and `SwitchesUnavailable` when the file
        cannot be read, does not validate or cannot be replaced (nothing is changed then)."""
        if not set(changes) <= {"enabled", "owner_data_enabled"} or not all(
            type(value) is bool for value in changes.values()
        ):
            raise ValueError("switch changes")
        path = self.path()
        with CONFIG_WRITE_LOCK:
            try:
                raw = _transient(lambda: _read_limited(path))
            except OSError:
                raise SwitchesUnavailable("switches_unavailable") from None
            if len(raw) > MAX_FILE_BYTES:
                raise SwitchesUnavailable("switches_unavailable")
            try:
                data = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(data, dict):
                    raise TypeError("ui-config-invalid")
                current = self._parse(data).askme
            except Exception:  # noqa: BLE001 - an invalid file is never rewritten
                raise SwitchesUnavailable("switches_unavailable") from None
            if current.revision != revision:
                raise RevisionConflict
            section = dict(data.get("askme") or {})
            section.update(
                {
                    "enabled": changes.get("enabled", current.enabled),
                    "owner_data_enabled": changes.get(
                        "owner_data_enabled", current.owner_data_enabled
                    ),
                    "revision": current.revision + 1,
                }
            )
            updated = {**data, "askme": section}
            try:
                written = self._parse(updated).askme
            except Exception:  # noqa: BLE001 - never write a document load_ui would refuse
                raise SwitchesUnavailable("switches_unavailable") from None
            _replace(path, json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
        with self._lock:
            self._stamp = None  # the next read loads the new file
        return Switches(written.enabled, written.owner_data_enabled, written.revision, True)


def _read_limited(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_FILE_BYTES + 1)


def _transient(action: Callable[[], Any]) -> Any:
    """`action()`, tried again after each of `TRANSIENT_RETRY_SECONDS` while it raises
    PermissionError (Windows sharing violations, D3); other errors and the last failure
    propagate."""
    for wait in TRANSIENT_RETRY_SECONDS:
        try:
            return action()
        except PermissionError:
            time.sleep(wait)
    return action()


def _replace(path: Path, text: str) -> None:
    """Write `text` beside `path`, fsync, then replace `path` (keeping its permission bits)."""
    directory = path.parent
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = None
    try:
        handle, temporary = tempfile.mkstemp(prefix=".askme-", suffix=".tmp", dir=directory)
    except OSError:
        raise SwitchesUnavailable("switches_unavailable") from None
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(temporary, mode)
        _transient(lambda: os.replace(temporary, path))
    except OSError:
        with suppress(OSError):
            os.unlink(temporary)
        raise SwitchesUnavailable("switches_unavailable") from None


# --------------------------------------------------------------------------- sharing


class SharingGate:
    """Stopped when the latch is set, or `health.sharing_state` says stopped or cannot be read
    (N3). `store` is an `AskMeStore` (or None: then only the latch counts, and a missing store
    means stopped)."""

    def __init__(self, latch: share_switch.StopLatch, store: Any):
        self.latch = latch
        self.store = store

    def state(self) -> dict[str, Any]:
        """``{"stopped", "changed_at", "readable"}`` from a fresh read."""
        try:
            persisted = self.store.sharing_state()
        except Exception:  # noqa: BLE001 - fail closed: unreadable means stopped
            return {"stopped": True, "changed_at": None, "readable": False}
        if persisted["stopped"] and not self.latch.stopped:
            # A stop recorded elsewhere: the in-memory latch the other features check follows
            # it (`load` never clears, and nothing is written).
            self.latch.load(True)
        return {
            "stopped": bool(persisted["stopped"]) or self.latch.stopped,
            "changed_at": persisted.get("changed_at"),
            "readable": True,
        }

    def stopped(self) -> bool:
        if self.latch.stopped:
            return True
        return self.state()["stopped"]


def persist_to(latch: share_switch.StopLatch, store: Any) -> None:
    """Give `latch` the persistence hook `store.set_sharing` (M2a)."""

    def persist(stopped: bool) -> None:
        store.set_sharing(stopped)

    latch.set_persistence(persist)


def bind_latch(
    latch: share_switch.StopLatch, store: Any, *, wait_for_database: bool = False
) -> bool | None:
    """Give `latch` the persistence hook `store.set_sharing` and load the persisted state.

    Returns the loaded value (True: stopped). An unreadable `sharing_state` loads as stopped
    (N3). With `wait_for_database`, a database that cannot be reached (`LocalStorageUnavailable`:
    starting, down, schema behind) loads nothing and returns None, so the caller tries again
    later instead of turning a start-up race into a stop. For ASKME-09 at start-up; the Ask me
    routes also check the store on every request."""
    persist_to(latch, store)
    try:
        stopped: bool | None = bool(store.sharing_state()["stopped"])
    except LocalStorageUnavailable:
        if wait_for_database:
            return None
        stopped = None
    except Exception:  # noqa: BLE001 - unreadable: stopped
        stopped = None
    latch.load(stopped)
    return latch.stopped


def stop_sharing(latch: share_switch.StopLatch, store: Any) -> bool:
    """The stop path of the System page (M2a): the latch at once, then the hook records it in
    `health.sharing_state` with its share row. Returns False when the stop could not be saved
    (it then holds in memory until a restart)."""
    if store is not None and not latch.persistent:
        persist_to(latch, store)
    return latch.stop()


def resume_sharing(latch: share_switch.StopLatch, store: Any) -> dict[str, Any]:
    """The one resume path (Ask me and System routes, M2a), after the owner's typed confirmation:
    `latch.resume()` records `stopped = false` and the `sharing_resumed` row through the hook,
    then clears the latch. A failed write raises (the store's error, or `LatchNotPersisted`
    without a store) and leaves sharing stopped. Returns a fresh :meth:`SharingGate.state`."""
    if store is not None and not latch.persistent:
        persist_to(latch, store)
    latch.resume()
    return SharingGate(latch, store).state()


# --------------------------------------------------------------------------- one process


class ProcessGuard:
    """L3: Ask me in one process. `connect` returns a new psycopg connection (autocommit) as
    `phi_app` (or any object with `execute` and `close`, such as :func:`pool_session`); the lock
    is held on it until `release`. Tests inject a fake connection.

    While held, `acquire` re-checks at most every `recheck_seconds` that the session still holds
    the lock (`pg_locks`, this backend). A failed or negative check drops the connection (after
    a best-effort unlock) and takes the lock again on a new one; until that succeeds the routes
    refuse ("multi_process" when another process took it meanwhile, "storage" otherwise)."""

    def __init__(
        self,
        connect: Callable[[], Any] | None,
        *,
        environ: Mapping[str, str] | None = None,
        recheck_seconds: float = RECHECK_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._connect = connect
        self._environ = os.environ if environ is None else environ
        self._recheck = recheck_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._connection: Any = None
        self._checked_at: float | None = None
        self._closed = False
        self.reason: str | None = "not_started"
        #: How many times a held lock was found lost (for the status and tests).
        self.lost = 0

    @property
    def held(self) -> bool:
        return self._connection is not None

    def _workers(self) -> int:
        raw = str(self._environ.get(WORKERS_VARIABLE, "") or "").strip()
        if not raw:
            return 1
        return int(raw) if raw.isascii() and raw.isdecimal() else 2

    def _still_held(self) -> bool:
        """Called under `_lock` with a connection: the lock is still this session's."""
        now = self._clock()
        if self._checked_at is not None and 0 <= now - self._checked_at < self._recheck:
            return True
        try:
            row = self._connection.execute(
                _LOCK_STILL_HELD, _lock_parts(PROCESS_LOCK_KEY)
            ).fetchone()
            held = bool(row[0])
        except Exception:  # noqa: BLE001 - a dropped session: the lock is gone with it
            held = False
        if held:
            self._checked_at = now
        return held

    def _drop(self) -> None:
        """Called under `_lock`: forget a connection whose lock is gone."""
        connection, self._connection, self._checked_at = self._connection, None, None
        self.lost += 1
        self.reason = "storage"
        # A live session that somehow lost the check must not go back to a pool still holding
        # the lock; a dead one fails here harmlessly.
        with suppress(Exception):
            connection.execute("SELECT pg_advisory_unlock(%s)", (PROCESS_LOCK_KEY,))
        with suppress(Exception):
            connection.close()

    def acquire(self) -> bool:
        """Take the process lock once; True while held. Refuses (False, `reason`
        "multi_process") with more than one worker or when another process holds the lock,
        and ("storage") when the database cannot be reached or after `release`."""
        with self._lock:
            if self._connection is not None:
                if self._still_held():
                    return True
                self._drop()
            if self._closed:
                self.reason = "storage"
                return False
            if self._workers() != 1:
                self.reason = "multi_process"
                return False
            if self._connect is None:
                self.reason = "storage"
                return False
            try:
                connection = self._connect()
            except Exception:  # noqa: BLE001 - reported as a code only
                self.reason = "storage"
                return False
            try:
                row = connection.execute(
                    "SELECT pg_try_advisory_lock(%s)", (PROCESS_LOCK_KEY,)
                ).fetchone()
                taken = bool(row[0])
            except Exception:  # noqa: BLE001
                with suppress(Exception):
                    connection.close()
                self.reason = "storage"
                return False
            if not taken:
                with suppress(Exception):
                    connection.close()
                self.reason = "multi_process"
                return False
            self._connection = connection
            self._checked_at = self._clock()
            self.reason = None
            return True

    def release(self) -> None:
        """Unlock and close (dashboard shutdown); later calls to `acquire` refuse."""
        with self._lock:
            connection, self._connection = self._connection, None
            self._closed = True
            self.reason = "not_started"
        if connection is not None:
            with suppress(Exception):
                connection.execute("SELECT pg_advisory_unlock(%s)", (PROCESS_LOCK_KEY,))
            with suppress(Exception):
                connection.close()


class _PoolSession:
    """One connection borrowed from a `LocalPool` for as long as the process lock is held:
    verified like every pooled connection, and given back on `close`."""

    def __init__(self, pool: Any):
        self._borrowed = pool.connection()
        self._connection = self._borrowed.__enter__()

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._connection.execute(*args, **kwargs)

    def close(self) -> None:
        borrowed, self._borrowed = self._borrowed, None
        if borrowed is not None:
            borrowed.__exit__(None, None, None)


def pool_session(pool: Any) -> Callable[[], Any]:
    """The `connect` of a :class:`ProcessGuard` over the dashboard's `phi_app` pool."""
    return lambda: _PoolSession(pool)


# --------------------------------------------------------------------------- lifecycle


class AskMeLifecycle:
    """What the dashboard starts with Ask me and stops at shutdown (ASKME-09).

    `start` gives the latch its hook at once (no database), starts the owner index thread
    (`index_thread`: it runs passes only while `askme.enabled`) and one helper thread that

    1. loads the persisted latch (:func:`bind_latch` with `wait_for_database`), retrying while
       the database cannot be reached, so a persisted stop holds as soon as it can be read;
    2. then takes the process lock (`process.acquire`), closes turns left pending by an earlier
       process (`store.recover_pending`) and creates the deletion ledger file if missing
       (`ledger.ensure`), each best effort (the routes check again on use);
    3. then calls `refresh_prices` every `price_seconds` (the periodic price refresh).

    `stop` ends the helper thread and the index thread and releases the process lock. Nothing
    here raises into the app or logs.
    """

    def __init__(
        self,
        *,
        latch: share_switch.StopLatch,
        store: Any,
        process: ProcessGuard | None = None,
        index_thread: Any = None,
        ledger: Any = None,
        refresh_prices: Callable[[], Any] | None = None,
        retry_seconds: Sequence[float] = BIND_RETRY_SECONDS,
        price_seconds: float = PRICE_REFRESH_SECONDS,
    ):
        self.latch = latch
        self.store = store
        self.process = process
        self.index_thread = index_thread
        self.ledger = ledger
        self.refresh_prices = refresh_prices
        self._retry = tuple(retry_seconds) or (1.0,)
        self._price_seconds = price_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="askme-start", daemon=True)
        #: The loaded latch value once read (True: stopped), None before.
        self.loaded: bool | None = None
        #: Set once the start-up steps after the binding ran.
        self.ready = threading.Event()

    def start(self) -> None:
        persist_to(self.latch, self.store)
        if self.index_thread is not None:
            with suppress(Exception):
                self.index_thread.start()
        if not self._thread.is_alive() and not self._stop.is_set():
            self._thread.start()

    def _bind(self) -> bool:
        attempt = 0
        while not self._stop.is_set():
            loaded = bind_latch(self.latch, self.store, wait_for_database=True)
            if loaded is not None:
                self.loaded = loaded
                return True
            self._stop.wait(self._retry[min(attempt, len(self._retry) - 1)])
            attempt += 1
        return False

    def _run(self) -> None:
        if not self._bind():
            return
        steps = (
            lambda: self.process is not None and self.process.acquire(),
            self.store.recover_pending,
            lambda: self.ledger is not None and self.ledger.ensure(),
        )
        for step in steps:
            if self._stop.is_set():
                return
            with suppress(Exception):  # each is checked again on use
                step()
        self.ready.set()
        while self.refresh_prices is not None and not self._stop.is_set():
            with suppress(Exception):
                self.refresh_prices()
            self._stop.wait(self._price_seconds)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        if self.index_thread is not None:
            with suppress(Exception):
                self.index_thread.stop(timeout)
        if self.process is not None:
            self.process.release()


__all__ = [
    "CONFIG_WRITE_LOCK",
    "OFF",
    "PROCESS_LOCK_KEY",
    "AskMeLifecycle",
    "ProcessGuard",
    "SharingGate",
    "SwitchFile",
    "Switches",
    "SwitchesUnavailable",
    "bind_latch",
    "persist_to",
    "pool_session",
    "resume_sharing",
    "stop_sharing",
]
