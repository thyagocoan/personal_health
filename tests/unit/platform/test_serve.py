"""Serve entrypoint of the dashboard and receiver (CONTAINER_PLATFORM.md 2.3, 3, 4.7; CONT-05).

Synthetic profiles and fake ``phi_ops`` stores only; real sockets on 127.0.0.1.
"""

import json
import shutil
import socket
import struct
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import uvicorn

from api import local_sync
from api.local_sync import create_app, create_profile
from api.platform import home_layout, ops_store, serve, trust
from api.platform.serve import ServeError, ServiceAgent, ServiceStore, decide_command

T0 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
EDGE = "172.29.31.0/29"
HEADER = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT"


def gateway_routes(address="172.29.31.1"):
    value = format(struct.unpack("<L", socket.inet_aton(address))[0], "08X")
    return lambda: f"{HEADER}\neth0\t00000000\t{value}\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"


def dashboard_environ(**values):
    return {
        "PHI_RUNTIME": "container",
        "PHI_EDGE_DASHBOARD_SUBNET": EDGE,
        "PHI_SERVE_ADDRESS": "172.29.31.2",
        **values,
    }


def dashboard_rule(**values):
    return trust.container_rule(
        "dashboard", environ=dashboard_environ(**values), read_routes=gateway_routes()
    )


def row(action, *, requested=T0 + timedelta(seconds=5), expires=None, number=1):
    return ops_store.ServiceCommandRow(
        number, action, "web", requested, expires or requested + timedelta(minutes=10)
    )


# --------------------------------------------------------------------------- plan


@pytest.fixture
def layout(tmp_path):
    """Volumes laid out from a synthetic profile made by the host code."""
    profile = tmp_path / "legacy"
    create_profile(profile, "192.168.50.10/24", 8743)
    layout = home_layout.Layout(
        home=tmp_path / "run-home",
        config_system=tmp_path / "config-system",
        secrets=tmp_path / "secrets",
        spool=tmp_path / "spool",
    )
    layout.config_system.mkdir()
    shutil.copy(profile / "profile.json", layout.config_system / "profile.json")
    settings = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "postgres",
            "port": 5432,
            "database": "phi_local",
            "migrator_role": "phi_migrator",
            "migrator_password_file": "migrator-password",
            "app_role": "phi_app",
            "app_password_file": "app-password",
        },
        "qdrant": {
            "url": "http://qdrant:6333",
            "api_key_file": "qdrant-api-key",
            "read_key_file": "qdrant-read-key",
        },
        "backup": {"root": "/var/lib/phi/backups", "key_file": "backup-key"},
    }
    (layout.config_system / "storage.json").write_text(json.dumps(settings))
    for service, names in home_layout.CORE_FILES.items():
        layout.core(service).mkdir(parents=True)
        for name in names:
            shutil.copy(profile / name, layout.core(service) / name)
        layout.generated(service).mkdir(parents=True)
        (layout.generated(service) / "app-password").write_text("synthetic-password\n")
    layout.spool.mkdir()
    return layout


def test_plan_refuses_outside_container_mode(layout):
    with pytest.raises(ServeError) as caught:
        serve.plan("dashboard", environ={}, layout=layout)
    assert caught.value.code == serve.NOT_CONTAINER
    assert not layout.home.exists()


def test_plan_builds_the_rule_address_and_home(layout):
    decided = serve.plan(
        "dashboard", environ=dashboard_environ(), layout=layout, read_routes=gateway_routes()
    )
    assert decided.owner and decided.port == 3110
    assert decided.addresses == ("172.29.31.2", "127.0.0.1")
    assert decided.rule.allows("172.29.31.1") and not decided.rule.allows("127.0.0.1")
    assert decided.home == layout.home and (layout.home / "store-key").is_file()
    assert decided.config["bind"] == "192.168.50.10"


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"PHI_TRUSTED_PEERS": "172.29.31.0/29"}, "trusted_peer_invalid"),
        ({"PHI_TRUSTED_PEERS": "dashboard"}, "trusted_peer_invalid"),
        ({"PHI_EDGE_DASHBOARD_SUBNET": "172.29.32.0/29"}, "trusted_peer_invalid"),
        ({"PHI_PUBLIC_PORT": "x"}, "public_port_invalid"),
        ({"PHI_SERVE_ADDRESS": "0.0.0.0"}, "serve_address_invalid"),
        ({"PHI_SERVE_ADDRESS": "172.29.31.1"}, "serve_address_invalid"),
    ],
)
def test_a_trust_refusal_stops_before_the_home_is_built(layout, values, code):
    with pytest.raises(ServeError) as caught:
        serve.plan(
            "dashboard",
            environ=dashboard_environ(**values),
            layout=layout,
            read_routes=gateway_routes(),
        )
    assert caught.value.code == code
    assert not layout.home.exists()


