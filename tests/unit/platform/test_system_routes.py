"""CONT-09: the System page API (CONTAINER_PLATFORM.md 2.5, 4.7 to 4.11, 6, 7.3, 7.4).

``phi_ops`` is the in-memory :class:`FakeOps`; the one-shot volumes are temporary folders.
Recovery keys are synthetic (random bytes made here) and must never reach a job parameter,
an ops row or a log line.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from api.askme.ledger import LedgerError
from api.localdb.askme_store import InvalidAskMeInput
from api.localdb.contracts import RevisionConflict
from api.platform import backup_jobs, jobs, ops_store, secrets_api, system_routes, trust
from api.research import share_switch

BASE = "/v1/system"
ORIGIN = "http://127.0.0.1:3110"
PEER = "172.29.31.1"
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def container_rule(**values: str) -> trust.PeerRule:
    gateway = format(struct.unpack("<L", socket.inet_aton(PEER))[0], "08X")
    table = (
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        f"eth0\t00000000\t{gateway}\t0003\t0\t0\t0\t00000000\n"
    )
    environ = {"PHI_RUNTIME": "container", "PHI_EDGE_DASHBOARD_SUBNET": "172.29.31.0/29",
               **values}  # fmt: skip
    return trust.container_rule("dashboard", environ=environ, read_routes=lambda: table)


def owner_client(app: FastAPI, peer: str = PEER) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:3110", client=(peer, 50000))


def writes() -> dict[str, str]:
    return {"Origin": ORIGIN}


def reveal_headers() -> dict[str, str]:
    return {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}


class DbRateLimit(Exception):
    """A driver error carrying SQLSTATE 54000, like the service-command trigger raises."""

    sqlstate = "54000"


RESET_SPEC = jobs.JobSpec(
    kind="health.reset_store",
    worker="health",
    argv=("api.platform.selftest", "reset"),
    max_minutes=5,
    params={"scope": jobs.EnumParam(("askme", "research", "all"), flag="--scope")},
)


def registry() -> jobs.Registry:
    specs = {spec.kind: spec for spec in backup_jobs.JOBS}
    specs[RESET_SPEC.kind] = RESET_SPEC
    return jobs.Registry(specs)


class FakeOps:
    """The :class:`system_routes.PgOps` methods over dictionaries."""

    def __init__(self) -> None:
        self.registry = registry()
        self.heartbeats: dict[str, dict[str, Any]] = {}
        self.steps: dict[str, dict[str, Any]] = {}
        self.overview: list[dict[str, Any]] = []
        self.queued: list[tuple[str, str, Any]] = []
        self.commands: dict[int, dict[str, Any]] = {}
        self.runs: dict[int, dict[str, Any]] = {}
        self.services_queued: list[tuple[str, str]] = []
        self.acks: dict[tuple[str, str], str] = {}
        self.secret_rows: dict[str, dict[str, Any]] = {}
        self.replaced_at: str | None = None
        self.fail: Exception | None = None
        self.service_error: Exception | None = None
        self.on_queue = None
        self.schedule_error: Exception | None = None
        self.drill_reads = 0
        self.reopens: list[datetime] = []
        self.reopen_error: Exception | None = None
        # Whole seconds of succeeded runs per kind, newest first (SYSTEM-LIVE).
        self.durations: dict[str, list[int]] = {}
        # The params of each queued command, by command id (SYSTEM-LIVE caps).
        self.command_params: dict[int, dict[str, Any]] = {}

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    def services(self):
        self._check()
        return list(self.heartbeats.values())

    def jobs_overview(self, zone, now):
        self._check()
        return [dict(job) for job in self.overview]

    def job_runs(self, kind, limit):
        self._check()
        return [run for run in self.runs.values() if run["kind"] == kind][:limit]

    def run_detail(self, run_id):
        self._check()
        run = self.runs.get(run_id)
        return None if run is None else {**run, "log": list(run.get("log", []))}

    def queue_job(self, kind, action, params):
        self._check()
        spec = self.registry.get(kind)
        if spec is None:
            raise ops_store.UnknownKind()
        if action == "run_now":
            try:
                clean = jobs.validate_params(spec, params or {})
            except jobs.ParamsError as error:
                raise ops_store.InvalidRequest(error.code) from None
        elif params:
            raise ops_store.InvalidRequest("params_not_allowed")
        else:
            clean = {}
        command_id = len(self.commands) + 1
        self.queued.append((kind, action, clean))
        self.command_params[command_id] = dict(clean)
        self.commands[command_id] = {"id": command_id, "kind": kind, "outcome": None,
                                     "outcome_code": None, "run_id": None, "action": action,
                                     "requested_at": NOW.isoformat(),
                                     "claimed_at": None}  # fmt: skip
        if self.on_queue is not None:
            self.on_queue(command_id, kind, clean)
        return command_id

    def finish(self, command_id, state, codes=(), log=()):
        run_id = 100 + command_id
        self.commands[command_id].update(outcome="accepted", run_id=run_id)
        self.runs[run_id] = {
            "id": run_id, "kind": self.commands[command_id]["kind"], "state": state,
            "started_at": NOW.isoformat(), "finished_at": NOW.isoformat(),
            "error_codes": list(codes), "progress": None, "exit_code": 0,
            "log": list(log),
        }  # fmt: skip

    def queue_service(self, service, action):
        self._check()
        if self.service_error is not None:
            raise self.service_error
        self.services_queued.append((service, action))
        return len(self.services_queued)

    def update_schedule(self, kind, **fields):
        self._check()
        if self.schedule_error is not None:
            raise self.schedule_error
        return fields["revision"] + 1

    def job_command(self, command_id):
        self._check()
        return self.commands.get(command_id)

    def last_commands(self):
        self._check()
        return {}, {}

    def setup_steps(self):
        self._check()
        return list(self.steps.values())

    def set_setup_step(self, step, state, code=None):
        self._check()
        self.steps[step] = {
            "step": step,
            "state": state,
            "at": None if state == "todo" else NOW.isoformat(),
            "code": code,
        }

    def drill_facts(self, since):
        self._check()
        self.drill_reads += 1
        kind = system_routes.DRILL_KIND
        runs = sorted(
            (r for r in self.runs.values()
             if r["kind"] == kind and datetime.fromisoformat(r["started_at"]) > since),
            key=lambda r: (r["started_at"], r["id"]), reverse=True,
        )  # fmt: skip
        commands = [c for c in self.commands.values()
                    if c["kind"] == kind and c.get("action") in ("run_now", "cancel")
                    and datetime.fromisoformat(c["requested_at"]) > since]  # fmt: skip
        newest = max(commands, key=lambda c: c["id"], default=None)
        return {
            "runs": [{k: r.get(k) for k in ("state", "started_at", "finished_at")} for r in runs],
            "command": None if newest is None else {
                k: newest.get(k)
                for k in ("action", "outcome", "outcome_code", "requested_at", "claimed_at")
            },
        }  # fmt: skip

    def settle_drill_step(self, state, code, *, expected_code, expected_at):
        self._check()
        row = self.steps.get(system_routes.DRILL_STEP)
        if (row is None or row["state"] != "todo" or row["code"] != expected_code
                or datetime.fromisoformat(row["at"]) != expected_at):  # fmt: skip
            return False
        row.update(state=state, code=code, at=row["at"] if state == "todo" else NOW.isoformat())
        return True

    def reopen_recovery_step(self, expected_at):
        self.reopens.append(expected_at)
        if self.reopen_error is not None:
            raise self.reopen_error
        row = self.steps.get(system_routes.RECOVERY_STEP)
        if (row is None or row["state"] != "done" or row["at"] is None
                or datetime.fromisoformat(row["at"]) != expected_at):  # fmt: skip
            return False
        row.update(state="todo", at=None, code=None)
        return True

    def secret_status(self):
        self._check()
        return dict(self.secret_rows)

    def record_secret(self, name, *, set_at, verified_at=None, verify_code=None,
                      limit_remaining_usd=None):  # fmt: skip
        self.secret_rows[name] = {"set_at": set_at, "verified_at": verified_at,
                                  "verify_code": verify_code,
                                  "limit_remaining_usd": limit_remaining_usd}  # fmt: skip

    def run_params(self, command_ids):
        self._check()
        return {i: dict(self.command_params[i]) for i in command_ids if i in self.command_params}

    def run_durations(self):
        self._check()
        return {kind: list(values) for kind, values in self.durations.items()}

    def migration_steps(self):
        return []

    def update_findings(self):
        return []

    def last_log_at(self, kind, code):
        return self.replaced_at

    def ack_handoff(self, file_id, code):
        self._check()
        if ("handoff_reveal", file_id) in self.acks:
            return False
        self.acks[("handoff_reveal", file_id)] = code
        return True

    def acknowledged_keyins(self):
        return {file_id for (channel, file_id) in self.acks if channel.startswith("keyin")}

    def keyins_in_use(self):
        if getattr(self, "in_use_error", None) is not None:
            raise self.in_use_error
        return set(getattr(self, "in_use", set()))


class FakeAskMe:
    def __init__(self) -> None:
        self.stopped = False
        self.changed_at = None
        self.revision = 0
        self.log: list[str] = []
        self.speed = {"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "2.00",
                      "revision": 0}  # fmt: skip

    def sharing_state(self):
        return {"stopped": self.stopped, "changed_at": self.changed_at, "revision": self.revision}

    def set_sharing(self, stopped, *, revision=None):
        if self.stopped != stopped:
            self.stopped, self.changed_at = stopped, NOW.isoformat()
            self.revision += 1
            self.log.append("sharing_stopped" if stopped else "sharing_resumed")
        return self.sharing_state()

    def velocity(self):
        return dict(self.speed)

    def save_velocity(self, fields, revision):
        if revision != self.speed["revision"]:
            raise RevisionConflict
        if not 1 <= fields["min_seconds"] <= 60:
            raise InvalidAskMeInput("Send numbers in range.")
        self.speed = {**fields, "revision": revision + 1}
        return dict(self.speed)


class Ledger:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.resets: list[frozenset[str]] = []

    def record_reset(self, scopes):
        if self.error is not None:
            raise self.error
        self.resets.append(frozenset(scopes))


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


def make_context(tmp_path: Path, ops: FakeOps, **overrides: Any) -> system_routes.SystemContext:
    for name in ("handoff", "keyin", "config-ui", "home", "keys"):
        (tmp_path / name).mkdir(exist_ok=True)
    files = overrides.pop("files", None) or secrets_api.SecretFiles(
        {secrets_api.DASHBOARD_KEYS: tmp_path / "keys", secrets_api.JOB_KEYS: tmp_path / "keys"}
    )
    clock = Clock()
    values: dict[str, Any] = {
        "ops": ops,
        "files": files,
        "checker": secrets_api.KeyChecker(files, run=lambda work: None),
        "home": tmp_path / "home",
        "handoff_dir": tmp_path / "handoff",
        "keyin_dir": tmp_path / "keyin",
        "config_ui": tmp_path / "config-ui",
        "handoff_uid": None,
        "local_port": lambda: 3110,
        "now": lambda: NOW,
        "clock": clock,
        "sleep": clock.sleep,
        "rotate_wait": 5.0,
        # Never the process's `share_switch.LATCH`: a stop here must not leak into other tests.
        "sharing_latch": share_switch.StopLatch(),
    }
    values.update(overrides)
    return system_routes.SystemContext(**values)


def build(tmp_path, ops=None, rule=None, **overrides):
    ops = ops or FakeOps()
    ctx = make_context(tmp_path, ops, **overrides)
    app = FastAPI()
    app.state.peer_rule = rule or container_rule()
    app.state.uploads_paused = False
    app.include_router(system_routes.create_system_router(ctx))
    return app, ctx, ops


def new_key() -> str:
    return backup_jobs.encode_recovery_key(secrets.token_bytes(backup_jobs.KEY_BYTES))


def hand_off(ctx, ops, key: str) -> int:
    """health-worker's side of ``recovery.issue``: the hand-off file for the queued param."""
    params = next(p for kind, _a, p in reversed(ops.queued) if kind == "recovery.issue")
    backup_jobs.write_oneshot(
        ctx.handoff_dir,
        backup_jobs.file_id_from_param(params["handoff"]),
        backup_jobs.handoff_content(key),
    )
    return params["handoff"]


