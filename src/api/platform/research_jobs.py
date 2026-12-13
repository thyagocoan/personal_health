"""The research worker's job kinds and their child-side wiring (CONTAINER_PLATFORM.md 4.1, 4.6, H1).

CONT-08. Three parts:

1. **``JOBS``**, read by every worker and by ``init`` through ``job_modules``. The specs use
   literal constants only: importing this module loads nothing from ``api.research`` (no numpy,
   no psycopg in ``health-worker``). ``tests/unit/platform/test_research_jobs.py`` pins the
   constants to the research values.

   ============================  ================================================  ==========
   kind                          child command                                     group
   ============================  ================================================  ==========
   ``research.daily``            ``scripts.research_daily run``, 14:30 daily       research.index
   ``research.resummarise``      ``scripts.research_daily resummarise``            research.index
   ``research.verify``           ``scripts.research_daily verify``                 own
   ``research.model_fetch``      ``api.platform.research_jobs model-fetch``        research.models
   ``research.prices``           ``api.platform.research_jobs prices``             research.index
   ``research.model_parity``     ``api.platform.research_jobs model-parity``       research.index
   ============================  ================================================  ==========

   ``research.intervals`` is EXAMS-08b's kind, not here. ``nutrition.food_library_build``,
   ``qdrant.snapshot`` and ``platform.update_check`` are not here either (see the CONT-08
   hand-off: the food datasets' hosts are not on the proxy allowlist, there is no snapshot
   command yet, and CONT-23 owns the update check).

   Every kind runs as ``phi_research_job`` (or no database role) with the OpenRouter job key and
   the Qdrant write key at most: never a ``phi_local`` credential (4.1).

2. **``child_hooks``**, imported lazily by ``scripts/research_daily.py`` when it runs under the
   worker (``PHI_OPS_RUN_ID`` set) or in container mode (``PHI_RUNTIME=container``). It fills
   the job's ``Deps`` (``api.research`` itself never imports the platform):

   * ``progress``: the job's ``(code, counts)`` hook written through ``progress.Reporter``.
     Counts are filtered to the kind's allow-listed keys; in ``research.daily`` the interval
     step's keys are reported with the ``interval_`` prefix so its ``spend_microusd`` does not
     overwrite the run's. ``*.done`` and ``intervals.cap_reached`` also write a log line.
   * in container mode, a missing or malformed ``HTTPS_PROXY`` is refused before the run
     starts (exit 3). Nothing else is replaced (CONT-08b): ``research.egress`` and
     ``research.model_client`` tunnel their own real transports through the egress proxy (H1),
     after their allowlist checks, and ``index.QdrantClient`` accepts the code-constant
     ``http://qdrant:6333`` itself in container mode (M2).
   * under the worker on Windows (test runs), CTRL_BREAK becomes ``KeyboardInterrupt``, so a
     cancel reaches the job's existing "interrupted" path (exit 2, ``cancelled``).

3. **The model kinds' child** (``python -m api.platform.research_jobs <command>``), container
   mode only: it wraps ``scripts/research_model.py``'s ``fetch``, ``prices`` and ``parity`` with
   the container layout, the job key and ``model_client.https_transport`` (proxied in
   container mode), reports counts, and maps the
   results onto the platform's exit codes (0 done, 2 interrupted, 3 configuration or a refused
   model, 4 network unavailable, 1 internal). A wrong model file is ``model_hash_mismatch``.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import time
from pathlib import Path
from typing import Any

from . import jobs, progress
from .jobs import EnumParam, IntParam, JobSpec
from .scheduler import Schedule

WORKER = "research"
DB_ROLE = "phi_research_job"
JOB_KEY_SECRET = "openrouter-job-key"  # noqa: S105, RUF100 - a file name
QDRANT_KEY_SECRET = "qdrant-api-key"  # noqa: S105, RUF100 - a file name
INDEX_GROUP = "research.index"
MODELS_GROUP = "research.models"
DAILY_KIND = "research.daily"
#: ``api.research.job.RUN_PROGRESS_KEYS`` (pinned by a test).
RUN_PROGRESS_KEYS = (
    "requests", "fetched", "new_items", "changed_items", "retracted", "chunks_indexed",
    "summaries_written", "summaries_rejected", "sources_ok", "sources_failed", "spend_microusd",
    "known_items", "retractions_flagged", "chunks_written", "vectors_queue", "vectors_upserted",
    "summaries_queue", "summaries_skipped_no_key", "failures",
    "capped", "new_items_cap", "vectorise_cap", "sources_skipped_cap", "windows_done",
    "windows_total", "download_bytes", "download_cap_bytes", "stage_seconds_sources",
    "stage_seconds_chunks", "stage_seconds_vectors", "stage_seconds_summaries",
    "ms_per_new_item", "ms_per_vector", "ms_per_summary",
    "enrich_done", "enrich_total", "enrich_cap", "details_backfilled",
    "sources_time_budget", "chunks_time_budget", "vectors_time_budget",
    "summaries_time_budget",
)  # fmt: skip
#: ``api.research.job.INTERVAL_PROGRESS_KEYS`` (pinned by a test).
INTERVAL_PROGRESS_KEYS = (
    "candidates", "excluded", "no_cue", "sent", "passed", "none_found", "rejected", "queued",
    "spend_microusd",
)  # fmt: skip
INTERVAL_PREFIX = "interval_"
DAILY_PROGRESS_KEYS = RUN_PROGRESS_KEYS + tuple(INTERVAL_PREFIX + k for k in INTERVAL_PROGRESS_KEYS)
SUMMARY_PROGRESS_KEYS = ("summaries_written", "summaries_rejected", "spend_microusd")
MODEL_FETCH_KEYS = ("files_total", "files_done", "files_downloaded", "bytes_total", "bytes_done")
PRICES_KEYS = ("models_total", "models_compliant")
PARITY_KEYS = ("requests", "spend_microusd", "passed")
#: ``scripts.research_daily``: backfill years 0-6 and ``--limit`` 1-100000 (pinned by a test).
MAX_BACKFILL_YEARS = 6
MAX_LIMIT = 100_000
#: ``research.daily`` ``max_new_items`` and ``max_vectorise`` (RESEARCH-BATCH), the same bounds
#: as research.json ``run.max_new_items_per_run`` and ``run.max_vectorise_per_run``
#: (``api.research.config``, pinned by a test).
MAX_NEW_ITEMS = 100_000
MAX_VECTORISE = 1_000_000
MAX_ENRICH = 100_000
#: Steps of ``research.daily`` (``api.research.job.RUN_PROGRESS_CODES``, the batch codes of
#: ``api.research.job.BATCH_PROGRESS_CODES`` and the interval step): steps finished so far.
DAILY_STEPS = 4
DAILY_STEP = {
    "run.start": 0,
    "sources.batch": 0,
    "sources.enrich": 0,
    "sources.details": 0,
    "run.sources": 1,
    "chunks.batch": 1,
    "index.batch": 1,
    "run.index": 2,
    "summaries.item": 2,
    "run.summaries": 3,
    "run.done": 4,
}
INTERVAL_STEP = 3  # the interval step runs after the summaries
MODEL_HASH_MISMATCH = "model_hash_mismatch"
#: ``research.model_client`` codes that mean "not reachable now" (exit 4, retried), not config.
UNAVAILABLE_MODEL_CODES = frozenset(
    {"network-error", "network", "timeout", "network-disabled", "provider-error",
     "provider-timeout", "rate-limited"}
)  # fmt: skip

_SECRETS = (QDRANT_KEY_SECRET, JOB_KEY_SECRET)

JOBS = (
    JobSpec(
        kind=DAILY_KIND,
        worker=WORKER,
        argv=("scripts.research_daily", "run"),
        # The job's own budget is `run.max_minutes` (85 by default), preflight included, and
        # never more than `api.research.job.MAX_RUN_MINUTES` (150; RESEARCH-TIMEBOX, pinned by a
        # test); the platform's limit is the backstop (SIGINT, then the ladder).
        max_minutes=180,
        exclusive_group=INDEX_GROUP,
        schedule=Schedule(time(14, 30)),
        params={
            "backfill_years": IntParam(0, MAX_BACKFILL_YEARS, "--backfill-years"),
            # RESEARCH-BATCH: this run only; scheduled runs use research.json's `run` caps.
            "max_new_items": IntParam(1, MAX_NEW_ITEMS, "--max-new-items"),
            "max_vectorise": IntParam(1, MAX_VECTORISE, "--max-vectorise"),
            "max_enrich": IntParam(1, MAX_ENRICH, "--max-enrich"),
        },
        progress_keys=DAILY_PROGRESS_KEYS,
        secrets=_SECRETS,
        db_roles=(DB_ROLE,),
    ),
    JobSpec(
        kind="research.resummarise",
        worker=WORKER,
        argv=("scripts.research_daily", "resummarise"),
        max_minutes=240,
        exclusive_group=INDEX_GROUP,
        params={
            "scope": EnumParam(
                ("all", "rejected"), value_argv={"all": (), "rejected": ("--rejected-only",)}
            ),
            "limit": IntParam(1, MAX_LIMIT, "--limit"),
        },
        progress_keys=SUMMARY_PROGRESS_KEYS,
        secrets=_SECRETS,
        db_roles=(DB_ROLE,),
    ),
    JobSpec(
        kind="research.verify",
        worker=WORKER,
        argv=("scripts.research_daily", "verify"),
        max_minutes=60,
        secrets=_SECRETS,
        db_roles=(DB_ROLE,),
    ),
    JobSpec(
        kind="research.model_fetch",
        worker=WORKER,
        argv=("api.platform.research_jobs", "model-fetch"),
        max_minutes=120,
        exclusive_group=MODELS_GROUP,
        progress_keys=MODEL_FETCH_KEYS,
    ),
    JobSpec(
        kind="research.prices",
        worker=WORKER,
        argv=("api.platform.research_jobs", "prices"),
        max_minutes=15,
        exclusive_group=INDEX_GROUP,
        progress_keys=PRICES_KEYS,
    ),
    JobSpec(
        kind="research.model_parity",
        worker=WORKER,
        argv=("api.platform.research_jobs", "model-parity"),
        max_minutes=60,
        exclusive_group=INDEX_GROUP,
        progress_keys=PARITY_KEYS,
        secrets=(JOB_KEY_SECRET,),
    ),
)


# --------------------------------------------------------------------------- progress


def progress_hook(reporter: Any, kind: str | None) -> Callable[[str, Mapping[str, int]], None]:
    """The job's ``Deps.progress`` written through ``reporter`` (codes and integers only)."""
    allowed = frozenset(getattr(reporter, "allowed", ()))

    def report(code: str, counts: Mapping[str, int]) -> None:
        interval = code.startswith("intervals.")
        prefix = INTERVAL_PREFIX if kind == DAILY_KIND and interval else ""
        clean = {
            prefix + key: value
            for key, value in counts.items()
            if isinstance(key, str) and prefix + key in allowed and type(value) is int
        }
        step = steps = None
        if kind == DAILY_KIND:
            step = INTERVAL_STEP if interval else DAILY_STEP.get(code)
            steps = DAILY_STEPS if step is not None else None
        reporter.progress(phase=code, step=step, steps=steps, counts=clean)
        if code.endswith(".done") or code == "intervals.cap_reached":
            reporter.log(code, clean)

    return report


