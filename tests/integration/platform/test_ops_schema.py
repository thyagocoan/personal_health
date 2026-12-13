"""Schema tests for the control store ``phi_ops`` (CONT-02).

Criteria: docs/architecture/CONTAINER_PLATFORM.md section 4.2 (tables and CHECKs; "no column holds
free text from data"), 4.6 ("a database trigger repeats the check") and the CONT-02 row of
section 16.

* The real files are contiguous, transactional, touch only schema ``ops`` and name every
  constraint; the runner applies them to an empty database (as ``--schema ops`` will), a re-run
  is a no-op, a dry run rolls back, and ``status`` and ``verify`` exit 0 for every role.
* Every CHECK constraint has a failing-insert case; a coverage test fails when a migration adds
  one without a case. Valid rows of every table are accepted.
* ``ops.enforce_codes`` refuses free text in every text, text[] and jsonb column, refuses column
  types that could carry text, and covers columns a later migration adds.
* The rule triggers: parameters against the kind's allowlist, progress keys, command and run
  state rules, a slot runs once, command retention keeps finished runs.
* Opt-in volume plans (``PHI_EXPLAIN_VOLUME``) and a backup and restore drill (``pg_dump -Fc``
  and ``pg_restore`` as the migrator, inside the disposable container).

Docker-free checks run with a plain ``pytest``; the rest need ``--postgres``. All data here is
synthetic.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from api.localdb import migrate
from api.platform import roles

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "platform" / "migrations"
MIGRATOR, DASHBOARD, RESEARCH, HEALTH, RECEIVER = roles.OPS_ROLES
T0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
REV = "1e09e0ed00b6"
FILE_ID = "0123456789abcdef0123456789abcdef"  # the 32 hex characters of <file-id>.once
TABLES = (
    "store_identity", "job_kind", "job_schedule", "job_command", "job_run", "job_log",
    "count_key", "service_heartbeat", "service_command", "secret_status", "setup_step",
    "update_finding", "migration_step", "oneshot_ack",
)
INT_SCHEMA = {"limit": {"type": "int", "min": 1, "max": 100000},
              "mode": {"type": "enum", "values": ["backfill", "reextract", "dry_run"]}}


def code_lines(path: Path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


# --------------------------------------------------------------------------- files (Docker-free)


def test_real_directory_is_contiguous_transactional_and_named():
    loaded = migrate.load_migrations(MIGRATIONS)
    assert [m.label for m in loaded] == ["0001_foundation", "0002_jobs", "0003_services",
                                              "0004_oneshot_ack", "0005_worker_upload_commands"]
    assert all(m.transactional for m in loaded)


def test_files_are_lf_utf8_without_bom():
    for path in migration_files():
        raw = path.read_bytes()
        assert b"\r\n" not in raw, path.name
        assert not raw.startswith(b"\xef\xbb\xbf"), path.name
        raw.decode("utf-8")


def test_files_touch_only_the_ops_schema_and_roles():
    for path in migration_files():
        text = code_lines(path)
        for name in re.findall(
            r"\b(?:CREATE\s+(?:TABLE|(?:UNIQUE\s+)?INDEX\s+\w+\s+ON|SCHEMA|FUNCTION)|REFERENCES"
            r"|ON\s+TABLE|ALTER\s+TABLE|TRIGGER\s+\w+\s+BEFORE\s+[\w\s]+?\s+ON)\s+([\w.]+)",
            text,
            re.IGNORECASE,
        ):
            assert name == "ops" or name.startswith("ops."), (path.name, name)
        assert not re.search(
            r"\bhealth\.|\bresearch\.|\bphi_app\b|\bphi_migrator\b|\bphi_local\b|\bphi_research",
            text,
        ), path
        assert not re.search(r"DEFAULT\s+PRIVILEGES[^;]*\bGRANT\b", text, re.IGNORECASE), path
        assert not re.search(r"INSERT\s+INTO\s+ops\.store_identity", text, re.IGNORECASE)
        assert "schema_migrations" not in text, path
        assert not re.search(r"FORCE\s+ROW\s+LEVEL", text, re.IGNORECASE), path
        # One SECURITY DEFINER function: the service-command rate limit, which must count rows
        # the inserting role cannot read.
        definers = re.findall(r"FUNCTION\s+([\w.]+)\(\)[^;]*?SECURITY\s+DEFINER", text,
                              re.IGNORECASE | re.DOTALL)
        assert definers == (["ops.service_command_rate_limit"]
                            if path.name == "0003_services.sql" else []), path
        for role in re.findall(r"\bphi_\w+", text):
            assert role in roles.OPS_ROLES, (path.name, role)


def test_every_constraint_is_named_in_the_files():
    for path in migration_files():
        text = code_lines(path)
        for match in re.finditer(r"\b(?:CHECK|PRIMARY KEY|UNIQUE|REFERENCES)\b", text):
            before = text[: match.start()]
            if re.search(r"(?:FOREIGN KEY\s*\([\w\s,]+\)\s*|CREATE\s+|WITH\s+)$", before):
                continue  # named table-level foreign key, CREATE UNIQUE INDEX, policy WITH CHECK
            assert re.search(r"CONSTRAINT\s+\w+\s*$", before), (
                path.name, text[max(0, match.start() - 80): match.end()])


# --------------------------------------------------------------------------- runner


@postgres
def test_runner_applies_every_file_to_an_empty_database(empty_ops_db, ops_kit, ops_schema):
    out = ops_kit.apply_all(empty_ops_db, schema=ops_schema)
    assert out.splitlines()[-1] == "schema at 0005"
    with empty_ops_db.connect(MIGRATOR) as conn:
        assert migrate.apply(conn, MIGRATIONS, schema="ops", expect_class="test") == 0
        rows = conn.execute(
            "SELECT version, name, applied_by FROM ops.schema_migrations ORDER BY version"
        ).fetchall()
        assert rows == [(1, "foundation", MIGRATOR), (2, "jobs", MIGRATOR),
                        (3, "services", MIGRATOR), (4, "oneshot_ack", MIGRATOR),
                        (5, "worker_upload_commands", MIGRATOR)]
        assert conn.execute("SELECT data_class FROM ops.store_identity").fetchall() == [("test",)]
    for role in roles.OPS_ROLES:
        with empty_ops_db.connect(role) as conn:
            assert migrate.verify(conn, MIGRATIONS, schema="ops", expect_class="test") == 0
            assert migrate.status(conn, MIGRATIONS, schema="ops", expect_class="test") == 0
            assert migrate.verify(conn, MIGRATIONS, schema="ops", expect_class="real") == 4


@postgres
def test_runner_dry_run_rolls_back_and_second_identity_is_refused(empty_ops_db, ops_schema):
    with empty_ops_db.connect(MIGRATOR) as conn:
        out = io.StringIO()
        code = migrate.apply(
            conn, MIGRATIONS, schema="ops", expect_class="test", dry_run=True,
            initialize=migrate.InitializeIdentity("test"), out=out,
        )
        assert code == 0, out.getvalue()
        assert conn.execute("SELECT to_regnamespace('ops')").fetchone()[0] is None
        assert migrate.apply(
            conn, MIGRATIONS, schema="ops", expect_class="test",
            initialize=migrate.InitializeIdentity("test"),
        ) == 0
        with pytest.raises(migrate.MigrationError) as refused:
            migrate.apply(
                conn, MIGRATIONS, schema="ops", expect_class="test",
                initialize=migrate.InitializeIdentity("test"),
            )
        assert refused.value.code == migrate.EXIT_REFUSED


@postgres
def test_runner_refuses_another_role_and_another_store(empty_ops_db, ops_cluster, ops_schema):
    with empty_ops_db.connect() as admin:
        admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO phi_ops_dashboard").format(
            sql.Identifier(empty_ops_db.name)))
    with empty_ops_db.connect(DASHBOARD) as conn, pytest.raises(migrate.MigrationError) as wrong:
        migrate.apply(conn, MIGRATIONS, schema="ops", expect_class="test",
                      initialize=migrate.InitializeIdentity("test"))
    assert wrong.value.code == migrate.EXIT_REFUSED
    with empty_ops_db.connect(MIGRATOR) as conn:
        conn.execute("CREATE SCHEMA health")
        with pytest.raises(migrate.MigrationError) as foreign:
            migrate.apply(conn, MIGRATIONS, schema="ops", expect_class="test",
                          initialize=migrate.InitializeIdentity("test"))
        assert foreign.value.code == migrate.EXIT_REFUSED
        assert conn.execute("SELECT to_regnamespace('ops')").fetchone()[0] is None


@postgres
def test_runner_profile_matches(ops_schema, ops_kit):
    """CONT-03's ``SCHEMAS['ops']`` (or the stand-in) is the profile this schema needs."""
    assert migrate.SCHEMAS[ops_schema] == ops_kit.ops_profile()


