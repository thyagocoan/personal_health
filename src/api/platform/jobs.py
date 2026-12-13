"""Job specs, the job registry and the ``platform.selftest`` kinds (CONTAINER_PLATFORM.md 4.1 to 4.9).

CONT-04. A feature registers background work in two steps (4.9):

1. A module, normally ``src/api/<feature>/jobspec.py``, exports ``JOBS: tuple[JobSpec, ...]``.
   It may also export ``START_HOOKS: tuple[StartHook, ...]`` (run by the worker before it
   reports healthy, for example the health worker's secret seeding) and
   ``COUNTER_SOURCES: tuple[CounterSource, ...]`` (integer heartbeat figures, 4.8).
2. One line naming that module, relative to the ``api`` package, is added to
   ``job_modules.MODULES``.

``init`` upserts ``ops.job_kind`` and the default schedules from :func:`load_registry`
(``ops_store.seed_catalogue``); the workers run the kinds of their role. The database copy of a
spec is for the dashboard and the row triggers. The workers trust only the in-code spec: they
re-validate every command's ``params`` with :func:`validate_params` before :func:`build_argv`.

Child processes and credentials (2.5, L2). The worker runs each job as a child process in its own
process group, as the same user in the same container. The child's environment carries only the
credential file paths its spec names (``secrets`` and ``db_roles``) as ``PHI_SECRET_<NAME>``
variables, plus the worker's own ``phi_ops`` password path for the progress reporter. **This is
hygiene, not a security boundary**: the child can read every file its worker can. The boundary is
the container: what is mounted into it and which networks it joins.

Exit codes of a child (4.5): 0 done, 2 partial (also after SIGINT), 3 configuration, 4 storage,
network or lock unavailable; a child's stdout may be one JSON document whose ``error_codes`` the
worker keeps (codes only) before discarding the rest. Stderr is discarded.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import signal
import sys
import time as _time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

from .scheduler import Schedule

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_PARTIAL = 2
EXIT_CONFIG = 3
EXIT_UNAVAILABLE = 4

WORKERS = ("research", "health")
SERVICES = {"research": "research-worker", "health": "health-worker"}
MAX_COUNT = 2**53 - 1
#: Error codes that turn exit 4 into ``skipped_locked`` (4.4): the design's ``locked`` and the
#: research job's existing ``run-in-progress``.
LOCKED_CODES = frozenset({"locked", "run-in-progress"})
#: Count keys every kind may use, whatever its spec lists (the reporter's ``log.dropped`` line).
RESERVED_COUNT_KEYS = ("dropped",)
#: Heartbeat counters of both workers (4.7): integers only; states go in reason codes.
WORKER_COUNTER_KEYS = (
    "running_run_id", "running_runs", "queue_length", "commands_accepted", "commands_rejected",
    "commands_expired", "commands_superseded", "runs_started", "runs_interrupted",
    "schedule_missed", "reporter_failures",
)
#: Password file of each database role a job may name in ``db_roles`` (2.5 names).
DB_ROLE_SECRETS = MappingProxyType({
    "phi_app": "app-password",
    "phi_migrator": "migrator-password",
    "phi_research_job": "research-job-password",
    "phi_research_migrator": "research-migrator-password",
    "phi_ops_migrator": "ops-migrator-password",
})
#: Which roles each worker's jobs may name (4.1, 4.9): research jobs never get a ``phi_local`` or
#: migrator role. A sanity check on specs, not a boundary (the mounts are).
WORKER_DB_ROLES = MappingProxyType({
    "research": frozenset({"phi_research_job"}),
    "health": frozenset({"phi_app", "phi_migrator", "phi_research_migrator", "phi_ops_migrator"}),
})
#: Opt-in for the self-test kinds (the rehearsal overlay sets it in init and both workers).
SELFTEST_ENV = "PHI_PLATFORM_SELFTEST"

KIND = re.compile(r"[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,39}")
GROUP = re.compile(r"[a-z][a-z0-9_]{0,23}(\.[a-z][a-z0-9_]{0,39})?")
PARAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
ENUM_VALUE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
COUNT_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
ERROR_CODE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
MODULE = re.compile(r"[a-z_][a-z0-9_]{0,63}(\.[a-z_][a-z0-9_]{0,63}){0,5}")
FIXED_ARG = re.compile(r"(--)?[a-z0-9][a-z0-9_.-]{0,63}")
FLAG = re.compile(r"--[a-z][a-z0-9-]{0,39}")
SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{2,47}")
ENV_NAME = re.compile(r"PHI_[A-Z0-9_]{1,60}")


class SpecError(ValueError):
    """A job spec or registry is invalid (a defect in code, found at import)."""


class ParamsError(ValueError):
    """A command's parameters fail the in-code ``params`` allowlist. ``code`` is the outcome code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- parameters


