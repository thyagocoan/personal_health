"""Container entrypoint of the dashboard and the receiver (CONTAINER_PLATFORM.md 2.3, 3, 4.7).

CONT-05. One process per container, one uvicorn server, no ``--workers`` (L3)::

    python -m api.platform.serve dashboard           # serve until SIGTERM or a restart command
    python -m api.platform.serve receiver
    python -m api.platform.serve dashboard --check   # Compose health check: GET /healthz

Start-up, in order (any refusal exits before a socket is bound):

1. ``PHI_RUNTIME=container`` is required (``not_container``); host mode keeps
   ``scripts/run_local_sync.py``.
2. The peer rule (``api.platform.trust.container_rule``): ``trusted_peer_invalid`` or
   ``public_port_invalid``; then ``PHI_SERVE_ADDRESS`` (``serve_address_invalid``).
3. The private home (``api.platform.home_layout.build_home``): its code, such as
   ``secret_missing``.
4. Two sockets on the same port: ``PHI_SERVE_ADDRESS`` (the edge or relay address) and
   ``127.0.0.1`` (the health check). The dashboard listens on 3110; the receiver on the
   profile's ``port`` (8743) with TLS from the home's ``server.pem`` and ``server-key.pem``.
5. ``api.local_sync.create_app`` with ``storage="postgres"`` and the rule; the pool connects in
   the background, so a database that is not ready never blocks the start (LOCAL_STORAGE 1.4).
6. A :class:`ServiceAgent` thread drives ``phi_ops`` as ``phi_ops_dashboard`` or
   ``phi_ops_receiver`` (connection constants in ``ops_store.OpsTarget.container``):

   - every 2 s it claims the service's commands (``ops_store.WorkerStore.claim_service_commands``;
     the claim commits before anything is acted on). Commands requested before this instance
     first reached the database are ``superseded``, and ones past ``expires_at`` ``expired``;
   - ``restart``: uvicorn stops accepting, finishes in-flight requests for up to 20 s, the
     receiver's upload queue stops (spooling what it holds), and the process exits 0 so
     ``restart: unless-stopped`` starts it again;
   - ``pause_uploads`` / ``resume_uploads`` (receiver only): the upload routes answer
     ``503`` with ``Retry-After: 300`` before reading the body. The latest accepted switch is
     read again at start, so a pause survives a restart until it is resumed;
   - every 15 s an ``ops.service_heartbeat`` row: state, reason codes, and the integer counters
     of :data:`COUNTER_KEYS` (``init`` registers them as ``counters:<service>`` count keys).

   The agent never stops the server on a database error: it logs a code and reconnects.

Environment: ``PHI_RUNTIME=container``; ``PHI_SERVE_ADDRESS``; the dashboard's
``PHI_EDGE_DASHBOARD_SUBNET`` and optional ``PHI_PUBLIC_PORT``; the receiver's
``PHI_RELAY_SUBNET`` (behind the relay) or ``PHI_EDGE_RECEIVER_SUBNET``; ``PHI_TRUSTED_PEERS``
(required behind the relay, else an optional override); ``PHI_REV`` (image revision fallback
when ``/app/VERSIONS.json`` has none). See ``api.platform.trust`` for the rules.

Exit codes: 0 stopped after a ``restart`` command or check passed, 1 check failed, 2
configuration refused, 3 bind failed. SIGTERM ends it as uvicorn does (graceful, then the
signal). Log lines are JSON with a service name, a code and counts only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import ssl
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import home_layout, ops_store, trust
from .roles import DASHBOARD_ROLE, RECEIVER_ROLE

EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_CONFIG = 2
EXIT_BIND = 3

SERVICES = trust.SERVICES
DASHBOARD_PORT = 3110
LIMIT_CONCURRENCY = 12
GRACEFUL_SHUTDOWN_SECONDS = 20
CHECK_TIMEOUT_SECONDS = 5
MAX_CHECK_RESPONSE = 64 * 1024
UNKNOWN_REVISION = "0000000"
NOT_CONTAINER = "not_container"
APP_INVALID = "app_invalid"

OPS_ROLES = {"dashboard": DASHBOARD_ROLE, "receiver": RECEIVER_ROLE}
#: ``service_heartbeat.counters`` keys per service; ``init`` must seed them as count keys of
#: scope ``counters:<service>`` (``ops_store.seed_catalogue(extra_count_keys=...)``).
COUNTER_KEYS: Mapping[str, tuple[str, ...]] = {
    "dashboard": (),
    "receiver": ("spool_depth", "spool_quarantined", "uploads_paused"),
}
UPLOAD_ACTIONS = {"pause_uploads": "pause", "resume_uploads": "resume"}


class ServeError(Exception):
    """Start-up refused with a fixed ``code`` (and, for a home file, its fixed ``name``)."""

    def __init__(self, code: str, name: str | None = None) -> None:
        self.code = code
        self.name = name
        super().__init__(code)


def _log(service: str, code: str, out: Any = None, **counts: int | str) -> None:
    line = {"service": service, "code": code, **counts}
    with contextlib.suppress(OSError, ValueError):
        print(json.dumps(line, sort_keys=True), file=out or sys.stdout, flush=True)


# --------------------------------------------------------------------------- start-up plan


@dataclass(frozen=True)
class Plan:
    """Everything the entrypoint decided before binding."""

    service: str
    rule: trust.PeerRule
    address: str
    home: Path
    config: Mapping[str, Any]
    port: int

    @property
    def owner(self) -> bool:
        return self.service == "dashboard"

    @property
    def addresses(self) -> tuple[str, str]:
        """The two listening addresses (2.3 "Bindings"): the network address and loopback."""
        return (self.address, trust.LOOPBACK)


def plan(
    service: str,
    *,
    environ: Mapping[str, str] | None = None,
    layout: home_layout.Layout = home_layout.CONTAINER,
    read_routes: trust.RouteReader | None = None,
) -> Plan:
    """Validate the environment and build the home. Raises :class:`ServeError`."""
    if service not in SERVICES:
        raise ValueError("unknown service")
    environ = os.environ if environ is None else environ
    if not trust.container_mode(environ):
        raise ServeError(NOT_CONTAINER)
    try:
        rule = trust.container_rule(service, environ=environ, read_routes=read_routes)
        address = trust.serve_address(rule, environ)
    except trust.TrustError as error:
        raise ServeError(error.code) from None
    try:
        home = home_layout.build_home(service, layout)
    except home_layout.HomeLayoutError as error:
        raise ServeError(error.code, error.name) from None
    config = json.loads((home / home_layout.PROFILE_FILE).read_text(encoding="utf-8"))
    port = DASHBOARD_PORT if service == "dashboard" else int(config["port"])
    return Plan(service, rule, address, home, config, port)


def bind_sockets(addresses: Sequence[str], port: int) -> list[socket.socket]:
    """Bind one IPv4 TCP socket per address on ``port`` (uvicorn listens on them).

    All or nothing: on any failure every socket opened so far is closed and the OSError raised.
    """
    sockets: list[socket.socket] = []
    try:
        for address in addresses:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sockets.append(sock)
            if os.name != "nt":  # on Windows SO_REUSEADDR would let another socket share it
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.set_inheritable(False)
            sock.bind((address, port))
    except OSError:
        for sock in sockets:
            sock.close()
        raise
    return sockets


def server_config(app: Any, service: str, home: Path) -> Any:
    """The uvicorn configuration: one process (L3), no proxy headers, no access log."""
    import uvicorn

    tls = (
        {}
        if service == "dashboard"
        else {"ssl_certfile": str(home / "server.pem"), "ssl_keyfile": str(home / "server-key.pem")}
    )
    return uvicorn.Config(
        app,
        workers=1,
        reload=False,
        lifespan="on",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        limit_concurrency=LIMIT_CONCURRENCY,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        log_level="warning",
        **tls,
    )


# --------------------------------------------------------------------------- service commands


def decide_command(
    service: str,
    row: ops_store.ServiceCommandRow,
    now: datetime,
    *,
    instance_start: datetime,
) -> ops_store.CommandDecision:
    """A service's own command: ``restart`` for both, upload switches for the receiver only."""
    if row.requested_at < instance_start:
        return ops_store.CommandDecision("superseded")
    if now > row.expires_at:
        return ops_store.CommandDecision("expired")
    if row.action == "restart":
        return ops_store.CommandDecision("accepted", None, "restart")
    if service == "receiver" and row.action in UPLOAD_ACTIONS:
        return ops_store.CommandDecision("accepted", None, UPLOAD_ACTIONS[row.action])
    return ops_store.CommandDecision("rejected", "action_unknown")


