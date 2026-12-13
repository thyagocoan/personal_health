"""The platform worker: runs jobs as child processes, driven through ``phi_ops`` (CONTAINER_PLATFORM.md 4).

CONT-04. ``python -m api.platform.worker --role research|health`` runs in ``research-worker`` and
``health-worker`` from the same image; only the mounted secrets differ. There is no Docker socket:
the web starts, stops and watches jobs by writing command rows, which the worker claims.

Loop (every 0.5 s):

* **Children.** Each job runs as ``python -m <module> ...`` (``jobs.build_argv``) in its own
  process group (``setsid``; on Windows a new process group). Stdin is closed, stderr is
  discarded, stdout is read up to 64 KiB for the JSON report's ``error_codes`` and then
  discarded. When the child exits its whole group is killed, so nothing it started outlives it.
* **Credentials (L2).** The child's environment carries only an allowlist of the worker's
  variables, the run's ``PHI_OPS_*`` reporter variables and ``PHI_SECRET_<NAME>`` paths for the
  credentials its spec names. **Per-child credential paths are not a security boundary**: the
  child is the same user in the same container and can read every file the worker can. They
  reduce accidents; the container (mounts and networks) is the boundary.
* **Cancel ladder** (4.5). SIGINT to the group (CTRL_BREAK on Windows), SIGTERM after 60 s,
  SIGKILL 30 s later. A run past ``max_minutes`` gets the same ladder (``timed_out``). On stop
  (SIGTERM to the worker, or a claimed ``restart``) the ladder is shortened to 40 s and 20 s, so it
  fits Compose's 90 s ``stop_grace_period``.
* **Exit-code table** (4.5): :func:`run_outcome`.
* **Commands** every 2 s (``ops_store.WorkerStore``): unclaimed commands from before this
  instance became active are ``superseded``, ones claimed after ``expires_at`` are ``expired``;
  the rest are decided by :func:`decide_job_command` (params re-validated against the in-code
  spec, ``web_allowed`` and ``exec``-only checks, exclusive groups) and the claim is committed
  before the worker acts. A claimed service ``restart`` is committed, then the worker stops its
  children and exits 0 so Docker restarts it.
* **Scheduler** every 60 s (``scheduler.decide``), in ``PHI_TZ``; runs of other instances whose
  heartbeat is older than 120 s become ``interrupted``.
* **Heartbeat** every 15 s: ``ops.service_heartbeat`` (state, reason codes, integer counters),
  the active runs' ``heartbeat_at``, and a local file for the container health check
  (``--check-heartbeat``), written only after the start hooks succeeded.
* **One active instance per role.** The worker holds ``pg_try_advisory_lock`` on a per-role key
  for its whole life; a second instance waits and does nothing else. If the database connection
  is lost, children keep running and finished runs are kept in memory until the worker
  reconnects and takes the lock again; if another instance has it by then, this one stops its
  children and exits 4.

Environment: ``PHI_TZ`` (IANA name; required), ``PHI_REV`` (fallback image revision when
``/app/VERSIONS.json`` has none), ``PHI_HEARTBEAT_FILE`` (default ``/tmp/phi-worker-heartbeat``),
``PHI_PLATFORM_SELFTEST=1`` (rehearsal only). Connection settings are code constants
(``ops_store.OpsTarget.container``, M2).

Exit codes: 0 stopped (signal or ``restart``), 3 configuration refused (time zone, registry,
role), 4 the database lock was lost to another instance.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import jobs, ops_store, progress, scheduler

EXIT_STOPPED = 0
EXIT_CONFIG = 3
EXIT_LOCK_LOST = 4

MAX_OUTPUT_BYTES = 64 * 1024
HEARTBEAT_MAX_AGE_SECONDS = 45
#: How often one committed command decision is tried before it is logged and dropped (M2).
MAX_DECISION_ATTEMPTS = 5
DEFAULT_HEARTBEAT_FILE = "/tmp/phi-worker-heartbeat"  # noqa: S108, RUF100 - tmpfs
VERSIONS_FILE = Path("/app/VERSIONS.json")
UNKNOWN_REVISION = "0000000"
_REVISION = re.compile(r"[0-9a-f]{7,40}")

#: Secret roots per worker (2.4, 2.5): ``<root>/<name>`` or ``<root>/<name>/key`` (owner keys).
DEFAULT_SECRET_ROOTS: Mapping[str, tuple[str, ...]] = {
    "research": ("/run/phi/secrets/research", "/run/phi/keys/keys-research-job"),
    "health": ("/run/phi/secrets/health", "/run/phi/secrets/core"),
}
#: Worker variables a child inherits; nothing else of the worker's environment is passed.
PASS_ENV = (
    "PATH", "LANG", "LC_ALL", "HOME", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED", "PYTHONIOENCODING", "VIRTUAL_ENV", "PHI_RUNTIME", "PHI_DATA_CLASS",
    "PHI_TZ", "PHI_REV", "HTTPS_PROXY", "NO_PROXY", "HF_HUB_DISABLE_TELEMETRY", "HF_HUB_OFFLINE",
    # Windows (test runs only): Python needs these to start.
    "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
)


# --------------------------------------------------------------------------- pure rules


def child_reporter_failures(stdout: bytes | str) -> int:
    """``reporter_failures`` of a child's JSON report: the progress and log writes its
    :class:`progress.Reporter` could not make (0 when absent or not a count)."""
    try:
        document = json.loads(stdout)
    except (ValueError, TypeError, RecursionError):
        return 0
    value = document.get("reporter_failures") if isinstance(document, dict) else None
    return value if type(value) is int and 0 <= value < 2**53 else 0


def run_outcome(
    returncode: int,
    *,
    reason: str | None,
    escalated: bool,
    error_codes: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """The stored state and error codes of a finished child (the 4.5 table).

    ``reason``: ``None``, ``cancel`` (a cancel command), ``timeout`` (``max_minutes``) or
    ``stop`` (the worker is stopping). ``escalated``: the worker sent SIGTERM or SIGKILL.

    ======================  =========================  ===================================
    child result            condition                  state
    ======================  =========================  ===================================
    exit 0                  -                          succeeded
    not 0                   worker stopping            interrupted (+ ``worker_stopped``)
    exit 2                  cancel requested           cancelled
    exit 2                  max_minutes reached        partial (+ ``timed_out``)
    exit 2                  otherwise                  partial
    exit 3                  -                          failed_config
    exit 4                  ``locked`` code            skipped_locked
    exit 4                  otherwise                  unavailable
    killed                  cancel requested           cancelled
    any other               -                          failed_internal (+ ``timed_out``,
                                                       ``killed`` where they apply)
    ======================  =========================  ===================================
    """
    codes = [c for c in error_codes if jobs.ERROR_CODE.fullmatch(c)]

    def plus(*extra: str) -> list[str]:
        return list(dict.fromkeys([*codes, *extra]))[:32]

    killed = returncode < 0 or escalated
    if returncode == 0:
        return "succeeded", plus()
    if reason == "stop":
        return "interrupted", plus("worker_stopped")
    if returncode == jobs.EXIT_PARTIAL:
        if reason == "cancel":
            return "cancelled", plus()
        if reason == "timeout":
            return "partial", plus("timed_out")
        return "partial", plus()
    if returncode == jobs.EXIT_CONFIG:
        return "failed_config", plus()
    if returncode == jobs.EXIT_UNAVAILABLE:
        if jobs.LOCKED_CODES & set(codes):
            return "skipped_locked", plus()
        return "unavailable", plus()
    if killed and reason == "cancel":
        return "cancelled", plus()
    extra = (("timed_out",) if reason == "timeout" else ()) + (("killed",) if killed else ())
    return "failed_internal", plus(*extra)


class CancelLadder:
    """SIGINT, then SIGTERM after ``interrupt_grace`` seconds, then SIGKILL after ``terminate_grace``."""

    def __init__(self, interrupt_grace: float, terminate_grace: float) -> None:
        self.interrupt_grace = interrupt_grace
        self.terminate_grace = terminate_grace
        self.stage = 0
        self.since: float | None = None

    @property
    def started(self) -> bool:
        return self.stage > 0

    @property
    def escalated(self) -> bool:
        return self.stage >= 2

    def begin(self, now: float) -> str | None:
        """``interrupt`` the first time; ``None`` when the ladder is already running."""
        if self.stage:
            return None
        self.stage, self.since = 1, now
        return "interrupt"

    def shorten(self, interrupt_grace: float, terminate_grace: float) -> None:
        self.interrupt_grace = min(self.interrupt_grace, interrupt_grace)
        self.terminate_grace = min(self.terminate_grace, terminate_grace)

    def step(self, now: float) -> str | None:
        """``terminate`` or ``kill`` when its time has come, else ``None``."""
        if self.stage == 1 and now - self.since >= self.interrupt_grace:  # type: ignore[operator]
            self.stage, self.since = 2, now
            return "terminate"
        if self.stage == 2 and now - self.since >= self.terminate_grace:  # type: ignore[operator]
            self.stage, self.since = 3, now
            return "kill"
        return None


Decision = ops_store.CommandDecision


def decide_job_command(
    row: ops_store.CommandRow,
    now: datetime,
    *,
    spec: jobs.JobSpec | None,
    worker: str,
    instance_start: datetime,
    group_busy: bool,
    kind_running: bool,
    kind_queued: bool,
) -> Decision:
    """The outcome of one claimed job command (4.4, 4.5 and the M6 rules).

    Order: ``superseded`` (requested before this instance became active), ``expired`` (claimed
    after ``expires_at``), then ``rejected`` with a code (``unknown_kind``, ``web_not_allowed``,
    ``exec_only``, a params code, ``busy``, ``not_schedulable``, ``not_running``), else
    ``accepted``. ``run_now`` on a busy exclusive group is rejected ``busy``, except for a
    schedulable kind with nothing queued yet, which is accepted and queued (``queued``).
    """
    if row.requested_at < instance_start:
        return Decision("superseded")
    if now > row.expires_at:
        return Decision("expired")
    if spec is None or spec.worker != worker:
        return Decision("rejected", "unknown_kind")
    if row.source == "web" and not spec.web_allowed:
        return Decision("rejected", "web_not_allowed")
    if spec.kind.startswith("migration.") and row.source != "exec":
        return Decision("rejected", "exec_only")
    if row.action == "run_now":
        try:
            clean = jobs.validate_params(spec, row.params)
        except jobs.ParamsError as exc:
            return Decision("rejected", exc.code)
        if group_busy:
            if spec.schedulable and not kind_queued:
                return Decision("accepted", "queued", "queue", clean)
            return Decision("rejected", "busy")
        return Decision("accepted", None, "start", clean)
    if row.action in ("pause", "resume"):
        if not spec.schedulable:
            return Decision("rejected", "not_schedulable")
        return Decision("accepted", None, row.action)
    if row.action == "cancel":
        if kind_running or kind_queued:
            return Decision("accepted", None, "cancel")
        return Decision("rejected", "not_running")
    return Decision("rejected", "action_unknown")


def decide_service_command(
    row: ops_store.ServiceCommandRow, now: datetime, *, instance_start: datetime
) -> Decision:
    """A worker's own service command: only ``restart`` exists for workers."""
    if row.requested_at < instance_start:
        return Decision("superseded")
    if now > row.expires_at:
        return Decision("expired")
    if row.action == "restart":
        return Decision("accepted", None, "restart")
    return Decision("rejected", "action_unknown")


