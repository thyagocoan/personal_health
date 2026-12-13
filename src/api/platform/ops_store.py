"""SQL over the control store ``phi_ops`` (CONTAINER_PLATFORM.md 4.2 to 4.7; CONT-04).

One module for every reader and writer of schema ``ops``, so the statements live in one place:

* **Connections.** :class:`OpsTarget` says where and as whom; :func:`connect` opens a psycopg
  connection with ``require_auth=scram-sha-256`` (M2). In container mode host, port and database
  are code constants (:meth:`OpsTarget.container`); a job child receives its worker's target
  through environment variables set by the worker (:meth:`OpsTarget.to_env`).
* **Catalogue** (``init``, CONT-06): :func:`seed_catalogue` upserts ``ops.job_kind`` from the
  code registry, inserts missing default schedules and the heartbeat counter keys. Run as
  ``phi_ops_migrator``.
* **Workers**: :class:`WorkerStore` (claims, runs, schedules, heartbeats).
* **Dashboard routes** (CONT-09): :func:`queue_job_command`, :func:`queue_service_command`,
  :func:`job_command`, :func:`service_command`, :func:`services`, :func:`jobs_overview`,
  :func:`job_runs`, :func:`run_detail`, :func:`update_schedule`; the rate-limit helper
  :func:`is_rate_limited` (SQLSTATE 54000 -> 429).
* **One-shot files**: :func:`ack_oneshot`.

Command rules (revision 3, M6), shared by the worker and the claim statements here:

* A worker claims only commands of its own worker requested since its instance started and not
  yet expired, oldest first, ``FOR UPDATE SKIP LOCKED``, and commits the claim (with its
  decision) before it acts on it or exits.
* An unclaimed command requested before the instance started is decided ``superseded``; one
  claimed after its ``expires_at`` (10 minutes) is ``expired``. Neither ever runs.

Every value written here is a code, an integer or a time: errors carry fixed text or a SQLSTATE,
never a value.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from . import jobs, scheduler
from .roles import (
    DASHBOARD_ROLE,
    DATABASE,
    HEALTH_WORKER_ROLE,
    MIGRATOR_ROLE,
    OPS_ROLES,
    RECEIVER_ROLE,
    RESEARCH_WORKER_ROLE,
)

CONTAINER_HOST = "postgres"
CONTAINER_PORT = 5432
CONNECT_TIMEOUT_SECONDS = 10
STATEMENT_TIMEOUT_MS = 30_000
LOCK_TIMEOUT_MS = 5_000

RATE_LIMIT_SQLSTATE = "54000"
UNIQUE_VIOLATION_SQLSTATE = "23505"
SLOT_ONCE_INDEX = "job_run_slot_once"
STALE_RUN_SECONDS = 120
STALE_HEARTBEAT_SECONDS = 60
CLAIM_LIMIT = 20
FAILURE_STREAK = 3
LOG_LIMIT = 200

#: The ``phi_ops`` role and its password file in each container (2.5 volumes).
WORKER_ROLES = {"research": RESEARCH_WORKER_ROLE, "health": HEALTH_WORKER_ROLE}
CONTAINER_PASSWORD_FILES = {
    RESEARCH_WORKER_ROLE: "/run/phi/secrets/research/ops-research-password",
    HEALTH_WORKER_ROLE: "/run/phi/secrets/health/ops-health-password",
    DASHBOARD_ROLE: "/run/phi/secrets/dashboard-gen/ops-dashboard-password",
    RECEIVER_ROLE: "/run/phi/secrets/receiver-gen/ops-receiver-password",
}
SERVICE_NAMES = ("dashboard", "receiver", "research-worker", "health-worker", "init")
COMMAND_SERVICES = ("dashboard", "receiver", "research-worker", "health-worker")
SERVICE_ACTIONS = ("restart", "pause_uploads", "resume_uploads")
JOB_ACTIONS = ("run_now", "pause", "resume", "cancel")
ONESHOT_CHANNELS = ("handoff_reveal", "keyin_confirm", "keyin_rotate", "keyin_restore")
ONESHOT_CODES = ("consumed", "refused_type", "refused_owner", "refused_size", "refused_link")

ENV_HOST = "PHI_OPS_HOST"
ENV_PORT = "PHI_OPS_PORT"
ENV_DATABASE = "PHI_OPS_DATABASE"
ENV_ROLE = "PHI_OPS_ROLE"
ENV_PASSWORD_FILE = "PHI_OPS_PASSWORD_FILE"  # noqa: S105, RUF100 - a variable name

_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}|\[?[0-9A-Fa-f:.]{2,45}\]?")
_DATABASE = re.compile(r"phi_ops|phi_test_[a-z0-9_]{1,54}")
_APPLICATION = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_FILE_ID = re.compile(r"[0-9a-f]{32}")


# --------------------------------------------------------------------------- errors


class OpsStoreError(Exception):
    """A refused request or a storage failure. ``code`` is a fixed code; no value is echoed."""

    code = "ops_error"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class UnknownKind(OpsStoreError):
    code = "unknown_kind"


class NotAllowed(OpsStoreError):
    code = "not_allowed"


class InvalidRequest(OpsStoreError):
    code = "invalid_request"


class RateLimited(OpsStoreError):
    """The database's per-service command limit (SQLSTATE 54000). Routes answer 429."""

    code = "rate_limited"