class ServiceStore(ops_store.WorkerStore):
    """The claim and heartbeat statements of :class:`ops_store.WorkerStore` for the dashboard or
    the receiver, which are services but not workers (no job rows, no role lock).

    Only :meth:`claim_service_commands`, :meth:`heartbeat`, :meth:`now` and the two methods
    below are used: the receiver's role has no rights on the job tables.
    """

    def __init__(self, conn: Any, service: str, instance_id: uuid.UUID) -> None:
        # Deliberately not WorkerStore.__init__, which accepts the two workers only.
        if service not in SERVICES:
            raise ValueError("bad service")
        self.conn = conn
        self.worker = None
        self.service = service
        self.instance_id = instance_id

    def try_lock(self) -> bool:
        raise NotImplementedError("services hold no role lock")

    def sweep_commands(self, since: datetime) -> dict[str, int]:
        """Decide this service's unclaimed commands that may never run (``service_command`` only)."""
        counts = {"superseded": 0, "expired": 0}
        for outcome, condition in (
            ("superseded", "requested_at < %(since)s"),
            ("expired", "requested_at >= %(since)s AND expires_at < now()"),
        ):
            result = self.conn.execute(
                "WITH due AS (SELECT id FROM ops.service_command WHERE service = %(service)s "  # noqa: S608, RUF100
                f"AND claimed_at IS NULL AND {condition} FOR UPDATE SKIP LOCKED) "
                "UPDATE ops.service_command AS c SET claimed_at = now(), claimed_by = %(me)s, "
                f"outcome = '{outcome}' FROM due WHERE c.id = due.id",
                {"service": self.service, "since": since, "me": self.instance_id},
            )
            counts[outcome] += result.rowcount
        return counts

    def upload_switch(self) -> str | None:
        """The latest accepted ``pause_uploads`` or ``resume_uploads`` of this service, if any."""
        row = self.conn.execute(
            "SELECT action FROM ops.service_command WHERE service = %s AND outcome = 'accepted' "
            "AND action IN ('pause_uploads', 'resume_uploads') "
            "ORDER BY claimed_at DESC, id DESC LIMIT 1",
            (self.service,),
        ).fetchone()
        return None if row is None else str(row[0])