def no_key_anywhere(key: str, ops: FakeOps, *texts: str) -> None:
    stored = repr([ops.queued, ops.steps, ops.secret_rows, ops.acks])
    for text in (stored, *texts):
        assert key not in text and key.replace("-", "") not in text


# --------------------------------------------------------------------------- runtime


def test_host_mode_answers_container_only_on_every_system_route(tmp_path):
    app, _ctx, ops = build(tmp_path, rule=trust.host_rule("dashboard"))
    client = owner_client(app, "127.0.0.1")
    for method, path in (("GET", "/overview"), ("GET", "/secrets"), ("POST", "/sharing/stop"),
                         ("POST", "/setup/recovery-key/handoff"), ("PUT", "/secrets/x")):  # fmt: skip
        response = client.request(method, BASE + path, headers=reveal_headers(), json={})
        assert (response.status_code, response.json()) == (404, {"code": "container_only"})
    assert ops.queued == [] and ops.services_queued == []


def test_requests_from_other_peers_are_refused(tmp_path):
    app, _ctx, _ops = build(tmp_path)
    assert owner_client(app, "172.29.31.4").get(BASE + "/overview").status_code == 403


# --------------------------------------------------------------------------- overview


def test_overview_reports_services_jobs_recovery_backups_and_spend(tmp_path):
    ops = FakeOps()
    ops.heartbeats = {
        "dashboard": {"service": "dashboard", "state": "ok", "stale": False,
                      "started_at": NOW.isoformat(), "image_revision": "abc1234",
                      "reason_codes": [], "counters": {}},
        "health-worker": {"service": "health-worker", "state": "ok", "stale": True,
                          "started_at": NOW.isoformat(), "image_revision": "abc1234",
                          "reason_codes": [], "counters": {
                              "recovery_key_active": 1, "recovery_key_pending": 0,
                              "recovery_key_issued": 20261201093015,
                              "backup_sets": 2, "backup_newest_age_minutes": 30,
                              "backup_newest_stamp": 20261211130000, "backup_newest_kind": 0,
                              "backup_newest_bytes": 4096, "backup_bytes": 9000}},
        "receiver": {"service": "receiver", "state": "degraded", "stale": False,
                     "started_at": NOW.isoformat(), "image_revision": "abc1234",
                     "reason_codes": ["spool_quarantined"],
                     "counters": {"uploads_paused": 1, "spool_depth": 3}},
    }  # fmt: skip
    ops.overview = [
        {"kind": "backup.scheduled", "worker": "health", "web_allowed": True,
         "schedulable": True, "schedule": {"enabled": True, "local_time": "13:00",
                                           "next_run": "2026-12-12T13:00:00+00:00",
                                           "revision": 1, "paused": False},
         "active_run": None, "last_run": None, "failing": True, "params_schema": {}},
        {"kind": "restore.into_empty", "worker": "health", "web_allowed": True,
         "schedulable": False, "schedule": None, "active_run": None, "failing": False,
         "last_run": {"state": "interrupted", "finished_at": NOW.isoformat(),
                      "error_codes": ["restore_interrupted"]}, "params_schema": {}},
    ]  # fmt: skip
    ops.replaced_at = (NOW - timedelta(hours=1)).isoformat()
    spend = {"features": [], "totals": {}, "caps": {}, "askme": {}}
    app, _ctx, _ = build(tmp_path, ops, spend=lambda now: spend, revision=lambda: "abc1234",
                         restore_available=lambda: True)  # fmt: skip
    client = owner_client(app)
    body = client.get(BASE + "/overview").json()

    services = {entry["name"]: entry for entry in body["services"]}
    assert services["dashboard"]["state"] == "ok"
    assert services["health-worker"]["state"] == "stale"
    assert "heartbeat_stale" in services["health-worker"]["reason_codes"]
    assert services["research-worker"]["state"] == "not_reporting"
    assert services["receiver"]["uploads_paused"] is True
    assert services["receiver"]["actions"] == ["restart", "pause_uploads", "resume_uploads"]
    assert services["init"]["actions"] == []
    jobs_ = {job["kind"]: job for job in body["jobs"]}
    assert jobs_["backup.scheduled"]["next_run_at"] == "2026-12-12T13:00:00+00:00"
    assert jobs_["backup.scheduled"]["actions"] == ["run_now", "pause", "resume", "cancel"]
    assert jobs_["backup.scheduled"]["consecutive_failures"] == 3
    assert "run_now" not in jobs_["restore.into_empty"]["actions"]
    assert body["restore"] == {"state": "incomplete", "at": NOW.isoformat(),
                               "code": "restore_interrupted"}  # fmt: skip
    assert set(body["warnings"]) == {"job_failing", "restore_incomplete"}
    assert body["recovery"]["state"] == "active" and body["recovery"]["pending"] is False
    assert body["recovery"]["replaced_at"] == ops.replaced_at
    assert ops.steps["recovery_key"]["state"] == "done"  # marked once an active key is seen
    assert body["backups"]["count"] == 2 and body["backups"]["restore_available"] is True
    # CONT-16 F2 (this pinned NOW - age before): the exact stamp of the newest set, its kind and
    # sizes from health-worker's listing; stable between reads.
    assert body["backups"]["sets"] == [{"id": "newest", "at": "2026-12-11T13:00:00+00:00",
                                        "kind": "scheduled", "bytes": 4096}]  # fmt: skip
    assert body["backups"]["newest_at"] == "2026-12-11T13:00:00+00:00"
    assert body["backups"]["bytes"] == 9000
    assert client.get(BASE + "/overview").json()["backups"] == body["backups"]
    # CONT-16 F4: the active key's issue time (this was the set-up step's time before).
    assert body["recovery"]["active_since"] == "2026-12-01T09:30:15+00:00"
    assert body["receiver"]["spool_depth"] == 3
    assert body["spend"] == spend
    assert body["revision"]["agree"] is True
    steps = {step["step"]: step["state"] for step in body["setup"]["steps"]}
    assert steps["spend_caps"] == "todo" and steps["recovery_key"] == "done"

    # The "replaced" banner goes once the owner dismisses it, and comes back for a newer one.
    dismissed = client.post(BASE + "/setup/recovery-key/replaced/dismiss", headers=writes())
    assert dismissed.status_code == 204
    assert client.get(BASE + "/overview").json()["recovery"]["replaced_at"] is None
    ops.replaced_at = (NOW + timedelta(minutes=5)).isoformat()
    assert client.get(BASE + "/overview").json()["recovery"]["replaced_at"] == ops.replaced_at


