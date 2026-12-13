"""Commands, run states and child processes of the platform worker (CONTAINER_PLATFORM.md 4.5; CONT-04).

* The command state machine: ``superseded`` before the instance started, ``expired`` after
  10 minutes, ``web_allowed`` and ``exec``-only kinds, params re-validated against the in-code
  spec (a forged param is refused), exclusive groups (busy or queued), cancel.
* The 4.5 exit-code table and the cancel ladder (SIGINT, SIGTERM after 60 s, SIGKILL 30 s later).
* Job specs, argv building and the registry; the CLI's parameter parsing.
* L2: a child's environment holds only the credential paths its spec names, and the docs say this
  is not a boundary.
* The worker loop with a fake store and fake children: timeout, cancel, restart.

No database and no real child process here (``tests/integration/platform/test_worker.py`` has
both). All data is synthetic.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from api.platform import cli, jobs, ops_store, progress, worker
from api.platform.ops_store import CommandRow, ServiceCommandRow
from api.platform.scheduler import Schedule, ScheduleState

T0 = datetime(2026, 12, 12, 14, 0, tzinfo=UTC)
START = T0 - timedelta(minutes=5)  # instance start


def spec(kind: str = "demo.job", **kwargs) -> jobs.JobSpec:
    base = {
        "worker": "research",
        "argv": ("api.demo", "run"),
        "max_minutes": 30,
        "params": {"limit": jobs.IntParam(1, 100, "--limit"),
                   "mode": jobs.EnumParam(("fast", "dry_run"), flag="--mode")},
        "progress_keys": ("items",),
    }
    base.update(kwargs)
    return jobs.JobSpec(kind=kind, **base)


def command(action: str = "run_now", params=None, *, source: str = "web", kind: str = "demo.job",
            requested: datetime = T0, expires: datetime | None = None) -> CommandRow:
    return CommandRow(1, kind, action, params or {}, source, requested,
                      expires or requested + timedelta(minutes=10))


def decide(row: CommandRow, *, now: datetime = T0, the_spec=..., busy=False, running=False,
           queued=False, start: datetime = START) -> ops_store.CommandDecision:
    return worker.decide_job_command(
        row, now, spec=spec() if the_spec is ... else the_spec, worker="research",
        instance_start=start, group_busy=busy, kind_running=running, kind_queued=queued,
    )


# --------------------------------------------------------------------------- command decisions


def test_instance_command_from_before_the_instance_start_is_superseded():
    decision = decide(command(requested=START - timedelta(seconds=1)))
    assert (decision.outcome, decision.act) == ("superseded", "none")


def test_instance_service_restart_from_before_the_start_is_superseded_not_obeyed():
    row = ServiceCommandRow(7, "restart", "web", START - timedelta(seconds=1),
                            START + timedelta(minutes=9))
    decision = worker.decide_service_command(row, T0, instance_start=START)
    assert (decision.outcome, decision.act) == ("superseded", "none")
    fresh = ServiceCommandRow(8, "restart", "web", T0, T0 + timedelta(minutes=10))
    assert worker.decide_service_command(fresh, T0, instance_start=START).act == "restart"


def test_expired_command_claimed_after_ten_minutes_never_runs():
    row = command(requested=T0 - timedelta(minutes=11))
    decision = decide(row, now=T0, start=T0 - timedelta(hours=1))
    assert (decision.outcome, decision.act) == ("expired", "none")
    late = ServiceCommandRow(9, "restart", "web", T0 - timedelta(minutes=11),
                             T0 - timedelta(minutes=1))
    assert worker.decide_service_command(late, T0, instance_start=START - timedelta(hours=1)
                                         ).outcome == "expired"


def test_expired_boundary_is_inclusive_of_expires_at():
    row = command(requested=T0 - timedelta(minutes=10), expires=T0)
    earlier = T0 - timedelta(hours=1)
    assert decide(row, now=T0, start=earlier).outcome == "accepted"
    assert decide(row, now=T0 + timedelta(microseconds=1), start=earlier).outcome == "expired"


def test_web_allowed_false_kind_from_the_web_is_rejected():
    hidden = spec(web_allowed=False)
    decision = decide(command(source="web"), the_spec=hidden)
    assert (decision.outcome, decision.code) == ("rejected", "web_not_allowed")
    # The same kind from the container CLI is accepted.
    assert decide(command(source="exec"), the_spec=hidden).outcome == "accepted"


def test_web_allowed_migration_kinds_take_exec_commands_only():
    migration = spec("migration.verify", worker="health", web_allowed=False, params={},
                     progress_keys=())
    for source in ("web", "worker", "init"):
        decision = worker.decide_job_command(
            command(source=source, kind="migration.verify"), T0, spec=migration, worker="health",
            instance_start=START, group_busy=False, kind_running=False, kind_queued=False)
        assert decision.outcome == "rejected", source
    accepted = worker.decide_job_command(
        command(source="exec", kind="migration.verify"), T0, spec=migration, worker="health",
        instance_start=START, group_busy=False, kind_running=False, kind_queued=False)
    assert (accepted.outcome, accepted.act) == ("accepted", "start")
    with pytest.raises(jobs.SpecError):
        spec("migration.import", worker="health", web_allowed=True)


def test_unknown_or_other_worker_kind_is_rejected():
    assert decide(command(), the_spec=None).code == "unknown_kind"
    other = spec(worker="health")
    assert decide(command(), the_spec=other).code == "unknown_kind"


@pytest.mark.parametrize(("params", "code"), [
    ({"limit": 0}, "param_range"),
    ({"limit": 101}, "param_range"),
    ({"limit": "5"}, "param_type"),
    ({"limit": 5.0}, "param_type"),
    ({"limit": True}, "param_type"),
    ({"mode": "rm -rf"}, "param_value"),
    ({"mode": 1}, "param_value"),
    ({"backfill_years": 5}, "param_unknown"),
    ({"limit": 5, "argv": "--evil"}, "param_unknown"),
])
def test_forged_params_are_refused_by_the_worker_re_validation(params, code):
    # The database copy of params_schema is not trusted: these may have passed a tampered one.
    decision = decide(command(params=params))
    assert (decision.outcome, decision.code) == ("rejected", code)


def test_valid_params_are_accepted_and_kept():
    decision = decide(command(params={"limit": 7, "mode": "dry_run"}))
    assert (decision.outcome, decision.act, dict(decision.params)) == (
        "accepted", "start", {"limit": 7, "mode": "dry_run"})


def test_busy_group_rejects_run_now_but_queues_one_for_a_scheduled_kind():
    plain = decide(command(), busy=True)
    assert (plain.outcome, plain.code) == ("rejected", "busy")
    scheduled = spec(schedule=Schedule(time(14, 30)))
    queued = decide(command(), the_spec=scheduled, busy=True)
    assert (queued.outcome, queued.code, queued.act) == ("accepted", "queued", "queue")
    again = decide(command(), the_spec=scheduled, busy=True, queued=True)
    assert (again.outcome, again.code) == ("rejected", "busy")


def test_pause_resume_need_a_schedule_and_cancel_needs_a_run():
    assert decide(command("pause")).code == "not_schedulable"
    scheduled = spec(schedule=Schedule(time(14, 30)))
    assert decide(command("pause"), the_spec=scheduled).act == "pause"
    assert decide(command("resume"), the_spec=scheduled).act == "resume"
    assert decide(command("cancel")).code == "not_running"
    assert decide(command("cancel"), running=True).act == "cancel"
    assert decide(command("cancel"), queued=True).act == "cancel"


# --------------------------------------------------------------------------- exit-code table


@pytest.mark.parametrize(("code", "reason", "escalated", "errors", "state", "extra"), [
    (0, None, False, [], "succeeded", []),
    (0, "cancel", False, [], "succeeded", []),
    (2, "cancel", False, ["interrupted"], "cancelled", []),
    (2, "timeout", False, [], "partial", ["timed_out"]),
    (2, None, False, ["source.failed"], "partial", []),
    (3, None, False, ["usage"], "failed_config", []),
    (4, None, False, ["locked"], "skipped_locked", []),
    (4, None, False, ["run-in-progress"], "skipped_locked", []),
    (4, None, False, ["storage-error:operationalerror"], "unavailable", []),
    (-9, "cancel", True, [], "cancelled", []),
    (1, "cancel", True, [], "cancelled", []),  # Windows: terminate() exits 1
    (-9, "timeout", True, [], "failed_internal", ["timed_out", "killed"]),
    (-11, None, False, [], "failed_internal", ["killed"]),
    (1, None, False, ["internal-error:valueerror"], "failed_internal", []),
    (2, "stop", False, ["interrupted"], "interrupted", ["worker_stopped"]),
])
def test_exit_code_table(code, reason, escalated, errors, state, extra):
    got_state, got_codes = worker.run_outcome(code, reason=reason, escalated=escalated,
                                              error_codes=errors)
    assert got_state == state
    assert got_codes == [*errors, *extra]


def test_outcome_drops_codes_that_are_not_codes():
    _, codes = worker.run_outcome(2, reason=None, escalated=False,
                                  error_codes=["ok.code", "Title With Spaces", "x" * 80])
    assert codes == ["ok.code"]


def test_child_error_codes_are_parsed_and_the_rest_discarded():
    out = b'{"error_codes": ["locked", "Patient Name", 5, "a.b"], "summary": "free text"}'
    assert jobs.child_error_codes(out) == ["locked", "a.b"]
    assert jobs.child_error_codes(b"not json") == []
    assert jobs.child_error_codes(b"[1, 2]") == []


# --------------------------------------------------------------------------- cancel ladder


def test_cancel_ladder_interrupts_then_terminates_then_kills():
    ladder = worker.CancelLadder(60, 30)
    assert ladder.step(0) is None
    assert ladder.begin(100) == "interrupt"
    assert ladder.begin(101) is None  # one ladder per run
    assert ladder.step(159) is None
    assert ladder.step(160) == "terminate" and ladder.escalated
    assert ladder.step(189) is None
    assert ladder.step(190) == "kill"
    assert ladder.step(500) is None


def test_stop_shortens_a_running_ladder():
    ladder = worker.CancelLadder(60, 30)
    ladder.begin(0)
    ladder.shorten(40, 20)
    assert ladder.step(40) == "terminate"
    assert ladder.step(60) == "kill"


# --------------------------------------------------------------------------- specs and argv


def test_build_argv_uses_only_validated_params_in_declaration_order():
    s = spec()
    assert jobs.build_argv(s, {"mode": "dry_run", "limit": 3}, python="py") == [
        "py", "-m", "api.demo", "run", "--limit", "3", "--mode", "dry_run"]
    with pytest.raises(jobs.ParamsError):
        jobs.build_argv(s, {"limit": "3; rm -rf /"}, python="py")


def test_enum_values_can_map_to_fixed_flags():
    s = spec(params={"mode": jobs.EnumParam(
        ("backfill", "dry_run"),
        value_argv={"backfill": ("--backfill",), "dry_run": ("--dry-run",)})})
    assert jobs.build_argv(s, {"mode": "dry_run"}, python="py")[-1] == "--dry-run"


@pytest.mark.parametrize("bad", [
    {"kind": "Bad.Kind"},
    {"kind": "nodot"},
    {"worker": "dashboard"},
    {"argv": ()},
    {"argv": ("api.demo", "run; rm")},
    {"argv": ("../evil",)},
    {"max_minutes": 0},
    {"max_minutes": 1441},
    {"progress_keys": ("Items",)},
    {"progress_keys": ("dropped",)},
    {"secrets": ("../core/store-key",)},
    {"db_roles": ("phi_app",)},  # research jobs never get a phi_local role
    {"env": ("PATH",)},
    {"params": {"Bad": jobs.IntParam(1, 2, "--bad")}},
])
def test_bad_specs_are_refused(bad):
    with pytest.raises(jobs.SpecError):
        spec(**bad)


def test_param_definitions_are_checked():
    with pytest.raises(jobs.SpecError):
        jobs.IntParam(5, 1, "--x")
    with pytest.raises(jobs.SpecError):
        jobs.IntParam(1, 2, "-x")
    with pytest.raises(jobs.SpecError):
        jobs.EnumParam(("a",))
    with pytest.raises(jobs.SpecError):
        jobs.EnumParam(("a", "a"), flag="--x")
    with pytest.raises(jobs.SpecError):
        jobs.EnumParam(("a", "b"), value_argv={"a": ("--a",)})


def test_spec_rows_for_the_catalogue():
    s = spec(schedule=Schedule(time(14, 30)))
    assert s.exclusive_group == "demo.job" and s.schedulable
    assert s.counter_keys == ("items", "dropped")
    assert s.params_schema() == {"limit": {"type": "int", "min": 1, "max": 100},
                                 "mode": {"type": "enum", "values": ["fast", "dry_run"]}}


def test_registry_refuses_duplicates_and_collects_hooks():
    class One:
        JOBS = (spec(),)
        START_HOOKS = (jobs.StartHook("health", "seed_secrets", lambda: None),)
        COUNTER_SOURCES = (jobs.CounterSource("health", ("disk_free_mb",), dict),)

    registry = jobs.build_registry([One])
    assert registry.get("demo.job") is not None and len(registry.start_hooks) == 1
    assert "disk_free_mb" in registry.count_keys()["counters:health-worker"]
    assert "disk_free_mb" not in registry.count_keys()["counters:research-worker"]
    with pytest.raises(jobs.SpecError):
        jobs.build_registry([One, One])


def test_selftest_kinds_are_opt_in():
    assert "platform.selftest" not in jobs.load_registry(include_selftest=False).jobs
    registry = jobs.load_registry(include_selftest=True)
    assert registry.get("platform.selftest").worker == "health"
    assert registry.get("platform.selftest_research").worker == "research"
    # job_modules is a plain list of module names relative to the api package.
    from api.platform import job_modules

    assert isinstance(job_modules.MODULES, tuple)
    assert all(isinstance(name, str) for name in job_modules.MODULES)


def test_cli_parses_params_against_the_in_code_spec():
    s = spec()
    assert cli.parse_params(s, ["--limit", "5", "--mode", "dry_run"]) == {
        "limit": 5, "mode": "dry_run"}
    for tokens in (["--limit"], ["--limit", "-5"], ["--limit", "1e3"], ["--other", "1"],
                   ["limit", "5"], ["--limit", "5", "--limit", "6"], ["--mode", "slow"]):
        with pytest.raises(jobs.ParamsError):
            cli.parse_params(s, tokens)


# --------------------------------------------------------------------------- credentials (L2)


def test_child_credential_paths_are_not_a_boundary_and_say_so():
    for module in (worker, jobs):
        assert "not a security boundary" in " ".join(module.__doc__.split()).lower()


def test_child_environment_holds_only_the_named_credentials(tmp_path: Path):
    research = tmp_path / "research"
    keys = tmp_path / "keys"
    (research).mkdir()
    (keys / "openrouter-job-key").mkdir(parents=True)
    (research / "research-job-password").write_text("synthetic-password-0001\n")
    (research / "qdrant-api-key").write_text("synthetic-qdrant-0001\n")
    (research / "ops-research-password").write_text("synthetic-ops-0001\n")
    (keys / "openrouter-job-key" / "key").write_text("synthetic-key\n")
    target = ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit", "phi_ops_research",
                                 research / "ops-research-password")
    w = worker.Worker(
        "research", jobs.build_registry([]), target=target, zone=None,
        secret_roots=(research, keys),
        environ={"PATH": "/usr/bin", "OPENROUTER_API_KEY": "leak", "PHI_STORE_KEY": "leak",
                 "PHI_TZ": "Etc/UTC"},
    )
    s = spec(secrets=("openrouter-job-key", "missing-secret"), db_roles=("phi_research_job",))
    env = w.child_env(s, 41)
    assert env[jobs.secret_env_name("openrouter-job-key")] == str(
        keys / "openrouter-job-key" / "key")
    assert env[jobs.secret_env_name("research-job-password")] == str(
        research / "research-job-password")
    assert jobs.secret_env_name("qdrant-api-key") not in env  # present, but not named
    assert jobs.secret_env_name("missing-secret") not in env
    assert "OPENROUTER_API_KEY" not in env and "PHI_STORE_KEY" not in env
    assert env["TZ"] == "UTC" and env["PATH"] == "/usr/bin"
    assert env[progress.ENV_RUN_ID] == "41" and env[progress.ENV_COUNTER_KEYS] == "items,dropped"
    assert ops_store.OpsTarget.from_env(env) == target
    assert jobs.secret_file("openrouter-job-key", env) == keys / "openrouter-job-key" / "key"


# --------------------------------------------------------------------------- worker loop (fakes)


class FakeChild:
    def __init__(self, argv, env):
        self.argv, self.env = argv, env
        self.signals: list[str] = []
        self.code: int | None = None
        self.stdout = b""

    def poll(self):
        return self.code

    def output(self):
        return self.stdout

    def interrupt(self):
        self.signals.append("interrupt")

    def terminate(self):
        self.signals.append("terminate")

    def kill(self):
        self.signals.append("kill")
        self.code = -9


class FakeStore:
    def __init__(self, conn, worker_name, instance_id):
        self.conn = conn
        conn.store = self
        self.runs: dict[int, dict] = {}
        self.job_commands: list[CommandRow] = []
        self.service_commands: list[ServiceCommandRow] = []
        self.decided: list = []
        self.heartbeats: list[dict] = []
        self.schedule_states: dict[str, ScheduleState] = {}
        self.wall = T0

    def try_lock(self):
        return self.conn.lock

    def now(self):
        return self.wall

    def sweep_commands(self, since):
        return {"superseded": 0, "expired": 0}

    def claim_service_commands(self, since, decide):
        rows, self.service_commands = self.service_commands, []
        out = [(row, decide(row, self.wall)) for row in rows]
        self.decided.extend(out)
        return out

    def claim_job_commands(self, since, decide):
        rows, self.job_commands = self.job_commands, []
        out = [(row, decide(row, self.wall)) for row in rows]
        self.decided.extend(out)
        return out

    def start_run(self, kind, trigger, *, image_revision, command_id=None, scheduled_for=None):
        run_id = len(self.runs) + 1
        self.runs[run_id] = {"kind": kind, "trigger": trigger, "state": "starting",
                             "command_id": command_id}
        return run_id

    def set_run_state(self, run_id, state):
        self.runs[run_id]["state"] = state

    def finish_run(self, run_id, state, exit_code, error_codes):
        self.runs[run_id].update(state=state, exit_code=exit_code, error_codes=list(error_codes))
        return True

    def touch_runs(self, run_ids):
        pass

    def interrupt_stale_runs(self):
        return []

    def schedules(self, kinds):
        return {k: v for k, v in self.schedule_states.items() if k in kinds}

    def slot_runs(self, kind, slot):
        return []

    def heartbeat(self, **kwargs):
        self.heartbeats.append(kwargs)


class FakeConn:
    closed = False
    broken = False

    def __init__(self, lock=True):
        self.lock = lock

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def rig(tmp_path):
    clock = Clock()
    children: list[FakeChild] = []
    conn = FakeConn()
    s = spec(max_minutes=1, schedule=Schedule(time(14, 30), enabled=False))
    w = worker.Worker(
        "research", jobs.build_registry([type("M", (), {"JOBS": (s,)})]),
        target=ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit", "phi_ops_research",
                                   tmp_path / "pw"),
        zone=None, connect=lambda target, name: conn,
        spawner=lambda argv, env, cwd: children.append(FakeChild(argv, env)) or children[-1],
        store_factory=FakeStore, clock=clock,
        timings=worker.Timings(command_poll=0, heartbeat=0, schedule=3600),
        heartbeat_file=tmp_path / "heartbeat", out=open(tmp_path / "log", "w"),  # noqa: SIM115
    )
    assert w.acquire()
    yield w, conn.store, children, clock
    w.out.close()


def test_worker_runs_a_command_and_records_the_outcome(rig):
    w, store, children, _clock = rig
    store.wall = w.started_at = T0
    store.job_commands.append(command(params={"limit": 3}))
    w.step()
    assert len(children) == 1 and children[0].argv[-2:] == ["--limit", "3"]
    assert store.runs[1]["state"] == "running" and store.runs[1]["command_id"] == 1
    children[0].stdout = b'{"error_codes": ["source.failed"]}'
    children[0].code = 2
    w.step()
    assert store.runs[1]["state"] == "partial"
    assert store.runs[1]["error_codes"] == ["source.failed"]
    assert store.heartbeats[-1]["counters"]["runs_started"] == 1
    assert (w.heartbeat_file).exists()


def test_worker_cancel_runs_the_ladder_to_a_cancelled_state(rig):
    w, store, children, clock = rig
    store.wall = w.started_at = T0
    store.job_commands.append(command())
    w.step()
    store.job_commands.append(command("cancel"))
    w.step()
    child = children[0]
    assert child.signals == ["interrupt"] and store.runs[1]["state"] == "cancelling"
    clock.now += 60
    w.step()
    assert child.signals == ["interrupt", "terminate"]
    clock.now += 30
    w.step()  # kill; the fake child is now dead
    w.step()
    assert child.signals[-1] == "kill"
    assert store.runs[1]["state"] == "cancelled"


def test_worker_timeout_interrupts_and_records_timed_out(rig):
    w, store, children, clock = rig
    store.wall = w.started_at = T0
    store.job_commands.append(command())
    w.step()
    clock.now += 61  # max_minutes = 1
    w.step()
    assert children[0].signals == ["interrupt"]
    children[0].code = 2
    w.step()
    assert (store.runs[1]["state"], store.runs[1]["error_codes"]) == ("partial", ["timed_out"])


def test_worker_restart_command_commits_then_stops_children_and_exits_zero(rig):
    w, store, children, _clock = rig
    store.wall = w.started_at = T0
    store.job_commands.append(command())
    w.step()
    store.service_commands.append(ServiceCommandRow(5, "restart", "web", T0, T0 + timedelta(
        minutes=10)))
    store.job_commands.append(command(params={"limit": 1}))
    w.step()
    assert w.stopping == "restart" and w.exit_code == 0
    assert children[0].signals == ["interrupt"]
    assert len(children) == 1  # nothing new starts while stopping
    children[0].code = 2
    w.step()
    assert store.runs[1]["state"] == "interrupted"
    assert "worker_stopped" in store.runs[1]["error_codes"]
    assert store.heartbeats[-1]["state"] == "degraded"


def test_worker_second_instance_does_not_become_active(tmp_path):
    conn = FakeConn(lock=False)
    w = worker.Worker(
        "health", jobs.build_registry([]),
        target=ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit", "phi_ops_health",
                                   tmp_path / "pw"),
        zone=None, connect=lambda target, name: conn, store_factory=FakeStore,
        out=open(tmp_path / "log", "w"),  # noqa: SIM115
    )
    assert not w.acquire()
    assert conn.closed and w.store is None
    w.out.close()


def test_worker_refuses_a_target_of_another_role(tmp_path):
    with pytest.raises(ValueError):
        worker.Worker("health", jobs.build_registry([]), zone=None,
                      target=ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit",
                                                 "phi_ops_research", tmp_path / "pw"))


def test_role_lock_keys_differ_per_role():
    assert ops_store.role_lock_key("research") != ops_store.role_lock_key("health")
    assert isinstance(uuid.uuid4(), uuid.UUID)


def test_image_revision_falls_back_and_never_invents(tmp_path):
    versions = tmp_path / "VERSIONS.json"
    versions.write_text('{"revision": "unset"}')
    assert worker.image_revision({"PHI_REV": "1e09e0ed00b6"}, versions) == ("1e09e0ed00b6", True)
    assert worker.image_revision({}, versions) == (worker.UNKNOWN_REVISION, False)
    versions.write_text('{"revision": "abcdef1234"}')
    assert worker.image_revision({}, versions) == ("abcdef1234", True)


def test_heartbeat_check_exit_codes(tmp_path):
    path = tmp_path / "beat"
    assert worker.check_heartbeat(path) == 1
    path.write_text("1")
    assert worker.check_heartbeat(path) == 0
    assert worker.check_heartbeat(path, max_age=-1) == 1


# --------------------------------------------------------------------------- review M1, M2


def hook_worker(tmp_path, hook, clock):
    module = type("M", (), {"JOBS": (), "START_HOOKS": (jobs.StartHook("research", "seed", hook),)})
    conn = FakeConn()
    w = worker.Worker(
        "research", jobs.build_registry([module]),
        target=ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit", "phi_ops_research",
                                   tmp_path / "pw"),
        zone=None, connect=lambda target, name: conn, store_factory=FakeStore, clock=clock,
        timings=worker.Timings(command_poll=0, heartbeat=0, schedule=3600, hook_retry=60),
        heartbeat_file=tmp_path / "heartbeat", out=open(tmp_path / "log", "w"),  # noqa: SIM115
    )
    return w, conn


def test_m1_a_failed_start_hook_is_retried_on_a_backoff_until_ready(tmp_path):
    clock = Clock()
    calls = {"n": 0}

    def hook():
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("secret volume not mounted yet")

    w, conn = hook_worker(tmp_path, hook, clock)
    try:
        assert w.acquire()
        assert (w.ready, calls["n"]) == (False, 1)
        assert "start_hook_failed:seed" in w.reasons
        assert conn.store.heartbeats[-1]["state"] == "degraded"
        w.step()  # before the backoff: not retried
        assert calls["n"] == 1 and not (tmp_path / "heartbeat").exists()
        clock.now += 60
        w.step()
        assert (w.ready, calls["n"]) == (False, 2)
        clock.now += 60
        w.step()
        assert (w.ready, calls["n"]) == (True, 3)
        assert "start_hook_failed:seed" not in w.reasons
        assert conn.store.heartbeats[-1]["state"] == "ok"
        assert (tmp_path / "heartbeat").exists()
        clock.now += 600
        w.step()
        assert calls["n"] == 3  # a hook that passed is not run again
    finally:
        w.out.close()


class FlakyStore(FakeStore):
    """``start_run`` fails while ``down`` is set, as a lost connection would."""

    down = False

    def start_run(self, kind, trigger, **kwargs):
        if self.down:
            self.conn.broken = True
            raise worker_psycopg().OperationalError("connection lost")
        return super().start_run(kind, trigger, **kwargs)


def worker_psycopg():
    import psycopg

    return psycopg


def test_m2_claimed_decisions_survive_a_failed_start_and_are_replayed(tmp_path):
    clock = Clock()
    conns: list[FakeConn] = []

    def connect(target, name):
        conns.append(FakeConn())
        return conns[-1]

    first = spec("demo.first", exclusive_group="g1")
    second = spec("demo.second", exclusive_group="g2")
    w = worker.Worker(
        "research", jobs.build_registry([type("M", (), {"JOBS": (first, second)})]),
        target=ops_store.OpsTarget("127.0.0.1", 5432, "phi_test_unit", "phi_ops_research",
                                   tmp_path / "pw"),
        zone=None, connect=connect, store_factory=FlakyStore, clock=clock,
        spawner=lambda argv, env, cwd: FakeChild(argv, env),
        timings=worker.Timings(command_poll=0, heartbeat=0, schedule=3600, reconnect=0),
        heartbeat_file=tmp_path / "heartbeat", out=open(tmp_path / "log", "w"),  # noqa: SIM115
    )
    try:
        assert w.acquire()
        store = conns[0].store
        store.wall = w.started_at = T0
        a = CommandRow(1, "demo.first", "run_now", {}, "web", T0, T0 + timedelta(minutes=10))
        b = CommandRow(2, "demo.second", "run_now", {}, "web", T0, T0 + timedelta(minutes=10))
        store.job_commands += [a, b]
        store.down = True
        w.step()  # both claimed and accepted; the first start fails and the connection breaks
        assert [d.outcome for _row, d in store.decided] == ["accepted", "accepted"]
        assert store.runs == {} and w.store is None
        assert [row.id for row, _d in w._unapplied] == [1, 2]
        w.step()  # reconnect
        fresh = conns[-1].store
        fresh.wall = T0
        w.step()  # the kept decisions are applied on the new connection
        assert {run["command_id"] for run in fresh.runs.values()} == {1, 2}
        assert w._unapplied == [] and len(w.active) == 2
    finally:
        w.out.close()


def test_m2_a_queued_run_stays_queued_when_its_start_fails(rig):
    w, store, _children, _clock = rig
    store.wall = w.started_at = T0
    w.queued["demo.job"] = ({}, 7)

    def broken(*args, **kwargs):
        raise worker_psycopg().OperationalError("lost")

    store.start_run = broken
    store.conn.broken = True
    w.step()
    assert "demo.job" in w.queued


def test_reporter_failures_from_a_child_report_are_counted(rig):
    w, store, children, _clock = rig
    store.wall = w.started_at = T0
    store.job_commands.append(command())
    w.step()
    children[0].stdout = b'{"error_codes": [], "reporter_failures": 3}'
    children[0].code = 0
    w.step()
    assert store.heartbeats[-1]["counters"]["reporter_failures"] == 3
    assert worker.child_reporter_failures(b'{"reporter_failures": true}') == 0
    assert worker.child_reporter_failures(b"not json") == 0