@dataclass
class AgentTimings:
    """Seconds between agent actions (4.7). Tests shorten them."""

    loop: float = 0.5
    command_poll: float = 2.0
    heartbeat: float = 15.0
    reconnect: float = 5.0


@dataclass
class ServiceAgent:
    """Service commands and heartbeats of one dashboard or receiver process (module doc).

    ``app`` is the FastAPI app: the agent sets ``app.state.uploads_paused`` and reads
    ``app.state.storage`` for the pool state and the spool counters. ``connect()`` returns an
    autocommit psycopg connection to ``phi_ops``; ``on_restart()`` asks the server to stop;
    ``ready()`` is true once the server is listening.
    """

    service: str
    app: Any
    connect: Callable[[], Any]
    on_restart: Callable[[], None]
    ready: Callable[[], bool] = lambda: True
    revision: str = UNKNOWN_REVISION
    revision_known: bool = True
    store_factory: Callable[[Any, str, uuid.UUID], Any] = ServiceStore
    clock: Callable[[], float] = time.monotonic
    timings: AgentTimings = field(default_factory=AgentTimings)
    out: Any = None
    instance_id: uuid.UUID = field(default_factory=uuid.uuid4)
    conn: Any = None
    store: Any = None
    started_at: datetime | None = None
    restarting: bool = False

    def __post_init__(self) -> None:
        if self.service not in SERVICES:
            raise ValueError("bad service")
        self._next = {"command": 0.0, "heartbeat": 0.0, "reconnect": 0.0}

    # ------------------------------------------------------------------ state

    def counters(self) -> dict[str, int]:
        if self.service != "receiver":
            return {}
        values = {"uploads_paused": int(bool(self.app.state.uploads_paused))}
        queue = getattr(getattr(self.app.state, "storage", None), "queue", None)
        if queue is not None:
            with contextlib.suppress(OSError):
                values["spool_depth"] = int(queue.spool.depth())
                values["spool_quarantined"] = int(queue.spool.quarantine_count())
        return {key: values[key] for key in COUNTER_KEYS[self.service] if key in values}

    def reasons(self) -> list[str]:
        reasons = []
        pool = getattr(getattr(self.app.state, "storage", None), "pool", None)
        reason = getattr(pool, "reason", None)
        if isinstance(reason, str):
            safe = "".join(c if c.isascii() and (c.isalnum() or c in "_-") else "_" for c in reason)
            reasons.append(f"storage:{safe.lower()[:48] or 'unknown'}")
        if self.service == "receiver" and self.app.state.uploads_paused:
            reasons.append("uploads_paused")
        if not self.revision_known:
            reasons.append("revision_unknown")
        if self.restarting:
            reasons.append("restarting")
        return reasons

    def state(self) -> str:
        if not self.ready():
            return "starting"
        return "degraded" if any(r.startswith("storage:") for r in self.reasons()) else "ok"

    # ------------------------------------------------------------------ loop

    def run(self, stop: threading.Event) -> None:
        """Step until ``stop`` is set (the server has finished)."""
        while not stop.is_set():
            self.step()
            stop.wait(self.timings.loop)
        self.close()

    def step(self) -> None:
        now = self.clock()
        if self.store is None:
            if now < self._next["reconnect"]:
                return
            self._next["reconnect"] = now + self.timings.reconnect
            if not self._safe(self._open, connecting=True):
                return  # then commands and the first heartbeat at once
        if not self.restarting and now >= self._next["command"]:
            self._next["command"] = now + self.timings.command_poll
            if not self._safe(self._commands):
                return
        if now >= self._next["heartbeat"]:
            self._next["heartbeat"] = now + self.timings.heartbeat
            self._safe(self._heartbeat)

    def _safe(self, action: Callable[[], Any], *, connecting: bool = False) -> bool:
        """Run a database action. Any failure is logged as a code; the server never stops."""
        import psycopg

        try:
            action()
            return True
        except psycopg.Error as exc:
            broken = connecting or self.conn is None or self.conn.closed or self.conn.broken
            self._log(
                "db_lost" if broken else "db_error", sqlstate=ops_store.sqlstate(exc) or "none"
            )
            if broken:
                self.close()
        except ops_store.OpsStoreError as exc:
            self._log("db_unavailable", reason=exc.code)
            self.close()
        except Exception as exc:  # noqa: BLE001 - the agent must not take the server down
            self._log("agent_error", error=type(exc).__name__)
            self.close()
        return False

    def _open(self) -> None:
        conn = self.connect()
        try:
            store = self.store_factory(conn, self.service, self.instance_id)
            if self.started_at is None:
                self.started_at = store.now()
                self._log("instance_active")
            self.conn = conn
            self.store = store
        except BaseException:
            with contextlib.suppress(Exception):
                conn.close()
            raise
        self.store.sweep_commands(self.started_at)
        if self.service == "receiver":
            switch = self.store.upload_switch()
            if switch in UPLOAD_ACTIONS:
                self.app.state.uploads_paused = UPLOAD_ACTIONS[switch] == "pause"
        self._next["command"] = 0.0
        self._next["heartbeat"] = 0.0

    def _commands(self) -> None:
        started = self.started_at

        def decide(row: ops_store.ServiceCommandRow, now: datetime) -> ops_store.CommandDecision:
            return decide_command(self.service, row, now, instance_start=started)

        for row, decision in self.store.claim_service_commands(started, decide):
            self._log("service_command", id=row.id, outcome=decision.outcome)
            if decision.act == "pause":
                self.app.state.uploads_paused = True
            elif decision.act == "resume":
                self.app.state.uploads_paused = False
            elif decision.act == "restart" and not self.restarting:
                # The claim is committed (autocommit, its own transaction) before this.
                self.restarting = True
                self.on_restart()

    def _heartbeat(self) -> None:
        self.store.heartbeat(
            started_at=self.started_at,
            image_revision=self.revision,
            state=self.state(),
            reason_codes=self.reasons(),
            counters=self.counters(),
        )

    def close(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.close()
        self.conn = self.store = None

    def _log(self, code: str, **counts: int | str) -> None:
        _log(self.service, code, self.out, **counts)


# --------------------------------------------------------------------------- health check


def _check_request(sock: socket.socket, host_header: str) -> bool:
    sock.sendall(
        f"GET {trust.HEALTH_PATH} HTTP/1.1\r\nHost: {host_header}\r\n"
        "Connection: close\r\n\r\n".encode("ascii")
    )
    data = bytearray()
    while len(data) <= MAX_CHECK_RESPONSE:
        chunk = sock.recv(8192)
        if not chunk:
            break
        data.extend(chunk)
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        return False
    try:
        return json.loads(body.decode("utf-8")) == {"ok": True}
    except (UnicodeDecodeError, ValueError):
        return False


def check(
    service: str,
    *,
    home: Path | None = None,
    port: int | None = None,
    timeout: float = CHECK_TIMEOUT_SECONDS,
) -> int:
    """``GET /healthz`` on ``127.0.0.1`` inside the container: 0 when it answers ``{"ok": true}``.

    The receiver is checked over TLS against the home's own ``server.pem`` (as the only trust
    anchor) for its LAN address, so the check proves the served certificate too.
    """
    if service not in SERVICES:
        raise ValueError("unknown service")
    home = Path(home or home_layout.CONTAINER.home)
    try:
        if service == "dashboard":
            port = port or DASHBOARD_PORT
            with socket.create_connection((trust.LOOPBACK, port), timeout=timeout) as sock:
                ok = _check_request(sock, f"{trust.LOOPBACK}:{port}")
        else:
            config = json.loads((home / home_layout.PROFILE_FILE).read_text(encoding="utf-8"))
            port = port or int(config["port"])
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=(home / "server.pem").read_text("ascii"))
            context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            with (
                socket.create_connection((trust.LOOPBACK, port), timeout=timeout) as raw,
                context.wrap_socket(raw, server_hostname=str(config["bind"])) as sock,
            ):
                ok = _check_request(sock, f"{config['bind']}:{port}")
    except (OSError, ValueError, KeyError, TypeError, ssl.SSLError):
        return EXIT_CHECK_FAILED
    return EXIT_OK if ok else EXIT_CHECK_FAILED