class RevisionConflict(OpsStoreError):
    """The schedule changed since the caller read it. Routes answer 409."""

    code = "revision_conflict"


def sqlstate(exc: BaseException) -> str | None:
    return getattr(exc, "sqlstate", None)


def is_rate_limited(exc: BaseException) -> bool:
    """True for the ``service_command`` rate-limit trigger's error (SQLSTATE 54000)."""
    return sqlstate(exc) == RATE_LIMIT_SQLSTATE


def is_unique_violation(exc: BaseException, constraint: str | None = None) -> bool:
    if sqlstate(exc) != UNIQUE_VIOLATION_SQLSTATE:
        return False
    if constraint is None:
        return True
    diag = getattr(exc, "diag", None)
    return getattr(diag, "constraint_name", None) == constraint


# --------------------------------------------------------------------------- connections


@dataclass(frozen=True)
class OpsTarget:
    """Where and as whom to connect to ``phi_ops``. The password stays in its file."""

    host: str
    port: int
    database: str
    role: str
    password_file: Path

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not _HOST.fullmatch(self.host):
            raise ValueError("bad ops host")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("bad ops port")
        if not isinstance(self.database, str) or not _DATABASE.fullmatch(self.database):
            raise ValueError("bad ops database")
        if self.role not in OPS_ROLES:
            raise ValueError("bad ops role")
        object.__setattr__(self, "password_file", Path(self.password_file))

    @classmethod
    def container(cls, role: str) -> OpsTarget:
        """Container mode (M2): host ``postgres``, port 5432 and ``phi_ops`` are constants."""
        if role not in CONTAINER_PASSWORD_FILES:
            raise ValueError("no container password file for this role")
        return cls(CONTAINER_HOST, CONTAINER_PORT, DATABASE, role,
                   Path(CONTAINER_PASSWORD_FILES[role]))

    def to_env(self) -> dict[str, str]:
        return {
            ENV_HOST: self.host,
            ENV_PORT: str(self.port),
            ENV_DATABASE: self.database,
            ENV_ROLE: self.role,
            ENV_PASSWORD_FILE: str(self.password_file),
        }

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> OpsTarget:
        """The target a worker passed to its child (:meth:`to_env`)."""
        try:
            port = environ[ENV_PORT]
            if not port.isascii() or not port.isdigit() or len(port) > 5:
                raise ValueError("bad ops port")
            return cls(environ[ENV_HOST], int(port), environ[ENV_DATABASE], environ[ENV_ROLE],
                       Path(environ[ENV_PASSWORD_FILE]))
        except KeyError:
            raise ValueError("the ops connection variables are not set") from None


def read_password(path: Path) -> str:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        raise OpsStoreError("password_unreadable") from None
    if len(raw) > 1024:
        raise OpsStoreError("password_unreadable")
    try:
        password = raw.decode("ascii").rstrip("\r\n")
    except UnicodeDecodeError:
        raise OpsStoreError("password_unreadable") from None
    if not password or not password.isprintable():
        raise OpsStoreError("password_unreadable")
    return password


def connection_kwargs(target: OpsTarget, application_name: str) -> dict[str, Any]:
    if not _APPLICATION.fullmatch(application_name):
        raise ValueError("application_name must be short lower-case text")
    return {
        "host": target.host,
        "port": target.port,
        "dbname": target.database,
        "user": target.role,
        "password": read_password(target.password_file),
        "require_auth": "scram-sha-256",
        "sslmode": "disable",
        "gssencmode": "disable",
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        "application_name": application_name,
        "options": (f"-c timezone=UTC -c statement_timeout={STATEMENT_TIMEOUT_MS} "
                    f"-c lock_timeout={LOCK_TIMEOUT_MS}"),
    }