def locate_secret(name: str, roots: Sequence[str | Path]) -> Path | None:
    """``<root>/<name>`` or ``<root>/<name>/key`` in the first root that has it."""
    if not jobs.SECRET_NAME.fullmatch(name):
        raise ValueError("bad secret name")
    for root in roots:
        for candidate in (Path(root) / name, Path(root) / name / "key"):
            if candidate.is_file():
                return candidate
    return None


def image_revision(
    environ: Mapping[str, str] | None = None, versions_file: Path = VERSIONS_FILE
) -> tuple[str, bool]:
    """The image's git revision (``/app/VERSIONS.json``, else ``PHI_REV``) and whether it is known."""
    env = os.environ if environ is None else environ
    try:
        revision = json.loads(versions_file.read_text("utf-8")).get("revision")
    except (OSError, ValueError, AttributeError):
        revision = None
    for value in (revision, env.get("PHI_REV")):
        if isinstance(value, str) and _REVISION.fullmatch(value):
            return value, True
    return UNKNOWN_REVISION, False


# --------------------------------------------------------------------------- child processes


class ChildProcess:
    """A job child in its own process group, with a bounded stdout buffer."""

    def __init__(self, popen: subprocess.Popen) -> None:
        self._popen = popen
        self.pid = popen.pid
        self._buffer = bytearray()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        stream = self._popen.stdout
        if stream is None:
            return
        with contextlib.suppress(OSError, ValueError):
            while chunk := stream.read(8192):
                room = MAX_OUTPUT_BYTES - len(self._buffer)
                if room > 0:
                    self._buffer.extend(chunk[:room])
        with contextlib.suppress(OSError):
            stream.close()

    def poll(self) -> int | None:
        code = self._popen.poll()
        if code is not None:
            self._reader.join(timeout=5)
            self._kill_group()
        return code

    def output(self) -> bytes:
        return bytes(self._buffer)

    def _signal_group(self, signum: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.pid, signum)  # type: ignore[attr-defined]

    def _kill_group(self) -> None:
        if os.name == "posix":
            self._signal_group(signal.SIGKILL)  # type: ignore[attr-defined]

    def interrupt(self) -> None:
        if os.name == "posix":
            self._signal_group(signal.SIGINT)
        else:
            with contextlib.suppress(OSError, ValueError):
                os.kill(self.pid, signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]

    def terminate(self) -> None:
        if os.name == "posix":
            self._signal_group(signal.SIGTERM)
        else:
            with contextlib.suppress(OSError):
                self._popen.terminate()

    def kill(self) -> None:
        if os.name == "posix":
            self._signal_group(signal.SIGKILL)  # type: ignore[attr-defined]
        else:
            with contextlib.suppress(OSError):
                self._popen.kill()


