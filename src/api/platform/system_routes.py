"""The System page's API: ``/v1/system/*`` and ``/v1/askme/velocity`` (CONTAINER_PLATFORM.md 6;
CONT-09). The page is ``system_ui.html`` (CONT-10).

* **Runtime.** Container mode only: on the Windows host every ``/v1/system/*`` route answers
  ``404 {"code": "container_only"}``. ``/v1/askme/velocity`` works in both (it needs the
  PostgreSQL health store).
* **Access.** Every route carries ``owner_only`` and the app's Origin middleware. The two routes
  that return a secret once (``setup/recovery-key/handoff``, ``receiver/token/reveal``) are POST
  and also require ``Origin`` to equal the owner origin exactly and ``Sec-Fetch-Site:
  same-origin``. Every response is ``Cache-Control: no-store`` (the app's middleware).
* **Writes** answer ``202 {"command_id"}`` when they queue work for a worker. ``phi_ops`` is
  reached as ``phi_ops_dashboard`` (:class:`PgOps`); the per-service command limit (SQLSTATE
  54000) and this process's own windows (:class:`RateLimits`) answer ``429 rate_limited``.
* **Recovery key** (2.5, 7.4). Nothing here makes or stores a key: ``recovery.issue`` on
  health-worker does, and writes it once into ``handoff``. The dashboard reads it from there
  exactly once, acknowledges it in ``ops.oneshot_ack`` first, answers it in one ``no-store``
  body and forgets it. Typed keys (confirm, rotate, restore) go the other way, into ``keyin``
  files (``O_CREAT | O_EXCL | O_NOFOLLOW | O_NONBLOCK``, ``dir_fd``, ``fstat``). A key is never
  in a job parameter, a ``phi_ops`` row or a log line: parameters carry only file numbers.
* **Resets** that delete Ask me conversations append ``ALL`` to the Ask me deletion ledger
  first (ASK_ME C13) and are refused with ``ledger_unavailable`` when that fails. The kind and
  its params are checked against the registry before that, so a refused command writes no entry.
* **Set-up steps** written by ``GET overview`` from stored state: ``recovery_key`` done once
  health-worker reports an active key and back to ``todo`` (compare-and-set) once it reports
  none after a ``recovery reset``, and the ``backups`` step after a migration
  (:class:`DrillTrigger`, CONT-06b: queues one restore drill, then ``done`` or
  ``drill_not_passed``).
* **Errors** are ``{"code": <fixed code>}`` (``{"askme": <code>}`` on the Ask me route); no
  value from the request is ever echoed.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets as _secrets
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ..owner_request import owner_only
from . import backup_jobs, jobs, ops_store, secrets_api

API = "/v1/system"
#: Succeeded runs per kind behind ``median_seconds`` (SYSTEM-LIVE): the page's finish estimate
#: for a running job when its progress has no done/total pair.
DURATION_RUNS = 5
VELOCITY_PATH = "/v1/askme/velocity"
CONTAINER_ONLY = "container_only"
MAX_BODY = 4096
MAX_SECRET_BODY = secrets_api.MAX_BODY_BYTES
MAX_TOKEN_BYTES = 1024
ONESHOT_LIFETIME = timedelta(minutes=10)
ROTATE_WAIT_SECONDS = 25.0
ROTATE_POLL_SECONDS = 0.5
RESUME_CONFIRMATION = "resume sharing"
CONFIG_UI = Path("/var/lib/phi/config-ui")
CONFIG_FILES = ("research.json", "research-ui.json")
MAX_CONFIG_BYTES = 256 * 1024
CAP_LIMIT = Decimal(1000)

#: Heartbeat services in page order; ``postgres`` is shown "ok" once ``phi_ops`` answered.
HEARTBEAT_SERVICES = ("dashboard", "receiver", "research-worker", "health-worker", "init")
#: Services that run once per ``up`` and exit (2.1): their heartbeat ages by design, so an old
#: one is not "stale" (CONT-16 F1). They show their last state and when they finished.
ONE_SHOT_SERVICES = frozenset({"init"})
#: The ``recovery.*`` and ``restore.*`` kinds are queued only by their own routes.
OWN_ROUTE_KINDS = ("recovery.issue", "recovery.confirm", "restore.into_empty")
#: ``setup_step`` rows the dashboard may write (``PUT setup/steps/{step}``; 4.11).
SETUP_STEPS = (
    "storage", "recovery_key", "receiver", "openrouter_keys", "spend_caps", "model",
    "first_run", "schedules", "backups",
)  # fmt: skip
OWNER_STEP_STATES = ("todo", "done", "skipped")
#: A setup row (not shown as a step) that remembers the owner dismissed the "replaced" banner.
REPLACED_SEEN_STEP = "recovery_replaced_seen"
RECOVERY_STEP = "recovery_key"
FAILED_RUN_STATES = frozenset(
    {"failed_config", "unavailable", "failed_internal", "interrupted", "cancelled",
     "skipped_locked"}
)  # fmt: skip
RESTORE_STOPPED_STATES = frozenset({"failed_config", "unavailable", "failed_internal",
                                    "interrupted", "partial"})  # fmt: skip
#: CONT-06b. ``init`` sets the ``backups`` step back to ``todo`` with this code after it migrated a
#: store holding data (``init.DRILL_DUE_CODE``); the overview then queues one restore drill.
DRILL_STEP = "backups"
DRILL_KIND = "backup.restore_drill"
DRILL_DUE_CODE = "drill_due_after_migration"
#: Left on the step when the drill after a migration did not succeed (the page's reason text).
DRILL_FAILED_CODE = "drill_not_passed"
#: At most one automatic drill command per this many seconds from this process.
DRILL_RETRY_SECONDS = 600.0
ACTIVE_RUN_STATES = frozenset({"starting", "running", "cancelling"})
_CODE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
_STEP = re.compile(r"[a-z][a-z0-9_]{1,39}")
_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,47}")
_SET_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
_SET_REF = re.compile(r"(?P<kind>[a-z-]{5,13}):(?P<stamp>[0-9]{14})")
_CAP = re.compile(r"(?:0|[1-9][0-9]{0,3})(?:\.[0-9]{1,2})?")
_TOKEN = re.compile(r"[A-Za-z0-9_.~+/=-]{16,256}")

#: Spend rows of the page (``spendFeatures`` in system_ui.js) over research's ledger features.
SPEND_FEATURES: tuple[tuple[str, frozenset[str], bool], ...] = (
    ("summaries", frozenset({"summary"}), True),
    ("embeddings", frozenset({"embed_bulk"}), True),
    ("ask", frozenset({"expand", "rerank", "answer"}), True),
    ("chat", frozenset({"chat_expand", "chat_rerank", "chat_answer"}), True),
    ("nutrition", frozenset({"nutrition_plan", "nutrition_targets"}), True),
    ("other", frozenset({"price_refresh", "interval_extract"}), True),
    ("askme", frozenset({"askme_answer"}), False),
)


class Refusal(Exception):
    """A route refusal: ``status`` and a fixed ``code``. ``key`` is ``code`` or ``askme``."""

    def __init__(self, status: int, code: str, *, key: str = "code") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.key = key

    def response(self) -> JSONResponse:
        return JSONResponse({self.key: self.code}, status_code=self.status)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _stamp_time(value: Any) -> str | None:
    """A ``YYYYMMDDHHMMSS`` UTC heartbeat counter as ISO 8601, or ``None`` when absent or bad."""
    if type(value) is not int or not 10**13 <= value < 10**14:
        return None
    try:
        moment = datetime.strptime(str(value), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    return _iso(moment)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


# --------------------------------------------------------------------------- rate limits


class RateLimits:
    """Sliding one-window counters per name, in this process (the dashboard is one process)."""

    LIMITS: Mapping[str, tuple[int, float]] = {
        "job": (10, 60.0),
        "service": (1, 60.0),  # per service; the database trigger is the shared limit
        "secret": (10, 60.0),
        "reveal": (5, 60.0),
        "handoff": (120, 60.0),
        "keyin": (10, 60.0),
        "token": (10, 60.0),
        "settings": (20, 60.0),
        "sharing": (20, 60.0),
        "step": (30, 60.0),
        "schedule": (20, 60.0),
    }

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        limits: Mapping[str, tuple[int, float]] | None = None,
    ) -> None:
        self._clock = clock
        self._limits = dict(limits or self.LIMITS)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, name: str, scope: str = "") -> None:
        count, window = self._limits[name]
        key = f"{name}:{scope}"
        with self._lock:
            now = self._clock()
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= window:
                hits.popleft()
            if len(hits) >= count:
                raise Refusal(429, "rate_limited")
            hits.append(now)


# --------------------------------------------------------------------------- phi_ops access


class PgOps:
    """``phi_ops`` as ``phi_ops_dashboard``: one short autocommit connection per call.

    The in-memory fake in the unit tests implements the same methods; an integration test
    against PostgreSQL is still to come (CONT-09 hand-back, residual risk)."""

    def __init__(
        self,
        target: Callable[[], ops_store.OpsTarget] | None = None,
        registry: jobs.Registry | None = None,
        *,
        connect: Callable[..., Any] = ops_store.connect,
    ) -> None:
        self._target = target or (lambda: ops_store.OpsTarget.container(ops_store.DASHBOARD_ROLE))
        self._registry = registry
        self._connect = connect

    @property
    def registry(self) -> jobs.Registry:
        if self._registry is None:
            self._registry = jobs.load_registry()
        return self._registry

    @contextlib.contextmanager
    def _conn(self):
        conn = self._connect(self._target(), "phi-dashboard-system", autocommit=True)
        try:
            yield conn
        finally:
            conn.close()

    def services(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return ops_store.services(conn)

    def jobs_overview(self, zone: Any, now: datetime) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return ops_store.jobs_overview(conn, self.registry, zone=zone, now=now)

    def job_runs(self, kind: str, limit: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return ops_store.job_runs(conn, kind, limit=limit)

    def run_detail(self, run_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            return ops_store.run_detail(conn, run_id)

    def queue_job(self, kind: str, action: str, params: Mapping[str, Any] | None) -> int:
        with self._conn() as conn:
            return ops_store.queue_job_command(conn, self.registry, kind, action, params)

    def queue_service(self, service: str, action: str) -> int:
        with self._conn() as conn:
            return ops_store.queue_service_command(conn, service, action)

    def update_schedule(self, kind: str, **fields: Any) -> int:
        with self._conn() as conn:
            return ops_store.update_schedule(conn, self.registry, kind, **fields)

    def job_command(self, command_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            return ops_store.job_command(conn, command_id)

    def last_commands(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """The newest job command per kind and service command per service."""
        with self._conn() as conn:
            job_rows = conn.execute(
                "SELECT DISTINCT ON (kind) kind, id, outcome, outcome_code, claimed_at, "
                "requested_at FROM ops.job_command ORDER BY kind, id DESC"
            ).fetchall()
            service_rows = conn.execute(
                "SELECT DISTINCT ON (service) service, id, outcome, outcome_code, claimed_at, "
                "requested_at FROM ops.service_command ORDER BY service, id DESC"
            ).fetchall()

        def shape(row: Any) -> dict[str, Any]:
            return {"id": row[1], "outcome": row[2], "outcome_code": row[3],
                    "claimed_at": _iso(row[4]), "requested_at": _iso(row[5])}  # fmt: skip

        return ({r[0]: shape(r) for r in job_rows}, {r[0]: shape(r) for r in service_rows})

    def setup_steps(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT step, state, at, code FROM ops.setup_step").fetchall()
        return [{"step": r[0], "state": r[1], "at": _iso(r[2]), "code": r[3]} for r in rows]

    def set_setup_step(self, step: str, state: str, code: str | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO ops.setup_step (step, state, at, code) VALUES (%s, %s, "
                "CASE WHEN %s = 'todo' THEN NULL ELSE now() END, %s) ON CONFLICT (step) DO "
                "UPDATE SET state = EXCLUDED.state, at = EXCLUDED.at, code = EXCLUDED.code",
                (step, state, state, code),
            )

    def drill_facts(self, since: datetime) -> dict[str, Any]:
        """Restore drill runs started after ``since`` (newest first) and the newest ``run_now``
        or ``cancel`` command for it requested after ``since`` (CONT-06b)."""
        with self._conn() as conn:
            runs = conn.execute(
                "SELECT state, started_at, finished_at FROM ops.job_run WHERE kind = %s "
                "AND started_at > %s ORDER BY started_at DESC, id DESC LIMIT 50",
                (DRILL_KIND, since),
            ).fetchall()
            command = conn.execute(
                "SELECT action, outcome, outcome_code, requested_at, claimed_at "
                "FROM ops.job_command WHERE kind = %s AND action IN ('run_now', 'cancel') "
                "AND requested_at > %s ORDER BY id DESC LIMIT 1",
                (DRILL_KIND, since),
            ).fetchone()
        return {
            "runs": [{"state": r[0], "started_at": _iso(r[1]), "finished_at": _iso(r[2])}
                     for r in runs],
            "command": None if command is None else {
                "action": command[0], "outcome": command[1], "outcome_code": command[2],
                "requested_at": _iso(command[3]), "claimed_at": _iso(command[4]),
            },
        }  # fmt: skip

    def settle_drill_step(
        self, state: str, code: str | None, *, expected_code: str, expected_at: datetime
    ) -> bool:
        """Move the ``backups`` step on only if it still is ``todo`` with ``expected_code`` and
        ``expected_at`` (an owner's change or a new ``init`` run wins). ``todo`` keeps ``at``,
        so a later drill is still compared with the migration time. True when a row changed."""
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE ops.setup_step SET state = %s, code = %s, "
                "at = CASE WHEN %s = 'todo' THEN at ELSE now() END "
                "WHERE step = %s AND state = 'todo' AND code = %s AND at = %s",
                (state, code, state, DRILL_STEP, expected_code, expected_at),
            )
            return cursor.rowcount == 1

    def reopen_recovery_step(self, expected_at: datetime) -> bool:
        """Set ``recovery_key`` back to ``todo`` only if it still is ``done`` at ``expected_at``
        (a newer confirmation or an owner's change wins). True when a row changed."""
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE ops.setup_step SET state = 'todo', at = NULL, code = NULL "
                "WHERE step = %s AND state = 'done' AND at = %s",
                (RECOVERY_STEP, expected_at),
            )
            return cursor.rowcount == 1

    def secret_status(self) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT name, set_at, verified_at, verify_code, limit_remaining_usd "
                "FROM ops.secret_status"
            ).fetchall()
        return {
            r[0]: {"set_at": _iso(r[1]), "verified_at": _iso(r[2]), "verify_code": r[3],
                   "limit_remaining_usd": None if r[4] is None else str(r[4])}
            for r in rows
        }  # fmt: skip

    def record_secret(
        self,
        name: str,
        *,
        set_at: datetime | None,
        verified_at: datetime | None = None,
        verify_code: str | None = None,
        limit_remaining_usd: str | None = None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO ops.secret_status (name, set_at, verified_at, verify_code, "
                "limit_remaining_usd) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (name) DO UPDATE "
                "SET set_at = EXCLUDED.set_at, verified_at = EXCLUDED.verified_at, "
                "verify_code = EXCLUDED.verify_code, "
                "limit_remaining_usd = EXCLUDED.limit_remaining_usd",
                (name, set_at, verified_at, verify_code, limit_remaining_usd),
            )

    def run_durations(self, limit: int = DURATION_RUNS) -> dict[str, list[int]]:
        """Whole seconds of the newest ``limit`` succeeded runs of each kind, newest first."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT kind, GREATEST(0, EXTRACT(EPOCH FROM finished_at - started_at))::bigint "
                "FROM (SELECT kind, started_at, finished_at, row_number() OVER (PARTITION BY kind "
                "ORDER BY started_at DESC, id DESC) AS n FROM ops.job_run WHERE state = 'succeeded' "
                "AND finished_at IS NOT NULL) AS r WHERE r.n <= %s ORDER BY kind, n",
                (limit,),
            ).fetchall()
        durations: dict[str, list[int]] = {}
        for kind, seconds in rows:
            durations.setdefault(kind, []).append(int(seconds))
        return durations

    def run_params(self, command_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        """The ``run_now`` params of the commands that started runs (SYSTEM-LIVE caps)."""
        ids = sorted({i for i in command_ids if type(i) is int})
        if not ids:
            return {}
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, params FROM ops.job_command WHERE id = ANY(%s)", (ids,)
            ).fetchall()
        return {row[0]: dict(row[1]) for row in rows if isinstance(row[1], Mapping)}

    def migration_steps(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT store, phase, state, counts, digest_matches, digest_total, at "
                "FROM ops.migration_step ORDER BY store, phase"
            ).fetchall()
        return [
            {"store": r[0], "phase": r[1], "state": r[2], "counts": r[3],
             "digest_matches": r[4], "digest_total": r[5], "at": _iso(r[6])}
            for r in rows
        ]  # fmt: skip

    def update_findings(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT component, kind, current, available, advisory_ids, severity, checked_at "
                "FROM ops.update_finding ORDER BY component, kind"
            ).fetchall()
        return [
            {"component": r[0], "kind": r[1], "current": r[2], "available": r[3],
             "advisory_ids": list(r[4]), "severity": r[5], "checked_at": _iso(r[6])}
            for r in rows
        ]  # fmt: skip

    def last_log_at(self, kind: str, code: str) -> str | None:
        """When the newest ``code`` line of a ``kind`` run was logged (``recovery_key_replaced``)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT max(l.at) FROM ops.job_log AS l JOIN ops.job_run AS r ON r.id = l.run_id "
                "WHERE r.kind = %s AND l.code = %s",
                (kind, code),
            ).fetchone()
        return None if row is None else _iso(row[0])

    def ack_handoff(self, file_id: str, code: str) -> bool:
        with self._conn() as conn:
            return ops_store.ack_oneshot(conn, "handoff_reveal", file_id, code)

    def acknowledged_keyins(self) -> set[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT file_id FROM ops.oneshot_ack WHERE channel = ANY(%s)",
                (list(backup_jobs.KEYIN_CHANNELS),),
            ).fetchall()
        return {r[0] for r in rows}

    def keyins_in_use(self) -> set[str]:
        """File IDs a job command still refers to (review L1): not yet decided and not expired,
        or accepted with its run not finished. The sweep keeps them past 10 minutes."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT c.params FROM ops.job_command AS c WHERE c.kind = ANY(%s) AND ("
                "(c.outcome IS NULL AND c.expires_at > now()) OR (c.outcome = 'accepted' AND "
                "c.requested_at > now() - interval '1 day' AND NOT EXISTS (SELECT 1 FROM "
                "ops.job_run AS r WHERE r.command_id = c.id AND r.finished_at IS NOT NULL)))",
                (list(KEYIN_PARAMS),),
            ).fetchall()
        return keyin_ids([r[0] for r in rows])


# --------------------------------------------------------------------------- context


@dataclass
class SystemContext:
    """Everything the routes reach. :func:`default_context` builds the container one."""

    ops: Any
    files: secrets_api.SecretFiles
    checker: secrets_api.KeyChecker
    home: Path
    handoff_dir: Path = Path(backup_jobs.CONTAINER_PATHS["handoff"])
    keyin_dir: Path = Path(backup_jobs.CONTAINER_PATHS["keyin"])
    config_ui: Path = CONFIG_UI
    #: ``None`` skips the owner check on a hand-off file (tests on Windows).
    handoff_uid: int | None = backup_jobs.WORKER_UID
    file_ops: Any = None
    local_port: Callable[[], int] = lambda: 3110
    zone: Callable[[], Any] = lambda: UTC
    ledger: Callable[[], Any] | None = None
    askme_store: Callable[[], Any] | None = None
    #: The process's sharing stop latch (ASK_ME M2a); ``None`` is ``share_switch.LATCH``. Stop
    #: and resume go through it, so the in-memory latch and the store never disagree.
    sharing_latch: Any = None
    spend: Callable[[datetime], dict[str, Any] | None] | None = None
    restore_available: Callable[[], bool] = lambda: False
    revision: Callable[[], str] = lambda: "unknown"
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = _now
    limits: RateLimits = field(default_factory=RateLimits)
    rotate_wait: float = ROTATE_WAIT_SECONDS


@dataclass
class _Pending:
    param: int
    created: float
    command_id: int | None = None
    rotate_param: int | None = None


class _RecoveryState:
    """The one outstanding hand-off and restore key file of this process (2.5)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.issue: _Pending | None = None
        self.restore: _Pending | None = None


