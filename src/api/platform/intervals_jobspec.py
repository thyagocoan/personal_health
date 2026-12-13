"""The ``research.intervals`` job kind (EXAMS-08b; PANEL_EXAM_PLANNING.md section 10, CP1 to CP3).

Registered on the ``research`` worker through ``job_modules`` (CONTAINER_PLATFORM.md 4.9). It runs
the EXAMS-08 command ``python -m scripts.research_daily intervals`` on demand from the System page.
There is no schedule, because daily extraction is step 10b of the research run
(``research.daily``). A kind without a schedule cannot be paused or resumed
(``not_schedulable``); to stop daily extraction, pause ``research.daily``.

* ``params``: ``mode`` (``backfill``, ``reextract`` or ``dry_run``, mapped to the command's
  ``--backfill``, ``--reextract`` and ``--dry-run`` flags; left out, the command reads only items
  first seen in the last 30 days) and ``limit`` (1 to 100000, ``--limit N``).
* Progress: integer counts only (CP2, CP8), with spend as ``spend_microusd``.
* Locking (CP3): exclusive group ``research.index``, shared with the other research index jobs;
  the job's own advisory lock stays as the second line (exit 4 ``run-in-progress`` becomes
  ``skipped_locked``).
* Credentials (L2, hygiene and not a boundary): the job's OpenRouter key file and the
  ``phi_research_job`` password only.
* Exit codes of the command (4.5): 0 done, also when a cap pauses it; 2 interrupted (SIGINT) or
  another deferral; 3 ``intervals-disabled`` or a usage error; 4 storage or lock unavailable.

Dependency direction (lead decision, EXAMS-08b): this module lives in ``api.platform`` because the
research package must not import the platform. It imports nothing from ``api.research`` either:
``api.research.job`` would pull numpy, psycopg and the whole job into every process that loads the
registry. The research constants below are copies, pinned equal to their sources by
``tests/unit/platform/test_intervals_jobspec.py``.
"""

from __future__ import annotations

from .jobs import EnumParam, IntParam, JobSpec

KIND = "research.intervals"
EXCLUSIVE_GROUP = "research.index"
MODULE = "scripts.research_daily"
COMMAND = "intervals"
MAX_MINUTES = 240

#: Copy of ``api.research.job.INTERVAL_MODES``.
INTERVAL_MODES = ("backfill", "reextract", "dry_run")
#: Copy of ``api.research.job.INTERVAL_PROGRESS_KEYS``.
INTERVAL_PROGRESS_KEYS = (
    "candidates", "excluded", "no_cue", "sent", "passed", "none_found", "rejected", "queued",
    "spend_microusd",
)  # fmt: skip
#: Copy of ``scripts.research_daily.MAX_INTERVAL_LIMIT``.
MAX_LIMIT = 100_000
#: Copy of ``api.research.config.JOB_KEY_FILE``.
JOB_KEY_FILE = "openrouter-job-key"
#: Each mode value and the command-line flag that selects it.
MODE_FLAGS = {"backfill": ("--backfill",), "reextract": ("--reextract",), "dry_run": ("--dry-run",)}

INTERVALS_JOB = JobSpec(
    kind=KIND,
    worker="research",
    argv=(MODULE, COMMAND),
    max_minutes=MAX_MINUTES,
    exclusive_group=EXCLUSIVE_GROUP,
    schedule=None,
    params={
        "mode": EnumParam(INTERVAL_MODES, value_argv=MODE_FLAGS),
        "limit": IntParam(1, MAX_LIMIT, "--limit"),
    },
    progress_keys=INTERVAL_PROGRESS_KEYS,
    secrets=(JOB_KEY_FILE,),
    db_roles=("phi_research_job",),
    web_allowed=True,
)

JOBS: tuple[JobSpec, ...] = (INTERVALS_JOB,)