# --------------------------------------------------------------------------- research_daily hooks


class ChildHooks:
    """What ``scripts/research_daily.py`` adds to the job's ``Deps`` (see the module doc)."""

    def __init__(self, *, reporter: Any = None, kind: str | None = None) -> None:
        self.reporter = reporter
        self.kind = kind
        self.progress = progress_hook(reporter, kind) if reporter is not None else None

    def apply(self, deps: Any) -> Any:
        """``deps`` (a ``job.Deps`` or None) with the progress hook filled when it is unset."""
        import dataclasses

        from ..research import job

        deps = deps if deps is not None else job.Deps()
        if self.progress is None or deps.progress is not None:
            return deps
        return dataclasses.replace(deps, progress=self.progress)

    def close(self) -> None:
        if self.reporter is not None:
            with contextlib.suppress(Exception):  # closing never fails the job
                self.reporter.close()
            self.reporter = None


def child_hooks(
    environ: Mapping[str, str] | None = None,
    *,
    reporter: Any = None,
) -> ChildHooks | None:
    """The hooks for this process, or None on the host outside a worker run.

    Raises ``api.research.config.ConfigError`` when container mode is on and the proxy setting
    is unusable (the script turns it into exit 3), before anything else is set up. The proxied
    transports and the Qdrant client are the research package's own (CONT-08b): nothing here
    replaces them.
    """
    from ..research import config

    env = os.environ if environ is None else environ
    under_worker = bool(env.get(progress.ENV_RUN_ID))
    container = config.container_mode(env)
    if not under_worker and not container:
        return None
    if container:
        config.https_proxy(env)  # refuse a missing or malformed proxy before the run starts
    if under_worker:
        jobs._interrupt_on_break()
        if reporter is None:
            try:
                reporter = progress.Reporter.from_env(env)
            except ValueError:
                reporter = None  # progress is best effort; the run's state still is recorded
    return ChildHooks(reporter=reporter, kind=env.get(progress.ENV_KIND) or None)