@dataclass(frozen=True)
class IntParam:
    """An integer in ``[minimum, maximum]``, passed as ``<flag> <value>``."""

    minimum: int
    maximum: int
    flag: str

    def __post_init__(self) -> None:
        if type(self.minimum) is not int or type(self.maximum) is not int:
            raise SpecError("int param bounds must be integers")
        if not 0 <= self.minimum <= self.maximum <= MAX_COUNT:
            raise SpecError("int param bounds out of range")
        if not FLAG.fullmatch(self.flag):
            raise SpecError("bad param flag")

    def schema(self) -> dict[str, Any]:
        return {"type": "int", "min": self.minimum, "max": self.maximum}

    def argv(self, value: int) -> list[str]:
        return [self.flag, str(value)]


@dataclass(frozen=True)
class EnumParam:
    """One of ``values``: passed as ``<flag> <value>``, or as the fixed arguments in ``value_argv``.

    ``value_argv`` maps every value to its arguments, for commands whose options are flags
    (``research_daily intervals --backfill``).
    """

    values: tuple[str, ...]
    flag: str | None = None
    value_argv: Mapping[str, tuple[str, ...]] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.values, tuple) or not 1 <= len(self.values) <= 32:
            raise SpecError("enum param needs 1 to 32 values")
        if len(set(self.values)) != len(self.values):
            raise SpecError("enum values repeat")
        if not all(isinstance(v, str) and ENUM_VALUE.fullmatch(v) for v in self.values):
            raise SpecError("bad enum value")
        if (self.flag is None) == (self.value_argv is None):
            raise SpecError("an enum param needs exactly one of flag and value_argv")
        if self.flag is not None and not FLAG.fullmatch(self.flag):
            raise SpecError("bad param flag")
        if self.value_argv is not None:
            if set(self.value_argv) != set(self.values):
                raise SpecError("value_argv must map every value")
            for args in self.value_argv.values():
                if not isinstance(args, tuple) or not all(
                    isinstance(a, str) and FIXED_ARG.fullmatch(a) for a in args
                ):
                    raise SpecError("bad value_argv argument")
            object.__setattr__(self, "value_argv", MappingProxyType(dict(self.value_argv)))

    def schema(self) -> dict[str, Any]:
        return {"type": "enum", "values": list(self.values)}

    def argv(self, value: str) -> list[str]:
        if self.value_argv is not None:
            return list(self.value_argv[value])
        return [self.flag, value]  # type: ignore[list-item]


Param = IntParam | EnumParam


# --------------------------------------------------------------------------- specs