def spawn_child(argv: Sequence[str], env: Mapping[str, str], cwd: str | None) -> ChildProcess:
    """Start ``argv`` (no shell) in a new process group; stdin closed, stderr discarded."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "env": dict(env),
        "cwd": cwd,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    return ChildProcess(subprocess.Popen(list(argv), **kwargs))  # noqa: S603, RUF100


# --------------------------------------------------------------------------- worker


@dataclass
class Timings:
    """Seconds between loop actions (4.4 to 4.7). Tests shorten them."""

    loop: float = 0.5
    command_poll: float = 2.0
    heartbeat: float = 15.0
    schedule: float = 60.0
    reconnect: float = 5.0
    #: A failed start hook is tried again this often until it passes (review M1).
    hook_retry: float = 60.0
    interrupt_grace: float = 60.0
    terminate_grace: float = 30.0
    stop_interrupt_grace: float = 40.0
    stop_terminate_grace: float = 20.0


@dataclass
class ActiveRun:
    run_id: int
    spec: jobs.JobSpec
    child: ChildProcess
    deadline: float
    ladder: CancelLadder
    reason: str | None = None


@dataclass
class _Batch:
    groups: set[str] = field(default_factory=set)
    queued: dict[str, tuple[Mapping[str, Any], int]] = field(default_factory=dict)


class Worker:
    """One worker instance (see the module doc). Drive it with :meth:`run_forever`, or with
    :meth:`acquire` and :meth:`step` in tests."""

    def __init__(
        self,
        worker: str,
        registry: jobs.Registry,
        *,
        target: ops_store.OpsTarget,
        zone: Any,
        revision: str = UNKNOWN_REVISION,
        revision_known: bool = True,
        connect: Callable[[ops_store.OpsTarget, str], Any] = ops_store.connect,
        spawner: Callable[[Sequence[str], Mapping[str, str], str | None], Any] = spawn_child,
        store_factory: Callable[[Any, str, uuid.UUID], Any] = ops_store.WorkerStore,
        clock: Callable[[], float] = time.monotonic,
        timings: Timings | None = None,
        secret_roots: Sequence[str | Path] | None = None,
        environ: Mapping[str, str] | None = None,
        python: str | None = None,
        cwd: str | None = None,
        heartbeat_file: str | Path | None = None,
        out: Any = None,
    ) -> None:
        if worker not in jobs.WORKERS:
            raise ValueError("bad worker")
        if target.role != ops_store.WORKER_ROLES[worker]:
            raise ValueError("the target role does not belong to this worker")
        self.worker = worker
        self.service = jobs.SERVICES[worker]
        self.registry = registry
        self.specs = {spec.kind: spec for spec in registry.for_worker(worker)}
        self.target = target
        self.zone = zone
        self.revision = revision
        self.revision_known = revision_known
        self._connect = connect
        self._spawn = spawner
        self._store_factory = store_factory
        self._clock = clock
        self.timings = timings or Timings()
        self.secret_roots = tuple(secret_roots if secret_roots is not None
                                  else DEFAULT_SECRET_ROOTS[worker])
        self.environ = dict(os.environ if environ is None else environ)
        self.python = python or sys.executable
        self.cwd = cwd
        self.heartbeat_file = Path(heartbeat_file) if heartbeat_file else None
        self.out = out if out is not None else sys.stdout
        self.instance_id = uuid.uuid4()
        self.conn: Any = None
        self.store: ops_store.WorkerStore | None = None
        self.started_at: datetime | None = None
        self.active: dict[int, ActiveRun] = {}
        self.queued: dict[str, tuple[Mapping[str, Any], int]] = {}
        self.counters: Counter[str] = Counter()
        self.reasons: set[str] = set() if revision_known else {"revision_unknown"}
        self.ready = False
        self.stopping: str | None = None
        self.exit_code: int | None = None
        self._pending: list[tuple[int, str, int | None, list[str]]] = []
        #: Claimed and committed command decisions not yet acted on (review M2), replayed in
        #: order on the next pass or after a reconnect, with the attempts each has had.
        self._unapplied: list[tuple[ops_store.CommandRow, Decision]] = []
        self._attempts: Counter[int] = Counter()
        self._failed_hooks: set[str] | None = None
        self._missed: set[tuple[str, datetime]] = set()
        self._source_values: dict[int, tuple[float, dict[str, int]]] = {}
        self._next = {
            "command": 0.0,
            "schedule": 0.0,
            "heartbeat": 0.0,
            "reconnect": 0.0,
            "hooks": 0.0,
        }

    # ------------------------------------------------------------------ logging

    def _log(self, code: str, **counts: int | str) -> None:
        line = {"service": self.service, "code": code, **counts}
        with contextlib.suppress(OSError, ValueError):
            print(json.dumps(line, sort_keys=True), file=self.out, flush=True)

    # ------------------------------------------------------------------ start

    def _open(self) -> bool:
        """Connect and take the role lock; ``False`` when another instance holds it."""
        conn = self._connect(self.target, f"phi-{self.worker}-worker")
        store = self._store_factory(conn, self.worker, self.instance_id)
        if not store.try_lock():
            with contextlib.suppress(Exception):
                conn.close()
            return False
        self.conn, self.store = conn, store
        return True

    def acquire(self) -> bool:
        """Become the active instance of the role. ``False``: another instance is active."""
        import psycopg

        try:
            if not self._open():
                return False
        except (psycopg.Error, ops_store.OpsStoreError, OSError) as exc:
            self._log("db_unavailable", sqlstate=ops_store.sqlstate(exc) or "none")
            return False
        self.started_at = self.store.now()  # type: ignore[union-attr]
        self._log("instance_active")
        self._run_start_hooks()
        self._safe(self._commands_sweep)
        self._safe(self._heartbeat)
        return True

    def _run_start_hooks(self) -> None:
        """Run the start hooks; after the first pass only the ones that failed (review M1).

        ``ready`` (and so the container health check) follows once every hook has passed.
        """
        failed: set[str] = set()
        for hook in self.registry.start_hooks:
            if hook.worker != self.worker:
                continue
            if self._failed_hooks is not None and hook.name not in self._failed_hooks:
                continue
            reason = f"start_hook_failed:{hook.name}"
            try:
                hook.run()
            except Exception:  # noqa: BLE001 - any failure keeps the worker unhealthy
                failed.add(hook.name)
                self.reasons.add(reason)
                self._log("start_hook_failed", hook=hook.name)
                continue
            if reason in self.reasons:
                self.reasons.discard(reason)
                self._log("start_hook_recovered", hook=hook.name)
        self._failed_hooks = failed
        self._next["hooks"] = self._clock() + self.timings.hook_retry
        self.ready = not failed

    # ------------------------------------------------------------------ loop

    def run_forever(self, stop: threading.Event | None = None) -> int:
        stop = stop or threading.Event()
        while not self.acquire():
            if stop.wait(self.timings.reconnect):
                return EXIT_STOPPED
        while True:
            if stop.is_set() and self.stopping is None:
                self.request_stop("signal", EXIT_STOPPED)
            self.step()
            if self.exit_code is not None and not self.active:
                self._safe(self._flush_pending)
                self._safe(self._heartbeat)
                self.close()
                return self.exit_code
            time.sleep(self.timings.loop)

    def step(self) -> None:
        """One pass: children, then (when due) commands, queued runs, schedule and heartbeat."""
        now = self._clock()
        self._reap(now)
        if self._failed_hooks and self.stopping is None and now >= self._next["hooks"]:
            self._run_start_hooks()
        if self.store is None:
            if now >= self._next["reconnect"]:
                self._next["reconnect"] = now + self.timings.reconnect
                self._reconnect()
            return
        if not self._safe(self._flush_pending):
            return
        if self.stopping is None:
            if now >= self._next["command"]:
                self._next["command"] = now + self.timings.command_poll
                if not self._safe(self._commands):
                    return
            if not self._safe(self._start_queued):
                return
            if now >= self._next["schedule"]:
                self._next["schedule"] = now + self.timings.schedule
                if not self._safe(self._schedule):
                    return
        if now >= self._next["heartbeat"]:
            self._next["heartbeat"] = now + self.timings.heartbeat
            self._safe(self._heartbeat)

    def _safe(self, action: Callable[[], Any]) -> bool:
        """Run a database action; a lost connection drops the store, other errors are logged."""
        import psycopg

        if self.store is None:
            return False
        try:
            action()
            return True
        except psycopg.Error as exc:
            broken = self.conn is None or self.conn.closed or self.conn.broken
            self._log("db_lost" if broken else "db_error",
                      sqlstate=ops_store.sqlstate(exc) or "none")
            if broken:
                self._drop_connection()
            return False

    def _drop_connection(self) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()
        self.conn = self.store = None

    def _reconnect(self) -> None:
        import psycopg

        try:
            opened = self._open()
        except (psycopg.Error, ops_store.OpsStoreError, OSError):
            return
        if not opened:
            self._log("lock_lost")
            self.request_stop("lock_lost", EXIT_LOCK_LOST)
            return
        self._log("reconnected")

    def close(self) -> None:
        if self.conn is not None:
            self._drop_connection()

    def request_stop(self, reason: str, exit_code: int) -> None:
        """Stop taking work, interrupt every child on the short ladder, then exit ``exit_code``."""
        if self.stopping is not None:
            return
        self.stopping, self.exit_code = reason, exit_code
        self.queued.clear()
        now = self._clock()
        for run in self.active.values():
            run.ladder.shorten(self.timings.stop_interrupt_grace,
                               self.timings.stop_terminate_grace)
            self._cancel(run, "stop", now)
        self._log("stopping", reason=reason)

    # ------------------------------------------------------------------ children

    def _reap(self, now: float) -> None:
        for run in list(self.active.values()):
            code = run.child.poll()
            if code is None:
                if run.reason is None and now >= run.deadline:
                    self._cancel(run, "timeout", now)
                action = run.ladder.step(now)
                if action == "terminate":
                    run.child.terminate()
                elif action == "kill":
                    run.child.kill()
                continue
            del self.active[run.run_id]
            output = run.child.output()
            state, codes = run_outcome(
                code, reason=run.reason, escalated=run.ladder.escalated,
                error_codes=jobs.child_error_codes(output),
            )
            self.counters["reporter_failures"] += child_reporter_failures(output)
            self._pending.append((run.run_id, state, code, codes))
            self._log("run_finished", kind=run.spec.kind, run_id=run.run_id, state=state)
        if self._pending and self.store is not None:
            self._safe(self._flush_pending)

    def _flush_pending(self) -> None:
        import psycopg

        while self._pending:
            run_id, state, code, codes = self._pending[0]
            try:
                self.store.finish_run(run_id, state, code, codes)  # type: ignore[union-attr]
            except psycopg.Error:
                if self.conn is None or self.conn.closed or self.conn.broken:
                    raise  # kept for the reconnect
                self._log("finish_refused", run_id=run_id)
            self._pending.pop(0)

    def _cancel(self, run: ActiveRun, reason: str, now: float) -> None:
        if run.reason is None or reason == "stop":
            run.reason = reason
        if run.ladder.begin(now) == "interrupt":
            run.child.interrupt()
            if self.store is not None:
                self._safe(lambda: self.store.set_run_state(run.run_id, "cancelling"))

    def _group_busy(self, group: str) -> bool:
        return any(run.spec.exclusive_group == group for run in self.active.values())

    def child_env(self, spec: jobs.JobSpec, run_id: int) -> dict[str, str]:
        """The child's whole environment (L2: hygiene, not a boundary)."""
        env = {name: self.environ[name] for name in (*PASS_ENV, *spec.env) if name in self.environ}
        env["TZ"] = "UTC"
        env[progress.ENV_RUN_ID] = str(run_id)
        env[progress.ENV_KIND] = spec.kind
        env[progress.ENV_COUNTER_KEYS] = ",".join(spec.counter_keys)
        env.update(self.target.to_env())
        for name in spec.secret_names:
            path = locate_secret(name, self.secret_roots)
            if path is not None:
                env[jobs.secret_env_name(name)] = str(path)
        return env

    def _start_run(
        self,
        spec: jobs.JobSpec,
        trigger: str,
        params: Mapping[str, Any],
        *,
        command_id: int | None = None,
        slot: datetime | None = None,
    ) -> int | None:
        if self.stopping is not None or self.store is None:
            return None
        argv = jobs.build_argv(spec, params, python=self.python)  # re-validated (M6)
        run_id = self.store.start_run(  # type: ignore[union-attr]
            spec.kind, trigger, image_revision=self.revision, command_id=command_id,
            scheduled_for=slot,
        )
        if run_id is None:
            return None
        try:
            child = self._spawn(argv, self.child_env(spec, run_id), self.cwd)
        except OSError:
            self._quiet(lambda: self.store.finish_run(  # type: ignore[union-attr]
                run_id, "failed_internal", None, ["spawn_failed"]))
            self._log("spawn_failed", kind=spec.kind, run_id=run_id)
            return run_id
        now = self._clock()
        self.active[run_id] = ActiveRun(
            run_id, spec, child, now + spec.max_minutes * 60,
            CancelLadder(self.timings.interrupt_grace, self.timings.terminate_grace),
        )
        # The run row exists: from here a database failure must not replay the decision that
        # created it (M2). A stale "starting" row is settled by the stale-run sweep.
        self._quiet(lambda: self.store.set_run_state(run_id, "running"))  # type: ignore[union-attr]
        self.counters["runs_started"] += 1
        self._log("run_started", kind=spec.kind, run_id=run_id, trigger=trigger)
        return run_id

    def _quiet(self, action: Callable[[], Any]) -> None:
        """A database write that must not be raised (M2); a broken connection is dropped."""
        import psycopg

        try:
            if self.store is None:
                raise psycopg.OperationalError("no connection")
            action()
        except psycopg.Error as exc:
            self._log("db_error", sqlstate=ops_store.sqlstate(exc) or "none")
            if self.conn is None or self.conn.closed or self.conn.broken:
                self._drop_connection()

    def _start_queued(self) -> None:
        for kind, (params, command_id) in list(self.queued.items()):
            spec = self.specs[kind]
            if self.store is None or self._group_busy(spec.exclusive_group):
                continue
            # Removed only once the run row exists: a failed insert keeps it queued (M2).
            self._start_run(spec, "run_now", params, command_id=command_id)
            self.queued.pop(kind, None)

    # ------------------------------------------------------------------ commands

    def _commands_sweep(self) -> None:
        swept = self.store.sweep_commands(self.started_at)  # type: ignore[union-attr]
        self.counters["commands_superseded"] += swept["superseded"]
        self.counters["commands_expired"] += swept["expired"]

    def _commands(self) -> None:
        self._apply_decisions()  # what a lost connection left over (M2)
        self._commands_sweep()
        since = self.started_at
        restart = self.store.claim_service_commands(  # type: ignore[union-attr]
            since, lambda row, now: decide_service_command(row, now, instance_start=since)
        )
        for row, decision in restart:
            self._log("service_command", id=row.id, outcome=decision.outcome)
            if decision.act == "restart":
                self.request_stop("restart", EXIT_STOPPED)
                return
        batch = _Batch()

        def decide(row: ops_store.CommandRow, now: datetime) -> Decision:
            spec = self.specs.get(row.kind)
            group = spec.exclusive_group if spec else ""
            running = any(r.spec.kind == row.kind for r in self.active.values())
            decision = decide_job_command(
                row, now, spec=spec, worker=self.worker, instance_start=since,
                group_busy=bool(spec) and (self._group_busy(group) or group in batch.groups),
                kind_running=running,
                kind_queued=row.kind in self.queued or row.kind in batch.queued,
            )
            if decision.act == "start":
                batch.groups.add(group)
            elif decision.act == "queue":
                batch.queued[row.kind] = (decision.params or {}, row.id)
            elif decision.act == "cancel":
                batch.queued.pop(row.kind, None)
            return decision

        decided = self.store.claim_job_commands(since, decide)  # type: ignore[union-attr]
        # The claim is committed: act on it. Decisions are kept until applied (M2), so a lost
        # connection part-way through does not drop the later ones.
        for row, decision in decided:
            outcome_key = ("commands_accepted" if decision.outcome == "accepted"
                           else "commands_rejected" if decision.outcome == "rejected"
                           else f"commands_{decision.outcome}")
            self.counters[outcome_key] += 1
            self._log("job_command", id=row.id, kind=row.kind, outcome=decision.outcome,
                      outcome_code=decision.code or "none")
            if decision.act in ("start", "queue", "cancel"):
                self._unapplied.append((row, decision))
        self._apply_decisions()

    def _apply_decisions(self) -> None:
        """Act on the committed decisions in order (review M2).

        A decided command row cannot change (``job_command_decided_final``), so a start that
        fails is not re-marked: the decision stays here and is applied again on the next pass,
        after a reconnect if the connection broke. A decision that fails
        ``MAX_DECISION_ATTEMPTS`` times for another reason is logged and dropped. A start whose
        group is busy by then is queued instead, which keeps the exclusive groups.
        """
        import psycopg

        while self._unapplied:
            if self.store is None or self.stopping is not None:
                return
            row, decision = self._unapplied[0]
            spec = self.specs.get(row.kind)
            try:
                if decision.act == "start" and spec is not None:
                    if self._group_busy(spec.exclusive_group):
                        self.queued[row.kind] = (decision.params or {}, row.id)
                    else:
                        self._start_run(spec, "run_now", decision.params or {}, command_id=row.id)
                elif decision.act == "queue":
                    self.queued[row.kind] = (decision.params or {}, row.id)
                elif decision.act == "cancel":
                    self.queued.pop(row.kind, None)
                    now = self._clock()
                    for run in self.active.values():
                        if run.spec.kind == row.kind:
                            self._cancel(run, "cancel", now)
            except Exception as exc:  # one decision never ends the others
                self._attempts[row.id] += 1
                broken = isinstance(exc, psycopg.Error) and (
                    self.conn is None or self.conn.closed or self.conn.broken
                )
                if self._attempts[row.id] < MAX_DECISION_ATTEMPTS:
                    self._log("decision_deferred", id=row.id, kind=row.kind)
                    if broken:
                        raise  # _safe drops the connection; replayed after the reconnect
                    return  # tried again on the next pass
                self._log("decision_dropped", id=row.id, kind=row.kind)
            self._unapplied.pop(0)
            self._attempts.pop(row.id, None)

    # ------------------------------------------------------------------ schedule

    def _schedule(self) -> None:
        stale = self.store.interrupt_stale_runs()  # type: ignore[union-attr]
        if stale:
            self.counters["runs_interrupted"] += len(stale)
            self._log("runs_interrupted", count=len(stale))
        schedulable = [kind for kind, spec in self.specs.items() if spec.schedulable]
        if not schedulable:
            return
        states = self.store.schedules(schedulable)  # type: ignore[union-attr]
        wall = self.store.now()  # type: ignore[union-attr]
        for kind in schedulable:
            state = states.get(kind)
            if state is None or not state.schedule.enabled or state.paused:
                continue
            slot = scheduler.latest_slot(wall, state.schedule, self.zone)
            if slot is None:
                continue
            runs = self.store.slot_runs(kind, slot)  # type: ignore[union-attr]
            decision = scheduler.decide(wall, state, self.zone, runs, slot=slot)
            spec = self.specs[kind]
            if decision.action == "run":
                if self._group_busy(spec.exclusive_group) or kind in self.queued:
                    continue  # due again on the next pass (as catch_up while in its window)
                self._start_run(spec, decision.trigger, {}, slot=decision.slot)  # type: ignore[arg-type]
            elif decision.action == "missed" and (kind, slot) not in self._missed:
                self._missed.add((kind, slot))
                self.counters["schedule_missed"] += 1
                self._log("schedule.missed", kind=kind)

    # ------------------------------------------------------------------ heartbeat

    def heartbeat_counters(self) -> dict[str, int]:
        counters = {key: int(self.counters.get(key, 0)) for key in jobs.WORKER_COUNTER_KEYS}
        counters["running_run_id"] = max(self.active, default=0)
        counters["running_runs"] = len(self.active)
        counters["queue_length"] = len(self.queued)
        now = self._clock()
        for index, source in enumerate(self.registry.counter_sources):
            if source.worker != self.worker:
                continue
            due, values = self._source_values.get(index, (0.0, {}))
            if now >= due:
                try:
                    read = source.read()
                    values = {k: int(v) for k, v in read.items()
                              if k in source.keys and type(v) is int and 0 <= v < 2**53}
                except Exception:  # noqa: BLE001 - a figure is optional
                    values = {}
                self._source_values[index] = (now + source.interval_seconds, values)
            counters.update(values)
        return counters

    def _heartbeat(self) -> None:
        self.store.touch_runs(list(self.active))  # type: ignore[union-attr]
        if self.stopping is not None:
            state = "degraded"
        elif not self.ready:
            state = "starting" if not self.reasons else "degraded"
        else:
            state = "degraded" if self.reasons - {"revision_unknown"} else "ok"
        reasons = sorted(self.reasons | ({f"stopping:{self.stopping}"} if self.stopping else set()))
        self.store.heartbeat(  # type: ignore[union-attr]
            started_at=self.started_at, image_revision=self.revision, state=state,
            reason_codes=reasons, counters=self.heartbeat_counters(),
        )
        if self.ready and self.heartbeat_file is not None and self.stopping is None:
            with contextlib.suppress(OSError):
                self.heartbeat_file.write_text(str(int(time.time())), encoding="ascii")