# --------------------------------------------------------------------------- helpers


def column_types(conn, table: str) -> dict[str, str]:
    return dict(conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a"
        " WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped",
        (f"ops.{table}",),
    ).fetchall())


def _adapt(value):
    return Jsonb(value) if isinstance(value, dict | list) and not _is_text_list(value) else value


def _is_text_list(value) -> bool:
    return isinstance(value, list) and all(item is None or isinstance(item, str) for item in value)


def insert(conn, table: str, row: dict, *, returning: str | None = None):
    """INSERT one row with every value cast to its column type (lists of str are text[])."""
    types = column_types(conn, table)
    names = list(row)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier("ops", table),
        sql.SQL(", ").join(map(sql.Identifier, names)),
        sql.SQL(", ").join(sql.SQL("%s::{}").format(sql.SQL(types[name])) for name in names),
    )
    if returning:
        statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    values = [
        Jsonb(value) if types[name] == "jsonb" and value is not None else value
        for name, value in row.items()
    ]
    cursor = conn.execute(statement, values)
    return cursor.fetchone()[0] if returning else None


KINDS = {
    "research.daily": {
        "worker": "research", "schedulable": True, "max_minutes": 240,
        "params_schema": {"backfill_years": {"type": "int", "min": 0, "max": 6}},
        "exclusive_group": "research.index",
        "counter_keys": ["requests", "fetched", "new_items", "spend_microusd", "source_pubmed",
                         "items"],
        "web_allowed": True,
    },
    "research.intervals": {
        "worker": "research", "schedulable": False, "max_minutes": 600,
        "params_schema": INT_SCHEMA, "exclusive_group": "research.index",
        "counter_keys": ["requests"], "web_allowed": True,
    },
    "backup.scheduled": {
        "worker": "health", "schedulable": True, "max_minutes": 120, "params_schema": {},
        "exclusive_group": "storage", "counter_keys": ["bytes", "files"], "web_allowed": True,
    },
    "receiver.rotate_token": {
        "worker": "health", "schedulable": False, "max_minutes": 5, "params_schema": {},
        "exclusive_group": "storage", "counter_keys": [], "web_allowed": True,
    },
    "restore.into_empty": {
        "worker": "health", "schedulable": False, "max_minutes": 240, "params_schema": {},
        "exclusive_group": "storage", "web_allowed": True,
    },
    "migration.sqlite_import": {
        "worker": "health", "schedulable": False, "max_minutes": 600,
        "params_schema": {"mode": {"type": "enum", "values": ["dry_run", "apply"]}},
        "exclusive_group": "storage", "counter_keys": ["stores"], "web_allowed": False,
    },
}
COUNT_KEYS = {
    "counters:receiver": ["spool_depth", "uploads_paused", "pool"],
    "counters:dashboard": ["pool"],
    "counters:research-worker": ["queue"],
    "counters:health-worker": ["queue"],
    "migration:clinical": ["documents", "results"],
}


def seed(conn) -> None:
    """The job catalogue and two schedules, as init writes them (owner, no row security)."""
    for kind, spec in KINDS.items():
        insert(conn, "job_kind", {"kind": kind, **spec})
    for kind, at in (("research.daily", dtime(14, 30)), ("backup.scheduled", dtime(13, 0))):
        insert(conn, "job_schedule", {"kind": kind, "enabled": True, "local_time": at,
                                      "revision": 1})
    for scope, keys in COUNT_KEYS.items():
        for key in keys:
            insert(conn, "count_key", {"scope": scope, "key": key})


def command_row(**overrides) -> dict:
    return {"kind": "research.intervals", "worker": "research", "action": "run_now",
            "params": {"mode": "backfill", "limit": 100}, "source": "web", **overrides}


def run_row(**overrides) -> dict:
    return {
        "kind": "research.daily", "worker": "research", "trigger": "schedule",
        "scheduled_for": T0, "state": "running", "started_at": T0,
        "heartbeat_at": T0 + timedelta(minutes=1), "error_codes": [],
        "progress": {"phase": "fetch", "step": 1, "steps": 3, "counts": {"requests": 2}},
        "worker_instance": uuid.uuid4(), "image_revision": REV, **overrides,
    }


def valid_rows(ctx: dict) -> dict[str, dict]:
    claimed = {"claimed_at": T0, "claimed_by": uuid.uuid4()}
    return {
        "store_identity": {"singleton": True, "instance_id": uuid.uuid4(), "data_class": "test"},
        "job_kind": {"kind": "test.kind", "worker": "health", "schedulable": True,
                     "max_minutes": 60, "params_schema": INT_SCHEMA,
                     "exclusive_group": "storage", "counter_keys": ["bytes"]},
        "job_schedule": {"kind": "research.intervals", "enabled": True,
                         "local_time": dtime(9, 15), "weekdays": 64, "months": 585,
                         "first_week_only": True, "catch_up_hours": 20, "paused": False,
                         "revision": 1, "updated_at": T0},
        "job_command": command_row(requested_at=T0, expires_at=T0 + timedelta(minutes=15)),
        "job_command_claimed": command_row(requested_at=T0, expires_at=T0 + timedelta(minutes=15),
                                           outcome="rejected", outcome_code="busy", **claimed),
        "job_run": run_row(scheduled_for=T0 + timedelta(days=1)),
        "job_log": {"run_id": ctx["run_id"], "seq": 2, "at": T0, "level": "info",
                    "code": "source.done", "counts": {"source_pubmed": 1, "items": 42}},
        "service_heartbeat": {"service": "receiver", "instance_id": uuid.uuid4(),
                              "started_at": T0, "heartbeat_at": T0 + timedelta(seconds=15),
                              "image_revision": REV, "state": "ok", "reason_codes": [],
                              "counters": {"spool_depth": 0, "uploads_paused": 0,
                                           "pool": 1}},
        "count_key": {"scope": "migration:clinical", "key": "reviews"},
        "service_command": {"service": "receiver", "action": "pause_uploads", "source": "web",
                            "requested_at": T0, "expires_at": T0 + timedelta(minutes=15)},
        "service_command_claimed": {"service": "receiver", "action": "restart",
                                    "source": "web", "requested_at": T0,
                                    "expires_at": T0 + timedelta(minutes=15),
                                    "outcome": "rejected", "outcome_code": "busy", **claimed},
        "secret_status": {"name": "openrouter-job", "set_at": T0, "verified_at": T0,
                          "verify_code": "ok", "limit_remaining_usd": "4.5000"},
        "setup_step": {"step": "recovery_key", "state": "done", "at": T0, "code": None},
        "update_finding": {"component": "pypi:cryptography", "kind": "advisory",
                           "current": "44.0.1", "available": "44.0.2",
                           "advisory_ids": ["GHSA-abcd-1234-efgh", "CVE-2026-12345"],
                           "severity": "high", "checked_at": T0},
        "migration_step": {"store": "clinical", "phase": "d", "state": "done",
                           "counts": {"documents": 3}, "digest_matches": 3,
                           "digest_total": 3, "at": T0},
        "oneshot_ack": {"channel": "keyin_confirm", "file_id": FILE_ID, "code": "consumed",
                        "at": T0},
    }