# --------------------------------------------------------------------------- model kinds' child


class _Failed(Exception):
    def __init__(self, code: str, exit_code: int) -> None:
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


def _script(name: str) -> Any:
    """``scripts.<name>`` from the checkout (``/app`` in the image)."""
    root = str(Path(__file__).resolve().parents[3])
    if root not in sys.path:
        sys.path.append(root)
    return importlib.import_module(f"scripts.{name}")


def _model_code(code: str, prefix: str) -> _Failed:
    if code in UNAVAILABLE_MODEL_CODES:
        return _Failed("network-unavailable", jobs.EXIT_UNAVAILABLE)
    return _Failed(f"{prefix}:{code}", jobs.EXIT_CONFIG)


def _integrity(error: Any) -> _Failed:
    if error.code in ("size-mismatch", "hash-mismatch", "missing-file", "missing-directory",
                      "not-a-regular-file"):  # fmt: skip
        return _Failed(MODEL_HASH_MISMATCH, jobs.EXIT_CONFIG)
    return _Failed(f"model-{error.code}", jobs.EXIT_CONFIG)


def _network_error(error: BaseException) -> bool:
    import http.client
    import urllib.error

    return isinstance(error, urllib.error.URLError | TimeoutError | ConnectionError
                      | http.client.HTTPException)  # fmt: skip