# --------------------------------------------------------------------------- entry point


def serve(service: str, *, environ: Mapping[str, str] | None = None, out: Any = None) -> int:
    """Plan, bind, build the app and run it with its agent until it stops."""
    try:
        decided = plan(service, environ=environ)
    except ServeError as error:
        extra = {"name": error.name} if error.name else {}
        _log(service, error.code, out, **extra)
        return EXIT_CONFIG
    try:
        sockets = bind_sockets(decided.addresses, decided.port)
    except OSError:
        _log(service, "bind_failed", out)
        return EXIT_BIND
    try:
        import uvicorn

        from .. import local_sync
        from .worker import image_revision

        try:
            app = local_sync.create_app(
                decided.home,
                dict(decided.config),
                owner=decided.owner,
                storage="postgres",
                peer_rule=decided.rule,
            )
        except (OSError, ValueError) as error:
            _log(service, APP_INVALID, out, error=type(error).__name__)
            return EXIT_CONFIG
        server = uvicorn.Server(server_config(app, service, decided.home))
        revision, known = image_revision(environ)
        target = ops_store.OpsTarget.container(OPS_ROLES[service])
        agent = ServiceAgent(
            service,
            app,
            connect=lambda: ops_store.connect(target, f"phi-{service}-agent"),
            on_restart=lambda: setattr(server, "should_exit", True),
            ready=lambda: bool(server.started),
            revision=revision,
            revision_known=known,
            out=out,
        )
        stop = threading.Event()
        thread = threading.Thread(
            target=agent.run, args=(stop,), name="phi-service-agent", daemon=True
        )
        thread.start()
        try:
            server.run(sockets=sockets)
        finally:
            stop.set()
            thread.join(timeout=10)
        _log(service, "stopped", out, restart=int(agent.restarting))
        return EXIT_OK
    finally:
        for sock in sockets:
            sock.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m api.platform.serve",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("service", choices=SERVICES)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 0 when GET /healthz on 127.0.0.1 answers (health check)",
    )
    args = parser.parse_args(argv)
    if args.check:
        return check(args.service)
    return serve(args.service)


if __name__ == "__main__":
    sys.exit(main())