def setup_ctx(conn) -> dict:
    """Seed the catalogue plus one command and one run the cases can point at."""
    seed(conn)
    command_id = insert(conn, "job_command", command_row(), returning="id")
    run_id = insert(conn, "job_run", run_row(), returning="id")
    insert(conn, "job_log", {"run_id": run_id, "seq": 1, "at": T0, "level": "info",
                             "code": "run.start"})
    return {"command_id": command_id, "run_id": run_id}


def base_table(key: str) -> str:
    return key.removesuffix("_claimed")


@postgres
def test_valid_rows_of_every_table_are_accepted(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        conn.execute("DELETE FROM ops.store_identity")
        rows = valid_rows(ctx)
        for key, row in rows.items():
            insert(conn, base_table(key), row)
        for table in TABLES:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("ops", table))
            ).fetchone()[0] >= 1, table
        # Edge values that are still codes.
        insert(conn, "job_command", command_row(params={}))
        insert(conn, "job_command", command_row(kind="research.daily", action="pause",
                                                params={}))
        insert(conn, "job_run", run_row(
            trigger="run_now", scheduled_for=None, state="succeeded", exit_code=0,
            finished_at=T0 + timedelta(minutes=5), progress={}, error_codes=["storage-error:x"],
        ))
        insert(conn, "update_finding", {"component": "base:python", "kind": "digest",
                                        "current": "3.12.8-slim-trixie",
                                        "available": "3.12.9-slim-trixie", "checked_at": T0})
        insert(conn, "job_command", command_row(kind="migration.sqlite_import", worker="health",
                                                params={"mode": "dry_run"}, source="exec"))


# --------------------------------------------------------------------------- CHECK constraints