def _model_fetch(
    env: Mapping[str, str],
    layout: Any,
    report: Callable[..., None],
    open_url: Callable[[str], Any] | None,
    files: Sequence[Any] | None,
) -> dict:
    from ..research import embedding

    research_model = _script("research_model")
    home = Path(layout.home)
    if not home.is_dir():
        raise _Failed("home-missing", jobs.EXIT_CONFIG)
    pinned = tuple(files if files is not None else embedding.PINNED_FILES)
    counts = {"files_total": len(pinned), "files_done": 0, "files_downloaded": 0,
              "bytes_total": sum(p.size for p in pinned), "bytes_done": 0}  # fmt: skip
    report(counts)
    kwargs = {"open_url": open_url} if open_url is not None else {}
    try:
        for entry in pinned:
            result = research_model.fetch(home, files=(entry,), **kwargs)
            if result["files"][0]["status"] == "downloaded":
                counts["files_downloaded"] += 1
            counts["files_done"] += 1
            counts["bytes_done"] += entry.size
            report(counts)
        embedding.verify_model_files(embedding.model_directory(home), pinned)
    except research_model.FetchError as error:
        if error.code in ("size-mismatch", "hash-mismatch"):
            raise _Failed(MODEL_HASH_MISMATCH, jobs.EXIT_CONFIG) from None
        raise _Failed(f"model-fetch:{error.code}", jobs.EXIT_CONFIG) from None
    except embedding.ModelIntegrityError as error:
        raise _integrity(error) from None
    return counts


def _prices(
    env: Mapping[str, str],
    layout: Any,
    report: Callable[..., None],
    transport: Callable[[Any], Any],
) -> dict:
    from ..research import model_client

    research_model = _script("research_model")
    try:
        result = research_model.prices(
            Path(layout.home), client=model_client.ModelClient(transport=transport)
        )
    except research_model.FetchError as error:
        raise _model_code(error.code, "prices") from None
    models = result["models"].values()
    counts = {"models_total": len(models),
              "models_compliant": sum(1 for m in models if m["compliant"])}  # fmt: skip
    report(counts)
    if not result["all_compliant"]:
        raise _Failed("model-refused", jobs.EXIT_CONFIG)
    return counts


