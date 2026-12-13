"""``recovery reset`` against a real ``phi_ops`` (security review L-2, CONT-18-FIX-A).

Run with ``--postgres``. The dashboard role cannot queue ``recovery.revoke`` (row policy and
trigger), while ``python -m api.platform.cli recovery reset --confirm "reset recovery key"`` as
``phi_ops_health`` queues it with ``source = 'exec'`` and the in-process worker runs the real child.
Outside the container the child finds no ``recovery`` volume and refuses with
``recovery_volume_missing``: that code (not ``confirmation_required``) proves the confirmation
parameter reached the child. The volume work itself is covered in
``tests/unit/platform/test_recovery_admin.py``. Synthetic data only.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from api.platform import (
    backup_jobs,
    cli,
    jobs,
    ops_store,
    recovery_admin,
    roles,
    scheduler,
    system_routes,
    worker,
)

pytestmark = pytest.mark.postgres

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
MIGRATOR, DASHBOARD, _RESEARCH, HEALTH, _RECEIVER = roles.OPS_ROLES


@pytest.fixture
def ops(ops_db, ops_cluster, tmp_path):
    if Path(backup_jobs.CONTAINER_PATHS["recovery"]).exists():  # pragma: no cover
        pytest.skip("a real recovery volume is mounted here")
    ops_cluster.reset()
    reg = jobs.build_registry([recovery_admin])
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(conn, reg)

    def target(role: str) -> ops_store.OpsTarget:
        path = tmp_path / f"{role}.password"
        path.write_text(ops_cluster.passwords[role] + "\n", encoding="ascii")
        server = ops_cluster.server
        return ops_store.OpsTarget(server.host, server.port, ops_db.name, role, path)

    w = worker.Worker(
        "health", reg, target=target(ops_store.WORKER_ROLES["health"]),
        zone=scheduler.load_zone("Etc/UTC"), revision="1e09e0ed00b6",
        timings=worker.Timings(command_poll=0, heartbeat=0, schedule=0, interrupt_grace=3,
                               terminate_grace=3),
        secret_roots=(tmp_path,), environ={**os.environ, "PYTHONPATH": str(SRC)},
        python=sys.executable, cwd=str(REPO), heartbeat_file=tmp_path / "health.heartbeat",
        out=io.StringIO(),
    )  # fmt: skip
    ns = type("Ops", (), {})()
    ns.registry, ns.worker = reg, w
    ns.connect = lambda role: ops_store.connect(target(role), "phi-test")
    yield ns
    for run in list(w.active.values()):
        run.child.kill()
    w.close()


def test_the_dashboard_role_cannot_queue_the_reset(ops):
    import psycopg

    with ops.connect(DASHBOARD) as conn, pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO ops.job_command (kind, worker, action, params, source) VALUES "
            "('recovery.revoke', 'health', 'run_now', "
            "'{\"confirm\": \"reset-recovery-key\"}', 'web')"
        )
    with ops.connect(DASHBOARD) as conn, pytest.raises(ops_store.NotAllowed):
        ops_store.queue_job_command(
            conn, ops.registry, "recovery.revoke", "run_now",
            {"confirm": "reset-recovery-key"},
        )  # fmt: skip
    with ops.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT count(*) FROM ops.job_command").fetchone() == (0,)


def test_cli_reset_queues_an_exec_command_that_the_worker_runs(ops):
    w = ops.worker
    assert w.acquire()
    out = io.StringIO()
    refused = cli.run(["--role", "health", "recovery", "reset"], registry=ops.registry,
                      connect=lambda: ops.connect(HEALTH), out=out)  # fmt: skip
    assert refused == cli.EXIT_REFUSED
    with ops.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT count(*) FROM ops.job_command").fetchone() == (0,)

    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            w.step()
            time.sleep(0.05)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        out = io.StringIO()
        code = cli.run(
            ["--role", "health", "recovery", "reset", "--confirm", "reset recovery key"],
            registry=ops.registry, connect=lambda: ops.connect(HEALTH), out=out,
            sleep=lambda s: time.sleep(0.05),
        )  # fmt: skip
    finally:
        stop.set()
        thread.join(timeout=10)
    result = json.loads(out.getvalue())
    assert (result["command"], result["kind"], result["outcome"]) == (
        "recovery reset",
        "recovery.revoke",
        "accepted",
    )
    assert result["error_codes"] == ["recovery_volume_missing"], result
    assert code == cli.EXIT_UNAVAILABLE
    with ops.connect(DASHBOARD) as conn:
        rows = conn.execute(
            "SELECT c.source, c.params, r.kind FROM ops.job_command AS c "
            "JOIN ops.job_run AS r ON r.command_id = c.id WHERE c.kind = 'recovery.revoke'"
        ).fetchall()
    assert rows == [("exec", {"confirm": "reset-recovery-key"}, "recovery.revoke")]


# --------------------------------------------------------------------------- CONT-18-FIX-D


@pytest.fixture
def ops_full(ops_db, ops_cluster, tmp_path):
    """The backup and recovery kinds, with no worker: commands are only queued and decided."""
    ops_cluster.reset()
    reg = jobs.build_registry([backup_jobs, recovery_admin])
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(conn, reg)

    def target(role: str) -> ops_store.OpsTarget:
        path = tmp_path / f"{role}.password"
        path.write_text(ops_cluster.passwords[role] + "\n", encoding="ascii")
        server = ops_cluster.server
        return ops_store.OpsTarget(server.host, server.port, ops_db.name, role, path)

    ns = type("Ops", (), {})()
    ns.registry = reg
    ns.connect = lambda role: ops_store.connect(target(role), "phi-test")
    ns.control = backup_jobs.OpsControl(
        lambda: ops_store.connect(target(ops_store.WORKER_ROLES["health"]), "phi-test")
    )
    ns.pg = system_routes.PgOps(lambda: target(DASHBOARD), reg)
    return ns


def test_the_reset_rejects_undecided_recovery_commands_as_phi_ops_health(ops_full):
    import uuid

    with ops_full.connect(DASHBOARD) as conn:
        issue = ops_store.queue_job_command(
            conn, ops_full.registry, "recovery.issue", "run_now", {"handoff": 8}
        )
        confirm = ops_store.queue_job_command(
            conn, ops_full.registry, "recovery.confirm", "run_now", {"file": 7}
        )
        backup = ops_store.queue_job_command(conn, ops_full.registry, "backup.manual", "run_now")
        decided = ops_store.queue_job_command(
            conn, ops_full.registry, "recovery.confirm", "run_now", {"file": 9}
        )
    with ops_full.connect(HEALTH) as conn:  # the worker accepted this one already
        conn.execute(
            "UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s, "
            "outcome = 'accepted' WHERE id = %s",
            (uuid.uuid4(), decided),
        )
    found = ops_full.control.reject_pending(recovery_admin.CANCEL_KINDS, recovery_admin.CANCEL_CODE)
    assert found == 2
    with ops_full.connect(DASHBOARD) as conn:
        rows = {r[0]: r[1:] for r in conn.execute(
            "SELECT id, outcome, outcome_code, claimed_by IS NOT NULL FROM ops.job_command"
        ).fetchall()}  # fmt: skip
    assert rows[issue] == ("rejected", "recovery_reset", True)
    assert rows[confirm] == ("rejected", "recovery_reset", True)
    assert rows[backup] == (None, None, False)
    assert rows[decided][0] == "accepted"
    # Nothing left to cancel: idempotent.
    assert ops_full.control.reject_pending(recovery_admin.CANCEL_KINDS, "recovery_reset") == 0


def test_the_dashboard_reopens_the_recovery_step_only_from_the_read_done_time(ops_full):
    pg = ops_full.pg
    pg.set_setup_step("recovery_key", "done")
    row = next(s for s in pg.setup_steps() if s["step"] == "recovery_key")
    done_at = system_routes._parse_time(row["at"])
    assert done_at is not None
    from datetime import timedelta

    assert pg.reopen_recovery_step(done_at + timedelta(microseconds=1)) is False
    assert pg.reopen_recovery_step(done_at) is True
    row = next(s for s in pg.setup_steps() if s["step"] == "recovery_key")
    assert (row["state"], row["at"], row["code"]) == ("todo", None, None)
    assert pg.reopen_recovery_step(done_at) is False