C = {"claimed_at": T0, "claimed_by": uuid.UUID(int=7)}
# constraint name -> list of (valid_rows key, overrides). Each case trips only its constraint
# with code-shaped values, so the codes trigger (which fires first) lets it through.
CASES: dict[str, list[tuple[str, dict]]] = {
    "store_identity_singleton_check": [("store_identity", {"singleton": False})],
    "store_identity_data_class_check": [("store_identity", {"data_class": "research"})],
    "job_kind_kind_check": [("job_kind", {"kind": "research"}),
                            ("job_kind", {"kind": "a.b"})],
    "job_kind_worker_check": [("job_kind", {"worker": "web"})],
    "job_kind_max_minutes_check": [("job_kind", {"max_minutes": 0}),
                                   ("job_kind", {"max_minutes": 1441})],
    "job_kind_params_schema_check": [
        ("job_kind", {"params_schema": {"limit": {"type": "int", "min": 5, "max": 1}}}),
        ("job_kind", {"params_schema": {"limit": {"type": "int", "min": 1}}}),
        ("job_kind", {"params_schema": {"limit": {"type": "int", "min": 1, "max": 2,
                                                  "step": 1}}}),
        ("job_kind", {"params_schema": {"mode": {"type": "enum", "values": []}}}),
        ("job_kind", {"params_schema": {"mode": {"type": "enum", "values": ["a", "a"]}}}),
        ("job_kind", {"params_schema": {"mode": {"type": "enum", "values": [1]}}}),
        ("job_kind", {"params_schema": {"mode": {"type": "text"}}}),
        ("job_kind", {"params_schema": {"mode": "int"}}),
        ("job_kind", {"params_schema": ["limit"]}),
    ],
    "job_kind_exclusive_group_check": [("job_kind", {"exclusive_group": "storage.a.b"})],
    "job_kind_web_allowed_check": [("job_kind", {"kind": "migration.verify",
                                                 "web_allowed": True})],
    "job_kind_counter_keys_check": [("job_kind", {"counter_keys": ["Requests"]}),
                                    ("job_kind", {"counter_keys": ["1st"]})],
    "job_schedule_local_time_check": [("job_schedule", {"local_time": dtime(14, 30, 15)})],
    "job_schedule_weekdays_check": [("job_schedule", {"weekdays": 0}),
                                    ("job_schedule", {"weekdays": 128})],
    "job_schedule_months_check": [("job_schedule", {"months": 4096}),
                                  ("job_schedule", {"months": 0})],
    "job_schedule_catch_up_hours_check": [("job_schedule", {"catch_up_hours": 169})],
    "job_schedule_revision_check": [("job_schedule", {"revision": 0})],
    "job_command_worker_check": [("job_command", {"worker": "web"})],
    "job_command_action_check": [("job_command", {"action": "restart", "params": {}})],
    "job_command_params_check": [("job_command", {"kind": "nope.kind", "params": ["mode"]})],
    "job_command_source_check": [("job_command", {"source": "cli"})],
    "job_command_outcome_check": [("job_command", {**C, "outcome": "done"})],
    "job_command_outcome_code_check": [
        ("job_command", {**C, "outcome": "rejected", "outcome_code": "Busy"})],
    "job_command_params_action_check": [("job_command", {"action": "cancel",
                                                         "params": {"limit": 5}})],
    "job_command_claim_check": [("job_command", {"claimed_at": T0}),
                                ("job_command", {"claimed_by": uuid.UUID(int=7)})],
    "job_command_decided_check": [("job_command", {"outcome": "accepted"})],
    "job_command_expires_check": [
        ("job_command", {"expires_at": T0}),
        ("job_command", {"expires_at": T0 + timedelta(days=1, seconds=1)})],
    "job_command_expiry_check": [
        ("job_command", {"outcome": "accepted", "claimed_at": T0 + timedelta(minutes=16),
                         "claimed_by": uuid.UUID(int=7)}),
        ("job_command", {"outcome": "expired", "claimed_at": T0 + timedelta(minutes=1),
                         "claimed_by": uuid.UUID(int=7)})],
    "job_command_outcome_shape_check": [
        ("job_command", {"outcome_code": "busy"}),
        ("job_command", {**C, "outcome": "rejected", "outcome_code": None})],
    "job_run_worker_check": [("job_run", {"worker": "web"})],
    "job_run_trigger_check": [("job_run", {"trigger": "manual", "scheduled_for": None})],
    "job_run_state_check": [("job_run", {"state": "done",
                                         "finished_at": T0 + timedelta(hours=1)})],
    "job_run_error_codes_check": [("job_run", {"error_codes": ["Storage"]}),
                                  ("job_run", {"error_codes": ["x"] * 33})],
    "job_run_progress_check": [
        ("job_run", {"progress": {"phase": "fetch", "step": 4, "steps": 3}}),
        ("job_run", {"progress": {"phase": "fetch:all"}}),
        ("job_run", {"progress": {"stage": "fetch"}}),
        ("job_run", {"progress": {"step": "one"}}),
        ("job_run", {"progress": {"phase": 3}}),
        ("job_run", {"progress": {"counts": {"requests": "two"}}}),
        ("job_run", {"progress": ["fetch"]}),
    ],
    "job_run_image_revision_check": [("job_run", {"image_revision": "ABCDEF1"}),
                                     ("job_run", {"image_revision": "abc12"})],
    "job_run_finished_check": [("job_run", {"finished_at": T0 + timedelta(hours=1)}),
                               ("job_run", {"state": "succeeded"})],
    "job_run_times_check": [("job_run", {"heartbeat_at": T0 - timedelta(minutes=1)}),
                            ("job_run", {"state": "failed_internal",
                                         "finished_at": T0 - timedelta(minutes=1)})],
    "job_run_slot_check": [("job_run", {"scheduled_for": None}),
                           ("job_run", {"trigger": "run_now"})],
    "job_run_exit_code_check": [("job_run", {"exit_code": 0}),
                                ("job_run", {"state": "succeeded", "exit_code": 256,
                                             "finished_at": T0 + timedelta(hours=1)})],
    "job_run_command_check": [("job_run", {"command_id": "<command_id>"})],
    "job_log_seq_check": [("job_log", {"seq": 2001}), ("job_log", {"seq": 0})],
    "job_log_level_check": [("job_log", {"level": "debug"})],
    "job_log_code_check": [("job_log", {"code": "Source.done"}),
                           ("job_log", {"code": "source:done"})],
    "job_log_counts_check": [("job_log", {"counts": {"items": "many"}}),
                             ("job_log", {"counts": [1]})],
    "service_heartbeat_service_check": [("service_heartbeat", {"service": "qdrant",
                                                               "counters": {}})],
    "service_heartbeat_image_revision_check": [
        ("service_heartbeat", {"image_revision": "v1.2"})],
    "service_heartbeat_state_check": [("service_heartbeat", {"state": "stale"})],
    "service_heartbeat_reason_codes_check": [
        ("service_heartbeat", {"reason_codes": ["Spool"]})],
    "service_heartbeat_counters_check": [("service_heartbeat", {"counters": [1]}),
                                         ("service_heartbeat", {"counters": {"pool": "ok"}})],
    "service_heartbeat_times_check": [
        ("service_heartbeat", {"heartbeat_at": T0 - timedelta(seconds=1)})],
    "service_command_service_check": [("service_command", {"service": "qdrant",
                                                           "action": "restart"})],
    "service_command_action_check": [("service_command", {"action": "stop"})],
    "service_command_source_check": [("service_command", {"source": "init"})],
    "service_command_outcome_check": [("service_command", {**C, "outcome": "done"})],
    "service_command_outcome_code_check": [
        ("service_command", {**C, "outcome": "rejected", "outcome_code": "Busy"})],
    "service_command_action_service_check": [("service_command", {"service": "dashboard"})],
    "service_command_claim_check": [("service_command", {"claimed_at": T0})],
    "service_command_decided_check": [("service_command", {"outcome": "accepted"})],
    "service_command_expires_check": [("service_command", {"expires_at": T0})],
    "service_command_expiry_check": [
        ("service_command", {"outcome": "accepted", "claimed_at": T0 + timedelta(minutes=16),
                             "claimed_by": uuid.UUID(int=7)}),
        ("service_command", {"outcome": "expired", "claimed_at": T0,
                             "claimed_by": uuid.UUID(int=7)})],
    "count_key_scope_check": [("count_key", {"scope": "counters:qdrant"}),
                              ("count_key", {"scope": "migration:records"}),
                              ("count_key", {"scope": "clinical"})],
    "count_key_key_check": [("count_key", {"key": "Reviews"})],
    "service_command_outcome_shape_check": [
        ("service_command", {"outcome_code": "busy"}),
        ("service_command", {**C, "outcome": "rejected", "outcome_code": None})],
    "secret_status_name_check": [("secret_status", {"name": "OpenRouter"}),
                                 ("secret_status", {"name": "ab"}),
                                 ("secret_status", {"name": "a" * 49})],
    "secret_status_verify_code_check": [("secret_status", {"verify_code": "Invalid"})],
    "secret_status_verified_check": [("secret_status", {"set_at": None})],
    "secret_status_verify_shape_check": [("secret_status", {"verified_at": None,
                                                            "set_at": None})],
    "setup_step_step_check": [("setup_step", {"step": "Recovery"})],
    "setup_step_state_check": [("setup_step", {"state": "pending"})],
    "setup_step_code_check": [("setup_step", {"code": "Bad"})],
    "setup_step_at_check": [("setup_step", {"at": None})],
    "update_finding_component_check": [("update_finding", {"component": "PyPI:x"})],
    "update_finding_kind_check": [("update_finding", {"kind": "cve", "advisory_ids": [],
                                                      "severity": None})],
    "update_finding_current_check": [("update_finding", {"current": "1/2"})],
    "update_finding_available_check": [("update_finding", {"available": "1/2"})],
    "update_finding_advisory_ids_check": [
        ("update_finding", {"advisory_ids": ["ghsa-abcd-1234"]}),
        ("update_finding", {"advisory_ids": ["GHSA"]})],
    "update_finding_severity_check": [("update_finding", {"severity": "severe"})],
    "update_finding_shape_check": [
        ("update_finding", {"severity": None}),
        ("update_finding", {"advisory_ids": []}),
        ("update_finding", {"kind": "digest"}),
        ("update_finding", {"kind": "release", "advisory_ids": [], "severity": None,
                            "available": None})],
    "migration_step_store_check": [("migration_step", {"store": "records", "counts": {}})],
    "migration_step_phase_check": [("migration_step", {"phase": "g"}),
                                   ("migration_step", {"phase": "apply"})],
    "migration_step_state_check": [("migration_step", {"state": "ok"})],
    "migration_step_counts_check": [("migration_step", {"counts": {"documents": "x"}})],
    "migration_step_digests_check": [("migration_step", {"digest_matches": 4}),
                                     ("migration_step", {"digest_total": None}),
                                     ("migration_step", {"digest_matches": None}),
                                     ("migration_step", {"digest_matches": -1})],
    "oneshot_ack_channel_check": [("oneshot_ack", {"channel": "handoff"}),
                                  ("oneshot_ack", {"channel": "keyin_export"})],
    "oneshot_ack_file_id_check": [("oneshot_ack", {"file_id": FILE_ID.upper()}),
                                  ("oneshot_ack", {"file_id": FILE_ID[:31]}),
                                  ("oneshot_ack", {"file_id": FILE_ID + "0"}),
                                  ("oneshot_ack", {"file_id": FILE_ID[:-5] + ".once"})],
    "oneshot_ack_code_check": [("oneshot_ack", {"code": "refused"}),
                               ("oneshot_ack", {"code": "read"})],
}


@postgres
def test_every_check_constraint_has_a_failing_case(ops_db):
    with ops_db.connect(MIGRATOR) as conn:
        names = {
            row[0] for row in conn.execute(
                "SELECT conname FROM pg_constraint WHERE contype = 'c'"
                " AND connamespace = 'ops'::regnamespace")
        }
    assert names == set(CASES)


@postgres
@pytest.mark.parametrize(
    ("constraint", "key", "overrides"),
    [(name, key, overrides) for name, cases in CASES.items() for key, overrides in cases],
    ids=[f"{name}-{i}" for name, cases in CASES.items() for i in range(len(cases))],
)
def test_check_constraint_refuses(ops_db, constraint, key, overrides):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        if key == "store_identity":
            conn.execute("DELETE FROM ops.store_identity")
        row = {**valid_rows(ctx)[key], **{
            name: ctx[value[1:-1]] if isinstance(value, str) and value.startswith("<") else value
            for name, value in overrides.items()
        }}
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, base_table(key), row)
        assert refused.value.diag.constraint_name == constraint


# --------------------------------------------------------------------------- codes-only trigger