def _parity(
    env: Mapping[str, str],
    layout: Any,
    report: Callable[..., None],
    transport: Callable[[Any], Any],
    local: Any,
) -> dict:
    from ..research import config, embedding, model_client, spend

    research_model = _script("research_model")
    cfg = config.load_container(environ=env, layout=layout)
    choice = config.choose_key(cfg)
    if choice.key is None:
        raise _Failed(choice.reason or "key-missing", jobs.EXIT_CONFIG)
    try:
        table = spend.PriceTable.load(cfg.price_file)
        guard = spend.SpendGuard(spend.JsonlLedger(cfg.ledger_file), cfg.ai.caps)
        client = model_client.ModelClient(choice.key, table, guard, transport=transport)
        if local is None:
            local = embedding.load_local_embedder(embedding.model_directory(cfg.home))
        result = research_model.parity(cfg.home, client=client, local=local)
    except research_model.FetchError as error:
        raise _Failed(f"parity:{error.code}", jobs.EXIT_CONFIG) from None
    except spend.SpendError as error:
        raise _Failed(f"parity:{error.code}", jobs.EXIT_CONFIG) from None
    except model_client.ModelClientError as error:
        raise _model_code(error.code, "parity") from None
    except embedding.ModelIntegrityError as error:
        raise _integrity(error) from None
    except embedding.EmbeddingError as error:
        raise _Failed(f"parity:{error.code}", jobs.EXIT_CONFIG) from None
    counts = {"requests": int(result["requests"]),
              "spend_microusd": spend.to_microusd(result["cost_usd"]),
              "passed": int(bool(result["passed"]))}  # fmt: skip
    report(counts)
    if not result["passed"]:
        raise _Failed("parity-failed", jobs.EXIT_CONFIG)
    return counts


COMMANDS = ("model-fetch", "prices", "model-parity")


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    layout: Any = None,
    reporter: Any = None,
    open_url: Callable[[str], Any] | None = None,
    transport: Callable[[Any], Any] | None = None,
    local: Any = None,
    files: Sequence[Any] | None = None,
    out: Any = None,
) -> int:
    """``python -m api.platform.research_jobs model-fetch|prices|model-parity`` (container only).

    Prints one JSON document (command, outcome, exit code, error codes, counts) and returns the
    exit code. Tests inject the layout, the transports, the local model and the pinned files.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if environ is None else environ
    out = out or sys.stdout
    command = args[0] if len(args) == 1 and args[0] in COMMANDS else None
    document: dict[str, Any] = {"command": command or "usage", "outcome": "failed"}
    exit_code = jobs.EXIT_CONFIG
    codes: list[str] = []
    counts: dict[str, int] = {}
    kind = {"model-fetch": "research.model_fetch", "prices": "research.prices",
            "model-parity": "research.model_parity"}.get(command or "")  # fmt: skip
    own_reporter = reporter is None
    from ..research import config

    try:
        if command is None:
            raise _Failed("usage", jobs.EXIT_CONFIG)
        if not config.container_mode(env):
            raise _Failed("container-only", jobs.EXIT_CONFIG)
        if env.get(progress.ENV_RUN_ID):
            jobs._interrupt_on_break()
            if reporter is None:
                with contextlib.suppress(ValueError):
                    reporter = progress.Reporter.from_env(env)
        layout = layout or config.CONTAINER
        config.https_proxy(env)  # refuse a missing or malformed proxy before anything is sent
        if transport is None:
            from ..research import model_client

            transport = model_client.https_transport  # proxied in container mode (H1)

        def report(values: Mapping[str, int]) -> None:
            counts.clear()
            counts.update(values)
            if reporter is not None:
                allowed = frozenset(getattr(reporter, "allowed", ()))
                reporter.progress(
                    phase=f"{kind}.progress",
                    counts={k: v for k, v in values.items() if k in allowed},
                )

        if command == "model-fetch":
            _model_fetch(env, layout, report, open_url, files)
        elif command == "prices":
            _prices(env, layout, report, transport)
        else:
            _parity(env, layout, report, transport, local)
        exit_code, document["outcome"] = jobs.EXIT_OK, "done"
    except _Failed as failure:
        exit_code, codes = failure.exit_code, [failure.code]
    except config.ConfigError as error:
        exit_code, codes = jobs.EXIT_CONFIG, [error.code]
    except KeyboardInterrupt:
        exit_code, codes = jobs.EXIT_PARTIAL, ["interrupted"]
    except Exception as error:  # noqa: BLE001  a code, never the message
        name = type(error).__name__.lower()
        if _network_error(error):
            exit_code, codes = jobs.EXIT_UNAVAILABLE, ["network-unavailable"]
        else:
            exit_code, codes = jobs.EXIT_INTERNAL, [f"internal-error:{name}"]
    finally:
        if reporter is not None:
            with contextlib.suppress(Exception):
                if kind is not None:
                    done = {k: v for k, v in counts.items()
                            if k in frozenset(getattr(reporter, "allowed", ()))}  # fmt: skip
                    reporter.log(f"{kind}.done" if exit_code == 0 else f"{kind}.failed", done)
                if own_reporter:
                    reporter.close()
    document.update({"exit_code": exit_code, "error_codes": codes, "counts": counts})
    out.write(json.dumps(document) + "\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