# --------------------------------------------------------------------------- helpers


async def _json(request: Request, limit: int = MAX_BODY, *, empty_ok: bool = False) -> Any:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    body = bytearray()
    length = request.headers.get("content-length")
    if length and (len(length) > 10 or not length.isascii() or not length.isdecimal()):
        raise Refusal(400, "invalid_length")
    if length and int(length) > limit:
        raise Refusal(413, "too_large")
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise Refusal(413, "too_large")
    if not body and empty_ok:
        return {}
    if media != "application/json":
        raise Refusal(415, "content_type")
    try:
        return json.loads(bytes(body))
    except (ValueError, UnicodeDecodeError):
        raise Refusal(400, "invalid_json") from None


def _object(data: Any, allowed: Iterable[str]) -> dict[str, Any]:
    if not isinstance(data, dict) or not set(data) <= set(allowed):
        raise Refusal(422, "invalid_request")
    return data


def _same_origin(request: Request, ctx: SystemContext) -> None:
    """The one-time reveals: exact owner Origin and ``Sec-Fetch-Site: same-origin`` (2.5)."""
    rule = request.app.state.peer_rule
    if (
        request.headers.get("origin") != rule.owner_origin(ctx.local_port())
        or request.headers.get("sec-fetch-site") != "same-origin"
    ):
        raise Refusal(403, "same_origin_required")