def connect(target: OpsTarget, application_name: str, *, autocommit: bool = True) -> Any:
    """A psycopg connection to ``phi_ops`` (autocommit unless asked otherwise)."""
    import psycopg

    return psycopg.connect(**connection_kwargs(target, application_name), autocommit=autocommit)


def _jsonb(value: Any) -> Any:
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


# --------------------------------------------------------------------------- catalogue (init)


def catalogue_rows(registry: jobs.Registry) -> list[dict[str, Any]]:
    """The ``ops.job_kind`` rows of ``registry``, in kind order."""
    return [
        {
            "kind": spec.kind,
            "worker": spec.worker,
            "schedulable": spec.schedulable,
            "max_minutes": spec.max_minutes,
            "params_schema": spec.params_schema(),
            "exclusive_group": spec.exclusive_group,
            "counter_keys": list(spec.counter_keys),
            "web_allowed": spec.web_allowed,
        }
        for spec in sorted(registry.jobs.values(), key=lambda s: s.kind)
    ]


def seed_catalogue(
    conn: Any,
    registry: jobs.Registry,
    *,
    extra_count_keys: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, int]:
    """Upsert the job catalogue, default schedules and count keys (5.1 step 7). Idempotent.

    Run as ``phi_ops_migrator`` in one transaction. Kinds missing from ``registry`` are kept (runs
    and commands refer to them) but lose ``web_allowed``; existing schedules are never changed.
    ``extra_count_keys`` adds keys of other scopes (``counters:dashboard``, ``migration:apple``
    ...) for the services init seeds on their behalf. Returns counts of rows written.
    """
    rows = catalogue_rows(registry)
    scopes: dict[str, list[str]] = {k: list(v) for k, v in registry.count_keys().items()}
    for scope, keys in (extra_count_keys or {}).items():
        scopes.setdefault(scope, []).extend(keys)
    written = {"kinds": 0, "schedules": 0, "count_keys": 0, "retired": 0}
    with conn.transaction():
        for row in rows:
            conn.execute(
                "INSERT INTO ops.job_kind (kind, worker, schedulable, max_minutes, params_schema, "
                "exclusive_group, counter_keys, web_allowed, updated_at) "
                "VALUES (%(kind)s, %(worker)s, %(schedulable)s, %(max_minutes)s, %(params)s, "
                "%(exclusive_group)s, %(counter_keys)s, %(web_allowed)s, now()) "
                "ON CONFLICT (kind) DO UPDATE SET worker = EXCLUDED.worker, "
                "schedulable = EXCLUDED.schedulable, max_minutes = EXCLUDED.max_minutes, "
                "params_schema = EXCLUDED.params_schema, "
                "exclusive_group = EXCLUDED.exclusive_group, "
                "counter_keys = EXCLUDED.counter_keys, web_allowed = EXCLUDED.web_allowed, "
                "updated_at = now() "
                "WHERE (ops.job_kind.worker, ops.job_kind.schedulable, ops.job_kind.max_minutes, "
                "ops.job_kind.params_schema, ops.job_kind.exclusive_group, "
                "ops.job_kind.counter_keys, ops.job_kind.web_allowed) IS DISTINCT FROM "
                "(EXCLUDED.worker, EXCLUDED.schedulable, EXCLUDED.max_minutes, "
                "EXCLUDED.params_schema, EXCLUDED.exclusive_group, EXCLUDED.counter_keys, "
                "EXCLUDED.web_allowed)",
                {**row, "params": _jsonb(row["params_schema"])},
            )
            written["kinds"] += 1
        known = [row["kind"] for row in rows]
        retired = conn.execute(
            "UPDATE ops.job_kind SET web_allowed = false, updated_at = now() "
            "WHERE web_allowed AND kind <> ALL (%s)",
            (known,),
        )
        written["retired"] = retired.rowcount
        for spec in registry.jobs.values():
            if spec.schedule is None:
                continue
            s = spec.schedule
            inserted = conn.execute(
                "INSERT INTO ops.job_schedule (kind, enabled, local_time, weekdays, months, "
                "first_week_only, catch_up_hours) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (kind) DO NOTHING",
                (spec.kind, s.enabled, s.local_time, s.weekdays, s.months, s.first_week_only,
                 s.catch_up_hours),
            )
            written["schedules"] += inserted.rowcount
        for scope, keys in scopes.items():
            for key in dict.fromkeys(keys):
                inserted = conn.execute(
                    "INSERT INTO ops.count_key (scope, key) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (scope, key),
                )
                written["count_keys"] += inserted.rowcount
    return written


# --------------------------------------------------------------------------- worker side


