"""The daily research job's command line (RESEARCH_LAYER §3.1 and §8; ADR-016).

Subcommands:

  run          Fetch, store, index and summarise (§3.2). `--dry-run` prints the plan from the
               cursors (windows per source, queue, spend, key source) and sends nothing,
               loads no model and writes nothing. `--backfill-years N` sets how far back a
               topic with no cursor starts (default from research.json, else 5).
               `--max-new-items N` stores at most N new papers and `--max-vectorise N`
               vectorises at most N chunks this run (defaults: research.json `run`
               `max_new_items_per_run` and `max_vectorise_per_run`, else no cap); the next
               run carries on from where this one stopped. `--max-enrich N` bounds each
               enricher (Europe PMC, OpenAlex, Crossref updates, the CT.gov refresh); without
               it, a run with a new-papers cap enriches its new papers plus a slice of 100.
  status       Runs, cursor ages, item, chunk and summary counts, outbound requests per host
               over 30 days, AI spend against the caps, the summary queue, rejection codes,
               the key source and the price table age. Counts and ages only: no title,
               abstract, identifier or summary text. Under `intervals`: whether interval
               extraction is on, its model and sub-cap, readings by state, rejection codes,
               the parser-unparsed count, mentions and the daily and backfill queues; its
               spend is the `intervals-daily-cap` line of `ai.spend`.
  resummarise  Summaries for the configured summary model and the current prompt version,
               for items whose current version has none from them (§6.4 caching), within the
               caps. `--rejected-only` retries only items whose last summary was rejected;
               `--limit N` stops after N items; `--dry-run` prints the queue length only.
  verify       Integrity checks (§8): database identity and migrations, model file hashes,
               Qdrant separation, version (at least 1.20.3, RT13), alias, point parity and
               payload allowlist, plus everything `status` reports. Exit 0 when every check
               passes, 3 when one fails, 4 when PostgreSQL or Qdrant cannot be reached.
  purge-ai     Delete every stored AI summary (ADR-016 rollback). Without `--confirm` it only
               counts them and exits 3. The spend ledger stays. With AI still enabled the next
               run summarises the queue again.
  intervals    AI interval extraction outside the daily run (PANEL_EXAM_PLANNING §5.1; `run`
               does it as step 10b). Without a flag: exam-tagged items new or changed in the
               last 30 days and not read yet. `--backfill`: every exam-tagged item not read
               yet. `--reextract`: items not read by the current prompt and model, or not
               checked by the current pre-filter. `--dry-run`: the local pre-filter over the
               backfill queue, counts only; sends nothing, writes nothing, needs no key.
               `--limit N` (1 to 100000) stops after N items. Exits 3 with
               `intervals-disabled` while `ai.intervals.enabled` is false (not for
               `--dry-run`). Within the job's caps and the interval sub-cap; a cap pauses it
               without failing. SIGINT lets the requests in flight finish and be recorded,
               then exits 2.
  purge-intervals  Delete every interval reading and mention (rollback). Without `--confirm`
               it only counts them and exits 3. The spend ledger stays, and so do the
               intervals already chosen in exam plans (they are kept in the health store).

`status`, `verify` and `run` ask OpenRouter for the key's limit (`GET /api/v1/key`, free) and
report `limit_remaining`; `run` keeps it in the run record for the dashboard.

Under the platform worker (`PHI_OPS_RUN_ID` set) or in container mode (`PHI_RUNTIME=container`)
the job's dependencies are completed by `api.platform.research_jobs.child_hooks`, imported only
then (the research package never imports the platform): progress lines through the worker's
reporter, the egress and OpenRouter transports through the egress proxy, and the container's
Qdrant. In container mode `--home` is refused and the fixed container layout is read
(src/api/research/config.py); the OpenRouter key is then `openrouter-job-key` only, from
`PHI_SECRET_OPENROUTER_JOB_KEY` or `/run/phi/keys/keys-research-job/openrouter-job-key/key`.

Every command reads `<research-home>\\research-storage.json` and, when present,
`<research-home>\\research.json` (src/api/research/config.py). `<research-home>` defaults to
%LOCALAPPDATA%\\PersonalHealthResearch; `--home` overrides it. The OpenRouter key is read from
`<research-home>\\secrets\\openrouter-job-key`, else the lab cross-check key is used and the
output says so. No key, password, title or abstract is ever printed.

Usage, from the checkout root:

  uv run --locked python -m scripts.research_daily run [--home PATH] [--backfill-years N]
      [--max-new-items N] [--max-vectorise N] [--max-enrich N]
  uv run --locked python -m scripts.research_daily run --dry-run [--home PATH]
  uv run --locked python -m scripts.research_daily status [--home PATH]
  uv run --locked python -m scripts.research_daily resummarise [--home PATH]
                                                               [--rejected-only] [--limit N]
  uv run --locked python -m scripts.research_daily verify [--home PATH]
  uv run --locked python -m scripts.research_daily purge-ai --confirm [--home PATH]
  uv run --locked python -m scripts.research_daily intervals [--backfill | --reextract |
                                                             --dry-run] [--limit N] [--home PATH]
  uv run --locked python -m scripts.research_daily purge-intervals --confirm [--home PATH]

Output: one JSON document on standard output.

Exit codes (§3.1): 0 done; 2 partial (a source, topic, index or AI step failed and its cursor
or queue did not move; or the run was interrupted); 3 configuration, schema, identity, model
hash or separation check failed, or a usage error; 4 storage or network unavailable, or another
run holds the lock.
"""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from api.research import config, job

