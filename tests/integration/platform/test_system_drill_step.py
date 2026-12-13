"""CONT-06b: the dashboard queues the restore drill after a migration, against a real ``phi_ops``.

Run with ``--postgres``. ``init`` leaves ``ops.setup_step('backups')`` at ``todo`` with
``drill_due_after_migration`` after it migrated a store holding data; ``GET overview`` then runs
:class:`system_routes.DrillTrigger` through :class:`system_routes.PgOps` as
``phi_ops_dashboard``. These tests prove that role's existing grants (0002, 0003) cover every
read and write, with the health worker's side played by ``phi_ops_migrator``. Synthetic only.
"""

from __future__ import annotations

import uuid

import pytest
from psycopg.types.json import Jsonb

from api.platform import backup_jobs, jobs, ops_store, roles, system_routes

pytestmark = pytest.mark.postgres

MIGRATOR, DASHBOARD = roles.OPS_ROLES[0], roles.OPS_ROLES[1]
DRILL = system_routes.DRILL_KIND
REV = "abc1234"


@pytest.fixture
def drill(ops_db, ops_cluster, tmp_path):
    ops_cluster.reset()
    registry = jobs.Registry({spec.kind: spec for spec in backup_jobs.JOBS})
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(conn, registry)
        # What init writes after migrating a store that held data, and a reporting worker.
        conn.execute(
            "INSERT INTO ops.setup_step (step, state, at, code) VALUES "
            "('backups', 'todo', now() - interval '1 hour', %s)",
            (system_routes.DRILL_DUE_CODE,),
        )
        conn.execute(
            "INSERT INTO ops.service_heartbeat (service, instance_id, started_at, heartbeat_at, "
            "image_revision, state, counters) VALUES ('health-worker', %s, "
            "now() - interval '30 minutes', now(), %s, 'ok', %s)",
            (uuid.uuid4(), REV, Jsonb({})),
        )

    def target() -> ops_store.OpsTarget:
        path = tmp_path / "dashboard.password"
        path.write_text(ops_cluster.passwords[DASHBOARD] + "\n", encoding="ascii")
        server = ops_cluster.server
        return ops_store.OpsTarget(server.host, server.port, ops_db.name, DASHBOARD, path)

    pg = system_routes.PgOps(target, registry)

    def apply(trigger: system_routes.DrillTrigger) -> system_routes.DrillOutcome:
        step = {row["step"]: row for row in pg.setup_steps()}.get("backups")
        worker = {row["service"]: row for row in pg.services()}.get("health-worker")
        return trigger.apply(pg, step, worker, clock=lambda: 0.0, now=system_routes._now())

    def finish(command_id: int, state: str, codes: tuple[str, ...] = ()) -> None:
        """health-worker's side: claim the command and record a finished run."""
        with ops_db.connect(MIGRATOR) as conn:
            conn.execute(
                "UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s, "
                "outcome = 'accepted' WHERE id = %s",
                (uuid.uuid4(), command_id),
            )
            conn.execute(
                "INSERT INTO ops.job_run (kind, worker, trigger, command_id, state, started_at, "
                "heartbeat_at, finished_at, exit_code, error_codes, worker_instance, "
                "image_revision) VALUES (%s, 'health', 'run_now', %s, %s, now(), now(), now(), "
                "0, %s, %s, %s)",
                (DRILL, command_id, state, list(codes), uuid.uuid4(), REV),
            )

    def step_row() -> tuple:
        with ops_db.connect(MIGRATOR) as conn:
            return conn.execute(
                "SELECT state, at, code FROM ops.setup_step WHERE step = 'backups'"
            ).fetchone()

    def commands() -> list[tuple]:
        with ops_db.connect(MIGRATOR) as conn:
            return conn.execute(
                "SELECT id, kind, action, params, source FROM ops.job_command ORDER BY id"
            ).fetchall()

    ns = type("Drill", (), {})()
    ns.pg, ns.apply, ns.finish, ns.step_row, ns.commands = pg, apply, finish, step_row, commands
    return ns


def test_dashboard_queues_one_drill_then_marks_the_step_done(drill):
    trigger = system_routes.DrillTrigger(retry_seconds=0.0)
    first = drill.apply(trigger)
    assert first.action == "queue"
    rows = drill.commands()
    assert rows == [(first.command_id, DRILL, "run_now", {}, "web")]

    assert drill.apply(trigger).action == "wait"  # the unclaimed command is pending
    assert len(drill.commands()) == 1

    drill.finish(first.command_id, "succeeded")
    done = drill.apply(trigger)
    assert done.action == "done"
    state, at, code = drill.step_row()
    assert (state, code) == ("done", None) and at is not None
    assert drill.apply(trigger).action == "none" and len(drill.commands()) == 1


def test_a_failed_drill_keeps_the_step_todo_with_its_migration_time(drill):
    trigger = system_routes.DrillTrigger(retry_seconds=0.0)
    _state, migrated_at, _code = drill.step_row()
    queued = drill.apply(trigger)
    drill.finish(queued.command_id, "partial", ("drill_check_failed",))

    assert drill.apply(trigger).action == "failed"
    assert drill.step_row() == ("todo", migrated_at, system_routes.DRILL_FAILED_CODE)
    assert drill.apply(trigger).action == "none" and len(drill.commands()) == 1

    # The owner runs the next drill from the page; its success completes the step.
    owner = drill.pg.queue_job(DRILL, "run_now", {})
    drill.finish(owner, "succeeded")
    assert drill.apply(trigger).action == "done"
    assert drill.step_row()[0::2] == ("done", None)


def test_the_step_moves_only_while_it_still_has_the_expected_code_and_time(drill):
    state, migrated_at, code = drill.step_row()
    later = migrated_at.replace(microsecond=(migrated_at.microsecond + 1) % 1_000_000)
    assert not drill.pg.settle_drill_step("done", None, expected_code=code, expected_at=later)
    assert not drill.pg.settle_drill_step(
        "done", None, expected_code=system_routes.DRILL_FAILED_CODE, expected_at=migrated_at
    )
    assert drill.step_row() == (state, migrated_at, code)
    assert drill.pg.settle_drill_step("done", None, expected_code=code, expected_at=migrated_at)


def test_run_durations_reads_the_newest_succeeded_runs_per_kind(drill, ops_db):
    """SYSTEM-LIVE: ``PgOps.run_durations`` as ``phi_ops_dashboard``, newest first, succeeded
    runs only, at most ``DURATION_RUNS`` per kind."""
    rows = [
        (minutes, seconds, "succeeded")
        for minutes, seconds in [(60, 100), (50, 300), (40, 200), (30, 400), (20, 500), (10, 600)]
    ]
    rows.append((5, 50, "partial"))
    with ops_db.connect(MIGRATOR) as conn:
        for minutes, seconds, state in rows:
            conn.execute(
                "INSERT INTO ops.job_run (kind, worker, trigger, state, started_at, heartbeat_at, "
                "finished_at, exit_code, error_codes, worker_instance, image_revision) VALUES "
                "(%s, 'health', 'run_now', %s, now() - make_interval(mins => %s), now(), "
                "now() - make_interval(mins => %s) + make_interval(secs => %s), 0, '{}', %s, %s)",
                (DRILL, state, minutes, minutes, seconds, uuid.uuid4(), REV),
            )
    assert drill.pg.run_durations() == {DRILL: [600, 500, 400, 200, 300]}
    assert drill.pg.run_durations(limit=2) == {DRILL: [600, 500]}