@dataclass(frozen=True)
class CommandRow:
    id: int
    kind: str
    action: str
    params: Mapping[str, Any]
    source: str
    requested_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ServiceCommandRow:
    id: int
    action: str
    source: str
    requested_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class CommandDecision:
    """``outcome``: ``accepted``, ``rejected``, ``expired`` or ``superseded``; ``code`` for the row.

    ``act``: what the worker does after the claim commits (``start``, ``queue``, ``cancel``,
    ``pause``, ``resume``, ``restart`` or ``none``).
    """

    outcome: str
    code: str | None = None
    act: str = "none"
    params: Mapping[str, Any] | None = None


def role_lock_key(worker: str) -> int:
    """``pg_try_advisory_lock`` key of the one active instance per role (4.4)."""
    if worker not in jobs.WORKERS:
        raise ValueError("bad worker")
    digest = hashlib.sha256(f"phi.ops.worker v1 {worker}".encode("ascii")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class WorkerStore:
    """The statements of one worker instance over one autocommit psycopg connection.

    The same connection holds the role's advisory lock (:meth:`try_lock`), so losing it loses
    the lock: the worker must reconnect and take the lock again before it writes.
    """

    def __init__(self, conn: Any, worker: str, instance_id: uuid.UUID) -> None:
        if worker not in jobs.WORKERS:
            raise ValueError("bad worker")
        self.conn = conn
        self.worker = worker
        self.service = jobs.SERVICES[worker]
        self.instance_id = instance_id

    def now(self) -> datetime:
        return self.conn.execute("SELECT now()").fetchone()[0]

    def try_lock(self) -> bool:
        return bool(self.conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (role_lock_key(self.worker),)
        ).fetchone()[0])

    # ------------------------------------------------------------------ commands

    def sweep_commands(self, since: datetime) -> dict[str, int]:
        """Decide unclaimed commands that may never run: ``superseded`` and ``expired``."""
        counts = {"superseded": 0, "expired": 0}
        for table, where_worker in (("job_command", "worker = %(worker)s"),
                                    ("service_command", "service = %(service)s")):
            for outcome, condition in (
                ("superseded", "requested_at < %(since)s"),
                ("expired", "requested_at >= %(since)s AND expires_at < now()"),
            ):
                result = self.conn.execute(
                    f"WITH due AS (SELECT id FROM ops.{table} WHERE {where_worker} "  # noqa: S608, RUF100
                    f"AND claimed_at IS NULL AND {condition} FOR UPDATE SKIP LOCKED) "
                    f"UPDATE ops.{table} AS c SET claimed_at = now(), claimed_by = %(me)s, "
                    f"outcome = '{outcome}' FROM due WHERE c.id = due.id",
                    {"worker": self.worker, "service": self.service, "since": since,
                     "me": self.instance_id},
                )
                counts[outcome] += result.rowcount
        return counts

    def claim_job_commands(
        self,
        since: datetime,
        decide: Callable[[CommandRow, datetime], CommandDecision],
        *,
        limit: int = CLAIM_LIMIT,
    ) -> list[tuple[CommandRow, CommandDecision]]:
        """Claim, decide and commit in one transaction; pause and resume apply in it too."""
        decided: list[tuple[CommandRow, CommandDecision]] = []
        with self.conn.transaction():
            now = self.now()
            rows = self.conn.execute(
                "SELECT id, kind, action, params, source, requested_at, expires_at "
                "FROM ops.job_command WHERE worker = %s AND claimed_at IS NULL "
                "AND requested_at >= %s AND expires_at > now() "
                "ORDER BY requested_at, id LIMIT %s FOR UPDATE SKIP LOCKED",
                (self.worker, since, limit),
            ).fetchall()
            for raw in rows:
                row = CommandRow(*raw)
                decision = decide(row, now)
                if decision.act in ("pause", "resume"):
                    self.conn.execute(
                        "UPDATE ops.job_schedule SET paused = %s, revision = revision + 1, "
                        "updated_at = now() WHERE kind = %s",
                        (decision.act == "pause", row.kind),
                    )
                self.conn.execute(
                    "UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s, "
                    "outcome = %s, outcome_code = %s WHERE id = %s",
                    (self.instance_id, decision.outcome, decision.code, row.id),
                )
                decided.append((row, decision))
        return decided

    def claim_service_commands(
        self,
        since: datetime,
        decide: Callable[[ServiceCommandRow, datetime], CommandDecision],
        *,
        limit: int = CLAIM_LIMIT,
    ) -> list[tuple[ServiceCommandRow, CommandDecision]]:
        decided: list[tuple[ServiceCommandRow, CommandDecision]] = []
        with self.conn.transaction():
            now = self.now()
            rows = self.conn.execute(
                "SELECT id, action, source, requested_at, expires_at FROM ops.service_command "
                "WHERE service = %s AND claimed_at IS NULL AND requested_at >= %s "
                "AND expires_at > now() ORDER BY requested_at, id LIMIT %s "
                "FOR UPDATE SKIP LOCKED",
                (self.service, since, limit),
            ).fetchall()
            for raw in rows:
                row = ServiceCommandRow(*raw)
                decision = decide(row, now)
                self.conn.execute(
                    "UPDATE ops.service_command SET claimed_at = now(), claimed_by = %s, "
                    "outcome = %s, outcome_code = %s WHERE id = %s",
                    (self.instance_id, decision.outcome, decision.code, row.id),
                )
                decided.append((row, decision))
        return decided

    # ------------------------------------------------------------------ runs

    def start_run(
        self,
        kind: str,
        trigger: str,
        *,
        image_revision: str,
        command_id: int | None = None,
        scheduled_for: datetime | None = None,
    ) -> int | None:
        """Insert a ``starting`` run; ``None`` when the slot already ran (``job_run_slot_once``)."""
        import psycopg

        try:
            with self.conn.transaction():
                row = self.conn.execute(
                    "INSERT INTO ops.job_run (kind, worker, trigger, command_id, scheduled_for, "
                    "state, started_at, heartbeat_at, worker_instance, image_revision) "
                    "VALUES (%s, %s, %s, %s, %s, 'starting', now(), now(), %s, %s) RETURNING id",
                    (kind, self.worker, trigger, command_id, scheduled_for, self.instance_id,
                     image_revision),
                ).fetchone()
        except psycopg.errors.UniqueViolation as exc:
            if is_unique_violation(exc, SLOT_ONCE_INDEX):
                return None
            raise
        return int(row[0])

    def set_run_state(self, run_id: int, state: str) -> None:
        self.conn.execute(
            "UPDATE ops.job_run SET state = %s, heartbeat_at = greatest(heartbeat_at, now()) "
            "WHERE id = %s AND finished_at IS NULL",
            (state, run_id),
        )

    def finish_run(
        self, run_id: int, state: str, exit_code: int | None, error_codes: Sequence[str]
    ) -> bool:
        if exit_code is not None and not -128 <= exit_code <= 255:
            exit_code = None  # Windows NTSTATUS values do not fit; the state says enough
        result = self.conn.execute(
            "UPDATE ops.job_run SET state = %s, finished_at = now(), "
            "heartbeat_at = greatest(heartbeat_at, now()), exit_code = %s, error_codes = %s "
            "WHERE id = %s AND finished_at IS NULL",
            (state, exit_code, list(error_codes)[:32], run_id),
        )
        return result.rowcount == 1

    def touch_runs(self, run_ids: Sequence[int]) -> None:
        if run_ids:
            self.conn.execute(
                "UPDATE ops.job_run SET heartbeat_at = greatest(heartbeat_at, now()) "
                "WHERE id = ANY(%s) AND finished_at IS NULL",
                (list(run_ids),),
            )

    def interrupt_stale_runs(self, *, stale_seconds: int = STALE_RUN_SECONDS) -> list[int]:
        """Mark this worker's runs of other instances with a heartbeat older than 120 s."""
        rows = self.conn.execute(
            "UPDATE ops.job_run SET state = 'interrupted', finished_at = now(), "
            "error_codes = ARRAY['worker_lost'] WHERE worker = %s AND finished_at IS NULL "
            "AND worker_instance <> %s AND heartbeat_at < now() - make_interval(secs => %s) "
            "RETURNING id",
            (self.worker, self.instance_id, stale_seconds),
        ).fetchall()
        return [int(r[0]) for r in rows]

    # ------------------------------------------------------------------ schedules

    def schedules(self, kinds: Sequence[str]) -> dict[str, scheduler.ScheduleState]:
        rows = self.conn.execute(
            "SELECT kind, enabled, local_time, weekdays, months, first_week_only, "
            "catch_up_hours, paused, revision, updated_at FROM ops.job_schedule "
            "WHERE kind = ANY(%s)",
            (list(kinds),),
        ).fetchall()
        return {row[0]: _schedule_state(row[1:]) for row in rows}

    def slot_runs(self, kind: str, slot: datetime) -> list[scheduler.SlotRun]:
        rows = self.conn.execute(
            "SELECT trigger, state, started_at, finished_at, scheduled_for FROM ops.job_run "
            "WHERE kind = %s AND (started_at >= %s OR scheduled_for = %s) "
            "ORDER BY started_at, id",
            (kind, slot, slot),
        ).fetchall()
        return [scheduler.SlotRun(*row) for row in rows]

    # ------------------------------------------------------------------ heartbeat

    def heartbeat(
        self,
        *,
        started_at: datetime,
        image_revision: str,
        state: str,
        reason_codes: Sequence[str],
        counters: Mapping[str, int],
    ) -> None:
        self.conn.execute(
            "INSERT INTO ops.service_heartbeat (service, instance_id, started_at, heartbeat_at, "
            "image_revision, state, reason_codes, counters) "
            "VALUES (%s, %s, %s, now(), %s, %s, %s, %s) "
            "ON CONFLICT (service) DO UPDATE SET instance_id = EXCLUDED.instance_id, "
            "started_at = EXCLUDED.started_at, heartbeat_at = EXCLUDED.heartbeat_at, "
            "image_revision = EXCLUDED.image_revision, state = EXCLUDED.state, "
            "reason_codes = EXCLUDED.reason_codes, counters = EXCLUDED.counters",
            (self.service, self.instance_id, started_at, image_revision, state,
             list(reason_codes)[:32], _jsonb(dict(counters))),
        )