@dataclass(frozen=True)
class JobSpec:
    """One background job kind (4.9).

    ``argv``: the module to run with ``python -m`` and its fixed arguments; parameters are added
    only from the validated ``params``. ``schedule``: the default ``init`` inserts, or ``None``
    for a kind that only runs on command. ``progress_keys``: the count keys of its progress and
    log lines. ``secrets`` and ``db_roles``: the credential files the child is told about (L2: not
    a boundary). ``env``: extra ``PHI_*`` variables passed through from the worker unchanged.
    ``exclusive_group`` defaults to the kind itself.
    """

    kind: str
    worker: str
    argv: tuple[str, ...]
    max_minutes: int
    exclusive_group: str = ""
    schedule: Schedule | None = None
    params: Mapping[str, Param] = field(default_factory=dict)
    progress_keys: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    db_roles: tuple[str, ...] = ()
    web_allowed: bool = True
    env: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not KIND.fullmatch(self.kind):
            raise SpecError("bad kind")
        if self.worker not in WORKERS:
            raise SpecError(f"{self.kind}: bad worker")
        if not isinstance(self.argv, tuple) or not self.argv:
            raise SpecError(f"{self.kind}: argv needs a module")
        if not MODULE.fullmatch(self.argv[0]):
            raise SpecError(f"{self.kind}: bad module")
        if not all(isinstance(a, str) and FIXED_ARG.fullmatch(a) for a in self.argv[1:]):
            raise SpecError(f"{self.kind}: bad fixed argument")
        if type(self.max_minutes) is not int or not 1 <= self.max_minutes <= 1440:
            raise SpecError(f"{self.kind}: max_minutes must be 1 to 1440")
        if not self.exclusive_group:
            object.__setattr__(self, "exclusive_group", self.kind)
        if not GROUP.fullmatch(self.exclusive_group):
            raise SpecError(f"{self.kind}: bad exclusive group")
        if self.schedule is not None and not isinstance(self.schedule, Schedule):
            raise SpecError(f"{self.kind}: bad schedule")
        if not isinstance(self.params, Mapping) or len(self.params) > 16:
            raise SpecError(f"{self.kind}: at most 16 params")
        for name, param in self.params.items():
            if not isinstance(name, str) or not PARAM_NAME.fullmatch(name):
                raise SpecError(f"{self.kind}: bad param name")
            if not isinstance(param, IntParam | EnumParam):
                raise SpecError(f"{self.kind}: bad param")
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))
        keys = tuple(self.progress_keys)
        if len(set(keys)) != len(keys) or not all(
            isinstance(k, str) and COUNT_KEY.fullmatch(k) for k in keys
        ):
            raise SpecError(f"{self.kind}: bad progress key")
        if set(keys) & set(RESERVED_COUNT_KEYS):
            raise SpecError(f"{self.kind}: progress key is reserved")
        if len(keys) + len(RESERVED_COUNT_KEYS) > 64:
            raise SpecError(f"{self.kind}: at most {64 - len(RESERVED_COUNT_KEYS)} progress keys")
        if not all(isinstance(s, str) and SECRET_NAME.fullmatch(s) for s in self.secrets):
            raise SpecError(f"{self.kind}: bad secret name")
        if not set(self.db_roles) <= WORKER_DB_ROLES[self.worker]:
            raise SpecError(f"{self.kind}: db role not allowed on the {self.worker} worker")
        if type(self.web_allowed) is not bool:
            raise SpecError(f"{self.kind}: web_allowed must be a bool")
        if self.web_allowed and self.kind.startswith("migration."):
            raise SpecError(f"{self.kind}: migration kinds are never web_allowed (M6)")
        if not all(isinstance(e, str) and ENV_NAME.fullmatch(e) for e in self.env):
            raise SpecError(f"{self.kind}: bad env name")

    @property
    def schedulable(self) -> bool:
        return self.schedule is not None

    @property
    def counter_keys(self) -> tuple[str, ...]:
        """``job_kind.counter_keys``: the progress keys and the reserved keys."""
        return (*self.progress_keys, *RESERVED_COUNT_KEYS)

    @property
    def secret_names(self) -> tuple[str, ...]:
        """The credential files this kind's child is told about, in a stable order."""
        names = [*self.secrets, *(DB_ROLE_SECRETS[role] for role in self.db_roles)]
        return tuple(dict.fromkeys(names))

    def params_schema(self) -> dict[str, Any]:
        """``job_kind.params_schema`` (the allowlist format of ``ops.is_params_schema``)."""
        return {name: param.schema() for name, param in self.params.items()}


def validate_params(spec: JobSpec, params: Any) -> dict[str, int | str]:
    """``params`` checked against the in-code allowlist; raises :class:`ParamsError`.

    Names must be known, integers must be plain ``int`` (not ``bool`` or ``float``) within the
    bounds, and enum values must be listed strings. Names left out take the job's defaults.
    """
    if not isinstance(params, Mapping):
        raise ParamsError("params_not_object")
    clean: dict[str, int | str] = {}
    for name, value in params.items():
        param = spec.params.get(name) if isinstance(name, str) else None
        if param is None:
            raise ParamsError("param_unknown")
        if isinstance(param, IntParam):
            if type(value) is not int:
                raise ParamsError("param_type")
            if not param.minimum <= value <= param.maximum:
                raise ParamsError("param_range")
        elif type(value) is not str or value not in param.values:
            raise ParamsError("param_value")
        clean[name] = value
    return clean


def build_argv(spec: JobSpec, params: Any, *, python: str | None = None) -> list[str]:
    """``[python, "-m", module, *fixed, *params]``, the params re-validated first (M6)."""
    clean = validate_params(spec, params)
    argv = [python or sys.executable, "-m", *spec.argv]
    for name, param in spec.params.items():  # declaration order
        if name in clean:
            argv.extend(param.argv(clean[name]))  # type: ignore[arg-type]
    return argv


def secret_env_name(name: str) -> str:
    """``research-job-password`` -> ``PHI_SECRET_RESEARCH_JOB_PASSWORD``."""
    if not SECRET_NAME.fullmatch(name):
        raise ValueError("bad secret name")
    return "PHI_SECRET_" + re.sub(r"[^A-Z0-9]", "_", name.upper())