def test_a_home_refusal_carries_its_code_and_file_name(layout):
    (layout.core("receiver") / "server-key.pem").unlink()
    environ = {
        "PHI_RUNTIME": "container",
        "PHI_RELAY_SUBNET": "172.29.31.16/29",
        "PHI_TRUSTED_PEERS": "172.29.31.18",
        "PHI_SERVE_ADDRESS": "172.29.31.19",
    }
    with pytest.raises(ServeError) as caught:
        serve.plan("receiver", environ=environ, layout=layout, read_routes=None)
    assert (caught.value.code, caught.value.name) == ("secret_missing", "server-key.pem")


def test_serve_exits_2_with_a_code_line_on_a_refusal(capsys):
    environ = {"PHI_RUNTIME": "container", "PHI_TRUSTED_PEERS": "172.29.31.3/32"}
    assert serve.serve("dashboard", environ=environ) == serve.EXIT_CONFIG
    line = json.loads(capsys.readouterr().out.strip())
    assert line == {"service": "dashboard", "code": "trusted_peer_invalid"}
    assert serve.serve("receiver", environ={}) == serve.EXIT_CONFIG
    assert json.loads(capsys.readouterr().out)["code"] == "not_container"


# --------------------------------------------------------------------------- sockets and uvicorn


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_bind_sockets_binds_every_address_on_one_port_or_none():
    port = free_port()
    try:
        sockets = serve.bind_sockets(["127.0.0.1", "127.0.0.2"], port)
    except OSError:
        pytest.skip("127.0.0.2 is not bindable here")
    try:
        assert [s.getsockname() for s in sockets] == [("127.0.0.1", port), ("127.0.0.2", port)]
        assert not any(s.get_inheritable() for s in sockets)
    finally:
        for sock in sockets:
            sock.close()
    port = free_port()
    with pytest.raises(OSError):
        serve.bind_sockets(["127.0.0.1", "192.0.2.1"], port)  # not an address of this PC
    # The first socket was closed again: the port is free.
    serve.bind_sockets(["127.0.0.1"], port)[0].close()


def test_one_uvicorn_process_without_proxy_headers(tmp_path):
    """L3: one dashboard process; nothing trusts forwarded headers."""
    app = object()
    config = serve.server_config(app, "dashboard", tmp_path)
    assert (config.workers, config.reload, config.proxy_headers) == (1, False, False)
    assert (config.access_log, config.server_header) == (False, False)
    assert config.limit_concurrency == 12 and config.timeout_graceful_shutdown == 20
    assert config.ssl_certfile is None
    receiver = serve.server_config(app, "receiver", tmp_path)
    assert receiver.ssl_certfile == str(tmp_path / "server.pem")
    assert receiver.ssl_keyfile == str(tmp_path / "server-key.pem")
    assert receiver.workers == 1