def _ops_failure(error: Exception) -> Refusal:
    if isinstance(error, Refusal):
        return error
    if isinstance(error, ops_store.RateLimited) or ops_store.is_rate_limited(error):
        return Refusal(429, "rate_limited")
    if isinstance(error, ops_store.UnknownKind):
        return Refusal(404, "unknown_kind")
    if isinstance(error, ops_store.NotAllowed):
        return Refusal(403, "not_allowed")
    if isinstance(error, ops_store.RevisionConflict):
        return Refusal(409, "revision_mismatch")
    if isinstance(error, ops_store.InvalidRequest):
        code = error.code
        if code.startswith("param") or code in ("params_not_allowed",):
            return Refusal(422, "invalid_params")
        if code == "schedule_time":
            return Refusal(422, "invalid_time")
        if code in ("weekdays_invalid", "schedule_weekdays", "weekdays_empty"):
            return Refusal(422, "invalid_weekdays")
        return Refusal(422, code if _CODE.fullmatch(code) else "invalid_request")
    return Refusal(503, "ops_unavailable")


async def _ops(work: Callable[[], Any]) -> Any:
    try:
        return await run_in_threadpool(work)
    except Exception as error:  # noqa: BLE001 - mapped to a fixed code; nothing is echoed
        raise _ops_failure(error) from None


def _accepted(command_id: int) -> JSONResponse:
    return JSONResponse({"command_id": command_id}, status_code=202)


def _counter(heartbeats: Mapping[str, Mapping[str, Any]], service: str, name: str) -> int | None:
    row = heartbeats.get(service)
    counters = row.get("counters") if row else None
    value = counters.get(name) if isinstance(counters, Mapping) else None
    return value if type(value) is int else None


def _web_spec(registry: jobs.Registry, kind: str, action: str, params: Any) -> jobs.JobSpec:
    """The spec a web job command may queue, with the refusals ``queue_job_command`` would give."""
    spec = registry.get(kind)
    if spec is None:
        raise Refusal(404, "unknown_kind")
    if not spec.web_allowed or spec.kind.startswith("migration."):
        raise Refusal(403, "not_allowed")
    if action in ("pause", "resume") and not spec.schedulable:
        raise Refusal(403, "not_allowed")
    if action != "run_now" and params:
        raise Refusal(422, "invalid_params")
    return spec


def _checked_params(spec: jobs.JobSpec, action: str, params: Any) -> dict[str, Any]:
    """The validated params of a ``run_now`` (``{}`` for other actions), or 422."""
    if action != "run_now":
        return {}
    try:
        return jobs.validate_params(spec, params or {})
    except jobs.ParamsError:
        raise Refusal(422, "invalid_params") from None


def _reset_scopes(kind: str, params: Mapping[str, Any] | None) -> frozenset[str] | None:
    """The scopes of a job that resets stores, or ``None`` for any other job (C13)."""
    name = kind.split(".", 1)[1] if "." in kind else kind
    if not name.startswith("reset"):
        return None
    scope = (params or {}).get("scope")
    if isinstance(scope, str) and scope:
        return frozenset({scope})
    if isinstance(scope, list) and scope and all(isinstance(s, str) for s in scope):
        return frozenset(scope)
    return frozenset({"all"})


def _key_text(value: Any) -> str:
    """A typed recovery key in its canonical form, or 422 with the decode code."""
    if not isinstance(value, str) or not value or len(value) > 200:
        raise Refusal(422, "recovery_key_format")
    try:
        return backup_jobs.encode_recovery_key(backup_jobs.decode_recovery_key(value))
    except backup_jobs.RecoveryKeyError as error:
        raise Refusal(422, error.code) from None


def _write_keyin(ctx: SystemContext, channel: str, key: str) -> int:
    """A new ``keyin`` file for ``channel``; returns its job parameter (2.5)."""
    param = backup_jobs.new_file_param()
    content = backup_jobs.keyin_content(channel, key)
    try:
        backup_jobs.write_oneshot(
            ctx.keyin_dir, backup_jobs.file_id_from_param(param), content, ops=ctx.file_ops
        )
    except backup_jobs.BackupJobError:
        raise Refusal(503, "keyin_unavailable") from None
    finally:
        del content
    return param


def _remove_keyin(ctx: SystemContext, param: int | None) -> None:
    if param is None:
        return
    with contextlib.suppress(Exception):
        backup_jobs.remove_oneshot(
            ctx.keyin_dir, backup_jobs.file_id_from_param(param), ops=ctx.file_ops
        )


#: Job kinds whose parameters name ``keyin`` files, and which parameters (review L1).
KEYIN_PARAMS = {"recovery.issue": ("current",), "recovery.confirm": ("file",),
                "restore.into_empty": ("file",)}  # fmt: skip


def keyin_ids(params: Iterable[Any]) -> set[str]:
    """The ``keyin`` file IDs named by job-command parameter documents (others ignored)."""
    found: set[str] = set()
    for document in params:
        if not isinstance(document, Mapping):
            continue
        for name in ("file", "current"):
            value = document.get(name)
            if type(value) is int and 1 <= value <= backup_jobs.MAX_FILE_PARAM:
                found.add(backup_jobs.file_id_from_param(value))
    return found


def _sweep_keyin(ctx: SystemContext) -> None:
    """Writer side of ``keyin``: delete acknowledged files, and files older than 10 minutes
    that no live job command refers to (review L1: a queued command keeps its file until the
    command expires or its run ends). When that lookup fails only acknowledged files go."""
    with contextlib.suppress(Exception):
        done = ctx.ops.acknowledged_keyins()
        try:
            keep = ctx.ops.keyins_in_use()
            max_age = backup_jobs.ONESHOT_MAX_AGE
        except Exception:  # noqa: BLE001 - unknown references: delete nothing by age
            keep, max_age = set(), timedelta.max
        backup_jobs.sweep_written(
            ctx.keyin_dir, done, now=ctx.now(), max_age=max_age, keep=keep, ops=ctx.file_ops
        )


def _run_failure(ctx: SystemContext, command_id: int | None) -> tuple[str, list[str]] | None:
    """``(state, error codes)`` of the run a command started once it ended without success,
    ``("rejected", [code])`` for a rejected or expired command, else ``None``."""
    if command_id is None:
        return None
    command = ctx.ops.job_command(command_id)
    if command is None:
        return None
    if command.get("outcome") in ("rejected", "expired", "superseded"):
        return command["outcome"], [command.get("outcome_code") or command["outcome"]]
    run_id = command.get("run_id")
    if run_id is None:
        return None
    run = ctx.ops.run_detail(run_id)
    if run is None or run.get("finished_at") is None or run.get("state") == "succeeded":
        return None
    return run.get("state") or "failed", list(run.get("error_codes") or [])


def _succeeded(ctx: SystemContext, command_id: int) -> bool:
    command = ctx.ops.job_command(command_id)
    run_id = (command or {}).get("run_id")
    run = ctx.ops.run_detail(run_id) if run_id is not None else None
    return run is not None and run.get("state") == "succeeded"


def _issue_refusal(codes: list[str]) -> Refusal:
    if "current_key_mismatch" in codes:
        return Refusal(409, "current_key_mismatch")
    if "current_key_required" in codes:
        return Refusal(403, "current_key_required")
    first = next((c for c in codes if _CODE.fullmatch(c)), "issue_failed")
    return Refusal(409, first)


# --------------------------------------------------------------------------- overview parts


