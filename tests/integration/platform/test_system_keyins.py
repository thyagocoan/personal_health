"""``PgOps.keyins_in_use`` against a real ``phi_ops`` (review L1, CONT-18-FIX-B).

Run with ``--postgres``. A ``keyin`` file named by a job command stays protected while the
command is undecided, and while it is accepted and its run has not finished; once the command is
rejected or its run finishes, the file may go by age. Queried as ``phi_ops_dashboard``, as the
dashboard's sweep does. Synthetic data only.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from api.platform import backup_jobs, jobs, ops_store, roles, system_routes

pytestmark = pytest.mark.postgres

MIGRATOR, DASHBOARD, _RESEARCH, HEALTH, _RECEIVER = roles.OPS_ROLES


@pytest.fixture
def ops(ops_db, ops_cluster, tmp_path):
    ops_cluster.reset()
    reg = jobs.build_registry([backup_jobs])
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
    ns.pg = system_routes.PgOps(lambda: target(DASHBOARD), reg)
    return ns


def file_id(param: int) -> str:
    return backup_jobs.file_id_from_param(param)


def test_keyin_files_are_in_use_while_their_command_is_live(ops):
    with ops.connect(DASHBOARD) as conn:
        confirm = ops_store.queue_job_command(
            conn, ops.registry, "recovery.confirm", "run_now", {"file": 7}
        )
        ops_store.queue_job_command(
            conn, ops.registry, "recovery.issue", "run_now", {"handoff": 8, "current": 9}
        )
        ops_store.queue_job_command(conn, ops.registry, "backup.manual", "run_now", {})
    # Undecided: both keyin files are protected; the hand-off parameter is not a keyin file.
    assert ops.pg.keyins_in_use() == {file_id(7), file_id(9)}

    since = datetime.now().astimezone() - timedelta(hours=1)
    with ops.connect(HEALTH) as conn:
        store = ops_store.WorkerStore(conn, "health", uuid.uuid4())

        def decide(row, _now):
            if row.id == confirm:
                return ops_store.CommandDecision("accepted", None, "start", row.params)
            return ops_store.CommandDecision("rejected", "busy")

        store.claim_job_commands(since, decide)
        # Accepted, run not created yet or still running: protected.
        assert ops.pg.keyins_in_use() == {file_id(7)}
        run_id = store.start_run(
            "recovery.confirm", "run_now", image_revision="1e09e0ed00b6", command_id=confirm
        )
        assert ops.pg.keyins_in_use() == {file_id(7)}
        store.finish_run(run_id, "failed_config", 3, ["oneshot_missing"])
    assert ops.pg.keyins_in_use() == set()