def _schedule_state(row: Sequence[Any]) -> scheduler.ScheduleState:
    enabled, local_time, weekdays, months, first_week, catch_up, paused, revision, updated = row
    return scheduler.ScheduleState(
        scheduler.Schedule(local_time, weekdays, months, first_week, catch_up, enabled),
        paused,
        revision,
        updated,
    )


# --------------------------------------------------------------------------- commands (dashboard, cli)


def queue_job_command(
    conn: Any,
    registry: jobs.Registry,
    kind: str,
    action: str,
    params: Mapping[str, Any] | None = None,
    *,
    source: str = "web",
) -> int:
    """Insert a job command and return its id. Validated in code first (the worker re-validates).

    Raises :class:`UnknownKind`, :class:`NotAllowed` (``web_not_allowed``, ``exec_only``,
    ``not_schedulable``) or :class:`InvalidRequest` (``action_unknown`` or the
    ``jobs.ParamsError`` code). ``source`` is ``web`` for the dashboard and ``exec`` for the CLI.
    """
    spec = registry.get(kind) if isinstance(kind, str) else None
    if spec is None:
        raise UnknownKind()
    if action not in JOB_ACTIONS:
        raise InvalidRequest("action_unknown")
    if source not in ("web", "exec", "worker"):
        raise InvalidRequest("source_unknown")
    if source == "web" and not spec.web_allowed:
        raise NotAllowed("web_not_allowed")
    if spec.kind.startswith("migration.") and source != "exec":
        raise NotAllowed("exec_only")
    if action in ("pause", "resume") and not spec.schedulable:
        raise NotAllowed("not_schedulable")
    if action == "run_now":
        try:
            clean = jobs.validate_params(spec, params or {})
        except jobs.ParamsError as exc:
            raise InvalidRequest(exc.code) from None
    elif params:
        raise InvalidRequest("params_not_allowed")
    else:
        clean = {}
    row = conn.execute(
        "INSERT INTO ops.job_command (kind, worker, action, params, source) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (spec.kind, spec.worker, action, _jsonb(clean), source),
    ).fetchone()
    return int(row[0])