def _service_entries(
    heartbeats: Mapping[str, Mapping[str, Any]],
    last: Mapping[str, Mapping[str, Any]],
    uploads_paused: bool,
) -> list[dict[str, Any]]:
    entries = []
    for name in HEARTBEAT_SERVICES:
        row = heartbeats.get(name)
        actions = []
        if name in ops_store.COMMAND_SERVICES:
            actions.append("restart")
        if name == "receiver":
            actions += ["pause_uploads", "resume_uploads"]
        entry: dict[str, Any] = {
            "name": name, "state": "not_reporting", "since": None, "revision": None,
            "reason_codes": [], "actions": actions, "last_command": last.get(name),
        }  # fmt: skip
        if row is not None:
            stale = bool(row.get("stale")) and name not in ONE_SHOT_SERVICES
            entry.update(
                state="stale" if stale else row.get("state", "ok"),
                since=row.get("started_at"),
                revision=row.get("image_revision"),
                reason_codes=list(row.get("reason_codes") or []),
            )
            if stale:
                entry["reason_codes"].append("heartbeat_stale")
        if name in ONE_SHOT_SERVICES:
            # A one-shot writes its heartbeat when it finishes: that time, not a liveness signal.
            entry["one_shot"] = True
            entry["finished_at"] = row.get("heartbeat_at") if row is not None else None
        if name == "receiver":
            paused = _counter(heartbeats, "receiver", "uploads_paused")
            entry["uploads_paused"] = bool(paused) if paused is not None else None
        if name == "dashboard":
            entry["uploads_paused"] = None
            entry["dashboard_uploads_paused"] = uploads_paused
        entries.append(entry)
    entries.append({"name": "postgres", "state": "ok", "since": None, "revision": None,
                    "reason_codes": [], "actions": [], "last_command": None})  # fmt: skip
    return entries


def _median_seconds(durations: Iterable[Any] | None) -> tuple[int | None, int]:
    """``(median, runs)`` over whole, non-negative seconds; ``(None, 0)`` when there are none."""
    values = [int(v) for v in durations or () if type(v) is int and v >= 0][:DURATION_RUNS]
    if not values:
        return None, 0
    return round(statistics.median(values)), len(values)