DEBUG_VARIABLE = "PHI_RESEARCH_DEBUG"
# Set by the platform worker for a job child (api.platform.progress.ENV_RUN_ID).
PLATFORM_RUN_VARIABLE = "PHI_OPS_RUN_ID"
# CONTAINER_PLATFORM CP1 `params_schema`: limit 1..100000.
MAX_INTERVAL_LIMIT = 100_000


def _bounded(high: int):
    """An argparse type: a plain integer from 1 to `high` (RESEARCH-BATCH per-run caps)."""

    def parse(text: str) -> int:
        if not (text.isascii() and text.isdecimal()) or not 1 <= int(text) <= high:
            raise argparse.ArgumentTypeError(f"1 to {high}")
        return int(text)

    return parse


class _Parser(argparse.ArgumentParser):
    """Usage errors exit 3 (configuration), because exit 2 means a partial run here."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        print(json.dumps({"outcome": "failed", "exit_code": 3, "error_codes": ["usage"]}))
        raise SystemExit(job.EXIT_CONFIG)


def _print(data: dict) -> None:
    print(json.dumps(data, indent=2, default=str))


def _failed(command: str, code: str, exit_code: int) -> int:
    _print({"command": command, "outcome": "failed", "exit_code": exit_code, "error_codes": [code]})
    return exit_code


def execute(args: argparse.Namespace, deps: job.Deps | None = None) -> int:
    command = args.command + (" --dry-run" if getattr(args, "dry_run", False) else "")
    try:
        cfg = config.load(Path(args.home) if args.home else None)
    except config.ConfigError as error:
        return _failed(command, error.code, job.EXIT_CONFIG)
    worker = job.Job(cfg, deps)
    try:
        if args.command == "status":
            report = worker.status()
        elif args.command == "verify":
            report = worker.verify()
        elif args.command == "purge-ai":
            report = worker.purge_ai(confirm=args.confirm)
        elif args.command == "intervals":
            mode = next((name for name in job.INTERVAL_MODES if getattr(args, name, False)), None)
            report = worker.intervals(mode=mode, limit=args.limit)
        elif args.command == "purge-intervals":
            report = worker.purge_intervals(confirm=args.confirm)
        elif args.command == "resummarise":
            if args.dry_run:
                report = worker.dry_run()
                report.command = command
            else:
                report = worker.resummarise(rejected_only=args.rejected_only, limit=args.limit)
        elif args.dry_run:
            report = worker.dry_run(backfill_years=args.backfill_years)
        else:
            report = worker.run(
                backfill_years=args.backfill_years,
                max_new_items=args.max_new_items,
                max_vectorise=args.max_vectorise,
                max_enrich=args.max_enrich,
            )
    except KeyboardInterrupt:
        return _failed(command, "interrupted", job.EXIT_PARTIAL)
    except Exception as error:
        if os.environ.get(DEBUG_VARIABLE) == "1":
            raise
        name = type(error).__name__.lower()
        if type(error).__module__.startswith("psycopg"):
            return _failed(command, f"storage-error:{name}", job.EXIT_UNAVAILABLE)
        return _failed(command, f"internal-error:{name}", job.EXIT_PARTIAL)
    _print(report.as_json())
    return report.exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="research_daily", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    run = commands.add_parser("run", help="fetch, index and summarise")
    run.add_argument("--home", help="research home (default %%LOCALAPPDATA%%\\...)")
    run.add_argument("--dry-run", action="store_true", help="print the plan; send nothing")
    run.add_argument(
        "--backfill-years",
        type=int,
        choices=range(7),
        metavar="0-6",
        help="first-run history for topics without a cursor",
    )
    run.add_argument(
        "--max-new-items",
        type=_bounded(config.MAX_NEW_ITEMS_PER_RUN),
        metavar="N",
        help="store at most N new papers this run; the next run continues (default: research.json)",
    )
    run.add_argument(
        "--max-vectorise",
        type=_bounded(config.MAX_VECTORISE_PER_RUN),
        metavar="N",
        help="vectorise at most N chunks this run; the rest waits (default: research.json)",
    )
    run.add_argument(
        "--max-enrich",
        type=_bounded(config.MAX_ENRICH_PER_RUN),
        metavar="N",
        help="each enricher checks at most N papers this run (default: research.json)",
    )
    status = commands.add_parser("status", help="counts and ages, no titles")
    status.add_argument("--home", help="research home")
    again = commands.add_parser("resummarise", help="summaries for the current prompt and model")
    again.add_argument("--home", help="research home")
    again.add_argument("--rejected-only", action="store_true", help="retry rejected items only")
    again.add_argument("--limit", type=int, help="stop after this many items")
    again.add_argument("--dry-run", action="store_true", help="print the queue; send nothing")
    check = commands.add_parser("verify", help="integrity checks; exit 0 when all pass")
    check.add_argument("--home", help="research home")
    purge = commands.add_parser("purge-ai", help="delete every stored AI summary")
    purge.add_argument("--home", help="research home")
    purge.add_argument("--confirm", action="store_true", help="delete; without it, count only")
    found = commands.add_parser("intervals", help="AI interval extraction outside the run")
    found.add_argument("--home", help="research home")
    which = found.add_mutually_exclusive_group()
    which.add_argument("--backfill", action="store_true", help="every exam-tagged item")
    which.add_argument("--reextract", action="store_true", help="items read by an older version")
    which.add_argument(
        "--dry-run", action="store_true", help="pre-filter counts only; send and write nothing"
    )
    found.add_argument("--limit", type=int, help="stop after this many items (1 to 100000)")
    clear = commands.add_parser("purge-intervals", help="delete every interval reading")
    clear.add_argument("--home", help="research home")
    clear.add_argument("--confirm", action="store_true", help="delete; without it, count only")
    return parser


def _platform_hooks():
    """The platform's hooks under the worker or in container mode, else None (CONT-08).

    Imported here, lazily, so the script and the research package load nothing from
    `api.platform` on the host.
    """
    if not (os.environ.get(PLATFORM_RUN_VARIABLE) or config.container_mode()):
        return None
    from api.platform import research_jobs

    return research_jobs.child_hooks()


def main(argv: Sequence[str] | None = None, deps: job.Deps | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "limit", None) is not None and args.limit < 1:
        return _failed(args.command, "usage", job.EXIT_CONFIG)
    if args.command == "intervals" and args.limit is not None and args.limit > MAX_INTERVAL_LIMIT:
        return _failed(args.command, "usage", job.EXIT_CONFIG)
    try:
        hooks = _platform_hooks()
    except config.ConfigError as error:
        return _failed(args.command, error.code, job.EXIT_CONFIG)
    if hooks is None:
        return execute(args, deps)
    try:
        return execute(args, hooks.apply(deps))
    finally:
        hooks.close()


if __name__ == "__main__":
    sys.exit(main())