# --------------------------------------------------------------------------- entry point


def check_heartbeat(path: Path, *, max_age: float = HEARTBEAT_MAX_AGE_SECONDS) -> int:
    """Container health check: 0 when the heartbeat file is younger than ``max_age`` seconds."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return 1
    return 0 if age < max_age else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="api.platform.worker",
                                     description="Platform job worker (CONTAINER_PLATFORM.md 4)")
    parser.add_argument("--role", choices=jobs.WORKERS, required=True)
    parser.add_argument("--check-heartbeat", action="store_true",
                        help="exit 0 when the heartbeat file is fresh (health check)")
    args = parser.parse_args(argv)
    heartbeat_file = Path(os.environ.get("PHI_HEARTBEAT_FILE") or DEFAULT_HEARTBEAT_FILE)
    if args.check_heartbeat:
        return check_heartbeat(heartbeat_file)

    def refuse(code: str) -> int:
        print(json.dumps({"service": jobs.SERVICES[args.role], "code": code}), flush=True)
        return EXIT_CONFIG

    try:
        zone = scheduler.load_zone(os.environ.get("PHI_TZ"))
    except scheduler.ScheduleError as exc:
        return refuse(exc.code)
    try:
        registry = jobs.load_registry()
    except (jobs.SpecError, ImportError):
        return refuse("registry_invalid")
    revision, known = image_revision()
    worker = Worker(
        args.role,
        registry,
        target=ops_store.OpsTarget.container(ops_store.WORKER_ROLES[args.role]),
        zone=zone,
        revision=revision,
        revision_known=known,
        heartbeat_file=heartbeat_file,
    )
    stop = threading.Event()

    def on_signal(signum: int, frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    return worker.run_forever(stop)


if __name__ == "__main__":
    raise SystemExit(main())