def _job_entries(
    overview: list[dict[str, Any]],
    last: Mapping[str, Mapping[str, Any]],
    durations: Mapping[str, Iterable[Any]] | None = None,
    run_params: Mapping[int, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    entries = []
    for job in overview:
        kind = job["kind"]
        active = job.get("active_run")
        if isinstance(active, Mapping):
            # SYSTEM-LIVE: the params the run was started with, only names the kind allows and
            # only whole numbers or codes, so the page can show a cap beside its count.
            allowed = job.get("params_schema") or {}
            given = (run_params or {}).get(active.get("command_id")) or {}
            params = {name: value for name, value in given.items()
                      if name in allowed and (type(value) is int or isinstance(value, str))}  # fmt: skip
            job = {**job, "active_run": {**active, "params": params}}
        actions = []
        if job.get("web_allowed") and kind not in OWN_ROUTE_KINDS:
            actions.append("run_now")
        if job.get("schedulable"):
            actions += ["pause", "resume"]
        if job.get("web_allowed"):
            actions.append("cancel")
        schedule = job.get("schedule")
        failing = bool(job.get("failing"))
        median, runs = _median_seconds((durations or {}).get(kind))
        entries.append(
            {
                **job,
                # SYSTEM-LIVE: the median whole seconds of the newest succeeded runs, and how many.
                "median_seconds": median,
                "median_runs": runs,
                "next_run_at": schedule.get("next_run") if isinstance(schedule, Mapping) else None,
                "consecutive_failures": 3 if failing else 0,
                "actions": actions,
                "last_command": last.get(kind),
            }
        )
    return entries


async def _reopen_recovery_step(
    ctx: SystemContext,
    heartbeats: Mapping[str, Mapping[str, Any]],
    steps: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Mapping[str, Any]]:
    """``recovery_key`` back to ``todo`` when health-worker reports no active key (a reset).

    The step only becomes ``done`` from a heartbeat reporting an active key, and heartbeats only
    move forward, so a later report of ``0`` means the key is gone. The update is a
    compare-and-set on the ``done`` time; any failure leaves the step for the next read."""
    step = steps.get(RECOVERY_STEP) or {}
    if _counter(heartbeats, "health-worker", "recovery_key_active") != 0:
        return steps
    done_at = _parse_time(step.get("at"))
    if step.get("state") != "done" or done_at is None:
        return steps
    try:
        changed = await run_in_threadpool(ctx.ops.reopen_recovery_step, done_at)
    except Exception:  # noqa: BLE001 - the page still loads; the next read tries again
        return steps
    if not changed:
        return steps
    return {**steps, RECOVERY_STEP: {"step": RECOVERY_STEP, "state": "todo", "at": None,
                                     "code": None}}  # fmt: skip


def _recovery(
    heartbeats: Mapping[str, Mapping[str, Any]],
    steps: Mapping[str, Mapping[str, Any]],
    replaced_at: str | None,
) -> dict[str, Any]:
    active_counter = _counter(heartbeats, "health-worker", "recovery_key_active")
    pending_counter = _counter(heartbeats, "health-worker", "recovery_key_pending")
    step = steps.get("recovery_key") or {}
    active = active_counter == 1 or (active_counter is None and step.get("state") == "done")
    seen = steps.get(REPLACED_SEEN_STEP) or {}
    seen_at = _parse_time(seen.get("at"))
    replaced = _parse_time(replaced_at)
    show_replaced = replaced is not None and (seen_at is None or seen_at < replaced)
    issued = _stamp_time(_counter(heartbeats, "health-worker", "recovery_key_issued"))
    return {
        "state": "active" if active else ("pending" if pending_counter == 1 else "none"),
        # When the active key was issued, from health-worker's recovery volume (CONT-16 F4);
        # null when that figure is not reported, never an approximate time.
        "active_since": issued if active else None,
        "pending": pending_counter == 1,
        "pending_since": None,
        # The "Recovery key replaced" banner (rev. 3 M-1): the newest replacement the owner
        # has not dismissed (POST setup/recovery-key/replaced/dismiss).
        "replaced_at": replaced_at if show_replaced else None,
    }


def _backups(
    heartbeats: Mapping[str, Mapping[str, Any]],
    jobs_by_kind: Mapping[str, Mapping[str, Any]],
    restore_available: bool,
    ctx: SystemContext,
) -> dict[str, Any]:
    # From health-worker's set listing (4.8; CONT-16 F2): exact stamps and sizes, or null when
    # the worker does not report them. No time is derived from an age in minutes.
    count = _counter(heartbeats, "health-worker", "backup_sets")
    refused = _counter(heartbeats, "health-worker", "backup_root_refused")
    newest = _stamp_time(_counter(heartbeats, "health-worker", "backup_newest_stamp"))
    kind_index = _counter(heartbeats, "health-worker", "backup_newest_kind")
    kinds = backup_jobs.SET_KINDS
    kind = kinds[kind_index] if kind_index is not None and kind_index < len(kinds) else None
    drill = (jobs_by_kind.get("backup.restore_drill") or {}).get("last_run") or {}
    offsite = (jobs_by_kind.get("backup.offsite_copy") or {}).get("last_run") or {}
    newest_bytes = _counter(heartbeats, "health-worker", "backup_newest_bytes")
    sets = [{"id": "newest", "at": newest, "kind": kind, "bytes": newest_bytes}] if count else []
    return {
        "newest_at": newest, "count": count,
        "bytes": _counter(heartbeats, "health-worker", "backup_bytes"),
        "last_drill_at": drill.get("finished_at"), "last_drill_state": drill.get("state"),
        "offsite_configured": None, "offsite_at": offsite.get("finished_at")
        if offsite.get("state") == "succeeded" else None,
        "free_bytes": None, "reason_codes": ["backup_root_refused"] if refused else [],
        "restore_available": restore_available, "sets": sets,
    }  # fmt: skip


def restore_offered(
    probe: Callable[[], bool], last_restore_state: Callable[[], str | None]
) -> bool:
    """Whether the web offers restore into an empty system (review H1).

    ``probe`` answers from ``phi_local`` as ``phi_app``. While a stopped restore keeps the door
    closed (7.3: ``CONNECT`` revoked after the secrets were replaced) the probe cannot connect;
    the retry is offered when the last ``restore.into_empty`` run stopped, because
    health-worker checks emptiness itself, before and while the door is closed (M6), and
    resumes its own half-finished restore. Any other probe failure is raised: no offer.
    """
    try:
        return probe()
    except Exception:
        if last_restore_state() in RESTORE_STOPPED_STATES:
            return True
        raise


def _restore(jobs_by_kind: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    run = (jobs_by_kind.get("restore.into_empty") or {}).get("last_run")
    if not run or run.get("state") not in RESTORE_STOPPED_STATES:
        return None
    codes = run.get("error_codes") or []
    return {"state": "incomplete", "at": run.get("finished_at"),
            "code": codes[0] if codes else None}  # fmt: skip


def drill_step_since(step: Mapping[str, Any] | None) -> datetime | None:
    """The step's ``at`` when the ``backups`` step waits for a drill after a migration."""
    if not step or step.get("state") != "todo":
        return None
    if step.get("code") not in (DRILL_DUE_CODE, DRILL_FAILED_CODE):
        return None
    return _parse_time(step.get("at"))


def drill_step_action(code: str, facts: Mapping[str, Any], worker: Mapping[str, Any] | None) -> str:
    """What the overview does about a ``backups`` step that waits for a drill (CONT-06b).

    ``facts`` are :meth:`PgOps.drill_facts` since the step's ``at``; ``worker`` is the
    ``health-worker`` heartbeat row. Returns:

    * ``done``: a drill started after ``at`` succeeded;
    * ``wait``: a drill run is active, a command is unclaimed, a command is accepted and queued
      by the health-worker instance that is still running, or that worker is not reporting
      (a command would only be superseded when it starts);
    * ``failed``: the drills since ``at`` all ended without success. The step stays ``todo``
      with ``drill_not_passed``; there is no automatic retry, the owner runs the next drill;
    * ``queue``: nothing is pending, so one ``run_now`` command is due;
    * ``none``: nothing to do (already failed, or the owner cancelled the drill).
    """
    runs = list(facts.get("runs") or [])
    if any(run.get("state") == "succeeded" for run in runs):
        return "done"
    if any(run.get("state") in ACTIVE_RUN_STATES for run in runs):
        return "wait"
    if runs:
        return "failed" if code == DRILL_DUE_CODE else "none"
    if code != DRILL_DUE_CODE:
        return "none"
    alive = worker is not None and not worker.get("stale")
    started = _parse_time((worker or {}).get("started_at"))
    command = facts.get("command")
    if command is not None:
        if command.get("action") == "cancel":
            return "none"
        if command.get("outcome") is None:
            return "wait"
        claimed = _parse_time(command.get("claimed_at"))
        if (
            command.get("outcome") == "accepted"
            and alive
            and started is not None
            and claimed is not None
            and started <= claimed
        ):
            return "wait"  # queued behind the storage group in that worker's memory
    if not alive or started is None:
        return "wait"
    return "queue"


@dataclass(frozen=True)
class DrillOutcome:
    action: str
    step: dict[str, Any] | None = None
    command_id: int | None = None


class DrillTrigger:
    """Queues the restore drill ``init`` asks for and settles the ``backups`` step (CONT-06b).

    ``init`` cannot queue it (workers supersede commands requested before they start) and
    ``health-worker`` has no rights on ``ops.setup_step``, so ``GET overview`` does it as
    ``phi_ops_dashboard``, as it already marks ``recovery_key`` done. A GET may do this because
    it is driven only by stored state and converges: the command it queues is itself the
    "pending" fact on the next read; one lock serialises read, decision and write in this
    process (the dashboard is one process, L3); the step changes only by compare-and-set on its
    code and ``at``; and a lost or refused command is queued again at most once per
    :data:`DRILL_RETRY_SECONDS`. It does not use the owner's ``job`` rate limit.
    """

    def __init__(self, retry_seconds: float = DRILL_RETRY_SECONDS) -> None:
        self._lock = threading.Lock()
        self._retry = retry_seconds
        self._last_queue: float | None = None

    def apply(
        self,
        ops: Any,
        step: Mapping[str, Any] | None,
        worker: Mapping[str, Any] | None,
        *,
        clock: Callable[[], float],
        now: datetime,
    ) -> DrillOutcome:
        since = drill_step_since(step)
        if since is None or step is None:
            return DrillOutcome("none")
        code = step["code"]
        with self._lock:
            action = drill_step_action(code, ops.drill_facts(since), worker)
            if action == "queue":
                moment = clock()
                if self._last_queue is not None and moment - self._last_queue < self._retry:
                    return DrillOutcome("wait")
                self._last_queue = moment  # also after a failed insert: no retry storm
                return DrillOutcome("queue", command_id=ops.queue_job(DRILL_KIND, "run_now", {}))
            if action not in ("done", "failed"):
                return DrillOutcome(action)
            state, new_code = ("done", None) if action == "done" else ("todo", DRILL_FAILED_CODE)
            if not ops.settle_drill_step(state, new_code, expected_code=code, expected_at=since):
                return DrillOutcome("none")
            at = _iso(now) if state == "done" else step.get("at")
            row = {"step": DRILL_STEP, "state": state, "at": at, "code": new_code}
            return DrillOutcome(action, step=row)


def _receiver(ctx: SystemContext, heartbeats: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    paused = _counter(heartbeats, "receiver", "uploads_paused")
    return {
        "upload_url": None,
        "certificate_expires_at": None,
        "last_upload_at": None,
        "spool_depth": _counter(heartbeats, "receiver", "spool_depth"),
        "uploads_paused": None if paused is None else bool(paused),
        "ca_available": (ctx.home / "sync-ca.cer").is_file(),
    }


def research_spend(runtime_factory: Callable[[], Any], velocity: Callable[[], Any] | None):
    """A ``ctx.spend`` reader over research's ledger (``research.model_request``): UTC days and
    months, as the caps count them. Errors leave ``spend`` null on the page."""
    from ..research import spend

    def read(now: datetime) -> dict[str, Any] | None:
        runtime = runtime_factory()
        cfg = runtime.ready()
        caps = cfg.ai.caps
        day, month = spend.day_bounds(now), spend.month_bounds(now)
        with runtime.connect() as conn:
            ledger = runtime.ledger(conn)
            features = []
            for name, kinds, overall in SPEND_FEATURES:
                features.append({
                    "feature": name,
                    "today_usd": spend.money(ledger.spent(kinds, *day)),
                    "month_usd": spend.money(ledger.spent(kinds, *month)),
                    "cap_usd": None, "cap_period": None, "in_overall_caps": overall,
                })  # fmt: skip
            capped = spend.CAPPED_FEATURES
            totals = {"today_usd": spend.money(ledger.spent(capped, *day)),
                      "month_usd": spend.money(ledger.spent(capped, *month))}  # fmt: skip
            hour = ledger.spent(spend.ASKME_FEATURES, now - timedelta(hours=1), now)
        alert = None
        if velocity is not None:
            with contextlib.suppress(Exception):
                alert = hour >= Decimal(velocity()["alert_usd_per_hour"])
        return {
            "features": features,
            "totals": totals,
            "caps": {"daily_usd": spend.money(caps.daily_usd),
                     "monthly_usd": spend.money(caps.monthly_usd),
                     "ask_daily_usd": spend.money(caps.ask_daily_usd)},
            "askme": {"last_hour_usd": spend.money(hour), "alert_last_hour": alert},
            "day": "utc",
        }  # fmt: skip

    return read


# --------------------------------------------------------------------------- config caps


def _cap(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise Refusal(422, "cap_invalid")
    text = str(value).strip()
    if not _CAP.fullmatch(text):
        raise Refusal(422, "cap_invalid")
    amount = Decimal(text)
    if amount <= 0 or amount > CAP_LIMIT:
        raise Refusal(422, "cap_invalid")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _rewrite_config(path: Path, caps: Mapping[str, str]) -> bool:
    """Set ``ai.<cap>`` in one config file (temp file, fsync, rename); False when absent.

    Read and replaced under ``askme.settings.CONFIG_WRITE_LOCK``, the lock the Ask me switch
    writer (``SwitchFile.write``) holds too, so neither replaces ``research-ui.json`` from a
    copy read before the other's write (ASKME-13 L5)."""
    from ..askme.settings import CONFIG_WRITE_LOCK

    with CONFIG_WRITE_LOCK:
        return _rewrite_config_locked(path, caps)


def _rewrite_config_locked(path: Path, caps: Mapping[str, str]) -> bool:
    try:
        if path.is_symlink():
            raise Refusal(409, "config_unwritable")
        raw = path.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        raise Refusal(503, "config_unavailable") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise Refusal(409, "config_invalid")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise Refusal(409, "config_invalid") from None
    if not isinstance(data, dict):
        raise Refusal(409, "config_invalid")
    ai = data.get("ai")
    if ai is None:
        ai = data["ai"] = {}
    if not isinstance(ai, dict):
        raise Refusal(409, "config_invalid")
    ai.update(caps)
    text = (json.dumps(data, indent=2, sort_keys=False) + "\n").encode("utf-8")
    staging = path.with_name(f".{path.name}.{_secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        mode = path.stat().st_mode & 0o777
        descriptor = os.open(staging, flags | getattr(os, "O_BINARY", 0), 0o600)
        try:
            view = memoryview(text)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.chmod(staging, mode)
        os.replace(staging, path)
    except OSError:
        with contextlib.suppress(OSError):
            staging.unlink()
        raise Refusal(503, "config_unavailable") from None
    return True


# --------------------------------------------------------------------------- the router


def create_system_router(ctx: SystemContext) -> APIRouter:
    """``/v1/system/*`` and ``/v1/askme/velocity`` (see the module doc)."""
    router = APIRouter(dependencies=[Depends(owner_only)])
    recovery = _RecoveryState()
    drill_trigger = DrillTrigger()

    def container(request: Request) -> None:
        rule = getattr(request.app.state, "peer_rule", None)
        if rule is None or not rule.container:
            raise Refusal(404, CONTAINER_ONLY)

    def guarded(handler: Callable[..., Any]) -> Callable[..., Any]:
        """Container mode and fixed-code refusals for one route. ``functools.wraps`` keeps
        the handler's signature, so FastAPI still binds its path parameters."""

        @functools.wraps(handler)
        async def wrapper(request: Request, **kwargs: Any) -> Response:
            try:
                container(request)
                return await handler(request, **kwargs)
            except Refusal as refusal:
                return refusal.response()

        return wrapper

    def route(path: str, methods: list[str], handler: Callable[..., Any]) -> None:
        router.add_api_route(API + path, guarded(handler), methods=methods,
                             include_in_schema=False)  # fmt: skip

    # ---- overview

    async def overview(request: Request) -> Response:
        now = ctx.now()
        zone = ctx.zone()

        def read() -> dict[str, Any]:
            heartbeats = {row["service"]: row for row in ctx.ops.services()}
            job_rows = ctx.ops.jobs_overview(zone, now)
            last_jobs, last_services = ctx.ops.last_commands()
            steps = {row["step"]: row for row in ctx.ops.setup_steps()}
            replaced = ctx.ops.last_log_at("recovery.confirm", "recovery_key_replaced")
            return {
                "heartbeats": heartbeats, "jobs": job_rows, "last_jobs": last_jobs,
                "last_services": last_services, "steps": steps, "replaced": replaced,
                "migration": ctx.ops.migration_steps(), "findings": ctx.ops.update_findings(),
            }  # fmt: skip

        data = await _ops(read)
        await run_in_threadpool(_sweep_keyin, ctx)
        heartbeats, steps = data["heartbeats"], data["steps"]
        steps = await _reopen_recovery_step(ctx, heartbeats, steps)
        recovery_view = _recovery(heartbeats, steps, data["replaced"])
        if (
            recovery_view["state"] == "active"
            and (steps.get("recovery_key") or {}).get("state") != "done"
        ):
            with contextlib.suppress(Exception):
                await run_in_threadpool(ctx.ops.set_setup_step, "recovery_key", "done")
                steps = {**steps, "recovery_key": {"step": "recovery_key", "state": "done",
                                                   "at": _iso(now), "code": None}}  # fmt: skip
        last_jobs = data["last_jobs"]
        try:
            drill = await run_in_threadpool(
                drill_trigger.apply, ctx.ops, steps.get(DRILL_STEP),
                heartbeats.get("health-worker"), clock=ctx.clock, now=now,
            )  # fmt: skip
        except Exception:  # noqa: BLE001 - the page still loads; the next read tries again
            drill = DrillOutcome("none")
        if drill.step is not None:
            steps = {**steps, DRILL_STEP: drill.step}
        if drill.command_id is not None:
            last_jobs = {**last_jobs, DRILL_KIND: {
                "id": drill.command_id, "outcome": None, "outcome_code": None,
                "claimed_at": None, "requested_at": _iso(now)}}  # fmt: skip
        try:
            # Only a finish estimate depends on it, so a failed read leaves it out.
            durations = await run_in_threadpool(ctx.ops.run_durations)
        except Exception:  # noqa: BLE001 - no estimate from earlier runs this time
            durations = {}
        started_by = [(job.get("active_run") or {}).get("command_id") for job in data["jobs"]]
        try:
            run_params = await run_in_threadpool(ctx.ops.run_params, started_by)
        except Exception:  # noqa: BLE001 - no caps shown this time
            run_params = {}
        job_entries = _job_entries(data["jobs"], last_jobs, durations, run_params)
        by_kind = {job["kind"]: job for job in job_entries}
        try:
            restore_ok = bool(await run_in_threadpool(ctx.restore_available))
        except Exception:  # noqa: BLE001 - unknown emptiness: no restore offered
            restore_ok = False
        spend_view = None
        if ctx.spend is not None:
            try:
                spend_view = await run_in_threadpool(ctx.spend, now)
            except Exception:  # noqa: BLE001 - research store down: spend shown as unknown
                spend_view = None
        running = ctx.revision()
        revisions = {row.get("image_revision") for row in heartbeats.values()} - {None}
        warnings = []
        if any(job.get("failing") for job in job_entries):
            warnings.append("job_failing")
        restore_view = _restore(by_kind)
        if restore_view is not None:
            warnings.append("restore_incomplete")
        findings = data["findings"]
        checked = max((f["checked_at"] for f in findings if f.get("checked_at")), default=None)
        update_run = (by_kind.get("platform.update_check") or {}).get("last_run") or {}
        body = {
            "generated_at": _iso(now),
            "time_zone": getattr(zone, "key", "UTC"),
            "revision": {"running": running, "agree": revisions <= {running},
                         "dirty_build": running.endswith("-dirty"), "built_at": None},
            "restore": restore_view,
            "warnings": warnings,
            "setup": {
                "steps": [
                    {"step": name, **{k: (steps.get(name) or {}).get(k) for k in
                                      ("state", "at", "code")}}
                    for name in SETUP_STEPS
                ],
                "complete": all((steps.get(n) or {}).get("state") in ("done", "skipped")
                                for n in SETUP_STEPS),
                "backfill_estimates": [],
            },
            "migration": {"steps": data["migration"]},
            "services": _service_entries(
                heartbeats, data["last_services"], bool(request.app.state.uploads_paused)
            ),
            "jobs": job_entries,
            "backups": _backups(heartbeats, by_kind, restore_ok, ctx),
            "recovery": recovery_view,
            "storage": None,
            "spend": spend_view,
            "receiver": _receiver(ctx, heartbeats),
            "updates": {
                "check_state": update_run.get("state"), "checked_at": checked,
                "last_success_at": update_run.get("finished_at")
                if update_run.get("state") == "succeeded" else None,
                "findings": findings,
            },
        }  # fmt: skip
        for step in body["setup"]["steps"]:
            if step["state"] is None:
                step["state"] = "todo"
        return JSONResponse(body)

    route("/overview", ["GET"], overview)

    # ---- setup steps

    async def put_step(request: Request, step: str) -> Response:
        if step not in SETUP_STEPS:
            raise Refusal(404, "unknown_step")
        data = _object(await _json(request), ("state",))
        state = data.get("state")
        if state not in OWNER_STEP_STATES or (step == "recovery_key" and state == "done"):
            # The recovery key is done only when health-worker reports an active key.
            raise Refusal(422, "invalid_state")
        ctx.limits.check("step")
        await _ops(lambda: ctx.ops.set_setup_step(step, state))
        return Response(status_code=204)

    route("/setup/steps/{step}", ["PUT"], put_step)

    # ---- recovery key

    def _active(heartbeats: Mapping[str, Any], steps: Mapping[str, Any]) -> bool:
        return _recovery(heartbeats, steps, None)["state"] == "active"

    async def _recovery_facts() -> bool:
        def read() -> bool:
            heartbeats = {row["service"]: row for row in ctx.ops.services()}
            steps = {row["step"]: row for row in ctx.ops.setup_steps()}
            return _active(heartbeats, steps)

        return await _ops(read)

    async def _queue_issue(rotate_param: int | None) -> JSONResponse:
        handoff = backup_jobs.new_file_param()
        params: dict[str, int] = {"handoff": handoff}
        if rotate_param is not None:
            params["current"] = rotate_param
        try:
            command_id = await _ops(lambda: ctx.ops.queue_job("recovery.issue", "run_now", params))
        except Refusal:
            _remove_keyin(ctx, rotate_param)
            raise
        with recovery.lock:
            recovery.issue = _Pending(handoff, ctx.clock(), command_id, rotate_param)
        return _accepted(command_id)

    async def reveal(request: Request) -> Response:
        data = _object(await _json(request, empty_ok=True), ("rotate",))
        if "rotate" in data and type(data["rotate"]) is not bool:
            raise Refusal(422, "invalid_request")
        ctx.limits.check("reveal")
        if await _recovery_facts():
            # A rotation needs the current key first (rev. 3 M-1): POST .../rotate.
            raise Refusal(403, "current_key_required")
        return await _queue_issue(None)

    route("/setup/recovery-key/reveal", ["POST"], reveal)

    async def rotate(request: Request) -> Response:
        data = _object(await _json(request, empty_ok=True), ("current_key",))
        ctx.limits.check("reveal")
        active = await _recovery_facts()
        typed = data.get("current_key")
        if typed is None or typed == "":
            if active:
                raise Refusal(403, "current_key_required")
            return await _queue_issue(None)
        key = _key_text(typed)
        del typed
        param = _write_keyin(ctx, "keyin_rotate", key)
        del key
        response = await _queue_issue(param)
        command_id = json.loads(response.body)["command_id"]
        # Wait briefly for health-worker's check, so a wrong key answers 409 here.
        deadline = ctx.clock() + ctx.rotate_wait
        while ctx.clock() < deadline:
            failure = await _ops(lambda: _run_failure(ctx, command_id))
            if failure is not None:
                with recovery.lock:
                    recovery.issue = None
                _remove_keyin(ctx, param)
                raise _issue_refusal(failure[1])
            if await _ops(lambda: _succeeded(ctx, command_id)):
                break
            await run_in_threadpool(ctx.sleep, ROTATE_POLL_SECONDS)
        return response

    route("/setup/recovery-key/rotate", ["POST"], rotate)

    async def handoff(request: Request) -> Response:
        _same_origin(request, ctx)
        _object(await _json(request, empty_ok=True), ())
        ctx.limits.check("handoff")
        with recovery.lock:
            pending = recovery.issue
        if pending is None:
            raise Refusal(404, "no_request")
        if ctx.clock() - pending.created > ONESHOT_LIFETIME.total_seconds():
            with recovery.lock:
                recovery.issue = None
            raise Refusal(404, "no_request")
        failure = await _ops(lambda: _run_failure(ctx, pending.command_id))
        if failure is not None:
            with recovery.lock:
                recovery.issue = None
            _remove_keyin(ctx, pending.rotate_param)
            raise _issue_refusal(failure[1])
        file_id = backup_jobs.file_id_from_param(pending.param)

        def take() -> str:
            data = backup_jobs.read_oneshot(
                ctx.handoff_dir, file_id, expected_uid=ctx.handoff_uid, ops=ctx.file_ops
            )
            try:
                text = backup_jobs.parse_handoff(data)
            finally:
                del data
            # Acknowledged before it is answered (M-2): False means it was already read.
            if not ctx.ops.ack_handoff(file_id, "consumed"):
                raise Refusal(404, "already_revealed")
            return text

        try:
            key = await run_in_threadpool(take)
        except backup_jobs.OneShotRefused as refused:
            if refused.code == "oneshot_missing":
                raise Refusal(404, "not_ready") from None
            if refused.code in backup_jobs.REFUSAL_CODES:
                with contextlib.suppress(Exception):
                    await run_in_threadpool(ctx.ops.ack_handoff, file_id, refused.code)
            with recovery.lock:
                recovery.issue = None
            raise Refusal(409, "handoff_refused") from None
        except backup_jobs.BackupJobError:
            raise Refusal(503, "handoff_unavailable") from None
        except Refusal as refusal:
            with recovery.lock:
                recovery.issue = None
            raise refusal from None
        except Exception as error:  # noqa: BLE001 - phi_ops down: keep it pending, retry
            raise _ops_failure(error) from None
        with recovery.lock:
            recovery.issue = None
        _remove_keyin(ctx, pending.rotate_param)
        try:
            return JSONResponse({"recovery_key": key})
        finally:
            del key

    route("/setup/recovery-key/handoff", ["POST"], handoff)

    async def handoff_get(request: Request) -> Response:
        return JSONResponse({"code": "method_not_allowed"}, status_code=405,
                            headers={"Allow": "POST"})  # fmt: skip

    route("/setup/recovery-key/handoff", ["GET"], handoff_get)

    async def confirm(request: Request) -> Response:
        data = _object(await _json(request), ("key",))
        ctx.limits.check("keyin")
        key = _key_text(data.pop("key", None))
        param = _write_keyin(ctx, "keyin_confirm", key)
        del key
        try:
            command_id = await _ops(
                lambda: ctx.ops.queue_job("recovery.confirm", "run_now", {"file": param})
            )
        except Refusal:
            _remove_keyin(ctx, param)
            raise
        return _accepted(command_id)

    route("/setup/recovery-key/confirm", ["POST"], confirm)

    async def dismiss_replaced(request: Request) -> Response:
        _object(await _json(request, empty_ok=True), ())
        ctx.limits.check("step")
        await _ops(lambda: ctx.ops.set_setup_step(REPLACED_SEEN_STEP, "done"))
        return Response(status_code=204)

    route("/setup/recovery-key/replaced/dismiss", ["POST"], dismiss_replaced)

    # ---- restore into an empty system

    async def restore_key(request: Request) -> Response:
        data = _object(await _json(request), ("key",))
        ctx.limits.check("keyin")
        key = _key_text(data.pop("key", None))
        try:
            available = bool(await run_in_threadpool(ctx.restore_available))
        except Exception:  # noqa: BLE001 - unknown emptiness: refuse
            available = False
        if not available:
            raise Refusal(409, "not_empty")
        param = _write_keyin(ctx, "keyin_restore", key)
        del key
        with recovery.lock:
            old = recovery.restore
            recovery.restore = _Pending(param, ctx.clock())
        if old is not None:
            _remove_keyin(ctx, old.param)
        return Response(status_code=202)

    route("/restore/key", ["POST"], restore_key)

    def _restore_params(params: Mapping[str, Any]) -> dict[str, Any]:
        if set(params) - {"set_id"}:
            raise Refusal(422, "invalid_params")
        set_id = params.get("set_id", "newest")
        if not isinstance(set_id, str) or not _SET_ID.fullmatch(set_id):
            raise Refusal(422, "set_invalid")
        # The whole set ID is checked before the one-shot is taken (HS-BATCH-3 review L2): a
        # bad one ("bogus") is refused and the typed key stays usable.
        chosen: dict[str, Any] = {}
        if set_id != "newest":
            match = _SET_REF.fullmatch(set_id)
            if match is None or match["kind"] not in backup_jobs.SET_KINDS:
                raise Refusal(422, "set_invalid")
            chosen = {"set_kind": match["kind"], "stamp": int(match["stamp"])}
        with recovery.lock:
            pending = recovery.restore
            recovery.restore = None
        if pending is None:
            raise Refusal(409, "restore_key_required")
        if ctx.clock() - pending.created > ONESHOT_LIFETIME.total_seconds():
            # Taken and expired: its keyin file goes with it.
            _remove_keyin(ctx, pending.param)
            raise Refusal(409, "restore_key_required")
        # From here the one-shot is used; a later refusal removes its keyin file (the callers
        # do so for their own refusals).
        return {"file": pending.param, **chosen}

    # ---- services and jobs

    async def service_command(request: Request, name: str) -> Response:
        data = _object(await _json(request), ("action",))
        action = data.get("action")
        if name not in ops_store.COMMAND_SERVICES:
            raise Refusal(404, "unknown_service")
        if action not in ops_store.SERVICE_ACTIONS:
            raise Refusal(422, "invalid_action")
        ctx.limits.check("service", name)
        command_id = await _ops(lambda: ctx.ops.queue_service(name, action))
        return _accepted(command_id)

    route("/services/{name}/commands", ["POST"], service_command)

    async def job_command(request: Request, kind: str) -> Response:
        data = _object(await _json(request), ("action", "params"))
        action, params = data.get("action"), data.get("params")
        if not _KIND.fullmatch(kind):
            raise Refusal(404, "unknown_kind")
        if action not in ops_store.JOB_ACTIONS:
            raise Refusal(422, "invalid_action")
        if params is not None and not isinstance(params, dict):
            raise Refusal(422, "invalid_params")
        ctx.limits.check("job")
        if kind in ("recovery.issue", "recovery.confirm"):
            raise Refusal(403, "not_allowed")
        # Resolve the kind before any side effect: an unknown, exec-only or migration kind, or bad
        # params, must not consume the restore one-shot or write an Ask me ledger entry (C13).
        spec = await _ops(lambda: _web_spec(ctx.ops.registry, kind, action, params))
        keyin = None
        if kind == "restore.into_empty" and action == "run_now":
            # Validates the set ID first; from its return the restore one-shot is used.
            params = _restore_params(params or {})
            keyin = params["file"]
        try:
            clean = _checked_params(spec, action, params)
            scopes = _reset_scopes(kind, clean) if action == "run_now" else None
            if scopes is not None:
                # ASK_ME C13: the ledger entry first; a reset is refused when it cannot be
                # written.
                try:
                    if ctx.ledger is None:
                        raise RuntimeError("no ledger")
                    await run_in_threadpool(lambda: ctx.ledger().record_reset(scopes))
                except Exception:  # noqa: BLE001 - LedgerError, OSError, no key: refuse
                    raise Refusal(503, "ledger_unavailable") from None
            command_id = await _ops(lambda: ctx.ops.queue_job(kind, action, params))
        except BaseException:
            # Any refusal after the one-shot was taken removes its keyin file (review L2).
            _remove_keyin(ctx, keyin)
            raise
        return _accepted(command_id)

    route("/jobs/{kind}/commands", ["POST"], job_command)

    async def job_runs(request: Request, kind: str) -> Response:
        raw = request.query_params.get("limit", "20")
        if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= 200:
            raise Refusal(422, "invalid_limit")
        if not _KIND.fullmatch(kind):
            raise Refusal(404, "unknown_kind")
        runs = await _ops(lambda: ctx.ops.job_runs(kind, int(raw)))
        return JSONResponse({"runs": runs})

    route("/jobs/{kind}/runs", ["GET"], job_runs)

    async def run(request: Request, run_id: str) -> Response:
        if not run_id.isascii() or not run_id.isdecimal() or len(run_id) > 18:
            raise Refusal(404, "unknown_run")
        detail = await _ops(lambda: ctx.ops.run_detail(int(run_id)))
        if detail is None:
            raise Refusal(404, "unknown_run")
        log = detail.pop("log", [])
        return JSONResponse({"run": detail, "progress": detail.get("progress"), "log": log})

    route("/runs/{run_id}", ["GET"], run)

    async def schedule(request: Request, kind: str) -> Response:
        data = _object(await _json(request), ("enabled", "local_time", "weekdays", "revision"))
        if set(data) != {"enabled", "local_time", "weekdays", "revision"}:
            raise Refusal(422, "invalid_request")
        if not _KIND.fullmatch(kind):
            raise Refusal(404, "unknown_kind")
        weekdays = data["weekdays"]
        if type(weekdays) is not int or not 1 <= weekdays <= 127:
            raise Refusal(422, "invalid_weekdays")
        if not isinstance(data["local_time"], str):
            raise Refusal(422, "invalid_time")
        ctx.limits.check("schedule")
        revision = await _ops(lambda: ctx.ops.update_schedule(kind, **data))
        return JSONResponse({"revision": revision})

    route("/jobs/{kind}/schedule", ["PUT"], schedule)

    # ---- secrets (write-only)

    def _secret_entry(spec: secrets_api.SecretSpec, stored: Mapping[str, Any]) -> dict:
        set_at = ctx.files.set_at(spec)
        entry: dict[str, Any] = {
            "name": spec.name, "set": set_at is not None, "set_at": _iso(set_at),
            "verified_at": None, "verify_code": None, "label": None,
            "limit_remaining_usd": None, "unlimited": False,
        }  # fmt: skip
        if set_at is None:
            return entry
        status = ctx.checker.status(spec)
        if status is not None:
            entry.update(status)
        elif stored:
            entry.update({k: stored.get(k) for k in ("verified_at", "verify_code",
                                                     "limit_remaining_usd")})  # fmt: skip
        return entry

    async def list_secrets(request: Request) -> Response:
        try:
            stored = await run_in_threadpool(ctx.ops.secret_status)
        except Exception:  # noqa: BLE001 - the files are the truth; the rows only help
            stored = {}

        def build() -> list[dict[str, Any]]:
            return [_secret_entry(spec, stored.get(spec.name) or {})
                    for spec in secrets_api.OWNER_SECRETS]  # fmt: skip

        return JSONResponse({"secrets": await run_in_threadpool(build)})

    route("/secrets", ["GET"], list_secrets)

    async def put_secret(request: Request, name: str) -> Response:
        spec = secrets_api.lookup(name)
        if spec is None:
            raise Refusal(404, "unknown_secret")
        data = await _json(request, MAX_SECRET_BODY)
        if not isinstance(data, dict) or set(data) != {"value"}:
            raise Refusal(422, "invalid_request")
        ctx.limits.check("secret")
        try:
            await run_in_threadpool(ctx.files.write, spec, data.pop("value"))
        except secrets_api.SecretError as error:
            raise Refusal(error.status, error.code) from None
        finally:
            data.clear()
        ctx.checker.invalidate(spec)
        with contextlib.suppress(Exception):
            await run_in_threadpool(lambda: ctx.ops.record_secret(spec.name, set_at=ctx.now()))
        with contextlib.suppress(Exception):
            await run_in_threadpool(lambda: ctx.ops.set_setup_step("openrouter_keys", "done"))
        # Starts the background check, so the next GET shows "pending" and then the result.
        # The key is stored by now: a failure to start the check must not turn that into a 500
        # (review L5); the next GET starts it again.
        with contextlib.suppress(Exception):
            await run_in_threadpool(ctx.checker.status, spec)
        return Response(status_code=204)

    route("/secrets/{name}", ["PUT"], put_secret)

    async def delete_secret(request: Request, name: str) -> Response:
        spec = secrets_api.lookup(name)
        if spec is None:
            raise Refusal(404, "unknown_secret")
        ctx.limits.check("secret")
        try:
            removed = await run_in_threadpool(ctx.files.delete, spec)
        except secrets_api.SecretError as error:
            raise Refusal(error.status, error.code) from None
        ctx.checker.invalidate(spec)
        with contextlib.suppress(Exception):
            await run_in_threadpool(lambda: ctx.ops.record_secret(spec.name, set_at=None))
        if not removed:
            raise Refusal(404, "not_set")
        return Response(status_code=204)

    route("/secrets/{name}", ["DELETE"], delete_secret)

    # ---- spend caps

    async def put_spend(request: Request) -> Response:
        data = _object(await _json(request), ("daily_usd", "monthly_usd", "ask_daily_usd"))
        if set(data) != {"daily_usd", "monthly_usd", "ask_daily_usd"}:
            raise Refusal(422, "cap_invalid")
        caps = {name: _cap(value) for name, value in data.items()}
        if caps["daily_usd"] > caps["monthly_usd"] or caps["ask_daily_usd"] > caps["monthly_usd"]:
            raise Refusal(422, "cap_order")
        ctx.limits.check("settings")
        text = {name: format(value, "f") for name, value in caps.items()}

        def write() -> int:
            return sum(_rewrite_config(ctx.config_ui / name, text) for name in CONFIG_FILES)

        if not await run_in_threadpool(write):
            raise Refusal(409, "config_missing")
        with contextlib.suppress(Exception):
            await run_in_threadpool(lambda: ctx.ops.set_setup_step("spend_caps", "done"))
        return JSONResponse(text)

    route("/settings/spend", ["PUT"], put_spend)

    # ---- sharing (ASK_ME M2a)

    def _askme() -> Any:
        if ctx.askme_store is None:
            raise Refusal(503, "askme_unavailable")
        try:
            return ctx.askme_store()
        except Refusal:
            raise
        except Exception:  # noqa: BLE001 - no pool or no key: unavailable
            raise Refusal(503, "askme_unavailable") from None

    async def sharing(request: Request) -> Response:
        store = _askme()
        try:
            state = await run_in_threadpool(store.sharing_state)
        except Exception:  # noqa: BLE001 - N3: unreadable counts as stopped
            return JSONResponse({"state": "stopped", "changed_at": None, "readable": False})
        # An in-memory stop that could not be saved still holds (ASKME-09).
        stopped = state["stopped"] or _latch().stopped
        return JSONResponse({"state": "stopped" if stopped else "on",
                             "changed_at": state["changed_at"], "readable": True})  # fmt: skip

    route("/sharing", ["GET"], sharing)

    def _latch() -> Any:
        if ctx.sharing_latch is not None:
            return ctx.sharing_latch
        from ..research import share_switch

        return share_switch.LATCH

    async def sharing_stop(request: Request) -> Response:
        _object(await _json(request, empty_ok=True), ())
        ctx.limits.check("sharing")
        from ..askme import settings as askme_settings

        # The latch first, before the store is even opened (HS-BATCH-3 review M1): every
        # feature in this process stops at once, whatever the database. `load(True)` sets it
        # without the hook; the save below goes through the hook (ASKME-09). A store that
        # cannot be opened or a save that fails is 503 `stop_not_saved`: the stop holds in
        # memory until a restart, and resume stays refused (no hook: `LatchNotPersisted`, or
        # 503 `askme_unavailable` from the resume route). Setting the latch cannot fail, so
        # this route has no "nothing changed" answer.
        latch = _latch()
        latch.load(True)
        try:
            store = _askme()
        except Refusal:
            raise Refusal(503, "stop_not_saved") from None
        if not await run_in_threadpool(lambda: askme_settings.stop_sharing(latch, store)):
            raise Refusal(503, "stop_not_saved")
        try:
            state = await run_in_threadpool(store.sharing_state)
        except Exception:  # noqa: BLE001 - saved, but not read back
            state = {"changed_at": None}
        return JSONResponse({"state": "stopped", "changed_at": state["changed_at"]})

    route("/sharing/stop", ["POST"], sharing_stop)

    async def sharing_resume(request: Request) -> Response:
        data = await _json(request, empty_ok=True)
        if not isinstance(data, dict) or data.get("confirm") != RESUME_CONFIRMATION:
            raise Refusal(422, "confirm_required")
        _object(data, ("confirm",))
        ctx.limits.check("sharing")
        store = _askme()
        from ..askme import settings as askme_settings

        # The one resume path, shared with `POST /v1/askme/resume-sharing` (ASKME-09): the
        # store and its `sharing_resumed` row first, then the in-memory latch.
        latch = _latch()
        try:
            state = await run_in_threadpool(lambda: askme_settings.resume_sharing(latch, store))
        except Exception:  # noqa: BLE001 - nothing changed: sharing stays stopped
            raise Refusal(503, "askme_unavailable") from None
        return JSONResponse({"state": "stopped" if state["stopped"] else "on",
                             "changed_at": state["changed_at"]})  # fmt: skip

    route("/sharing/resume", ["POST"], sharing_resume)

    # ---- receiver

    async def token_reveal(request: Request) -> Response:
        _same_origin(request, ctx)
        _object(await _json(request, empty_ok=True), ())
        ctx.limits.check("token")

        def read() -> str:
            path = ctx.home / "upload-token"
            if path.is_symlink():
                raise Refusal(503, "token_unavailable")
            try:
                with path.open("rb") as handle:
                    raw = handle.read(MAX_TOKEN_BYTES + 1)
            except OSError:
                raise Refusal(404, "token_missing") from None
            text = raw.decode("ascii", "replace").strip()
            if len(raw) > MAX_TOKEN_BYTES or not _TOKEN.fullmatch(text):
                raise Refusal(503, "token_unavailable")
            return text

        token = await run_in_threadpool(read)
        return JSONResponse({"token": token})

    route("/receiver/token/reveal", ["POST"], token_reveal)

    async def ca_certificate(request: Request) -> Response:
        path = ctx.home / "sync-ca.cer"
        if not path.is_file() or path.is_symlink():
            raise Refusal(404, "certificate_missing")
        return FileResponse(path, media_type="application/pkix-cert",
                            filename="personal-health-ca.cer")  # fmt: skip

    route("/receiver/ca.cer", ["GET"], ca_certificate)

    # ---- Ask me velocity (ASK_ME 8.1; one owner: askme_setting in phi_local)

    async def velocity_get(request: Request) -> Response:
        try:
            store = _askme()
            return JSONResponse(await run_in_threadpool(store.velocity))
        except Refusal as refusal:
            return Refusal(refusal.status, refusal.code, key="askme").response()
        except Exception:  # noqa: BLE001 - an unreadable row or storage failure
            return Refusal(503, "askme_unavailable", key="askme").response()

    async def velocity_put(request: Request) -> Response:
        from ..localdb.askme_store import InvalidAskMeInput
        from ..localdb.contracts import RevisionConflict

        try:
            data = await _json(request)
            if not isinstance(data, dict) or set(data) != {
                "min_seconds", "per_hour", "alert_usd_per_hour", "revision"
            }:  # fmt: skip
                raise Refusal(422, "velocity_invalid")
            revision = data.pop("revision")
            if type(revision) is not int or revision < 0:
                raise Refusal(422, "velocity_invalid")
            ctx.limits.check("settings")
            store = _askme()
            try:
                saved = await run_in_threadpool(store.save_velocity, data, revision)
            except InvalidAskMeInput:
                raise Refusal(422, "velocity_invalid") from None
            except RevisionConflict:
                raise Refusal(409, "revision_conflict") from None
            except Exception:  # noqa: BLE001
                raise Refusal(503, "askme_unavailable") from None
            return JSONResponse(saved)
        except Refusal as refusal:
            return Refusal(refusal.status, refusal.code, key="askme").response()

    router.add_api_route(VELOCITY_PATH, velocity_get, methods=["GET"], include_in_schema=False)
    router.add_api_route(VELOCITY_PATH, velocity_put, methods=["PUT"], include_in_schema=False)
    return router


# --------------------------------------------------------------------------- production wiring


def default_context(
    home: Path, backend: Any, *, local_port: Callable[[], int], root_key: Callable[[], bytes]
) -> SystemContext:
    """The container context: ``phi_ops`` as ``phi_ops_dashboard``, the key volumes, the
    one-shot volumes, the ledger and the Ask me store over the health pool."""
    from .scheduler import load_zone

    ops = PgOps()
    files = secrets_api.SecretFiles()

    def record(spec: secrets_api.SecretSpec, fields: Mapping[str, Any], at: datetime) -> None:
        ops.record_secret(
            spec.name, set_at=files.set_at(spec), verified_at=at,
            verify_code=fields.get("verify_code"),
            limit_remaining_usd=fields.get("limit_remaining_usd"),
        )  # fmt: skip

    checker = secrets_api.KeyChecker(files, on_result=record)
    stores: list[Any] = []

    def askme_store() -> Any:
        if getattr(backend, "kind", None) != "postgres" or backend.pool is None:
            raise Refusal(503, "askme_requires_postgresql")
        if not stores:
            from ..askme.ledger import AskMeLedger
            from ..localdb.askme_store import AskMeStore

            key = root_key()
            stores.append(AskMeStore(backend.pool, root_key=key,
                                     ledger=AskMeLedger.from_environment(key)))  # fmt: skip
        return stores[0]

    def ledger() -> Any:
        from ..askme.ledger import AskMeLedger

        return AskMeLedger.from_environment(root_key())

    def zone() -> Any:
        try:
            return load_zone(os.environ.get("PHI_TZ"))
        except Exception:  # noqa: BLE001 - an unset zone shows UTC
            return UTC

    def restore_available() -> bool:
        if getattr(backend, "kind", None) != "postgres" or backend.pool is None:
            return False

        def probe() -> bool:
            with backend.pool.connection() as conn:
                return not backup_jobs.health_data_rows(conn)

        def last_restore_state() -> str | None:
            runs = ops.job_runs("restore.into_empty", 1)
            return runs[0].get("state") if runs else None

        return restore_offered(probe, last_restore_state)

    def revision() -> str:
        from .worker import image_revision

        return image_revision()[0]

    def runtime() -> Any:
        from ..research import routes as research_routes

        if not runtimes:
            runtimes.append(research_routes.RUNTIME_FACTORY(home))
        return runtimes[0]

    runtimes: list[Any] = []

    def velocity() -> Any:
        return askme_store().velocity()

    return SystemContext(
        ops=ops, files=files, checker=checker, home=Path(home), local_port=local_port,
        zone=zone, ledger=ledger, askme_store=askme_store,
        spend=research_spend(runtime, velocity), restore_available=restore_available,
        revision=revision,
    )  # fmt: skip


__all__ = [
    "API",
    "CONTAINER_ONLY",
    "PgOps",
    "RateLimits",
    "Refusal",
    "SystemContext",
    "create_system_router",
    "default_context",
    "research_spend",
]