WORDS = "Maria Silva"  # a synthetic name: free text that must never be stored
# (valid_rows key, column, value): each is refused by ops.enforce_codes before any CHECK.
FREE_TEXT = [
    ("job_kind", "kind", "research daily"),
    ("job_kind", "exclusive_group", WORDS),
    ("job_kind", "counter_keys", ["ok", "two words"]),
    ("job_kind", "counter_keys", ["ok", None]),
    ("job_kind", "counter_keys", ["a" * 97]),
    ("job_kind", "params_schema", {"limit": {"type": "Int", "min": 1, "max": 2}}),
    ("job_command", "params", {"mode": WORDS}),
    ("job_command", "params", {"mode": "backfill", "limit": 1.5}),
    ("job_command", "params", {"limit": 1.0}),
    ("job_command", "params", {"Mode": "backfill"}),
    ("job_command", "params", {"mode": None}),
    ("job_command", "params", {"mode": True}),
    ("job_command", "params", {"limit": 9007199254740992}),
    ("job_command", "outcome_code", "busy now"),
    ("job_run", "progress", {"phase": "a b"}),
    ("job_run", "progress", {"counts": {"a": {"b": {"c": {"d": 1}}}}}),
    ("job_run", "progress", {"counts": {f"k{i}": i for i in range(600)}}),
    ("job_run", "progress", {"phase": "x" * 65}),
    ("job_run", "error_codes", ["storage error"]),
    ("job_run", "error_codes", [WORDS]),
    ("job_run", "image_revision", "abc def"),
    ("job_log", "code", "Patient name"),
    ("job_log", "counts", {"items": 10 ** 20}),
    ("job_log", "counts", {"items": -1}),
    ("job_log", "counts", {"items": True}),
    ("service_heartbeat", "counters", {"pool": False}),
    ("job_log", "counts", {"items": [["a b"]]}),
    ("service_heartbeat", "counters", {"note": "free text here"}),
    ("service_heartbeat", "counters", {f"k{i}": 1 for i in range(65)}),
    ("job_run", "progress", {"counts": {f"k{i:060d}": 2 ** 52 for i in range(60)}}),
    ("service_heartbeat", "reason_codes", ["été"]),
    ("service_heartbeat", "image_revision", "1e09e0e\n"),
    ("secret_status", "name", "sk-or-v1-abc def"),
    ("secret_status", "verify_code", "invalid key"),
    ("setup_step", "code", "x\ny"),
    ("oneshot_ack", "file_id", "../../secrets/store-key"),
    ("oneshot_ack", "code", "consumed by owner"),
    ("setup_step", "step", "<script>"),
    ("update_finding", "current", "version 1"),
    ("update_finding", "advisory_ids", ["CVE 2026"]),
    ("migration_step", "store", "store name"),
    ("migration_step", "counts", {"documents": WORDS}),
    ("count_key", "key", "two words"),
]


@postgres
@pytest.mark.parametrize(("key", "column", "value"), FREE_TEXT,
                         ids=[f"{k}.{c}-{i}" for i, (k, c, _) in enumerate(FREE_TEXT)])
def test_codes_trigger_refuses_free_text(ops_db, key, column, value):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        row = {**valid_rows(ctx)[key], column: value}
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, base_table(key), row)
    diag = refused.value.diag
    assert (diag.constraint_name, diag.table_name, diag.column_name) == (
        "ops_codes_only", base_table(key), column)
    assert diag.message_primary == "ops: a value is not a code"
    assert WORDS not in str(refused.value) and "words" not in str(refused.value)


@postgres
def test_codes_trigger_also_checks_updates_and_identity(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        for statement, params in (
            ("UPDATE ops.store_identity SET data_class = %s", ("te st",)),
            ("UPDATE ops.job_run SET error_codes = %s WHERE id = %s", ([WORDS], ctx["run_id"])),
            ("UPDATE ops.job_run SET progress = %s WHERE id = %s",
             (Jsonb({"phase": WORDS}), ctx["run_id"])),
        ):
            with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
                conn.execute(statement, params)
            assert refused.value.diag.constraint_name == "ops_codes_only"


@postgres
def test_every_table_has_the_codes_trigger_and_only_allowed_types(ops_db):
    with ops_db.connect(MIGRATOR) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'ops'::regnamespace"
            " AND c.relkind = 'r' AND c.relname <> 'schema_migrations'")}
        assert tables == set(TABLES)
        triggered = {row[0] for row in conn.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
            " WHERE t.tgfoid = 'ops.enforce_codes()'::regprocedure AND t.tgenabled = 'O'"
            " AND t.tgtype & 2 = 2 AND t.tgtype & 4 = 4 AND t.tgtype & 16 = 16")}
        assert triggered == tables  # BEFORE ROW, INSERT and UPDATE, enabled
        types = {row[0] for row in conn.execute(
            "SELECT DISTINCT format_type(a.atttypid, NULL) FROM pg_attribute a"
            " JOIN pg_class c ON c.oid = a.attrelid WHERE c.relnamespace = 'ops'::regnamespace"
            " AND c.relkind = 'r' AND c.relname <> 'schema_migrations' AND a.attnum > 0"
            " AND NOT a.attisdropped")}
        assert types <= {"text", "text[]", "jsonb", "boolean", "smallint", "integer", "bigint",
                         "numeric", "timestamp with time zone", "time without time zone", "uuid"}
        # Every text, text[] and jsonb column also has a CHECK of its own (or is a key column
        # whose CHECK is the table's).
        unchecked = conn.execute(
            "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
            " WHERE c.relnamespace = 'ops'::regnamespace AND c.relkind = 'r'"
            " AND c.relname <> 'schema_migrations' AND a.attnum > 0 AND NOT a.attisdropped"
            " AND format_type(a.atttypid, NULL) IN ('text', 'text[]', 'jsonb')"
            " AND NOT EXISTS (SELECT FROM pg_constraint k WHERE k.conrelid = c.oid"
            "   AND k.contype = 'c' AND a.attnum = ANY (k.conkey))"
            " AND NOT EXISTS (SELECT FROM pg_constraint k WHERE k.conrelid = c.oid"
            "   AND k.contype = 'f' AND a.attnum = ANY (k.conkey))"
        ).fetchall()
        assert unchecked == []