def test_f1_a_finished_one_shot_is_not_stale(tmp_path):
    ops = FakeOps()
    ops.heartbeats = {
        "init": {"service": "init", "state": "ok", "stale": True,
                 "started_at": NOW.isoformat(), "heartbeat_at": NOW.isoformat(),
                 "image_revision": "abc1234", "reason_codes": [], "counters": {}},
        "health-worker": {"service": "health-worker", "state": "ok", "stale": True,
                          "started_at": NOW.isoformat(), "image_revision": "abc1234",
                          "reason_codes": [], "counters": {}},
    }  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    services = {e["name"]: e for e in owner_client(app).get(BASE + "/overview").json()["services"]}
    assert services["init"]["state"] == "ok"
    assert "heartbeat_stale" not in services["init"]["reason_codes"]
    assert services["init"]["one_shot"] is True
    assert services["init"]["finished_at"] == NOW.isoformat()
    assert services["health-worker"]["state"] == "stale"  # long-running services still go stale
    assert "one_shot" not in services["health-worker"]
    # A one-shot that failed keeps its own state and reasons.
    ops.heartbeats["init"].update(state="degraded", reason_codes=["store_key_missing"])
    services = {e["name"]: e for e in owner_client(app).get(BASE + "/overview").json()["services"]}
    assert services["init"]["state"] == "degraded"
    assert services["init"]["reason_codes"] == ["store_key_missing"]


def test_f2_f4_without_exact_figures_times_are_null_not_approximate(tmp_path):
    ops = FakeOps()
    ops.heartbeats = {
        "health-worker": {"service": "health-worker", "state": "ok", "stale": False,
                          "started_at": NOW.isoformat(), "image_revision": "abc1234",
                          "reason_codes": [], "counters": {
                              "recovery_key_active": 1, "backup_sets": 1,
                              "backup_newest_age_minutes": 30}},
    }  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    body = owner_client(app).get(BASE + "/overview").json()
    assert body["backups"]["newest_at"] is None and body["backups"]["bytes"] is None
    assert body["backups"]["sets"] == [{"id": "newest", "at": None, "kind": None, "bytes": None}]
    assert body["recovery"]["state"] == "active" and body["recovery"]["active_since"] is None


def _recovery_counter_ops(active: int | None, step_state: str = "done") -> FakeOps:
    ops = FakeOps()
    counters = {} if active is None else {"recovery_key_active": active, "recovery_key_pending": 0}
    ops.heartbeats["health-worker"] = {
        "service": "health-worker", "state": "ok", "stale": False, "reason_codes": [],
        "started_at": NOW.isoformat(), "image_revision": "abc1234", "counters": counters,
    }  # fmt: skip
    ops.steps[system_routes.RECOVERY_STEP] = {
        "step": "recovery_key", "state": step_state,
        "at": "2026-12-01T09:30:15.123456+00:00", "code": None,
    }  # fmt: skip
    return ops


def _setup_step(body, name="recovery_key"):
    return next(step for step in body["setup"]["steps"] if step["step"] == name)


def test_overview_sets_the_recovery_step_back_to_todo_after_a_reset(tmp_path):
    """FIX-D 4: a done step and a heartbeat reporting no active key: compare-and-set to todo."""
    ops = _recovery_counter_ops(0)
    app, _ctx, _ = build(tmp_path, ops)
    body = owner_client(app).get(BASE + "/overview").json()
    assert ops.reopens == [datetime(2026, 12, 1, 9, 30, 15, 123456, tzinfo=UTC)]
    assert ops.steps["recovery_key"] == {"step": "recovery_key", "state": "todo", "at": None,
                                         "code": None}  # fmt: skip
    assert _setup_step(body)["state"] == "todo" and body["recovery"]["state"] == "none"
    assert body["setup"]["complete"] is False


@pytest.mark.parametrize("active", [1, None])
def test_overview_keeps_the_recovery_step_while_a_key_is_active_or_unreported(tmp_path, active):
    ops = _recovery_counter_ops(active)
    app, _ctx, _ = build(tmp_path, ops)
    body = owner_client(app).get(BASE + "/overview").json()
    assert ops.reopens == [] and ops.steps["recovery_key"]["state"] == "done"
    assert _setup_step(body)["state"] == "done"


def test_overview_reopen_is_a_compare_and_set(tmp_path):
    """A step marked done again since the read (a new confirmation) is left alone."""
    ops = _recovery_counter_ops(0)
    original = ops.setup_steps

    def read_then_confirm():
        rows = original()
        ops.steps["recovery_key"] = {**ops.steps["recovery_key"], "at": NOW.isoformat()}
        return rows

    ops.setup_steps = read_then_confirm
    app, _ctx, _ = build(tmp_path, ops)
    body = owner_client(app).get(BASE + "/overview").json()
    assert len(ops.reopens) == 1 and ops.steps["recovery_key"]["state"] == "done"
    assert _setup_step(body)["state"] == "done"


def test_overview_loads_when_the_recovery_step_cannot_be_reopened(tmp_path):
    ops = _recovery_counter_ops(0)
    ops.reopen_error = OSError("ops down")
    app, _ctx, _ = build(tmp_path, ops)
    response = owner_client(app).get(BASE + "/overview")
    assert response.status_code == 200
    assert _setup_step(response.json())["state"] == "done"
    assert response.json()["recovery"]["state"] == "none"


def test_overview_answers_503_when_phi_ops_is_down(tmp_path):
    ops = FakeOps()
    ops.fail = OSError("connection refused")
    app, _ctx, _ = build(tmp_path, ops)
    response = owner_client(app).get(BASE + "/overview")
    assert (response.status_code, response.json()) == (503, {"code": "ops_unavailable"})


def test_setup_steps_accept_owner_states_only(tmp_path):
    app, _ctx, ops = build(tmp_path)
    client = owner_client(app)
    assert client.put(BASE + "/setup/steps/storage", json={"state": "done"},
                      headers=writes()).status_code == 204  # fmt: skip
    assert ops.steps["storage"]["state"] == "done"
    for step, state in (("storage", "failed"), ("recovery_key", "done"), ("storage", 1)):
        response = client.put(BASE + f"/setup/steps/{step}", json={"state": state},
                              headers=writes())  # fmt: skip
        assert (response.status_code, response.json()) == (422, {"code": "invalid_state"})
    response = client.put(BASE + "/setup/steps/nope", json={"state": "done"}, headers=writes())
    assert response.status_code == 404


# --------------------------------------------------------------------------- drill after migration

MIGRATED = NOW - timedelta(hours=1)
DRILL = system_routes.DRILL_KIND


def drill_due_ops(*, worker: str | None = "fresh", started: datetime | None = None) -> FakeOps:
    """``backups`` as ``init`` leaves it after migrating a store that held data (CONT-06b)."""
    ops = FakeOps()
    ops.steps["backups"] = {"step": "backups", "state": "todo", "at": MIGRATED.isoformat(),
                            "code": "drill_due_after_migration"}  # fmt: skip
    if worker is not None:
        ops.heartbeats["health-worker"] = {
            "service": "health-worker", "state": "ok", "stale": worker == "stale",
            "started_at": (started or MIGRATED + timedelta(minutes=1)).isoformat(),
            "image_revision": "abc1234", "reason_codes": [], "counters": {},
        }  # fmt: skip
    return ops


def drill_commands(ops: FakeOps) -> list[tuple[str, str, Any]]:
    return [entry for entry in ops.queued if entry[0] == DRILL and entry[1] == "run_now"]


def backups_step(body: dict[str, Any]) -> dict[str, Any]:
    return next(step for step in body["setup"]["steps"] if step["step"] == "backups")


def test_drill_codes_match_init_and_the_page():
    from api.platform import init

    assert system_routes.DRILL_DUE_CODE == init.DRILL_DUE_CODE
    page = (Path(system_routes.__file__).parent.parent / "system_ui.js").read_text("utf-8")
    assert f'["{system_routes.DRILL_FAILED_CODE}",' in page  # the page has words for it
    assert f'["{system_routes.DRILL_DUE_CODE}",' in page  # and for the drill still to run


def test_overview_queues_one_drill_after_a_migration_and_marks_the_step_done(tmp_path):
    ops = drill_due_ops()
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)

    body = client.get(BASE + "/overview").json()
    assert drill_commands(ops) == [(DRILL, "run_now", {})]
    assert backups_step(body) == {"step": "backups", "state": "todo",
                                  "at": MIGRATED.isoformat(),
                                  "code": "drill_due_after_migration"}  # fmt: skip
    for _ in range(3):  # the unclaimed command is the pending fact: GETs do not add more
        client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 1

    # Accepted and queued behind the storage group by the running worker: still pending.
    command = ops.commands[1]
    command.update(outcome="accepted", outcome_code="queued",
                   claimed_at=(NOW - timedelta(minutes=5)).isoformat())  # fmt: skip
    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 1

    ops.finish(1, "succeeded")  # a drill started after the step's ``at`` passed
    body = client.get(BASE + "/overview").json()
    assert backups_step(body) == {"step": "backups", "state": "done", "at": NOW.isoformat(),
                                  "code": None}  # fmt: skip
    assert ops.steps["backups"]["state"] == "done" and ops.steps["backups"]["code"] is None
    reads = ops.drill_reads
    client.get(BASE + "/overview")
    assert ops.drill_reads == reads and len(drill_commands(ops)) == 1  # done: nothing more


