"""EXAMS-08b: the ``research.intervals`` job kind (PANEL_EXAM_PLANNING.md section 10, CP1 to CP3).

The spec's contract (kind, worker, params, progress keys, group, credentials), the copied research
constants pinned to their sources, the argv the worker builds for every mode and how the EXAMS-08
command line reads it, the child's credentials, the registry, and the import boundary: loading the
spec imports nothing from ``api.research`` and no owner module.

This test may import research modules; the spec module may not. No database, no network and no
real research home: the command line is only parsed, never run. All data is synthetic.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from api.platform import intervals_jobspec, jobs, ops_store, progress, worker
from api.research import config, job

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
OWNER_MODULES = (
    "api.local_sync",
    "api.localdb",
    "api.personal_clinical",
    "api.sync_store",
    "api.personal_profile",
    "api.health_overview",
    "api.mobile_health",
)

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import research_daily

SPEC = intervals_jobspec.INTERVALS_JOB
PY = "/app/.venv/bin/python"


# ---------------------------------------------------------------------- the spec (CP1 to CP3)


def test_the_module_exports_one_research_intervals_spec():
    assert intervals_jobspec.JOBS == (SPEC,)
    assert SPEC.kind == "research.intervals"
    assert SPEC.worker == "research"
    assert SPEC.argv == ("scripts.research_daily", "intervals")
    assert SPEC.max_minutes == 240
    assert SPEC.web_allowed is True


def test_it_has_no_schedule_because_daily_extraction_is_step_10b():
    assert SPEC.schedule is None
    assert SPEC.schedulable is False


def test_it_shares_the_research_index_group():
    assert SPEC.exclusive_group == "research.index"


def test_the_params_schema_is_mode_and_limit_only():
    assert SPEC.params_schema() == {
        "mode": {"type": "enum", "values": ["backfill", "reextract", "dry_run"]},
        "limit": {"type": "int", "min": 1, "max": 100000},
    }


def test_progress_keys_are_integer_counts_with_spend_in_microusd():
    expected = (
        "candidates",
        "excluded",
        "no_cue",
        "sent",
        "passed",
        "none_found",
        "rejected",
        "queued",
        "spend_microusd",
    )
    assert SPEC.progress_keys == expected
    assert "spend_usd" not in SPEC.progress_keys
    assert SPEC.counter_keys == (*expected, "dropped")


def test_credentials_are_the_job_key_and_the_research_job_password_only():
    assert SPEC.secrets == ("openrouter-job-key",)
    assert SPEC.db_roles == ("phi_research_job",)
    assert SPEC.secret_names == ("openrouter-job-key", "research-job-password")
    assert SPEC.env == ()


def test_a_health_role_is_refused_on_the_research_worker():
    # Guard on the platform rule the spec relies on (4.1): no phi_app or migrator role here.
    with pytest.raises(jobs.SpecError):
        jobs.JobSpec(
            kind=SPEC.kind,
            worker="research",
            argv=SPEC.argv,
            max_minutes=240,
            db_roles=("phi_app",),
        )


# ---------------------------------------------------------------------- copies pinned to sources


def test_the_copied_progress_keys_equal_the_jobs():
    assert intervals_jobspec.INTERVAL_PROGRESS_KEYS == job.INTERVAL_PROGRESS_KEYS
    assert SPEC.progress_keys == job.INTERVAL_PROGRESS_KEYS


def test_the_copied_modes_equal_the_jobs():
    assert intervals_jobspec.INTERVAL_MODES == job.INTERVAL_MODES
    assert tuple(SPEC.params["mode"].values) == job.INTERVAL_MODES


def test_the_copied_limit_equals_the_command_lines():
    assert intervals_jobspec.MAX_LIMIT == research_daily.MAX_INTERVAL_LIMIT
    assert SPEC.params["limit"].maximum == research_daily.MAX_INTERVAL_LIMIT


def test_the_copied_key_name_equals_the_jobs_key_file():
    assert intervals_jobspec.JOB_KEY_FILE == config.JOB_KEY_FILE
    assert SPEC.secrets == (config.JOB_KEY_FILE,)


# ---------------------------------------------------------------------- argv and the command line


@pytest.mark.parametrize(
    ("params", "tail"),
    [
        ({}, []),
        ({"mode": "backfill"}, ["--backfill"]),
        ({"mode": "reextract"}, ["--reextract"]),
        ({"mode": "dry_run"}, ["--dry-run"]),
        ({"limit": 1}, ["--limit", "1"]),
        ({"limit": 100000, "mode": "backfill"}, ["--backfill", "--limit", "100000"]),
        ({"mode": "dry_run", "limit": 25}, ["--dry-run", "--limit", "25"]),
    ],
)
def test_argv_for_each_mode_and_limit(params, tail):
    argv = jobs.build_argv(SPEC, params, python=PY)
    assert argv == [PY, "-m", "scripts.research_daily", "intervals", *tail]


@pytest.mark.parametrize("mode", [None, *job.INTERVAL_MODES])
@pytest.mark.parametrize("limit", [None, 1, 100000])
def test_the_command_line_reads_the_built_argv_as_the_same_mode_and_limit(mode, limit):
    params = {name: value for name, value in (("mode", mode), ("limit", limit)) if value}
    argv = jobs.build_argv(SPEC, params, python=PY)
    assert argv[1:3] == ["-m", "scripts.research_daily"]
    args = research_daily.build_parser().parse_args(argv[3:])
    assert args.command == "intervals"
    assert args.home is None  # the spec never passes a path
    # The same selection research_daily.execute makes.
    chosen = next((name for name in job.INTERVAL_MODES if getattr(args, name, False)), None)
    assert chosen == mode
    assert args.limit == limit


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"mode": "new"}, "param_value"),
        ({"mode": "--backfill"}, "param_value"),
        ({"mode": 1}, "param_value"),
        ({"limit": 0}, "param_range"),
        ({"limit": 100001}, "param_range"),
        ({"limit": -1}, "param_range"),
        ({"limit": True}, "param_type"),
        ({"limit": 5.0}, "param_type"),
        ({"limit": "5"}, "param_type"),
        ({"home": "x"}, "param_unknown"),
        ({"confirm": True}, "param_unknown"),
        (["mode"], "params_not_object"),
    ],
)
def test_forged_params_are_refused_before_any_argv(params, code):
    with pytest.raises(jobs.ParamsError) as caught:
        jobs.build_argv(SPEC, params, python=PY)
    assert caught.value.code == code


def test_the_command_line_module_is_in_the_image_where_the_worker_runs_it():
    # The worker runs `python -m scripts.research_daily` from WORKDIR /app with PYTHONPATH
    # /app/src; the image copies the script to /app/scripts.
    assert (REPO / "scripts" / "research_daily.py").is_file()
    dockerfile = (REPO / "containers" / "platform" / "Dockerfile").read_text(encoding="utf-8")
    copy = next(
        line
        for line in dockerfile.splitlines()
        if line.startswith("COPY scripts/") and "research_daily.py" in line
    )
    assert copy.rstrip().endswith("./scripts/")
    assert "WORKDIR /app\n" in dockerfile and "PYTHONPATH=/app/src" in dockerfile


# ---------------------------------------------------------------------- child credentials (L2)


def test_the_child_is_told_only_about_its_key_and_role_password(tmp_path: Path):
    research = tmp_path / "secrets-research"
    keys = tmp_path / "keys-research-job"
    research.mkdir()
    (keys / "openrouter-job-key").mkdir(parents=True)
    (keys / "openrouter-job-key" / "key").write_text("synthetic-key-0001\n", encoding="utf-8")
    (research / "research-job-password").write_text("synthetic-password-0001\n", encoding="utf-8")
    (research / "qdrant-api-key").write_text("synthetic-qdrant-0001\n", encoding="utf-8")
    (research / "ops-research-password").write_text("synthetic-ops-0001\n", encoding="utf-8")
    target = ops_store.OpsTarget(
        "127.0.0.1", 5432, "phi_test_unit", "phi_ops_research", research / "ops-research-password"
    )
    registry = jobs.build_registry([intervals_jobspec])
    w = worker.Worker(
        "research",
        registry,
        target=target,
        zone=None,
        secret_roots=(research, keys),
        environ={"PATH": "/usr/bin", "OPENROUTER_API_KEY": "leak"},
    )
    env = w.child_env(SPEC, 7)
    secrets = {name: value for name, value in env.items() if name.startswith("PHI_SECRET_")}
    assert secrets == {
        jobs.secret_env_name("openrouter-job-key"): str(keys / "openrouter-job-key" / "key"),
        jobs.secret_env_name("research-job-password"): str(research / "research-job-password"),
    }
    assert "OPENROUTER_API_KEY" not in env
    assert env[progress.ENV_KIND] == "research.intervals"
    assert env[progress.ENV_COUNTER_KEYS] == ",".join(SPEC.counter_keys)
    assert "synthetic" not in "".join(env.values())  # paths only, never a value


# ---------------------------------------------------------------------- registry


def test_the_registry_loads_it_by_its_job_modules_name():
    registry = jobs.load_registry(
        include_selftest=True, module_names=("platform.intervals_jobspec",)
    )
    assert registry.get("research.intervals") is SPEC
    assert SPEC in registry.for_worker("research")
    assert SPEC not in registry.for_worker("health")
    assert registry.get("platform.selftest_research") is not None  # no clash with the selftests


def test_registering_it_twice_is_refused():
    with pytest.raises(jobs.SpecError):
        jobs.build_registry([intervals_jobspec, intervals_jobspec])


# ---------------------------------------------------------------------- import boundary


def _api_imports(path: Path) -> set[str]:
    package = list(path.relative_to(SRC).parts[:-1])
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            found.add(module)
    return {name for name in found if name == "api" or name.startswith("api.")}


def test_the_spec_module_imports_only_the_platform_spec_types():
    assert _api_imports(SRC / "api" / "platform" / "intervals_jobspec.py") == {"api.platform.jobs"}


def test_loading_the_spec_loads_no_research_or_owner_module():
    code = (
        "import sys; sys.path[:0] = [sys.argv[1]];"
        "import api.platform.intervals_jobspec;"
        "print('\\n'.join(sorted(m for m in sys.modules if m == 'api' or m.startswith('api.'))));"
        "print('numpy' in sys.modules, 'psycopg' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SRC)],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    *modules, heavy = result.stdout.splitlines()
    assert set(modules) == {
        "api",
        "api.platform",
        "api.platform.intervals_jobspec",
        "api.platform.jobs",
        "api.platform.scheduler",
    }
    assert heavy == "False False"
    assert not [m for m in modules if m.startswith(("api.research", *OWNER_MODULES))]