@postgres
def test_codes_trigger_covers_columns_a_later_migration_adds(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        setup_ctx(conn)
        conn.execute("ALTER TABLE ops.setup_step ADD COLUMN note text, ADD COLUMN memo varchar,"
                     " ADD COLUMN raw bytea, ADD COLUMN doc json")
        insert(conn, "setup_step", {"step": "fine", "state": "todo", "note": "a_code"})
        for column, value in (("note", WORDS), ("memo", "code"), ("raw", b"\x00"),
                              ("doc", '{"a": 1}')):
            with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
                conn.execute(
                    sql.SQL("INSERT INTO ops.setup_step (step, state, {}) VALUES ('x2', 'todo', %s)")
                    .format(sql.Identifier(column)), (value,))
            assert refused.value.diag.column_name == column


@postgres
def test_validators_directly(ops_db):
    with ops_db.connect(MIGRATOR) as conn:
        def doc(value) -> bool:
            return conn.execute("SELECT ops.is_code_document(%s)", (Jsonb(value),)).fetchone()[0]

        assert doc({}) and doc([]) and doc({"a": [1, "b"]}) and doc(5) and doc(2 ** 53 - 1)
        assert not doc(-5) and not doc(True) and not doc({"a": False}) and not doc(2 ** 53)
        assert doc({"a": {"b": {"c": 1}}})              # three levels below the top
        assert not doc({"a": {"b": {"c": {"d": 1}}}})   # four
        assert not doc([[["a b"]]]) and not doc([1.5]) and not doc([None])
        assert not doc({f"k{i}": {"x": 1} for i in range(33)})  # 66 keys in all
        assert not doc({"a-b": 1}) and not doc({"": 1}) and not doc("UPPER")
        assert conn.execute("SELECT ops.is_code_document(NULL)").fetchone()[0] is False
        assert conn.execute("SELECT ops.is_count_map(NULL)").fetchone()[0] is False
        assert conn.execute("SELECT ops.is_progress(NULL)").fetchone()[0] is False
        assert conn.execute("SELECT ops.is_params_schema(NULL)").fetchone()[0] is False
        assert conn.execute("SELECT ops.params_match(NULL, '{}')").fetchone()[0] is False
        assert conn.execute("SELECT ops.all_match(NULL, '.', 1)").fetchone()[0] is False
        assert conn.execute(
            "SELECT ops.all_match(ARRAY[['a'],['b']], '^[a-z]$', 4)").fetchone()[0] is False
        assert conn.execute("SELECT ops.all_match('{}', '^x$', 0)").fetchone()[0] is True


# --------------------------------------------------------------------------- rule triggers


def refused_by(conn, constraint: str, statement, params=()):
    with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
        conn.execute(statement, params)
    assert refused.value.diag.constraint_name == constraint


@postgres
def test_command_parameters_follow_the_kind_allowlist(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        seed(conn)
        for params in ({}, {"limit": 1}, {"limit": 100000}, {"mode": "dry_run", "limit": 5}):
            insert(conn, "job_command", command_row(params=params))
        for params in ({"limit": 0}, {"limit": 100001}, {"limit": "5"}, {"mode": "other"},
                       {"mode": ["backfill"]}, {"unknown": 1}):
            with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
                insert(conn, "job_command", command_row(params=params))
            assert refused.value.diag.constraint_name == "job_command_params_allowed", params
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "job_command", command_row(action="pause", params={}))
        assert refused.value.diag.constraint_name == "job_command_schedulable"


@postgres
def test_web_allowed_and_exec_only_kinds(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        seed(conn)
        insert(conn, "job_kind", {"kind": "research.verify", "worker": "research",
                                  "schedulable": False, "max_minutes": 5,
                                  "exclusive_group": "research"})  # web_allowed defaults off
        restore = command_row(kind="restore.into_empty", worker="health", params={})
        insert(conn, "job_command", restore)  # web-allowed; health-worker re-checks emptiness
        for row, constraint in (
            (command_row(kind="research.verify", params={}), "job_command_web_allowed"),
            (command_row(kind="migration.sqlite_import", worker="health", params={}),
             "job_command_web_allowed"),
            (command_row(kind="migration.sqlite_import", worker="health", params={},
                         source="worker"), "job_command_exec_only"),
            (command_row(kind="migration.sqlite_import", worker="health", params={},
                         source="init"), "job_command_exec_only"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
                insert(conn, "job_command", row)
            assert refused.value.diag.constraint_name == constraint
        insert(conn, "job_command", command_row(kind="research.verify", params={},
                                                source="worker"))
        insert(conn, "job_command", command_row(kind="migration.sqlite_import", worker="health",
                                                params={"mode": "apply"}, source="exec"))


@postgres
def test_commands_are_fixed_once_requested_and_final_once_decided(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        cid = ctx["command_id"]
        row = conn.execute("SELECT requested_at, expires_at FROM ops.job_command WHERE id = %s",
                           (cid,)).fetchone()
        assert row[1] - row[0] == timedelta(minutes=10)
        for statement in ("UPDATE ops.job_command SET action = 'cancel', params = '{}'",
                          "UPDATE ops.job_command SET expires_at = expires_at + interval '1 h'",
                          "UPDATE ops.job_command SET requested_at = now() - interval '1 min'"):
            refused_by(conn, "job_command_request_fixed", statement + " WHERE id = %s", (cid,))
        conn.execute("UPDATE ops.job_command SET claimed_at = now(), claimed_by = %s,"
                     " outcome = 'accepted' WHERE id = %s", (uuid.uuid4(), cid))
        refused_by(conn, "job_command_decided_final",
                   "UPDATE ops.job_command SET outcome = 'superseded' WHERE id = %s", (cid,))
        sid = insert(conn, "service_command", {"service": "receiver", "action": "restart",
                                               "source": "web"}, returning="id")
        refused_by(conn, "service_command_request_fixed",
                   "UPDATE ops.service_command SET action = 'pause_uploads' WHERE id = %s", (sid,))
        conn.execute("UPDATE ops.service_command SET claimed_at = now(), claimed_by = %s,"
                     " outcome = 'superseded', outcome_code = 'expired' WHERE id = %s",
                     (uuid.uuid4(), sid))
        refused_by(conn, "service_command_decided_final",
                   "UPDATE ops.service_command SET outcome_code = 'stale' WHERE id = %s", (sid,))


@postgres
def test_runs_move_forward_keep_identity_and_finish_once(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        rid = ctx["run_id"]
        conn.execute("UPDATE ops.job_run SET heartbeat_at = heartbeat_at + interval '15 s',"
                     " progress = %s WHERE id = %s",
                     (Jsonb({"phase": "index", "step": 2, "steps": 3,
                             "counts": {"requests": 5, "spend_microusd": 1200}}), rid))
        refused_by(conn, "job_run_state_order",
                   "UPDATE ops.job_run SET state = 'starting' WHERE id = %s", (rid,))
        refused_by(conn, "job_run_identity_fixed",
                   "UPDATE ops.job_run SET image_revision = 'abcdef0' WHERE id = %s", (rid,))
        refused_by(conn, "job_run_progress_allowed",
                   "UPDATE ops.job_run SET progress = %s WHERE id = %s",
                   (Jsonb({"counts": {"bytes": 1}}), rid))
        conn.execute("UPDATE ops.job_run SET state = 'cancelling' WHERE id = %s", (rid,))
        refused_by(conn, "job_run_state_order",
                   "UPDATE ops.job_run SET state = 'running' WHERE id = %s", (rid,))
        conn.execute("UPDATE ops.job_run SET state = 'cancelled', finished_at = now(),"
                     " exit_code = 2 WHERE id = %s", (rid,))
        refused_by(conn, "job_run_finished_final",
                   "UPDATE ops.job_run SET error_codes = '{timed_out}' WHERE id = %s", (rid,))
        refused_by(conn, "job_run_command_fixed",
                   "UPDATE ops.job_run SET command_id = %s WHERE id = %s",
                   (ctx["command_id"], rid))
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "job_run", run_row(scheduled_for=T0 + timedelta(days=3),
                                            progress={"counts": {"bytes": 1}}))
        assert refused.value.diag.constraint_name == "job_run_progress_allowed"


@postgres
def test_log_counts_and_registered_keys(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        ctx = setup_ctx(conn)
        rows = valid_rows(ctx)
        insert(conn, "job_log", {**rows["job_log"], "seq": 3,
                                 "counts": {"requests": 1, "items": 2}})
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "job_log", {**rows["job_log"], "seq": 4, "counts": {"bytes": 1}})
        assert refused.value.diag.constraint_name == "job_log_counts_allowed"
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "service_heartbeat", {**rows["service_heartbeat"],
                                               "counters": {"queue": 1}})
        assert refused.value.diag.constraint_name == "service_heartbeat_counters_allowed"
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "migration_step", {**rows["migration_step"],
                                            "counts": {"reviews": 1}})
        assert refused.value.diag.constraint_name == "migration_step_counts_allowed"
        with pytest.raises(psycopg.errors.CheckViolation) as refused, conn.transaction():
            insert(conn, "job_run", run_row(scheduled_for=T0 + timedelta(days=4),
                                            progress={"counts": {"requests": {"a": 1}}}))
        assert refused.value.diag.constraint_name == "job_run_progress_allowed"  # depth 3
        insert(conn, "count_key", {"scope": "migration:clinical", "key": "reviews"})
        insert(conn, "migration_step", {**rows["migration_step"], "counts": {"reviews": 1}})


@postgres
def test_a_slot_runs_once_and_retries_share_it(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        seed(conn)
        slot = T0 + timedelta(days=2)
        insert(conn, "job_run", run_row(scheduled_for=slot, state="unavailable", exit_code=4,
                                        finished_at=T0 + timedelta(days=2, minutes=1)))
        with pytest.raises(psycopg.errors.UniqueViolation) as twice, conn.transaction():
            insert(conn, "job_run", run_row(scheduled_for=slot, trigger="catch_up"))
        assert twice.value.diag.constraint_name == "job_run_slot_once"
        insert(conn, "job_run", run_row(scheduled_for=slot, trigger="retry"))
        insert(conn, "job_run", run_row(scheduled_for=slot, trigger="retry",
                                        started_at=T0 + timedelta(days=2, hours=1),
                                        heartbeat_at=T0 + timedelta(days=2, hours=1)))


@postgres
def test_command_retention_keeps_finished_runs(ops_db):
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        seed(conn)
        cid = insert(conn, "job_command", command_row(), returning="id")
        rid = insert(conn, "job_run", run_row(trigger="run_now", scheduled_for=None,
                                              command_id=cid, state="succeeded", exit_code=0,
                                              finished_at=T0 + timedelta(hours=1)),
                     returning="id")
        conn.execute("DELETE FROM ops.job_command WHERE id = %s", (cid,))
        assert conn.execute("SELECT command_id, state FROM ops.job_run WHERE id = %s",
                            (rid,)).fetchone() == (None, "succeeded")
        conn.execute("DELETE FROM ops.job_run WHERE id = %s", (rid,))  # 2-year retention


def age_service_commands(db, seconds: int) -> None:
    """Move every service command back in time (the migrator, request trigger off for it)."""
    with db.connect(MIGRATOR) as conn, conn.transaction():
        conn.execute("ALTER TABLE ops.service_command DISABLE TRIGGER service_command_rules")
        conn.execute("UPDATE ops.service_command SET requested_at = requested_at - %s,"
                     " expires_at = expires_at - %s",
                     (timedelta(seconds=seconds), timedelta(seconds=seconds)))
        conn.execute("ALTER TABLE ops.service_command ENABLE TRIGGER service_command_rules")


INSERT_SERVICE = ("INSERT INTO ops.service_command (service, action, source)"
                  " VALUES (%s, %s, %s)")


@postgres
def test_service_commands_are_rate_limited_per_service(ops_db):
    with ops_db.connect(MIGRATOR) as conn:
        seed(conn)
    with ops_db.connect(DASHBOARD) as conn:
        conn.execute(INSERT_SERVICE, ("receiver", "pause_uploads", "web"))
        conn.execute(INSERT_SERVICE, ("dashboard", "restart", "web"))  # another service
    with ops_db.connect(HEALTH) as conn:  # counted although the health role cannot read it
        with pytest.raises(psycopg.errors.ProgramLimitExceeded) as limited:
            conn.execute(INSERT_SERVICE, ("receiver", "restart", "worker"))
        assert limited.value.diag.constraint_name == "service_command_rate_limit"
        assert "receiver" not in str(limited.value)
    age_service_commands(ops_db, 61)
    with ops_db.connect(HEALTH) as conn:
        conn.execute(INSERT_SERVICE, ("receiver", "restart", "worker"))
    with ops_db.connect(DASHBOARD) as conn:
        with pytest.raises(psycopg.errors.ProgramLimitExceeded):
            conn.execute(INSERT_SERVICE, ("receiver", "resume_uploads", "web"))
        conn.execute(INSERT_SERVICE, ("dashboard", "restart", "web"))


# --------------------------------------------------------------------------- volume plans

VOLUME = int(os.environ.get("PHI_EXPLAIN_VOLUME") or 0)


def explain(conn, statement, params=()) -> tuple[str, float]:
    rows = conn.execute(sql.SQL("EXPLAIN (ANALYZE, BUFFERS) ") + sql.SQL(statement), params)
    plan = "\n".join(row[0] for row in rows)
    found = re.search(r"Execution Time: ([\d.]+) ms", plan)
    return plan, float(found[1]) if found else -1.0


@postgres
@pytest.mark.skipif(not VOLUME, reason="opt-in: PHI_EXPLAIN_VOLUME=<job_run rows>")
def test_query_plans_at_volume(ops_db):
    """Synthetic control rows far above realistic volume; prints every plan (run with -s)."""
    n = VOLUME
    with ops_db.connect() as admin:  # superuser: bulk load with triggers and keys off
        admin.execute("SET session_replication_role = replica")
        admin.execute(
            "INSERT INTO ops.job_kind (kind, worker, schedulable, max_minutes, exclusive_group,"
            " counter_keys, web_allowed) SELECT CASE WHEN i % 2 = 0 THEN 'research.k' ELSE"
            " 'backup.k' END || i, CASE WHEN i % 2 = 0 THEN 'research' ELSE 'health' END, true,"
            " 60, 'storage', '{items,requests}', true FROM generate_series(0, 39) AS i")
        admin.execute(
            "INSERT INTO ops.job_command (kind, worker, action, source, requested_at, expires_at,"
            " claimed_at, claimed_by, outcome) SELECT k.kind, k.worker, 'run_now', 'web', t,"
            " t + interval '10 minutes', t + interval '2 seconds', gen_random_uuid(), 'accepted'"
            " FROM generate_series(1, %s) AS i,"
            " LATERAL (SELECT now() - (i * interval '1 second') * (63072000.0 / %s) AS t) AS ts,"
            " LATERAL (SELECT kind, worker FROM ops.job_kind ORDER BY kind"
            "          OFFSET (i %% 40) LIMIT 1) AS k", (n // 2, n // 2))
        admin.execute(
            "INSERT INTO ops.job_command (kind, worker, action, source)"
            " SELECT CASE WHEN i % 2 = 0 THEN 'research.k0' ELSE 'backup.k1' END,"
            " CASE WHEN i % 2 = 0 THEN 'research' ELSE 'health' END, 'run_now', 'web'"
            " FROM generate_series(1, 40) AS i")
        admin.execute(
            "INSERT INTO ops.job_run (kind, worker, trigger, command_id, state, started_at,"
            " heartbeat_at, finished_at, exit_code, progress, worker_instance, image_revision)"
            " SELECT 'research.k' || (2 * (i %% 20)), 'research', 'run_now',"
            " CASE WHEN i %% 10 = 0 THEN i / 2 END, 'succeeded', t, t + interval '1 min',"
            " t + interval '5 min', 0, '{\"counts\": {\"items\": 3}}', gen_random_uuid(), %s"
            " FROM generate_series(1, %s) AS i,"
            " LATERAL (SELECT now() - (i * interval '1 second') * (63072000.0 / %s) AS t) AS ts",
            (REV, n // 2, n // 2))
        admin.execute(
            "INSERT INTO ops.job_run (kind, worker, trigger, state, started_at, heartbeat_at,"
            " finished_at, exit_code, worker_instance, image_revision)"
            " SELECT 'backup.k' || (2 * (i %% 20) + 1), 'health', 'run_now',"
            " CASE WHEN i <= 3 THEN 'running' ELSE 'succeeded' END, t, t + interval '1 min',"
            " CASE WHEN i > 3 THEN t + interval '5 min' END, CASE WHEN i > 3 THEN 0 END,"
            " gen_random_uuid(), %s FROM generate_series(1, %s) AS i,"
            " LATERAL (SELECT now() - (i * interval '1 second') * (63072000.0 / %s) AS t) AS ts",
            (REV, n - n // 2, n - n // 2))
        admin.execute(
            "INSERT INTO ops.job_log (run_id, seq, at, level, code, counts)"
            " SELECT r.id, s, r.started_at, 'info', 'source.done', '{\"items\": 1}'"
            " FROM ops.job_run AS r, generate_series(1, 2) AS s")
        admin.execute("SET session_replication_role = origin")
        admin.execute("VACUUM (ANALYZE) ops.job_kind, ops.job_command, ops.job_run, ops.job_log")
        sizes = admin.execute(
            "SELECT relname, n_live_tup FROM pg_stat_user_tables WHERE schemaname = 'ops'"
            " AND relname IN ('job_command', 'job_run', 'job_log') ORDER BY relname").fetchall()
        busiest = admin.execute("SELECT kind FROM ops.job_run GROUP BY kind"
                                " ORDER BY count(*) DESC LIMIT 1").fetchone()[0]
        old_run = admin.execute("SELECT max(id) FROM ops.job_run WHERE worker = 'research'"
                                ).fetchone()[0]
    print(f"\nvolume {sizes}")
    cases = [
        (DASHBOARD, "claim queue (research)", "job_command_queue_idx",
         ("SELECT id, kind, action, params FROM ops.job_command WHERE worker = 'research'"
          " AND claimed_at IS NULL AND requested_at >= now() - interval '1 hour'"
          " AND expires_at > now() ORDER BY requested_at, id LIMIT 10"), ()),
        (RESEARCH, "claim queue, own role, FOR UPDATE SKIP LOCKED", "job_command_queue_idx",
         ("SELECT id, kind, action, params FROM ops.job_command WHERE worker = 'research'"
          " AND claimed_at IS NULL AND requested_at >= now() - interval '1 hour'"
          " AND expires_at > now() ORDER BY requested_at, id LIMIT 10 FOR UPDATE SKIP LOCKED"),
         ()),
        (DASHBOARD, "runs of a kind, newest 20", "job_run_kind_started_idx",
         ("SELECT id, state, started_at, finished_at, exit_code, error_codes FROM ops.job_run"
          " WHERE kind = %s ORDER BY started_at DESC, id DESC LIMIT 20"), (busiest,)),
        (DASHBOARD, "last run per kind", "job_run_kind_started_idx",
         ("SELECT k.kind, r.state, r.started_at FROM ops.job_kind AS k LEFT JOIN LATERAL"
          " (SELECT state, started_at FROM ops.job_run AS r WHERE r.kind = k.kind"
          "  ORDER BY started_at DESC, id DESC LIMIT 1) AS r ON true"), ()),
        (RESEARCH, "catch-up check", "job_run_kind_started_idx",
         "SELECT EXISTS (SELECT FROM ops.job_run WHERE kind = %s AND started_at >= %s)",
         (busiest, datetime.now(UTC) - timedelta(hours=20))),
        (HEALTH, "stale runs at worker start", "job_run_active_idx",
         ("SELECT id FROM ops.job_run WHERE worker = 'health' AND finished_at IS NULL"
          " AND heartbeat_at < now() - interval '120 seconds'"), ()),
        (DASHBOARD, "log tail of a run", "job_log_pkey",
         ("SELECT seq, at, level, code, counts FROM ops.job_log WHERE run_id = %s"
          " ORDER BY seq DESC LIMIT 200"), (old_run,)),
        (RESEARCH, "log tail of a run, own role", "job_log_pkey",
         ("SELECT seq, at, level, code, counts FROM ops.job_log WHERE run_id = %s"
          " ORDER BY seq DESC LIMIT 200"), (old_run,)),
    ]
    for role, label, index, statement, params in cases:
        with ops_db.connect(role) as conn, conn.transaction(force_rollback=True):
            plan, ms = explain(conn, statement, params)
        print(f"\n--- {label} as {role}: {ms:.3f} ms\n{plan}")
        assert index in plan, label
        assert ms < 50, label
    with ops_db.connect(MIGRATOR) as conn, conn.transaction(force_rollback=True):
        for label, statement in (
            ("daily command prune (one day of rows)",
             ("DELETE FROM ops.job_command WHERE requested_at < now() - interval '30 days'"
              " AND requested_at >= now() - interval '31 days'")),
            ("daily log prune (one day of rows)",
             ("DELETE FROM ops.job_log WHERE at < now() - interval '30 days'"
              " AND at >= now() - interval '31 days'")),
        ):
            plan, ms = explain(conn, statement)
            print(f"\n--- {label} as {MIGRATOR}: {ms:.3f} ms\n{plan}")
    # Trigger cost: 2,000 log lines through every trigger, as the health worker.
    with ops_db.connect(HEALTH) as conn:
        run = conn.execute(
            "INSERT INTO ops.job_run (kind, worker, trigger, state, started_at, heartbeat_at,"
            " worker_instance, image_revision) VALUES ('backup.k1', 'health', 'run_now',"
            " 'running', now(), now(), %s, %s) RETURNING id", (uuid.uuid4(), REV)).fetchone()[0]
        started = time.perf_counter()
        with conn.transaction(), conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO ops.job_log (run_id, seq, at, level, code, counts)"
                " VALUES (%s, %s, now(), 'info', 'source.done', %s)",
                [(run, seq, Jsonb({"items": seq, "requests": 1})) for seq in range(1, 2001)])
        per_row = (time.perf_counter() - started) / 2000 * 1e6
    print(f"\n--- 2,000 job_log inserts with triggers as {HEALTH}: {per_row:.0f} us per row")


# --------------------------------------------------------------------------- backup and restore


def _docker_pg(server, *args, input_bytes=None, password=None):
    env = {**os.environ, "PGPASSWORD": password} if password else None
    return subprocess.run(
        [server.docker_cli or "docker", "exec", "-i", "-e", "PGPASSWORD", server.container_id,
         *args],
        input=input_bytes, capture_output=True, timeout=300, env=env, check=False,
    )


@postgres
def test_backup_and_restore_drill_as_the_migrator(ops_db, ops_cluster, ops_kit):
    """``pg_dump -Fc`` as phi_ops_migrator (row security on, owner bypasses it), then
    ``pg_restore --no-owner`` as the migrator into a fresh provisioned database. The password
    travels in the environment of the docker CLI, never on a command line."""
    server = ops_cluster.server
    if server.container_id is None:
        pytest.skip("the drill runs pg_dump inside the disposable container")
    with ops_db.connect(MIGRATOR) as conn:
        ctx = setup_ctx(conn)
        for key, row in valid_rows(ctx).items():
            if key != "store_identity":
                insert(conn, base_table(key), row)
    password = ops_cluster.passwords[MIGRATOR]
    dumped = _docker_pg(server, "pg_dump", "-Fc", "-h", "127.0.0.1", "-U", MIGRATOR,
                        "-d", ops_db.name, password=password)
    assert dumped.returncode == 0, dumped.stderr.decode(errors="replace")[-400:]
    assert password.encode() not in dumped.stdout
    target = ops_kit.new_ops_db(ops_cluster, None)
    try:
        restored = _docker_pg(server, "pg_restore", "--exit-on-error", "--no-owner", "-h",
                              "127.0.0.1", "-U", MIGRATOR, "-d", target.name,
                              input_bytes=dumped.stdout, password=password)
        assert restored.returncode == 0, restored.stderr.decode(errors="replace")[-400:]

        def snapshot(db):
            with db.connect() as conn:
                counts = {t: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
                    sql.Identifier("ops", t))).fetchone()[0] for t in TABLES}
                identity = conn.execute(
                    "SELECT instance_id, data_class FROM ops.store_identity").fetchall()
                policies = conn.execute("SELECT count(*) FROM pg_policies"
                                        " WHERE schemaname = 'ops'").fetchone()[0]
                triggers = conn.execute(
                    "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
                    " WHERE c.relnamespace = 'ops'::regnamespace AND NOT t.tgisinternal"
                ).fetchone()[0]
                acl = conn.execute(
                    "SELECT relname, relacl::text, relrowsecurity FROM pg_class"
                    " WHERE relnamespace = 'ops'::regnamespace AND relkind = 'r'"
                    " ORDER BY relname").fetchall()
            return counts, identity, policies, triggers, acl

        assert snapshot(target) == snapshot(ops_db)
        for role in roles.OPS_ROLES:
            with target.connect(role) as conn:
                assert migrate.verify(conn, MIGRATIONS, schema="ops", expect_class="test") == 0
        with target.connect(RESEARCH) as conn:
            assert {r[0] for r in conn.execute("SELECT worker FROM ops.job_run")} == {"research"}
        with target.connect(MIGRATOR) as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE ops.setup_step SET code = %s", (WORDS,))
    finally:
        server.drop_database(target.name)