def run_server(app, service, home, sockets):
    server = uvicorn.Server(serve.server_config(app, service, home))
    thread = threading.Thread(target=server.run, kwargs={"sockets": sockets}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    return server, thread


def test_the_health_check_reaches_both_services_on_loopback(tmp_path):
    port = free_port()
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", port)
    rule = dashboard_rule()
    owner = create_app(home, config, owner=True, peer_rule=rule)
    dashboard_port = free_port()
    servers = [
        run_server(owner, "dashboard", home, serve.bind_sockets(["127.0.0.1"], dashboard_port)),
    ]
    relay = trust.container_rule(
        "receiver",
        environ={
            "PHI_RUNTIME": "container",
            "PHI_RELAY_SUBNET": "172.29.31.16/29",
            "PHI_TRUSTED_PEERS": "172.29.31.18",
        },
        read_routes=gateway_routes(),
    )
    receiver = create_app(home, config, peer_rule=relay)
    servers.append(run_server(receiver, "receiver", home, serve.bind_sockets(["127.0.0.1"], port)))
    try:
        assert serve.check("dashboard", home=home, port=dashboard_port) == serve.EXIT_OK
        # TLS against the served certificate, for the profile's LAN address.
        assert serve.check("receiver", home=home) == serve.EXIT_OK
        other = tmp_path / "other"
        create_profile(other, "127.0.0.1/32", port)
        assert serve.check("receiver", home=other) == serve.EXIT_CHECK_FAILED
        # 127.0.0.1 is trusted for /healthz only.
        with socket.create_connection(("127.0.0.1", dashboard_port), timeout=5) as sock:
            sock.sendall(
                b"GET /v1/sync/status HTTP/1.1\r\nHost: 127.0.0.1:3110\r\nConnection: close\r\n\r\n"
            )
            assert sock.recv(64).startswith(b"HTTP/1.1 403")
    finally:
        for server, thread in servers:
            server.should_exit = True
            thread.join(timeout=10)
    assert serve.check("dashboard", home=home, port=dashboard_port) == serve.EXIT_CHECK_FAILED


# --------------------------------------------------------------------------- service commands


def test_service_commands_are_decided_like_worker_commands():
    def decide(service, command, now=T0 + timedelta(seconds=10)):
        return decide_command(service, command, now, instance_start=T0)

    assert decide("dashboard", row("restart")) == ops_store.CommandDecision(
        "accepted", None, "restart"
    )
    assert decide("dashboard", row("restart", requested=T0 - timedelta(seconds=1))).outcome == (
        "superseded"
    )
    late = row("restart", expires=T0 + timedelta(seconds=6))
    assert decide("receiver", late).outcome == "expired"
    assert decide("receiver", row("pause_uploads")).act == "pause"
    assert decide("receiver", row("resume_uploads")).act == "resume"
    assert decide("dashboard", row("pause_uploads")) == ops_store.CommandDecision(
        "rejected", "action_unknown"
    )


class FakeOps:
    """One phi_ops conversation shared by every store the agent opens."""

    def __init__(self, switch=None):
        self.pending = []
        self.beats = []
        self.sweeps = []
        self.switch = switch
        self.opened = 0
        self.fail_next = None

    def connect(self):
        self.opened += 1
        return SimpleNamespace(closed=False, broken=False, close=lambda: None)

    def factory(self, conn, service, instance_id):
        ops = self

        class Store:
            def now(self):
                return T0

            def sweep_commands(self, since):
                ops.sweeps.append(since)
                return {"superseded": 0, "expired": 0}

            def upload_switch(self):
                return ops.switch

            def claim_service_commands(self, since, decide):
                if ops.fail_next is not None:
                    error, ops.fail_next = ops.fail_next, None
                    raise error
                decided = [
                    (command, decide(command, T0 + timedelta(seconds=30)))
                    for command in ops.pending
                ]
                ops.pending = []
                return decided

            def heartbeat(self, **values):
                ops.beats.append(values)

        return Store()


def agent_for(service, ops, *, ready=lambda: True, app=None, restarts=None):
    app = app or SimpleNamespace(state=SimpleNamespace(uploads_paused=False, storage=None))
    clock = [0.0]
    agent = ServiceAgent(
        service,
        app,
        connect=ops.connect,
        on_restart=lambda: (restarts if restarts is not None else []).append(1),
        ready=ready,
        revision="abcdef0",
        store_factory=ops.factory,
        clock=lambda: clock[0],
        out=open(__import__("os").devnull, "w"),  # noqa: SIM115
    )
    return agent, app, clock


def test_the_receiver_pauses_resumes_and_keeps_a_pause_across_a_restart():
    ops = FakeOps(switch="pause_uploads")
    agent, app, clock = agent_for("receiver", ops)
    agent.step()
    assert agent.started_at == T0 and ops.sweeps == [T0]
    assert app.state.uploads_paused is True  # the latest accepted switch, read at start
    assert ops.beats[-1]["reason_codes"] == ["uploads_paused"]
    assert ops.beats[-1]["counters"] == {"uploads_paused": 1}
    ops.pending = [row("resume_uploads")]
    clock[0] += 2
    agent.step()
    assert app.state.uploads_paused is False
    ops.pending = [row("pause_uploads", number=2)]
    clock[0] += 2
    agent.step()
    assert app.state.uploads_paused is True


def test_a_claimed_restart_stops_the_server_once_and_stops_claiming():
    ops = FakeOps()
    restarts = []
    agent, _, clock = agent_for("dashboard", ops, restarts=restarts)
    agent.step()
    ops.pending = [row("restart")]
    clock[0] += 2
    agent.step()
    assert restarts == [1] and agent.restarting
    ops.pending = [row("restart", number=2)]
    clock[0] += 20
    agent.step()
    assert restarts == [1] and ops.pending  # no further claims once restarting
    assert "restarting" in ops.beats[-1]["reason_codes"]


def test_heartbeats_report_starting_until_the_server_listens():
    ops = FakeOps()
    listening = [False]
    agent, _, clock = agent_for("dashboard", ops, ready=lambda: listening[0])
    agent.step()
    assert ops.beats[-1]["state"] == "starting"
    assert ops.beats[-1]["image_revision"] == "abcdef0"
    assert ops.beats[-1]["started_at"] == T0 and ops.beats[-1]["counters"] == {}
    listening[0] = True
    clock[0] += 15
    agent.step()
    assert ops.beats[-1]["state"] == "ok"


def test_a_database_failure_is_logged_and_the_agent_reconnects():
    import psycopg

    ops = FakeOps()
    agent, _, clock = agent_for("receiver", ops)
    agent.step()
    ops.fail_next = psycopg.OperationalError("synthetic")
    agent.conn.broken = True
    clock[0] += 2
    agent.step()
    assert agent.store is None and ops.opened == 1
    clock[0] += 5
    agent.step()
    assert agent.store is not None and ops.opened == 2
    assert agent.started_at == T0  # the instance start does not move on a reconnect
    ops.fail_next = RuntimeError("synthetic")
    clock[0] += 2
    agent.step()  # never raises
    assert agent.store is None


def test_the_agent_thread_stops_with_the_server():
    ops = FakeOps()
    agent, _, _ = agent_for("dashboard", ops)
    agent.clock = time.monotonic
    agent.timings = serve.AgentTimings(loop=0.01)
    stop = threading.Event()
    thread = threading.Thread(target=agent.run, args=(stop,), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not ops.beats and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive() and agent.store is None and ops.beats


def test_counter_keys_are_registered_names():
    for keys in serve.COUNTER_KEYS.values():
        for key in keys:
            assert key.isascii() and key.replace("_", "").isalnum() and key[0].isalpha()


# --------------------------------------------------------------------------- the store


class RecordingConn:
    def __init__(self, rows=()):
        self.statements = []
        self.rows = list(rows)

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        rows = self.rows
        return SimpleNamespace(rowcount=0, fetchone=lambda: rows[0] if rows else None)


def test_the_service_store_touches_only_service_commands():
    conn = RecordingConn()
    store = ServiceStore(conn, "receiver", uuid.uuid4())
    assert store.sweep_commands(T0) == {"superseded": 0, "expired": 0}
    assert all(
        "ops.service_command" in sql and "job_command" not in sql for sql, _ in conn.statements
    )
    assert all(params["service"] == "receiver" for _, params in conn.statements)
    assert store.upload_switch() is None
    switched = ServiceStore(RecordingConn([("pause_uploads",)]), "receiver", uuid.uuid4())
    assert switched.upload_switch() == "pause_uploads"
    with pytest.raises(NotImplementedError):
        store.try_lock()
    for name in ("research", "health", "research-worker"):
        with pytest.raises(ValueError):
            ServiceStore(conn, name, uuid.uuid4())


def test_the_ops_roles_are_the_services_own():
    assert ops_store.OpsTarget.container(serve.OPS_ROLES["dashboard"]).password_file.name == (
        "ops-dashboard-password"
    )
    assert ops_store.OpsTarget.container(serve.OPS_ROLES["receiver"]).host == "postgres"
    assert local_sync.LOCAL_PORT == serve.DASHBOARD_PORT