def secret_file(name: str, environ: Mapping[str, str] | None = None) -> Path | None:
    """In a job child: the path of credential ``name`` the worker passed, or ``None``."""
    value = (os.environ if environ is None else environ).get(secret_env_name(name))
    return Path(value) if value else None


def child_error_codes(stdout: bytes | str, *, limit: int = 24) -> list[str]:
    """The ``error_codes`` of a child's JSON report, codes only; anything else is ignored."""
    try:
        document = json.loads(stdout)
    except (ValueError, TypeError, RecursionError):
        return []
    codes = document.get("error_codes") if isinstance(document, dict) else None
    if not isinstance(codes, list):
        return []
    found = [c for c in codes if isinstance(c, str) and ERROR_CODE.fullmatch(c)]
    return list(dict.fromkeys(found))[:limit]


# --------------------------------------------------------------------------- registry


@dataclass(frozen=True)
class StartHook:
    """Runs once in a worker of ``worker`` before it reports healthy; an exception keeps it unhealthy."""

    worker: str
    name: str
    run: Callable[[], None]

    def __post_init__(self) -> None:
        if self.worker not in WORKERS or not COUNT_KEY.fullmatch(self.name):
            raise SpecError("bad start hook")


@dataclass(frozen=True)
class CounterSource:
    """Integer heartbeat figures of a worker (4.8), read at most every ``interval_seconds``."""

    worker: str
    keys: tuple[str, ...]
    read: Callable[[], Mapping[str, int]]
    interval_seconds: int = 3600

    def __post_init__(self) -> None:
        if self.worker not in WORKERS or not self.keys:
            raise SpecError("bad counter source")
        if not all(COUNT_KEY.fullmatch(k) for k in self.keys):
            raise SpecError("bad counter key")
        if type(self.interval_seconds) is not int or self.interval_seconds < 15:
            raise SpecError("counter interval must be at least 15 s")


@dataclass(frozen=True)
class Registry:
    jobs: Mapping[str, JobSpec]
    start_hooks: tuple[StartHook, ...] = ()
    counter_sources: tuple[CounterSource, ...] = ()

    def get(self, kind: str) -> JobSpec | None:
        return self.jobs.get(kind)

    def for_worker(self, worker: str) -> list[JobSpec]:
        return [spec for spec in self.jobs.values() if spec.worker == worker]

    def count_keys(self) -> dict[str, tuple[str, ...]]:
        """``ops.count_key`` rows of the two workers' heartbeat scopes."""
        scopes: dict[str, tuple[str, ...]] = {}
        for worker, service in SERVICES.items():
            keys = list(WORKER_COUNTER_KEYS)
            for source in self.counter_sources:
                if source.worker == worker:
                    keys.extend(source.keys)
            scopes[f"counters:{service}"] = tuple(dict.fromkeys(keys))
        return scopes


def build_registry(modules: Iterable[ModuleType | Any]) -> Registry:
    """Collect ``JOBS``, ``START_HOOKS`` and ``COUNTER_SOURCES``; refuses a duplicated kind."""
    jobs: dict[str, JobSpec] = {}
    hooks: list[StartHook] = []
    sources: list[CounterSource] = []
    for module in modules:
        for spec in getattr(module, "JOBS", ()):
            if not isinstance(spec, JobSpec):
                raise SpecError("JOBS must hold JobSpec values")
            if spec.kind in jobs:
                raise SpecError(f"{spec.kind}: registered twice")
            jobs[spec.kind] = spec
        for hook in getattr(module, "START_HOOKS", ()):
            if not isinstance(hook, StartHook):
                raise SpecError("START_HOOKS must hold StartHook values")
            hooks.append(hook)
        for source in getattr(module, "COUNTER_SOURCES", ()):
            if not isinstance(source, CounterSource):
                raise SpecError("COUNTER_SOURCES must hold CounterSource values")
            sources.append(source)
    for worker in WORKERS:
        keys = [k for s in sources if s.worker == worker for k in s.keys]
        if len(set(keys) | set(WORKER_COUNTER_KEYS)) > 64:
            raise SpecError("too many heartbeat counter keys")
    return Registry(MappingProxyType(jobs), tuple(hooks), tuple(sources))


def _api_root() -> str:
    # "api" in the containers, "src.api" on the host launch path (CR-FIX-1).
    return __package__.rsplit(".", 1)[0]