def queue_service_command(conn: Any, service: str, action: str, *, source: str = "web") -> int:
    """Insert a service command; :class:`RateLimited` when the service had one in the last 60 s."""
    import psycopg

    if service not in COMMAND_SERVICES:
        raise InvalidRequest("service_unknown")
    if action not in SERVICE_ACTIONS or (action != "restart" and service != "receiver"):
        raise InvalidRequest("action_unknown")
    try:
        row = conn.execute(
            "INSERT INTO ops.service_command (service, action, source) VALUES (%s, %s, %s) "
            "RETURNING id",
            (service, action, source),
        ).fetchone()
    except psycopg.Error as exc:
        if is_rate_limited(exc):
            raise RateLimited() from None
        raise
    return int(row[0])


def job_command(conn: Any, command_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT c.id, c.kind, c.action, c.params, c.source, c.requested_at, c.expires_at, "
        "c.claimed_at, c.outcome, c.outcome_code, "
        "(SELECT r.id FROM ops.job_run AS r WHERE r.command_id = c.id ORDER BY r.id DESC LIMIT 1) "
        "FROM ops.job_command AS c WHERE c.id = %s",
        (command_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "kind": row[1], "action": row[2], "params": row[3], "source": row[4],
        "requested_at": _iso(row[5]), "expires_at": _iso(row[6]), "claimed_at": _iso(row[7]),
        "outcome": row[8], "outcome_code": row[9], "run_id": row[10],
    }


def service_command(conn: Any, command_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, service, action, source, requested_at, expires_at, claimed_at, outcome, "
        "outcome_code FROM ops.service_command WHERE id = %s",
        (command_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "service": row[1], "action": row[2], "source": row[3],
        "requested_at": _iso(row[4]), "expires_at": _iso(row[5]), "claimed_at": _iso(row[6]),
        "outcome": row[7], "outcome_code": row[8],
    }


# --------------------------------------------------------------------------- reads (dashboard)

_RUN_COLUMNS = (
    "r.id, r.kind, r.trigger, r.command_id, r.scheduled_for, r.state, r.started_at, "
    "r.heartbeat_at, r.finished_at, r.exit_code, r.error_codes, r.progress, r.image_revision"
)


def _run(row: Sequence[Any]) -> dict[str, Any]:
    started, finished = row[6], row[8]
    duration = None if finished is None else max(0, int((finished - started).total_seconds()))
    return {
        "id": row[0], "kind": row[1], "trigger": row[2], "command_id": row[3],
        "scheduled_for": _iso(row[4]), "state": row[5], "started_at": _iso(started),
        "heartbeat_at": _iso(row[7]), "finished_at": _iso(finished), "duration_seconds": duration,
        "exit_code": row[9], "error_codes": list(row[10]), "progress": row[11],
        "image_revision": row[12],
    }


def services(conn: Any, *, stale_after: int = STALE_HEARTBEAT_SECONDS) -> list[dict[str, Any]]:
    """Every service heartbeat, with ``stale`` when older than 60 s (4.7)."""
    rows = conn.execute(
        "SELECT service, instance_id, started_at, heartbeat_at, image_revision, state, "
        "reason_codes, counters, heartbeat_at < now() - make_interval(secs => %s) "
        "FROM ops.service_heartbeat ORDER BY service",
        (stale_after,),
    ).fetchall()
    return [
        {
            "service": r[0], "instance_id": str(r[1]), "started_at": _iso(r[2]),
            "heartbeat_at": _iso(r[3]), "image_revision": r[4], "state": r[5],
            "reason_codes": list(r[6]), "counters": r[7], "stale": bool(r[8]),
        }
        for r in rows
    ]


def jobs_overview(
    conn: Any, registry: jobs.Registry, *, zone: Any, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Each registered kind: schedule, next slot, last and active run, three-failure warning."""
    now = now or conn.execute("SELECT now()").fetchone()[0]
    kinds = sorted(registry.jobs)
    schedules = {
        row[0]: (row[1:], _schedule_state(row[1:]))
        for row in conn.execute(
            "SELECT kind, enabled, local_time, weekdays, months, first_week_only, "
            "catch_up_hours, paused, revision, updated_at FROM ops.job_schedule "
            "WHERE kind = ANY(%s)",
            (kinds,),
        ).fetchall()
    }
    recent: dict[str, list[dict[str, Any]]] = {kind: [] for kind in kinds}
    for row in conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM (SELECT j.*, row_number() OVER "  # noqa: S608, RUF100
        "(PARTITION BY j.kind ORDER BY j.started_at DESC, j.id DESC) AS n FROM ops.job_run AS j "
        "WHERE j.kind = ANY(%s)) AS r WHERE r.n <= %s ORDER BY r.kind, r.n",
        (kinds, FAILURE_STREAK + 1),
    ).fetchall():
        recent[row[1]].append(_run(row))
    overview = []
    for kind in kinds:
        spec = registry.jobs[kind]
        runs = recent[kind]
        active = next((r for r in runs if r["finished_at"] is None), None)
        finished = [r for r in runs if r["finished_at"] is not None]
        schedule = None
        if kind in schedules:
            _, state = schedules[kind]
            s = state.schedule
            upcoming = (scheduler.next_slot(now, s, zone)
                        if s.enabled and not state.paused else None)
            schedule = {
                "enabled": s.enabled, "local_time": s.local_time.strftime("%H:%M"),
                "weekdays": s.weekdays, "months": s.months,
                "first_week_only": s.first_week_only, "catch_up_hours": s.catch_up_hours,
                "paused": state.paused, "revision": state.revision, "next_run": _iso(upcoming),
            }
        streak = finished[:FAILURE_STREAK]
        overview.append({
            "kind": kind, "worker": spec.worker, "web_allowed": spec.web_allowed,
            "schedulable": spec.schedulable, "exclusive_group": spec.exclusive_group,
            "max_minutes": spec.max_minutes, "params_schema": spec.params_schema(),
            "schedule": schedule, "active_run": active,
            "last_run": finished[0] if finished else None,
            "failing": spec.schedulable and len(streak) == FAILURE_STREAK
            and all(r["state"] != "succeeded" for r in streak),
        })
    return overview


def job_runs(conn: Any, kind: str, *, limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 200))
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM ops.job_run AS r WHERE r.kind = %s "  # noqa: S608, RUF100
        "ORDER BY r.started_at DESC, r.id DESC LIMIT %s",
        (kind, limit),
    ).fetchall()
    return [_run(row) for row in rows]


def run_detail(conn: Any, run_id: int, *, log_limit: int = LOG_LIMIT) -> dict[str, Any] | None:
    """A run with its last ``log_limit`` log lines (codes and counts), oldest first."""
    row = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM ops.job_run AS r WHERE r.id = %s",  # noqa: S608, RUF100
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    run = _run(row)
    lines = conn.execute(
        "SELECT seq, at, level, code, counts FROM (SELECT * FROM ops.job_log WHERE run_id = %s "
        "ORDER BY seq DESC LIMIT %s) AS l ORDER BY seq",
        (run_id, max(1, min(int(log_limit), 2000))),
    ).fetchall()
    run["log"] = [
        {"seq": r[0], "at": _iso(r[1]), "level": r[2], "code": r[3], "counts": r[4]}
        for r in lines
    ]
    return run


def update_schedule(
    conn: Any,
    registry: jobs.Registry,
    kind: str,
    *,
    enabled: bool,
    local_time: time | str,
    weekdays: int,
    revision: int,
) -> int:
    """Edit a schedule (``PUT jobs/{kind}/schedule``); returns the new revision.

    Raises :class:`UnknownKind`, :class:`InvalidRequest` or :class:`RevisionConflict` (409).
    """
    spec = registry.get(kind) if isinstance(kind, str) else None
    if spec is None or not spec.schedulable:
        raise UnknownKind()
    if isinstance(local_time, str):
        if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", local_time):
            raise InvalidRequest("schedule_time")
        local_time = time(int(local_time[:2]), int(local_time[3:]))
    if type(enabled) is not bool or type(revision) is not int:
        raise InvalidRequest("schedule_invalid")
    try:
        scheduler.Schedule(local_time, weekdays, enabled=enabled)
    except scheduler.ScheduleError as exc:
        raise InvalidRequest(exc.code) from None
    row = conn.execute(
        "UPDATE ops.job_schedule SET enabled = %s, local_time = %s, weekdays = %s, "
        "revision = revision + 1, updated_at = now() WHERE kind = %s AND revision = %s "
        "RETURNING revision",
        (enabled, local_time, weekdays, kind, revision),
    ).fetchone()
    if row is None:
        exists = conn.execute(
            "SELECT 1 FROM ops.job_schedule WHERE kind = %s", (kind,)
        ).fetchone()
        raise RevisionConflict() if exists else UnknownKind()
    return int(row[0])


# --------------------------------------------------------------------------- one-shot files


def ack_oneshot(conn: Any, channel: str, file_id: str, code: str) -> bool:
    """Record that a one-shot file was consumed or refused; ``False`` if it was already acknowledged.

    The reader calls this, on an autocommit connection, **before** it acts on the content
    (2.5, M-2/M-3): ``False`` means "already consumed: refuse, do not act".
    """
    if channel not in ONESHOT_CHANNELS or code not in ONESHOT_CODES:
        raise InvalidRequest("oneshot_invalid")
    if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
        raise InvalidRequest("oneshot_invalid")
    if not conn.autocommit:
        raise ValueError("ack_oneshot needs an autocommit connection, so the row commits first")
    import psycopg

    try:
        conn.execute(
            "INSERT INTO ops.oneshot_ack (channel, file_id, code) VALUES (%s, %s, %s)",
            (channel, file_id, code),
        )
    except psycopg.errors.UniqueViolation:
        return False
    return True


__all__ = [
    "CONTAINER_HOST", "CONTAINER_PORT", "MIGRATOR_ROLE", "OpsTarget", "WorkerStore",
    "ack_oneshot", "catalogue_rows", "connect", "is_rate_limited", "job_command", "job_runs",
    "jobs_overview", "queue_job_command", "queue_service_command", "run_detail", "seed_catalogue",
    "service_command", "services", "update_schedule",
]
