"""The platform worker against a real ``phi_ops`` (CONTAINER_PLATFORM.md 4.2 to 4.7, 14; CONT-04).

Run with ``--postgres``. Each test gets a fresh ``phi_test_*`` clone with every ops migration
applied (``tests/integration/platform/conftest.py``); the catalogue is seeded the way ``init``
will (``ops_store.seed_catalogue`` as ``phi_ops_migrator``). The worker runs in-process, driven
by ``Worker.step()``, and its children are real ``python -m api.platform.jobs selftest``
processes, so claims, runs, progress, log lines and the exit-code mapping go through the real
roles, row policies and triggers.

Covered: catalogue seeding (idempotent); run_now to ``succeeded`` with progress and log;
exit codes through real children; cancel; superseded, expired, web_allowed and forged params
(a tampered catalogue is not trusted); claiming with ``SKIP LOCKED``; exclusive groups; one
active instance per role; stale-run recovery; a scheduled slot that runs once; a claimed restart;
heartbeats; the CLI's exec commands; the dashboard reads; the rate-limit and one-shot helpers.
Synthetic data only.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import pytest

from api.platform import cli, jobs, ops_store, roles, scheduler, worker
from api.platform.scheduler import Schedule

pytestmark = pytest.mark.postgres

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
MIGRATOR, DASHBOARD, RESEARCH, HEALTH, RECEIVER = roles.OPS_ROLES
REV = "1e09e0ed00b6"
UTC_ZONE = scheduler.load_zone("Etc/UTC")
SELFTEST = ("api.platform.jobs", "selftest")


class TestKit:
    """Test-only kinds next to the real self-test kinds (synthetic)."""

    JOBS = (
        jobs.JobSpec(kind="testkit.hidden", worker="health", argv=SELFTEST, max_minutes=5,
                     params={"seconds": jobs.IntParam(0, 10, "--seconds")},
                     progress_keys=("ticks",), web_allowed=False),
        jobs.JobSpec(kind="testkit.quick", worker="health", argv=(*SELFTEST, "--seconds", "0"),
                     max_minutes=5, schedule=Schedule(dtime(0, 0), enabled=False),
                     progress_keys=("ticks",)),
        jobs.JobSpec(kind="testkit.sibling", worker="health", argv=SELFTEST, max_minutes=5,
                     exclusive_group="platform.selftest",
                     params={"seconds": jobs.IntParam(0, 10, "--seconds")},
                     progress_keys=("ticks",)),
    )


def registry() -> jobs.Registry:
    return jobs.build_registry([jobs._SelftestModule, TestKit])


@pytest.fixture
def ops(ops_db, ops_cluster, tmp_path):
    """The seeded database plus helpers to build workers and connections."""
    ops_cluster.reset()
    reg = registry()
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(conn, reg)

    def target(role: str) -> ops_store.OpsTarget:
        path = tmp_path / f"{role}.password"
        path.write_text(ops_cluster.passwords[role] + "\n", encoding="ascii")
        server = ops_cluster.server
        return ops_store.OpsTarget(server.host, server.port, ops_db.name, role, path)

    def make_worker(role: str = "health", **timings) -> worker.Worker:
        settings = {"command_poll": 0, "heartbeat": 0, "schedule": 0, "interrupt_grace": 3,
                    "terminate_grace": 3, **timings}
        return worker.Worker(
            role, reg, target=target(ops_store.WORKER_ROLES[role]), zone=UTC_ZONE,
            revision=REV, timings=worker.Timings(**settings), secret_roots=(tmp_path,),
            environ={**os.environ, "PYTHONPATH": str(SRC)}, python=sys.executable,
            cwd=str(REPO), heartbeat_file=tmp_path / f"{role}.heartbeat", out=io.StringIO(),
        )

    def connect(role: str):
        return ops_store.connect(target(role), "phi-test")

    ns = type("Ops", (), {})()
    ns.db, ns.registry, ns.target, ns.worker, ns.connect = ops_db, reg, target, make_worker, connect
    workers: list[worker.Worker] = []

    def tracked(*args, **kwargs):
        w = make_worker(*args, **kwargs)
        workers.append(w)
        return w

    ns.worker = tracked
    yield ns
    for w in workers:
        for run in list(w.active.values()):
            run.child.kill()
        w.close()


def drive(w: worker.Worker, until, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        w.step()
        if until():
            return
        time.sleep(0.05)
    raise AssertionError("the worker did not reach the expected state in time")


def queue(ops, kind: str, action: str = "run_now", params=None) -> int:
    with ops.connect(DASHBOARD) as conn:
        return ops_store.queue_job_command(conn, ops.registry, kind, action, params)


def command(ops, command_id: int) -> dict:
    with ops.connect(DASHBOARD) as conn:
        return ops_store.job_command(conn, command_id)


def run_of(ops, command_id: int) -> dict | None:
    with ops.connect(DASHBOARD) as conn:
        found = ops_store.job_command(conn, command_id)
        if found is None or found["run_id"] is None:
            return None
        return ops_store.run_detail(conn, found["run_id"])


def finished(ops, command_id: int):
    def check() -> bool:
        run = run_of(ops, command_id)
        return run is not None and run["finished_at"] is not None
    return check


# --------------------------------------------------------------------------- catalogue


def test_seed_catalogue_is_idempotent_and_retires_unknown_kinds(ops):
    with ops.db.connect(MIGRATOR) as conn:
        again = ops_store.seed_catalogue(conn, ops.registry)
        assert again["schedules"] == 0 and again["count_keys"] == 0
        rows = conn.execute(
            "SELECT kind, worker, schedulable, web_allowed, counter_keys, params_schema "
            "FROM ops.job_kind ORDER BY kind").fetchall()
        assert [r[0] for r in rows] == sorted(ops.registry.jobs)
        selftest = next(r for r in rows if r[0] == "platform.selftest")
        assert selftest[1:5] == ("health", True, True, ["ticks", "dropped"])
        assert selftest[5]["seconds"] == {"type": "int", "min": 0, "max": 3600}
        keys = {r[0] for r in conn.execute(
            "SELECT key FROM ops.count_key WHERE scope = 'counters:health-worker'")}
        assert set(jobs.WORKER_COUNTER_KEYS) <= keys
        # Init without the self-test overlay keeps the rows but the web cannot command them.
        retired = ops_store.seed_catalogue(conn, jobs.build_registry([TestKit]))
        assert retired["retired"] == 2
        assert conn.execute("SELECT web_allowed FROM ops.job_kind "
                            "WHERE kind = 'platform.selftest'").fetchone() == (False,)


# --------------------------------------------------------------------------- runs


def test_run_now_succeeds_with_progress_log_and_heartbeat(ops):
    w = ops.worker()
    assert w.acquire()
    command_id = queue(ops, "platform.selftest", params={"seconds": 1})
    drive(w, finished(ops, command_id))
    decided = command(ops, command_id)
    assert (decided["outcome"], decided["source"]) == ("accepted", "web")
    run = run_of(ops, command_id)
    assert (run["state"], run["exit_code"], run["trigger"]) == ("succeeded", 0, "run_now")
    assert run["progress"]["counts"] == {"ticks": 1}
    assert run["progress"]["phase"] == "selftest.tick"
    assert [line["code"] for line in run["log"]] == ["selftest.done"]
    assert run["log"][0]["counts"] == {"ticks": 1}
    w.step()
    with ops.connect(DASHBOARD) as conn:
        beat = next(s for s in ops_store.services(conn) if s["service"] == "health-worker")
    assert (beat["state"], beat["image_revision"], beat["stale"]) == ("ok", REV, False)
    assert beat["counters"]["runs_started"] == 1 and beat["counters"]["running_runs"] == 0
    assert (w.heartbeat_file).exists()


@pytest.mark.parametrize(("outcome", "state", "codes"), [
    ("partial", "partial", ["selftest.partial"]),
    ("failed_config", "failed_config", ["selftest.config"]),
    ("unavailable", "unavailable", ["storage-error:selftest"]),
    ("locked", "skipped_locked", ["locked"]),
    ("crash", "failed_internal", []),
])
def test_child_exit_codes_map_to_run_states(ops, outcome, state, codes):
    w = ops.worker()
    assert w.acquire()
    command_id = queue(ops, "platform.selftest", params={"seconds": 0, "outcome": outcome})
    drive(w, finished(ops, command_id))
    run = run_of(ops, command_id)
    assert (run["state"], run["error_codes"]) == (state, codes)


def test_cancel_ends_a_running_child_as_cancelled(ops):
    w = ops.worker()
    assert w.acquire()
    command_id = queue(ops, "platform.selftest", params={"seconds": 60})
    drive(w, lambda: (run_of(ops, command_id) or {}).get("progress", {}).get("phase")
          == "selftest.tick")
    cancel_id = queue(ops, "platform.selftest", "cancel")
    drive(w, finished(ops, command_id), timeout=30)
    assert command(ops, cancel_id)["outcome"] == "accepted"
    run = run_of(ops, command_id)
    assert run["state"] == "cancelled"
    assert run["duration_seconds"] < 30


def test_busy_group_rejects_a_plain_kind_and_queues_one_scheduled_run(ops):
    w = ops.worker()
    assert w.acquire()
    first = queue(ops, "platform.selftest", params={"seconds": 2})
    drive(w, lambda: run_of(ops, first) is not None)
    sibling = queue(ops, "testkit.sibling", params={"seconds": 0})
    queued = queue(ops, "platform.selftest", params={"seconds": 0})
    again = queue(ops, "platform.selftest", params={"seconds": 0})
    drive(w, lambda: command(ops, again)["outcome"] is not None)
    assert (command(ops, sibling)["outcome"], command(ops, sibling)["outcome_code"]) == (
        "rejected", "busy")
    assert command(ops, queued)["outcome_code"] == "queued"
    assert command(ops, again)["outcome_code"] == "busy"
    drive(w, finished(ops, queued))
    assert run_of(ops, queued)["state"] == "succeeded"


# --------------------------------------------------------------------------- M6 rules


def test_instance_superseded_and_expired_commands_never_run(ops):
    early = queue(ops, "platform.selftest", params={"seconds": 0})
    time.sleep(0.05)
    w = ops.worker()
    assert w.acquire()
    with ops.db.connect(MIGRATOR) as conn:
        expiring = conn.execute(
            "INSERT INTO ops.job_command (kind, worker, action, params, source, requested_at, "
            "expires_at) VALUES ('platform.selftest', 'health', 'run_now', '{}', 'web', %s, %s) "
            "RETURNING id", (w.started_at, w.started_at + timedelta(milliseconds=1)),
        ).fetchone()[0]
    time.sleep(0.05)
    drive(w, lambda: command(ops, expiring)["outcome"] is not None)
    assert command(ops, early)["outcome"] == "superseded"
    assert command(ops, expiring)["outcome"] == "expired"
    assert command(ops, early)["run_id"] is None and command(ops, expiring)["run_id"] is None
    with ops.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT count(*) FROM ops.job_run").fetchone() == (0,)


def test_web_allowed_is_taken_from_the_code_not_a_tampered_catalogue(ops):
    import psycopg

    with ops.connect(DASHBOARD) as conn, pytest.raises(psycopg.Error):
        conn.execute("INSERT INTO ops.job_command (kind, worker, action, source) "
                     "VALUES ('testkit.hidden', 'health', 'run_now', 'web')")
    w = ops.worker()
    assert w.acquire()
    with ops.db.connect(MIGRATOR) as conn:  # someone flips the database copy
        conn.execute("UPDATE ops.job_kind SET web_allowed = true WHERE kind = 'testkit.hidden'")
    with ops.connect(DASHBOARD) as conn:
        forged = conn.execute(
            "INSERT INTO ops.job_command (kind, worker, action, source) "
            "VALUES ('testkit.hidden', 'health', 'run_now', 'web') RETURNING id").fetchone()[0]
    drive(w, lambda: command(ops, forged)["outcome"] is not None)
    decided = command(ops, forged)
    assert (decided["outcome"], decided["outcome_code"], decided["run_id"]) == (
        "rejected", "web_not_allowed", None)


def test_forged_params_pass_a_tampered_schema_but_not_the_worker(ops):
    w = ops.worker()
    assert w.acquire()
    with ops.db.connect(MIGRATOR) as conn:
        conn.execute("UPDATE ops.job_kind SET params_schema = "
                     "'{\"seconds\": {\"type\": \"int\", \"min\": 0, \"max\": 99999}}' "
                     "WHERE kind = 'platform.selftest'")
    with ops.connect(DASHBOARD) as conn:
        forged = conn.execute(
            "INSERT INTO ops.job_command (kind, worker, action, params, source) "
            "VALUES ('platform.selftest', 'health', 'run_now', '{\"seconds\": 50000}', 'web') "
            "RETURNING id").fetchone()[0]
    drive(w, lambda: command(ops, forged)["outcome"] is not None)
    assert (command(ops, forged)["outcome"], command(ops, forged)["outcome_code"]) == (
        "rejected", "param_range")
    assert w.active == {}


def test_exec_only_kind_runs_from_the_cli(ops):
    w = ops.worker()
    assert w.acquire()
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            w.step()
            time.sleep(0.05)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        out = io.StringIO()
        code = cli.run(["--role", "health", "run", "testkit.hidden", "--seconds", "0"],
                       registry=ops.registry, connect=lambda: ops.connect(HEALTH), out=out,
                       sleep=lambda s: time.sleep(0.05))
        result = json.loads(out.getvalue())
        assert code == 0, result
        assert (result["outcome"], result["state"], result["exit_code"]) == (
            "accepted", "succeeded", 0)
        out = io.StringIO()
        assert cli.run(["--role", "health", "run", "testkit.hidden", "--seconds", "11"],
                       registry=ops.registry, connect=lambda: ops.connect(HEALTH),
                       out=out) == cli.EXIT_REFUSED
        assert json.loads(out.getvalue())["code"] == "param_range"
        out = io.StringIO()
        assert cli.run(["--role", "health", "status", "--kind", "testkit.hidden"],
                       registry=ops.registry, connect=lambda: ops.connect(HEALTH), out=out) == 0
        assert json.loads(out.getvalue())["runs"][0]["state"] == "succeeded"
    finally:
        stop.set()
        thread.join(timeout=10)
    with ops.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT DISTINCT source FROM ops.job_command "
                            "WHERE kind = 'testkit.hidden'").fetchall() == [("exec",)]


# --------------------------------------------------------------------------- claiming


def test_two_claimers_with_skip_locked_never_take_the_same_command(ops):
    with ops.connect(HEALTH) as a_conn, ops.connect(HEALTH) as b_conn, \
            ops.connect(HEALTH) as holder:
        a = ops_store.WorkerStore(a_conn, "health", uuid.uuid4())
        b = ops_store.WorkerStore(b_conn, "health", uuid.uuid4())
        since = a.now() - timedelta(seconds=1)
        ids = [queue(ops, "platform.selftest", params={"seconds": 0}) for _ in range(6)]
        def accept(row, now):
            return ops_store.CommandDecision("accepted", None, "none")

        with holder.transaction():
            held = [r[0] for r in holder.execute(
                "SELECT id FROM ops.job_command WHERE id = ANY(%s) ORDER BY id LIMIT 2 "
                "FOR UPDATE", (ids,))]
            got_b = [row.id for row, _ in b.claim_job_commands(since, accept)]
        got_a = [row.id for row, _ in a.claim_job_commands(since, accept)]
        assert set(got_b) == set(ids) - set(held)
        assert set(got_a) == set(held)
        assert not set(got_a) & set(got_b)


def test_one_active_instance_per_role(ops):
    first = ops.worker()
    second = ops.worker()
    research = ops.worker("research")
    assert first.acquire()
    assert not second.acquire()
    assert research.acquire()  # the other role has its own lock
    first.close()
    assert second.acquire()


def test_stale_runs_of_a_lost_instance_become_interrupted(ops):
    with ops.db.connect(MIGRATOR) as conn:
        stale = conn.execute(
            "INSERT INTO ops.job_run (kind, worker, trigger, state, started_at, heartbeat_at, "
            "worker_instance, image_revision) VALUES ('platform.selftest', 'health', 'run_now', "
            "'running', now() - interval '10 minutes', now() - interval '5 minutes', %s, %s) "
            "RETURNING id", (uuid.uuid4(), REV)).fetchone()[0]
        fresh = conn.execute(
            "INSERT INTO ops.job_run (kind, worker, trigger, state, started_at, heartbeat_at, "
            "worker_instance, image_revision) VALUES ('testkit.sibling', 'health', 'run_now', "
            "'running', now() - interval '1 minute', now() - interval '30 seconds', %s, %s) "
            "RETURNING id", (uuid.uuid4(), REV)).fetchone()[0]
    w = ops.worker()
    assert w.acquire()
    w.step()
    with ops.connect(DASHBOARD) as conn:
        old = ops_store.run_detail(conn, stale)
        recent = ops_store.run_detail(conn, fresh)
    assert (old["state"], old["error_codes"]) == ("interrupted", ["worker_lost"])
    assert recent["state"] == "running"  # heartbeat younger than 120 s


# --------------------------------------------------------------------------- schedule


def test_scheduled_slot_runs_once(ops):
    with ops.db.connect(MIGRATOR) as conn:
        now = conn.execute("SELECT now()").fetchone()[0]
        slot_time = (now - timedelta(minutes=1)).astimezone(UTC).time().replace(second=0,
                                                                                microsecond=0)
        conn.execute(
            "UPDATE ops.job_schedule SET enabled = true, local_time = %s, "
            "updated_at = now() - interval '2 days' WHERE kind = 'testkit.quick'", (slot_time,))
    w = ops.worker()
    assert w.acquire()

    def runs() -> list[dict]:
        with ops.connect(DASHBOARD) as conn:
            return ops_store.job_runs(conn, "testkit.quick")

    drive(w, lambda: bool(runs()) and runs()[0]["finished_at"] is not None)
    for _ in range(5):
        w.step()
    found = runs()
    assert len(found) == 1
    assert (found[0]["trigger"], found[0]["state"]) == ("schedule", "succeeded")
    slot = datetime.fromisoformat(found[0]["scheduled_for"])
    assert w.store.start_run("testkit.quick", "catch_up", image_revision=REV,
                             scheduled_for=slot) is None  # job_run_slot_once
    with ops.connect(DASHBOARD) as conn:
        overview = {j["kind"]: j for j in ops_store.jobs_overview(conn, ops.registry,
                                                                   zone=UTC_ZONE)}
    quick = overview["testkit.quick"]
    assert quick["last_run"]["id"] == found[0]["id"]
    assert datetime.fromisoformat(quick["schedule"]["next_run"]) > slot


def test_pause_and_resume_commands_change_the_schedule(ops):
    w = ops.worker()
    assert w.acquire()
    paused = queue(ops, "testkit.quick", "pause")
    drive(w, lambda: command(ops, paused)["outcome"] is not None)
    with ops.connect(DASHBOARD) as conn:
        row = conn.execute("SELECT paused, revision FROM ops.job_schedule "
                           "WHERE kind = 'testkit.quick'").fetchone()
    assert row == (True, 2)
    resumed = queue(ops, "testkit.quick", "resume")
    drive(w, lambda: command(ops, resumed)["outcome"] is not None)
    with ops.connect(DASHBOARD) as conn:
        assert conn.execute("SELECT paused FROM ops.job_schedule "
                            "WHERE kind = 'testkit.quick'").fetchone() == (False,)
        with pytest.raises(ops_store.RevisionConflict):
            ops_store.update_schedule(conn, ops.registry, "testkit.quick", enabled=True,
                                      local_time="14:30", weekdays=127, revision=1)
        assert ops_store.update_schedule(conn, ops.registry, "testkit.quick", enabled=False,
                                         local_time="14:30", weekdays=127, revision=3) == 4
        with pytest.raises(ops_store.InvalidRequest):
            ops_store.update_schedule(conn, ops.registry, "testkit.quick", enabled=True,
                                      local_time="25:00", weekdays=127, revision=4)


# --------------------------------------------------------------------------- service commands


def test_claimed_restart_is_committed_before_the_worker_exits(ops):
    w = ops.worker()
    assert w.acquire()
    running = queue(ops, "platform.selftest", params={"seconds": 60})
    drive(w, lambda: run_of(ops, running) is not None)
    with ops.connect(DASHBOARD) as conn:
        restart = ops_store.queue_service_command(conn, "health-worker", "restart")
        with pytest.raises(ops_store.RateLimited):
            ops_store.queue_service_command(conn, "health-worker", "restart")
    drive(w, lambda: w.stopping == "restart")
    with ops.connect(DASHBOARD) as conn:
        assert ops_store.service_command(conn, restart)["outcome"] == "accepted"
    drive(w, lambda: not w.active, timeout=30)
    assert w.exit_code == worker.EXIT_STOPPED
    run = run_of(ops, running)
    assert run["state"] == "interrupted" and "worker_stopped" in run["error_codes"]


def test_restart_from_before_the_instance_start_is_superseded(ops):
    with ops.connect(DASHBOARD) as conn:
        old = ops_store.queue_service_command(conn, "health-worker", "restart")
    time.sleep(0.05)
    w = ops.worker()
    assert w.acquire()
    w.step()
    assert w.stopping is None
    with ops.connect(DASHBOARD) as conn:
        assert ops_store.service_command(conn, old)["outcome"] == "superseded"


# --------------------------------------------------------------------------- helpers


def test_oneshot_ack_is_once_only(ops):
    file_id = "0123456789abcdef0123456789abcdef"
    with ops.connect(DASHBOARD) as conn:
        assert ops_store.ack_oneshot(conn, "handoff_reveal", file_id, "consumed") is True
        assert ops_store.ack_oneshot(conn, "handoff_reveal", file_id, "consumed") is False
        with pytest.raises(ops_store.InvalidRequest):
            ops_store.ack_oneshot(conn, "handoff_reveal", "../x", "consumed")


def test_dashboard_command_helpers_validate_in_code_first(ops):
    with ops.connect(DASHBOARD) as conn:
        with pytest.raises(ops_store.UnknownKind):
            ops_store.queue_job_command(conn, ops.registry, "nothing.here", "run_now")
        with pytest.raises(ops_store.NotAllowed):
            ops_store.queue_job_command(conn, ops.registry, "testkit.hidden", "run_now")
        with pytest.raises(ops_store.InvalidRequest) as caught:
            ops_store.queue_job_command(conn, ops.registry, "platform.selftest", "run_now",
                                        {"seconds": "5"})
        assert caught.value.code == "param_type"
        with pytest.raises(ops_store.NotAllowed):
            ops_store.queue_job_command(conn, ops.registry, "testkit.sibling", "pause")
        with pytest.raises(ops_store.InvalidRequest):
            ops_store.queue_service_command(conn, "health-worker", "pause_uploads")