def load_registry(
    *, include_selftest: bool | None = None, module_names: Sequence[str] | None = None
) -> Registry:
    """The registry of ``job_modules.MODULES`` (names relative to the ``api`` package).

    The self-test kinds are included when ``include_selftest`` is true, or, when it is ``None``,
    when ``PHI_PLATFORM_SELFTEST=1`` (the rehearsal overlay).
    """
    if module_names is None:
        from .job_modules import MODULES

        module_names = MODULES
    root = _api_root()
    modules: list[Any] = []
    for name in module_names:
        if not MODULE.fullmatch(name):
            raise SpecError("bad module name in job_modules")
        modules.append(importlib.import_module(f"{root}.{name}"))
    if include_selftest is None:
        include_selftest = os.environ.get(SELFTEST_ENV) == "1"
    if include_selftest:
        modules.append(_SelftestModule)
    return build_registry(modules)


# --------------------------------------------------------------------------- platform.selftest

SELFTEST_OUTCOMES = ("succeeded", "partial", "failed_config", "unavailable", "locked", "crash")
_SELFTEST_PARAMS = {
    "seconds": IntParam(0, 3600, "--seconds"),
    "outcome": EnumParam(SELFTEST_OUTCOMES, flag="--outcome"),
}
#: Off by default and never scheduled (``enabled=False``), but schedulable so pause and resume
#: can be exercised. One kind per worker so the rehearsal covers both.
SELFTEST_JOBS = (
    JobSpec(
        kind="platform.selftest",
        worker="health",
        argv=("api.platform.jobs", "selftest"),
        max_minutes=60,
        schedule=Schedule(time(3, 0), enabled=False),
        params=_SELFTEST_PARAMS,
        progress_keys=("ticks",),
    ),
    JobSpec(
        kind="platform.selftest_research",
        worker="research",
        argv=("api.platform.jobs", "selftest"),
        max_minutes=60,
        schedule=Schedule(time(3, 0), enabled=False),
        params=_SELFTEST_PARAMS,
        progress_keys=("ticks",),
    ),
)


class _SelftestModule:
    JOBS = SELFTEST_JOBS


_SELFTEST_EXIT = {
    "succeeded": (EXIT_OK, []),
    "partial": (EXIT_PARTIAL, ["selftest.partial"]),
    "failed_config": (EXIT_CONFIG, ["selftest.config"]),
    "unavailable": (EXIT_UNAVAILABLE, ["storage-error:selftest"]),
    "locked": (EXIT_UNAVAILABLE, ["locked"]),
}


def _interrupt_on_break() -> None:
    """On Windows the worker's interrupt is CTRL_BREAK; make it a ``KeyboardInterrupt`` too."""
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        def _raise(signum: int, frame: Any) -> None:
            raise KeyboardInterrupt

        signal.signal(sigbreak, _raise)


def selftest_main(argv: Sequence[str] | None = None, *, sleep: Callable[[float], None] = _time.sleep,
                  clock: Callable[[], float] = _time.monotonic) -> int:
    """``python -m api.platform.jobs selftest [--seconds N] [--outcome CODE]`` (synthetic only).

    Ticks once a second for ``seconds``, reporting ``ticks`` through the progress reporter when
    the worker set it up, then exits with the requested outcome. SIGINT ends it with exit 2 and
    ``interrupted``, as the research job does.
    """
    from . import progress

    parser = argparse.ArgumentParser(prog="platform.selftest")
    parser.add_argument("command", choices=["selftest"])
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--outcome", choices=SELFTEST_OUTCOMES, default="succeeded")
    args = parser.parse_args(argv)
    if not 0 <= args.seconds <= 3600:
        parser.error("seconds out of range")
    _interrupt_on_break()
    reporter = progress.Reporter.from_env()
    ticks = 0
    exit_code, codes = _SELFTEST_EXIT.get(args.outcome, (EXIT_OK, []))
    try:
        started = clock()
        if reporter:
            reporter.progress(phase="selftest.start", step=0, steps=args.seconds,
                              counts={"ticks": 0})
        while ticks < args.seconds:
            sleep(min(0.1, max(0.0, started + ticks + 1 - clock())))
            if clock() >= started + ticks + 1:
                ticks += 1
                if reporter:
                    reporter.progress(phase="selftest.tick", step=ticks, steps=args.seconds,
                                      counts={"ticks": ticks})
        if reporter:
            reporter.log("selftest.done", {"ticks": ticks})
        if args.outcome == "crash":
            raise RuntimeError("selftest crash")
    except KeyboardInterrupt:
        exit_code, codes = EXIT_PARTIAL, ["interrupted"]
        if reporter:
            reporter.log("selftest.interrupted", {"ticks": ticks}, level="warn")
    finally:
        if reporter:
            reporter.close()
    print(json.dumps({"command": "selftest", "exit_code": exit_code, "error_codes": codes}))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(selftest_main())