def test_a_failed_drill_leaves_the_step_todo_with_a_fixed_code_and_no_retry(tmp_path):
    ops = drill_due_ops()
    app, ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    client.get(BASE + "/overview")
    ops.finish(1, "partial", codes=["drill_check_failed"])

    body = client.get(BASE + "/overview").json()
    assert backups_step(body) == {"step": "backups", "state": "todo",
                                  "at": MIGRATED.isoformat(),
                                  "code": "drill_not_passed"}  # fmt: skip
    assert ops.steps["backups"]["at"] == MIGRATED.isoformat()  # the migration time is kept
    assert "drill_check_failed" not in repr(ops.steps)
    ctx.clock.value += 10 * system_routes.DRILL_RETRY_SECONDS
    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 1  # the owner runs the next drill from the page

    owner_run = ops.queue_job(DRILL, "run_now", {})
    ops.finish(owner_run, "succeeded")
    body = client.get(BASE + "/overview").json()
    assert backups_step(body)["state"] == "done" and backups_step(body)["code"] is None


def test_no_drill_is_queued_while_health_worker_is_not_reporting(tmp_path):
    for worker in (None, "stale"):
        ops = drill_due_ops(worker=worker)
        app, _ctx, _ = build(tmp_path, ops)
        body = owner_client(app).get(BASE + "/overview").json()
        assert drill_commands(ops) == []
        assert backups_step(body)["code"] == "drill_due_after_migration"


def test_a_lost_or_refused_drill_command_is_queued_again_after_the_retry_window(tmp_path):
    ops = drill_due_ops()
    app, ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    client.get(BASE + "/overview")
    ops.commands[1].update(outcome="superseded", claimed_at=NOW.isoformat())

    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 1  # within the retry window
    ctx.clock.value += system_routes.DRILL_RETRY_SECONDS
    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 2

    # Accepted and queued by a worker instance that has since restarted: lost, queued again.
    ops.commands[2].update(outcome="accepted", outcome_code="queued",
                           claimed_at=(MIGRATED + timedelta(minutes=10)).isoformat())  # fmt: skip
    ops.heartbeats["health-worker"]["started_at"] = (NOW - timedelta(minutes=1)).isoformat()
    ctx.clock.value += system_routes.DRILL_RETRY_SECONDS
    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 3


def test_an_owner_cancel_or_step_change_stops_the_automatic_drill(tmp_path):
    ops = drill_due_ops()
    app, ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    client.get(BASE + "/overview")
    ops.commands[1].update(outcome="accepted", claimed_at=NOW.isoformat())
    cancel = ops.queue_job(DRILL, "cancel", None)
    ops.commands[cancel].update(outcome="accepted", claimed_at=NOW.isoformat())
    ctx.clock.value += system_routes.DRILL_RETRY_SECONDS
    client.get(BASE + "/overview")
    assert len(drill_commands(ops)) == 1

    ops = drill_due_ops()
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    assert client.put(BASE + "/setup/steps/backups", json={"state": "skipped"},
                      headers=writes()).status_code == 204  # fmt: skip
    client.get(BASE + "/overview")
    assert drill_commands(ops) == [] and ops.drill_reads == 0


def test_the_step_is_changed_only_while_it_still_waits_for_the_drill(tmp_path):
    class Racing(FakeOps):
        def drill_facts(self, since):
            facts = super().drill_facts(since)
            self.steps["backups"] = {"step": "backups", "state": "skipped",
                                     "at": NOW.isoformat(), "code": None}  # fmt: skip
            return facts

    ops = Racing()
    ops.steps = drill_due_ops().steps
    ops.heartbeats = drill_due_ops().heartbeats
    ops.finish(ops.queue_job(DRILL, "run_now", {}), "succeeded")
    outcome = system_routes.DrillTrigger().apply(
        ops,
        dict(ops.steps["backups"]),
        ops.heartbeats["health-worker"],
        clock=lambda: 0.0,
        now=NOW,
    )
    assert outcome == system_routes.DrillOutcome("none")
    assert ops.steps["backups"]["state"] == "skipped"  # the owner's change won


def test_concurrent_overviews_queue_one_drill(tmp_path):
    import threading
    import time as _time

    ops = drill_due_ops()
    original = ops.drill_facts

    def slow(since):
        facts = original(since)
        _time.sleep(0.05)
        return facts

    ops.drill_facts = slow
    trigger = system_routes.DrillTrigger(retry_seconds=0.0)
    step, worker = dict(ops.steps["backups"]), ops.heartbeats["health-worker"]
    threads = [threading.Thread(target=trigger.apply, args=(ops, step, worker),
                                kwargs={"clock": lambda: 0.0, "now": NOW}) for _ in range(4)]  # fmt: skip
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(drill_commands(ops)) == 1


def test_the_overview_still_loads_when_the_drill_check_fails(tmp_path):
    ops = drill_due_ops()

    def broken(since):
        raise OSError("connection reset")

    ops.drill_facts = broken
    app, _ctx, _ = build(tmp_path, ops)
    response = owner_client(app).get(BASE + "/overview")
    assert response.status_code == 200 and drill_commands(ops) == []
    assert backups_step(response.json())["code"] == "drill_due_after_migration"


# --------------------------------------------------------------------------- recovery key


def test_reveal_queues_issue_and_the_handoff_returns_the_key_once(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    app, ctx, ops = build(tmp_path)
    client = owner_client(app)
    response = client.post(BASE + "/setup/recovery-key/reveal", json={}, headers=writes())
    assert response.status_code == 202 and response.json() == {"command_id": 1}
    kind, action, params = ops.queued[0]
    assert (kind, action, set(params)) == ("recovery.issue", "run_now", {"handoff"})

    # Polled before health-worker wrote the file: not ready yet.
    early = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert (early.status_code, early.json()) == (404, {"code": "not_ready"})

    key = new_key()
    handoff = hand_off(ctx, ops, key)
    shown = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert shown.status_code == 200 and shown.json() == {"recovery_key": key}
    assert shown.headers.get("cache-control") in (None, "no-store")  # the app adds no-store
    file_id = backup_jobs.file_id_from_param(handoff)
    assert ops.acks == {("handoff_reveal", file_id): "consumed"}

    again = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert (again.status_code, again.json()) == (404, {"code": "no_request"})
    assert client.get(BASE + "/setup/recovery-key/handoff").status_code == 405
    no_key_anywhere(key, ops, caplog.text, again.text)


def test_handoff_needs_the_exact_origin_and_same_origin_fetch(tmp_path):
    app, ctx, ops = build(tmp_path)
    client = owner_client(app)
    client.post(BASE + "/setup/recovery-key/reveal", json={}, headers=writes())
    key = new_key()
    hand_off(ctx, ops, key)
    for headers in (
        writes(),
        {**writes(), "Sec-Fetch-Site": "none"},
        {"Origin": "http://127.0.0.1:3111", "Sec-Fetch-Site": "same-origin"},
    ):
        refused = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=headers)
        assert refused.status_code == 403 and key not in refused.text
    assert ops.acks == {}  # nothing was read
    ok = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert ok.json() == {"recovery_key": key}


def test_handoff_refuses_a_file_another_reader_acknowledged(tmp_path):
    app, ctx, ops = build(tmp_path)
    client = owner_client(app)
    client.post(BASE + "/setup/recovery-key/reveal", json={}, headers=writes())
    key = new_key()
    param = hand_off(ctx, ops, key)
    ops.acks[("handoff_reveal", backup_jobs.file_id_from_param(param))] = "consumed"
    response = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert (response.status_code, response.json()) == (404, {"code": "already_revealed"})
    assert key not in response.text


def test_handoff_without_a_request_is_404(tmp_path):
    app, _ctx, _ops = build(tmp_path)
    response = owner_client(app).post(
        BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers()
    )
    assert (response.status_code, response.json()) == (404, {"code": "no_request"})


def test_reveal_with_an_active_key_needs_the_rotate_route(tmp_path):
    ops = FakeOps()
    ops.steps["recovery_key"] = {"step": "recovery_key", "state": "done", "at": NOW.isoformat(),
                                 "code": None}  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    for body in ({}, {"rotate": True}):
        response = client.post(BASE + "/setup/recovery-key/reveal", json=body, headers=writes())
        assert (response.status_code, response.json()) == (403, {"code": "current_key_required"})
    assert ops.queued == []


def _active_ops() -> FakeOps:
    ops = FakeOps()
    ops.heartbeats["health-worker"] = {
        "service": "health-worker", "state": "ok", "stale": False, "reason_codes": [],
        "counters": {"recovery_key_active": 1, "recovery_key_pending": 0},
    }  # fmt: skip
    return ops


def test_rotate_without_the_current_key_is_403(tmp_path):
    ops = _active_ops()
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    for body in ({}, {"current_key": ""}):
        response = client.post(BASE + "/setup/recovery-key/rotate", json=body, headers=writes())
        assert (response.status_code, response.json()) == (403, {"code": "current_key_required"})
    assert ops.queued == [] and list((tmp_path / "keyin").iterdir()) == []


