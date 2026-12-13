"""Modules that export job specs (CONTAINER_PLATFORM.md 4.9; created by CONT-04).

Each entry names a module relative to the ``api`` package (for example ``"research.jobspec"`` for
``src/api/research/jobspec.py``). The module exports ``JOBS: tuple[JobSpec, ...]`` and may export
``START_HOOKS`` and ``COUNTER_SOURCES`` (see ``api.platform.jobs``). Feature tasks add one line
each, in the order the lead sets (EXAMS-08b ``research.intervals``, CONT-07 backup jobs, CONT-08
research jobs, ...). The ``platform.selftest`` kinds are not listed here: ``jobs.load_registry``
adds them only when ``PHI_PLATFORM_SELFTEST=1``.
"""

MODULES: tuple[str, ...] = (
    "platform.intervals_jobspec",
    "platform.research_jobs",
    "platform.backup_jobs",
    "platform.legacy_import",
    "platform.recovery_admin",
)