def test_rotate_with_a_wrong_current_key_is_409_and_leaves_no_key_behind(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    ops = _active_ops()
    typed = new_key()
    seen = {}

    def worker(command_id, kind, params):
        # health-worker reads keyin_rotate, compares fingerprints and fails the run.
        file_id = backup_jobs.file_id_from_param(params["current"])
        data = backup_jobs.read_oneshot(tmp_path / "keyin", file_id, expected_uid=None)
        seen["typed"] = backup_jobs.parse_keyin(data, "keyin_rotate")
        ops.acks[("keyin_rotate", file_id)] = "consumed"
        ops.finish(command_id, "failed_config", ["current_key_mismatch"])

    ops.on_queue = worker
    app, _ctx, _ = build(tmp_path, ops)
    response = owner_client(app).post(
        BASE + "/setup/recovery-key/rotate", json={"current_key": typed.lower()}, headers=writes()
    )
    assert (response.status_code, response.json()) == (409, {"code": "current_key_mismatch"})
    assert seen["typed"] == typed  # canonical form went through keyin, nowhere else
    kind, _action, params = ops.queued[0]
    assert kind == "recovery.issue" and set(params) == {"handoff", "current"}
    assert all(isinstance(value, int) for value in params.values())
    assert list((tmp_path / "keyin").iterdir()) == []
    no_key_anywhere(typed, ops, caplog.text, response.text)


def test_rotate_with_the_right_key_is_accepted_and_the_new_key_arrives_once(tmp_path):
    ops = _active_ops()
    ops.on_queue = lambda command_id, kind, params: ops.finish(command_id, "succeeded")
    app, ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    response = client.post(
        BASE + "/setup/recovery-key/rotate", json={"current_key": new_key()}, headers=writes()
    )
    assert response.status_code == 202 and response.json() == {"command_id": 1}
    fresh = new_key()
    hand_off(ctx, ops, fresh)
    shown = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert shown.json() == {"recovery_key": fresh}


def test_rotate_refuses_a_malformed_key_before_writing_anything(tmp_path):
    ops = _active_ops()
    app, _ctx, _ = build(tmp_path, ops)
    key = new_key()
    broken = key[:-1] + ("0" if key[-1] != "0" else "1")
    response = owner_client(app).post(
        BASE + "/setup/recovery-key/rotate", json={"current_key": broken}, headers=writes()
    )
    assert response.status_code == 422
    assert response.json()["code"] in ("recovery_key_check", "recovery_key_format")
    assert ops.queued == [] and list((tmp_path / "keyin").iterdir()) == []


def test_rotate_failure_reported_later_reaches_the_handoff(tmp_path):
    ops = _active_ops()
    app, _ctx, _ = build(tmp_path, ops, rotate_wait=0.0)
    client = owner_client(app)
    response = client.post(
        BASE + "/setup/recovery-key/rotate", json={"current_key": new_key()}, headers=writes()
    )
    assert response.status_code == 202
    ops.finish(1, "failed_config", ["current_key_mismatch"])
    late = client.post(BASE + "/setup/recovery-key/handoff", json={}, headers=reveal_headers())
    assert (late.status_code, late.json()) == (409, {"code": "current_key_mismatch"})


def test_confirm_writes_a_keyin_file_and_queues_only_its_number(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    app, _ctx, ops = build(tmp_path)
    key = new_key()
    response = owner_client(app).post(
        BASE + "/setup/recovery-key/confirm", json={"key": key.replace("-", " ")}, headers=writes()
    )
    assert response.status_code == 202 and response.json() == {"command_id": 1}
    kind, _action, params = ops.queued[0]
    assert kind == "recovery.confirm" and set(params) == {"file"}
    file_id = backup_jobs.file_id_from_param(params["file"])
    data = backup_jobs.read_oneshot(tmp_path / "keyin", file_id, expected_uid=None)
    assert backup_jobs.parse_keyin(data, "keyin_confirm") == key
    if os.name != "nt":
        info = (tmp_path / "keyin" / f"{file_id}.once").stat()
        assert info.st_mode & 0o777 == backup_jobs.SECRET_MODE
    no_key_anywhere(key, ops, caplog.text, response.text)


def test_confirm_removes_the_file_when_the_command_cannot_be_queued(tmp_path):
    ops = FakeOps()
    app, _ctx, _ = build(tmp_path, ops)
    ops.fail = OSError("down")
    response = owner_client(app).post(
        BASE + "/setup/recovery-key/confirm", json={"key": new_key()}, headers=writes()
    )
    assert response.status_code == 503
    assert list((tmp_path / "keyin").iterdir()) == []


def test_keyin_files_are_swept_once_acknowledged(tmp_path):
    app, _ctx, ops = build(tmp_path)
    client = owner_client(app)
    client.post(BASE + "/setup/recovery-key/confirm", json={"key": new_key()}, headers=writes())
    file_id = backup_jobs.file_id_from_param(ops.queued[0][2]["file"])
    ops.acks[("keyin_confirm", file_id)] = "consumed"
    client.get(BASE + "/overview")
    assert list((tmp_path / "keyin").iterdir()) == []


def _age(path: Path, minutes: int) -> None:
    old = (NOW - timedelta(minutes=minutes)).timestamp()
    os.utime(path, (old, old))


def test_l1_a_keyin_file_a_live_command_refers_to_outlives_ten_minutes(tmp_path):
    app, _ctx, ops = build(tmp_path)
    client = owner_client(app)
    client.post(BASE + "/setup/recovery-key/confirm", json={"key": new_key()}, headers=writes())
    file_id = backup_jobs.file_id_from_param(ops.queued[0][2]["file"])
    path = tmp_path / "keyin" / f"{file_id}.once"
    _age(path, 15)
    ops.in_use = {file_id}  # the command is still queued: the worker has not decided it
    client.get(BASE + "/overview")
    assert path.exists()
    ops.in_use_error = RuntimeError("phi_ops down")  # unknown references: nothing goes by age
    client.get(BASE + "/overview")
    assert path.exists()
    ops.in_use_error = None
    ops.in_use = set()  # the command expired or its run ended
    client.get(BASE + "/overview")
    assert not path.exists()


def test_l1_an_acknowledged_keyin_file_goes_even_while_its_command_is_live(tmp_path):
    app, _ctx, ops = build(tmp_path)
    client = owner_client(app)
    client.post(BASE + "/setup/recovery-key/confirm", json={"key": new_key()}, headers=writes())
    file_id = backup_jobs.file_id_from_param(ops.queued[0][2]["file"])
    ops.in_use = {file_id}
    ops.acks[("keyin_confirm", file_id)] = "consumed"
    client.get(BASE + "/overview")
    assert list((tmp_path / "keyin").iterdir()) == []


def test_l1_keyin_ids_reads_only_the_file_parameters():
    ids = system_routes.keyin_ids([
        {"file": 7}, {"handoff": 9, "current": 5}, {"file": "7"}, {"file": True}, None,
        {"file": 0}, {"set_kind": "manual", "stamp": 20261210130000},
    ])  # fmt: skip
    assert ids == {backup_jobs.file_id_from_param(7), backup_jobs.file_id_from_param(5)}
    assert set(system_routes.KEYIN_PARAMS) == {
        "recovery.issue",
        "recovery.confirm",
        "restore.into_empty",
    }


def test_l5_a_stored_secret_answers_204_when_the_check_cannot_start(tmp_path):
    files = secrets_api.SecretFiles(
        {secrets_api.DASHBOARD_KEYS: tmp_path / "keys", secrets_api.JOB_KEYS: tmp_path / "keys"}
    )

    def broken(_work):
        raise RuntimeError("no thread for the check")

    app, _ctx, _ops = build(
        tmp_path, files=files, checker=secrets_api.KeyChecker(files, run=broken)
    )
    value = "sk-or-v1-" + "SyntheticRouteCanary" + "3" * 24
    response = owner_client(app).put(
        BASE + "/secrets/openrouter-ask", json={"value": value}, headers=writes()
    )
    assert response.status_code == 204
    assert files.set_at(secrets_api.lookup("openrouter-ask")) is not None


# --------------------------------------------------------------------------- restore


def test_h1_restore_is_offered_again_while_a_stopped_restore_keeps_the_door_closed():
    def closed() -> bool:
        raise OSError("connection refused: CONNECT revoked")

    assert system_routes.restore_offered(lambda: True, lambda: None) is True
    assert system_routes.restore_offered(lambda: False, lambda: "failed_config") is False
    for state in ("failed_config", "unavailable", "failed_internal", "interrupted", "partial"):
        assert system_routes.restore_offered(closed, lambda s=state: s) is True
    for state in (None, "succeeded", "running", "cancelled"):
        with pytest.raises(OSError):
            system_routes.restore_offered(closed, lambda s=state: s)


def test_restore_needs_the_key_first_and_translates_the_set(tmp_path):
    app, _ctx, ops = build(tmp_path, restore_available=lambda: True)
    client = owner_client(app)
    path = BASE + "/jobs/restore.into_empty/commands"
    early = client.post(path, json={"action": "run_now", "params": {"set_id": "newest"}},
                        headers=writes())  # fmt: skip
    assert (early.status_code, early.json()) == (409, {"code": "restore_key_required"})
    key = new_key()
    assert client.post(BASE + "/restore/key", json={"key": key},
                       headers=writes()).status_code == 202  # fmt: skip
    run = client.post(path, json={"action": "run_now",
                                  "params": {"set_id": "manual:20261210130000"}},
                      headers=writes())  # fmt: skip
    assert run.status_code == 202
    kind, _action, params = ops.queued[-1]
    assert kind == "restore.into_empty"
    assert params["set_kind"] == "manual" and params["stamp"] == 20261210130000
    file_id = backup_jobs.file_id_from_param(params["file"])
    data = backup_jobs.read_oneshot(tmp_path / "keyin", file_id, expected_uid=None)
    assert backup_jobs.parse_keyin(data, "keyin_restore") == key
    # The key file serves one run only.
    again = client.post(path, json={"action": "run_now"}, headers=writes())
    assert again.json() == {"code": "restore_key_required"}
    no_key_anywhere(key, ops)


def test_restore_key_is_refused_when_the_health_store_holds_data(tmp_path):
    app, _ctx, _ops = build(tmp_path, restore_available=lambda: False)
    response = owner_client(app).post(BASE + "/restore/key", json={"key": new_key()},
                                      headers=writes())  # fmt: skip
    assert (response.status_code, response.json()) == (409, {"code": "not_empty"})
    assert list((tmp_path / "keyin").iterdir()) == []


def test_restore_refuses_a_bad_set_id(tmp_path):
    app, _ctx, _ops = build(tmp_path, restore_available=lambda: True)
    client = owner_client(app)
    client.post(BASE + "/restore/key", json={"key": new_key()}, headers=writes())
    response = client.post(BASE + "/jobs/restore.into_empty/commands",
                           json={"action": "run_now", "params": {"set_id": "other:1"}},
                           headers=writes())  # fmt: skip
    assert (response.status_code, response.json()) == (422, {"code": "set_invalid"})


@pytest.mark.parametrize(
    "set_id",
    ["bogus", "other:1", "nonexist:20261210130000", "manual:2026", "MANUAL:20261210130000"],
)
def test_a_bad_set_id_keeps_the_restore_key_for_the_next_run(tmp_path, set_id):
    """HS-BATCH-3 review L2: the set ID is checked before the restore one-shot is taken."""
    app, _ctx, ops = build(tmp_path, restore_available=lambda: True)
    client = owner_client(app)
    client.post(BASE + "/restore/key", json={"key": new_key()}, headers=writes())
    keyin = list((tmp_path / "keyin").iterdir())
    assert len(keyin) == 1
    path = BASE + "/jobs/restore.into_empty/commands"
    response = client.post(path, json={"action": "run_now", "params": {"set_id": set_id}},
                           headers=writes())  # fmt: skip
    assert (response.status_code, response.json()) == (422, {"code": "set_invalid"})
    assert list((tmp_path / "keyin").iterdir()) == keyin and ops.queued == []
    run = client.post(path, json={"action": "run_now",
                                  "params": {"set_id": "manual:20261210130000"}},
                      headers=writes())  # fmt: skip
    assert run.status_code == 202 and ops.queued[-1][0] == "restore.into_empty"


def test_a_refusal_after_the_restore_key_is_taken_removes_its_keyin_file(tmp_path):
    app, _ctx, ops = build(tmp_path, restore_available=lambda: True)
    client = owner_client(app)
    client.post(BASE + "/restore/key", json={"key": new_key()}, headers=writes())
    assert len(list((tmp_path / "keyin").iterdir())) == 1
    ops.fail = RuntimeError("synthetic: ops store down")
    path = BASE + "/jobs/restore.into_empty/commands"
    refused = client.post(path, json={"action": "run_now"}, headers=writes())
    assert refused.status_code >= 400 and ops.queued == []
    assert list((tmp_path / "keyin").iterdir()) == []
    ops.fail = None
    again = client.post(path, json={"action": "run_now"}, headers=writes())
    assert again.json() == {"code": "restore_key_required"}


# --------------------------------------------------------------------------- jobs and services


def test_job_commands_validate_and_refuse_the_recovery_kinds(tmp_path):
    app, _ctx, ops = build(tmp_path)
    client = owner_client(app)
    ok = client.post(BASE + "/jobs/backup.manual/commands", json={"action": "run_now"},
                     headers=writes())  # fmt: skip
    assert ok.status_code == 202 and ops.queued[-1][:2] == ("backup.manual", "run_now")
    for kind in ("recovery.issue", "recovery.confirm"):
        response = client.post(BASE + f"/jobs/{kind}/commands",
                               json={"action": "run_now", "params": {"handoff": 5}},
                               headers=writes())  # fmt: skip
        assert (response.status_code, response.json()) == (403, {"code": "not_allowed"})
    bad = client.post(BASE + "/jobs/backup.restore_drill/commands",
                      json={"action": "run_now", "params": {"stamp": "x"}},
                      headers=writes())  # fmt: skip
    assert (bad.status_code, bad.json()) == (422, {"code": "invalid_params"})
    unknown = client.post(BASE + "/jobs/nope.kind/commands", json={"action": "run_now"},
                          headers=writes())  # fmt: skip
    assert (unknown.status_code, unknown.json()) == (404, {"code": "unknown_kind"})
    action = client.post(BASE + "/jobs/backup.manual/commands", json={"action": "explode"},
                         headers=writes())  # fmt: skip
    assert action.status_code == 422


def test_job_commands_are_rate_limited(tmp_path):
    app, _ctx, _ops = build(tmp_path)
    client = owner_client(app)
    codes = [client.post(BASE + "/jobs/backup.manual/commands", json={"action": "run_now"},
                         headers=writes()).status_code for _ in range(11)]  # fmt: skip
    assert codes[:10] == [202] * 10 and codes[10] == 429


def test_reset_records_the_ledger_entry_before_queueing(tmp_path):
    ledger = Ledger()
    order = []
    ops = FakeOps()
    ops.on_queue = lambda *_a: order.append("queued")
    original = ledger.record_reset
    ledger.record_reset = lambda scopes: (order.append("ledger"), original(scopes))
    app, _ctx, _ = build(tmp_path, ops, ledger=lambda: ledger)
    response = owner_client(app).post(
        BASE + "/jobs/health.reset_store/commands",
        json={"action": "run_now", "params": {"scope": "askme"}},
        headers=writes(),
    )
    assert response.status_code == 202
    assert order == ["ledger", "queued"] and ledger.resets == [frozenset({"askme"})]


@pytest.mark.parametrize("error", [LedgerError("ledger_unavailable"), OSError("disk"), None])
def test_reset_is_refused_when_the_ledger_cannot_be_written(tmp_path, error):
    ops = FakeOps()
    ledger = None if error is None else (lambda: Ledger(error))
    app, _ctx, _ = build(tmp_path, ops, ledger=ledger)
    response = owner_client(app).post(
        BASE + "/jobs/health.reset_store/commands", json={"action": "run_now"}, headers=writes()
    )
    assert (response.status_code, response.json()) == (503, {"code": "ledger_unavailable"})
    assert ops.queued == []


EXEC_RESET_SPEC = jobs.JobSpec(
    kind="health.reset_exec",
    worker="health",
    argv=("api.platform.selftest", "reset"),
    max_minutes=5,
    web_allowed=False,
)


@pytest.mark.parametrize(
    ("kind", "body", "status", "code"),
    [
        ("x.reset_all", {"action": "run_now"}, 404, "unknown_kind"),
        ("health.reset_exec", {"action": "run_now"}, 403, "not_allowed"),
        ("health.reset_store", {"action": "run_now", "params": {"scope": "nope"}}, 422,
         "invalid_params"),
        ("health.reset_store", {"action": "run_now", "params": {"other": "askme"}}, 422,
         "invalid_params"),
    ],
)  # fmt: skip
def test_a_refused_reset_command_writes_no_ledger_entry(tmp_path, kind, body, status, code):
    """FIX-D 1: the kind and params are checked against the registry before the ledger (C13)."""
    ledger = Ledger()
    ops = FakeOps()
    ops.registry = jobs.Registry({**ops.registry.jobs, EXEC_RESET_SPEC.kind: EXEC_RESET_SPEC})
    app, _ctx, _ = build(tmp_path, ops, ledger=lambda: ledger)
    response = owner_client(app).post(BASE + f"/jobs/{kind}/commands", json=body, headers=writes())
    assert (response.status_code, response.json()) == (status, {"code": code})
    assert ledger.resets == [] and ops.queued == []


def test_a_registry_failure_refuses_the_reset_before_the_ledger(tmp_path):
    class Broken(FakeOps):
        @property
        def registry(self):
            raise ImportError("job module")

        @registry.setter
        def registry(self, value):
            pass

    ledger = Ledger()
    ops = Broken()
    app, _ctx, _ = build(tmp_path, ops, ledger=lambda: ledger)
    response = owner_client(app).post(
        BASE + "/jobs/health.reset_store/commands", json={"action": "run_now"}, headers=writes()
    )
    assert (response.status_code, response.json()) == (503, {"code": "ops_unavailable"})
    assert ledger.resets == [] and ops.queued == []


def test_a_real_reset_kind_writes_exactly_one_ledger_entry(tmp_path):
    ledger = Ledger()
    ops = FakeOps()
    app, _ctx, _ = build(tmp_path, ops, ledger=lambda: ledger)
    response = owner_client(app).post(
        BASE + "/jobs/health.reset_store/commands",
        json={"action": "run_now", "params": {"scope": "research"}},
        headers=writes(),
    )
    assert response.status_code == 202
    assert ledger.resets == [frozenset({"research"})]
    assert ops.queued == [("health.reset_store", "run_now", {"scope": "research"})]


def test_service_commands_map_the_database_limit_to_429(tmp_path):
    ops = FakeOps()
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    path = BASE + "/services/receiver/commands"
    assert client.post(path, json={"action": "pause_uploads"}, headers=writes()).status_code == 202
    # This process allows one command per service a minute.
    again = client.post(path, json={"action": "resume_uploads"}, headers=writes())
    assert (again.status_code, again.json()) == (429, {"code": "rate_limited"})
    for error in (ops_store.RateLimited(), DbRateLimit()):
        ops.service_error = error
        fresh = build(tmp_path, ops)[0]
        response = owner_client(fresh).post(BASE + "/services/dashboard/commands",
                                            json={"action": "restart"}, headers=writes())  # fmt: skip
        assert (response.status_code, response.json()) == (429, {"code": "rate_limited"})
    bad = client.post(BASE + "/services/postgres/commands", json={"action": "restart"},
                      headers=writes())  # fmt: skip
    assert bad.status_code == 404


def test_schedule_conflict_is_revision_mismatch(tmp_path):
    ops = FakeOps()
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    body = {"enabled": True, "local_time": "13:30", "weekdays": 127, "revision": 4}
    path = BASE + "/jobs/backup.scheduled/schedule"
    assert client.put(path, json=body, headers=writes()).json() == {"revision": 5}
    ops.schedule_error = ops_store.RevisionConflict()
    response = client.put(path, json=body, headers=writes())
    assert (response.status_code, response.json()) == (409, {"code": "revision_mismatch"})
    ops.schedule_error = ops_store.InvalidRequest("schedule_time")
    assert client.put(path, json=body, headers=writes()).json() == {"code": "invalid_time"}
    weekdays = client.put(path, json={**body, "weekdays": 0}, headers=writes())
    assert weekdays.json() == {"code": "invalid_weekdays"}


def test_runs_and_run_detail(tmp_path):
    ops = FakeOps()
    ops.queue_job("backup.manual", "run_now", {})
    ops.finish(1, "succeeded", log=[{"seq": 1, "at": NOW.isoformat(), "level": "info",
                                     "code": "backup.set_done", "counts": {"files": 3}}])  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    client = owner_client(app)
    detail = client.get(BASE + "/runs/101").json()
    assert detail["run"]["state"] == "succeeded" and detail["log"][0]["code"] == "backup.set_done"
    assert client.get(BASE + "/runs/999").status_code == 404
    assert client.get(BASE + "/runs/abc").status_code == 404
    runs = client.get(BASE + "/jobs/backup.manual/runs?limit=20").json()["runs"]
    assert [run["id"] for run in runs] == [101]
    assert client.get(BASE + "/jobs/backup.manual/runs?limit=0").status_code == 422


# --------------------------------------------------------------------------- sharing and Ask me


def test_sharing_stop_and_resume_with_confirmation_write_share_rows(tmp_path):
    store = FakeAskMe()
    app, _ctx, _ops = build(tmp_path, askme_store=lambda: store)
    client = owner_client(app)
    assert client.get(BASE + "/sharing").json() == {"state": "on", "changed_at": None,
                                                    "readable": True}  # fmt: skip
    stopped = client.post(BASE + "/sharing/stop", headers=writes())
    assert stopped.json() == {"state": "stopped", "changed_at": NOW.isoformat()}
    for body in ({}, {"confirm": "yes"}, {"confirm": "resume sharing", "x": 1}):
        refused = client.post(BASE + "/sharing/resume", json=body, headers=writes())
        assert refused.status_code == 422
    assert client.post(BASE + "/sharing/resume", json={"confirm": "Resume sharing"},
                       headers=writes()).json() == {"code": "confirm_required"}  # fmt: skip
    resumed = client.post(BASE + "/sharing/resume", json={"confirm": "resume sharing"},
                          headers=writes())  # fmt: skip
    assert resumed.json()["state"] == "on"
    assert store.log == ["sharing_stopped", "sharing_resumed"]


def test_sharing_stop_and_resume_go_through_the_process_latch(tmp_path):
    """ASKME-09: the System page and Ask me share one stop and resume path, so the in-memory
    latch the other features check and `health.sharing_state` never disagree."""
    store = FakeAskMe()
    latch = share_switch.StopLatch()
    app, _ctx, _ops = build(tmp_path, askme_store=lambda: store, sharing_latch=latch)
    client = owner_client(app)
    assert client.post(BASE + "/sharing/stop", headers=writes()).status_code == 200
    assert latch.stopped and store.stopped and latch.persistent
    resumed = client.post(BASE + "/sharing/resume", json={"confirm": "resume sharing"},
                          headers=writes())  # fmt: skip
    assert resumed.json() == {"state": "on", "changed_at": NOW.isoformat()}
    assert not latch.stopped and not store.stopped
    assert store.log == ["sharing_stopped", "sharing_resumed"]
    # A stop saved elsewhere while the latch is clear: resume still writes and clears both.
    store.set_sharing(True)
    assert client.post(BASE + "/sharing/resume", json={"confirm": "resume sharing"},
                       headers=writes()).json()["state"] == "on"  # fmt: skip
    assert not store.stopped and store.log[-1] == "sharing_resumed"


def test_an_unsaved_stop_holds_in_memory_and_is_reported_stopped(tmp_path):
    class Failing(FakeAskMe):
        def set_sharing(self, stopped, *, revision=None):
            raise RuntimeError("synthetic write failure")

    store = Failing()
    latch = share_switch.StopLatch()
    app, _ctx, _ops = build(tmp_path, askme_store=lambda: store, sharing_latch=latch)
    client = owner_client(app)
    stopped = client.post(BASE + "/sharing/stop", headers=writes())
    # HS-BATCH-3 m1: the latch is set but the stop was not saved: `stop_not_saved`, so the
    # page does not say nothing changed.
    assert stopped.status_code == 503 and stopped.json() == {"code": "stop_not_saved"}
    assert latch.stopped and client.get(BASE + "/sharing").json()["state"] == "stopped"
    refused = client.post(BASE + "/sharing/resume", json={"confirm": "resume sharing"},
                          headers=writes())  # fmt: skip
    assert refused.status_code == 503 and latch.stopped


@pytest.mark.parametrize("store", ["broken", "none"])
def test_a_stop_without_the_askme_store_sets_the_latch_and_says_not_saved(tmp_path, store):
    """HS-BATCH-3 review M1: the in-process latch is set before the store is opened; a store
    that cannot be opened is 503 `stop_not_saved`, and resume stays refused."""

    def broken():
        raise RuntimeError("synthetic: no pool")

    latch = share_switch.StopLatch()
    factory = broken if store == "broken" else None
    app, _ctx, _ops = build(tmp_path, askme_store=factory, sharing_latch=latch)
    client = owner_client(app)
    stopped = client.post(BASE + "/sharing/stop", headers=writes())
    assert stopped.status_code == 503 and stopped.json() == {"code": "stop_not_saved"}
    assert latch.stopped and not latch.persistent
    refused = client.post(BASE + "/sharing/resume", json={"confirm": "resume sharing"},
                          headers=writes())  # fmt: skip
    assert refused.status_code == 503 and latch.stopped
    # Fail closed without a hook too: nothing can record a resume.
    with pytest.raises(share_switch.LatchNotPersisted):
        latch.resume()
    assert latch.stopped


def test_a_cross_check_after_a_stop_with_no_askme_store_is_refused(tmp_path, monkeypatch):
    """HS-BATCH-3 review M1: the System page stop holds for the lab cross-check (it reads the
    process latch) even when the Ask me store could not be opened to save it."""
    from api import panel_crosscheck

    fresh = share_switch.StopLatch()
    monkeypatch.setattr(share_switch, "LATCH", fresh)

    def broken():
        raise RuntimeError("synthetic: no pool")

    # No latch of its own: the route uses the process latch, as deployed.
    app, _ctx, _ops = build(tmp_path, askme_store=broken, sharing_latch=None)
    stopped = owner_client(app).post(BASE + "/sharing/stop", headers=writes())
    assert stopped.json() == {"code": "stop_not_saved"} and fresh.stopped
    sent = []

    class NoStore:
        def document(self, identifier):  # pragma: no cover - the stop refuses first
            raise AssertionError("the document was read")

    with pytest.raises(panel_crosscheck.CrossCheckFailure) as refused:
        panel_crosscheck.run(NoStore(), tmp_path, "synthetic", transport=sent.append)
    assert refused.value.reason == panel_crosscheck.SHARING_STOPPED and sent == []


def test_sharing_reads_unreadable_as_stopped(tmp_path):
    class Broken(FakeAskMe):
        def sharing_state(self):
            raise RuntimeError("unreadable")

    app, _ctx, _ops = build(tmp_path, askme_store=lambda: Broken())
    assert owner_client(app).get(BASE + "/sharing").json()["state"] == "stopped"


def test_askme_velocity_round_trip_conflict_and_range(tmp_path):
    store = FakeAskMe()
    # Velocity is not a /v1/system route: it also works on the host (PostgreSQL storage).
    app, _ctx, _ops = build(tmp_path, rule=trust.host_rule("dashboard"),
                            askme_store=lambda: store)  # fmt: skip
    client = owner_client(app, "127.0.0.1")
    assert client.get("/v1/askme/velocity").json() == {
        "min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "2.00", "revision": 0
    }  # fmt: skip
    body = {"min_seconds": 10, "per_hour": 30, "alert_usd_per_hour": "1.50", "revision": 0}
    saved = client.put("/v1/askme/velocity", json=body, headers=writes())
    assert saved.status_code == 200 and saved.json()["revision"] == 1
    stale = client.put("/v1/askme/velocity", json=body, headers=writes())
    assert (stale.status_code, stale.json()) == (409, {"askme": "revision_conflict"})
    out = client.put("/v1/askme/velocity", json={**body, "min_seconds": 0, "revision": 1},
                     headers=writes())  # fmt: skip
    assert (out.status_code, out.json()) == (422, {"askme": "velocity_invalid"})
    extra = client.put("/v1/askme/velocity", json={**body, "x": 1}, headers=writes())
    assert extra.json() == {"askme": "velocity_invalid"}


def test_askme_velocity_without_postgresql_is_503(tmp_path):
    def unavailable():
        raise system_routes.Refusal(503, "askme_requires_postgresql")

    app, _ctx, _ops = build(tmp_path, askme_store=unavailable)
    response = owner_client(app).get("/v1/askme/velocity")
    assert (response.status_code, response.json()) == (503, {"askme": "askme_requires_postgresql"})


# --------------------------------------------------------------------------- receiver and caps


def test_token_reveal_is_post_and_same_origin_only(tmp_path):
    app, ctx, _ops = build(tmp_path)
    token = secrets.token_urlsafe(32)
    (ctx.home / "upload-token").write_text(token + "\n")
    client = owner_client(app)
    assert client.get(BASE + "/receiver/token/reveal").status_code == 405
    assert client.post(BASE + "/receiver/token/reveal", headers=writes()).status_code == 403
    shown = client.post(BASE + "/receiver/token/reveal", headers=reveal_headers())
    assert shown.json() == {"token": token}
    assert client.get(BASE + "/receiver/ca.cer").status_code == 404
    (ctx.home / "sync-ca.cer").write_bytes(b"synthetic certificate")
    assert client.get(BASE + "/receiver/ca.cer").content == b"synthetic certificate"


def test_spend_caps_are_written_to_both_config_files(tmp_path):
    app, ctx, ops = build(tmp_path)
    client = owner_client(app)
    body = {"daily_usd": "2", "monthly_usd": "20.5", "ask_daily_usd": 3}
    missing = client.put(BASE + "/settings/spend", json=body, headers=writes())
    assert (missing.status_code, missing.json()) == (409, {"code": "config_missing"})
    (ctx.config_ui / "research.json").write_text(json.dumps({"ai": {"enabled": True}}))
    (ctx.config_ui / "research-ui.json").write_text(json.dumps({"postgres": {"port": 1}}))
    saved = client.put(BASE + "/settings/spend", json=body, headers=writes())
    assert saved.json() == {"daily_usd": "2.00", "monthly_usd": "20.50", "ask_daily_usd": "3.00"}
    job = json.loads((ctx.config_ui / "research.json").read_text())
    assert job["ai"] == {"enabled": True, "daily_usd": "2.00", "monthly_usd": "20.50",
                         "ask_daily_usd": "3.00"}  # fmt: skip
    ui = json.loads((ctx.config_ui / "research-ui.json").read_text())
    assert ui["postgres"] == {"port": 1} and ui["ai"]["monthly_usd"] == "20.50"
    assert ops.steps["spend_caps"]["state"] == "done"
    for bad in ({**body, "daily_usd": "-1"}, {**body, "daily_usd": "1e3"},
                {**body, "daily_usd": True}, {"daily_usd": "1"}):  # fmt: skip
        response = client.put(BASE + "/settings/spend", json=bad, headers=writes())
        assert (response.status_code, response.json()) == (422, {"code": "cap_invalid"})
    order = client.put(BASE + "/settings/spend", json={**body, "daily_usd": "30"},
                       headers=writes())  # fmt: skip
    assert order.json() == {"code": "cap_order"}


def test_bodies_must_be_json_objects(tmp_path):
    app, _ctx, _ops = build(tmp_path)
    client = owner_client(app)
    path = BASE + "/setup/steps/storage"
    raw = client.put(path, content=b"{", headers={**writes(), "Content-Type": "application/json"})
    assert raw.json() == {"code": "invalid_json"}
    text = client.put(path, content=b"{}", headers={**writes(), "Content-Type": "text/plain"})
    assert text.status_code == 415
    listed = client.put(path, json=["done"], headers=writes())
    assert listed.json() == {"code": "invalid_request"}


# --------------------------------------------------------------------------- SYSTEM-LIVE


def _running_job(kind: str, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "worker": "research", "web_allowed": True, "schedulable": False,
            "schedule": None, "failing": False, "params_schema": {}, "last_run": None,
            "active_run": None, **extra}  # fmt: skip


def test_overview_jobs_carry_the_active_run_progress_and_the_median_of_succeeded_runs(tmp_path):
    ops = FakeOps()
    active = {"id": 7, "kind": "research.daily", "state": "running",
              "started_at": (NOW - timedelta(minutes=12)).isoformat(), "finished_at": None,
              "progress": {"phase": "sources.batch", "step": 0, "steps": 4,
                           "counts": {"requests": 40, "sources_ok": 3}}}  # fmt: skip
    ops.overview = [
        _running_job("research.daily", active_run=active),
        _running_job("research.prices"),
        _running_job("backup.manual"),
        _running_job("research.verify"),
    ]
    # Newest first; only the newest five count. Odd, even and none.
    ops.durations = {"research.prices": [60, 600, 120], "backup.manual": [100, 200, 300, 400],
                     "research.verify": [10, 20, 30, 40, 50, 9999]}  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    body = owner_client(app).get(BASE + "/overview").json()
    jobs_ = {job["kind"]: job for job in body["jobs"]}
    daily = jobs_["research.daily"]
    # The page's live card reads these as they are: codes and counts only.
    assert daily["active_run"]["started_at"] == active["started_at"]
    assert daily["active_run"]["progress"] == active["progress"]
    assert (daily["median_seconds"], daily["median_runs"]) == (None, 0)
    medians = {kind: (job["median_seconds"], job["median_runs"]) for kind, job in jobs_.items()}
    assert medians["research.prices"] == (120, 3)
    assert medians["backup.manual"] == (250, 4)
    assert medians["research.verify"] == (30, 5)


def test_a_failed_duration_read_leaves_the_median_out_and_the_overview_loads(tmp_path):
    ops = FakeOps()
    ops.overview = [_running_job("research.prices")]

    def broken():
        raise RuntimeError("synthetic")

    ops.run_durations = broken
    app, _ctx, _ = build(tmp_path, ops)
    response = owner_client(app).get(BASE + "/overview")
    assert response.status_code == 200
    job = response.json()["jobs"][0]
    assert (job["median_seconds"], job["median_runs"]) == (None, 0)


def test_the_median_ignores_values_that_are_not_whole_non_negative_seconds():
    assert system_routes._median_seconds([True, -1, 1.5, "60", None, 90, 30]) == (60, 2)
    assert system_routes._median_seconds(None) == (None, 0)
    assert system_routes.DURATION_RUNS == 5


def test_an_active_run_carries_the_params_it_was_started_with_allowlisted(tmp_path):
    ops = FakeOps()
    schema = {"backfill_years": {"type": "int", "min": 0, "max": 6},
              "max_new_items": {"type": "int", "min": 1, "max": 100000}}  # fmt: skip
    active = {"id": 8, "kind": "research.daily", "state": "running", "command_id": 41,
              "started_at": NOW.isoformat(), "finished_at": None, "progress": None}  # fmt: skip
    ops.overview = [
        _running_job("research.daily", params_schema=schema, active_run=active),
        _running_job("research.prices", active_run={**active, "id": 9, "command_id": None}),
    ]
    # Names the kind does not take, and values that are neither whole numbers nor codes, go.
    ops.command_params = {41: {"max_new_items": 50, "backfill_years": 2, "other": 1,
                               "max_vectorise": True, "nested": {"a": 1}}}  # fmt: skip
    app, _ctx, _ = build(tmp_path, ops)
    jobs_ = {job["kind"]: job for job in owner_client(app).get(BASE + "/overview").json()["jobs"]}
    assert jobs_["research.daily"]["active_run"]["params"] == {"max_new_items": 50,
                                                               "backfill_years": 2}  # fmt: skip
    assert jobs_["research.prices"]["active_run"]["params"] == {}
    assert jobs_["research.daily"]["active_run"]["command_id"] == 41

    def broken(ids):
        raise RuntimeError("synthetic")

    ops.run_params = broken
    body = owner_client(app).get(BASE + "/overview").json()
    assert body["jobs"][0]["active_run"]["params"] == {}
