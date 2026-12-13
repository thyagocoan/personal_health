"""Progress and log lines of a running job: counts only, by construction (CONTAINER_PLATFORM.md 4.6).

CONT-04. A job child reports through :class:`Reporter`. The worker gives the child
``PHI_OPS_RUN_ID``, ``PHI_OPS_COUNTER_KEYS`` (the kind's allow-listed count keys) and its
``phi_ops`` connection (``ops_store.OpsTarget`` variables, with the role's password file);
:meth:`Reporter.from_env` returns ``None`` when they are absent, so a job runs unchanged outside
the worker.

* ``progress``: ``{"phase": <code>, "step": int, "steps": int, "counts": {<key>: int}}``. Each
  call updates the parts it names (``counts`` merge by key). Written at most once every 2 s;
  :meth:`Reporter.flush` and :meth:`Reporter.close` write what is pending.
* ``log``: a code, a level (``info``, ``warn``, ``error``) and integer counts, one ``job_log``
  row each. A run keeps at most 2,000 lines: lines 1 to 1,999 are written as they come, later
  ones are counted, and :meth:`Reporter.close` writes line 2,000 as ``log.dropped
  {"dropped": n}``.

What the reporter refuses, with :class:`ReportError` (a defect in the job, raised at once):
strings other than codes, floats, booleans, nested objects, negative numbers or numbers from
2^53, unknown keys, and documents over 64 keys or 4 KiB. The database trigger repeats the check
(``ops.check_documents``), so a defect cannot store a title, a name or text.

A database failure is never raised into the job: it is counted in ``failures`` and the
connection is reopened on the next write.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Self

ENV_RUN_ID = "PHI_OPS_RUN_ID"
ENV_KIND = "PHI_OPS_KIND"
ENV_COUNTER_KEYS = "PHI_OPS_COUNTER_KEYS"

MAX_LOG_LINES = 2000
MIN_INTERVAL_SECONDS = 2.0
MAX_KEYS = 64
MAX_DOCUMENT_BYTES = 4000  # the trigger allows 4 KiB of jsonb; JSON text is a safe proxy
MAX_COUNT = 2**53 - 1
LEVELS = ("info", "warn", "error")
DROPPED_CODE = "log.dropped"
DROPPED_KEY = "dropped"

CODE = re.compile(r"[a-z][a-z0-9_.]{0,63}")
COUNT_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")


class ReportError(ValueError):
    """A progress or log value is not allowed. ``code`` is fixed; no value is echoed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_count(value: Any) -> int:
    if type(value) is not int:  # refuses bool, float, str, None, nested values
        raise ReportError("count_not_integer")
    if not 0 <= value <= MAX_COUNT:
        raise ReportError("count_out_of_range")
    return value


def check_code(value: Any, *, what: str = "code") -> str:
    if not isinstance(value, str) or not CODE.fullmatch(value):
        raise ReportError(f"{what}_not_code")
    return value


def check_counts(counts: Any, allowed: Iterable[str]) -> dict[str, int]:
    """A ``{key: int}`` map whose keys are all in ``allowed``."""
    if counts is None:
        return {}
    if not isinstance(counts, Mapping):
        raise ReportError("counts_not_object")
    allowed = frozenset(allowed)
    clean: dict[str, int] = {}
    for key, value in counts.items():
        if not isinstance(key, str) or not COUNT_KEY.fullmatch(key) or key not in allowed:
            raise ReportError("count_key_unknown")
        clean[key] = check_count(value)
    if len(clean) > MAX_KEYS:
        raise ReportError("too_many_keys")
    return clean


def check_progress(document: Mapping[str, Any], allowed: Iterable[str]) -> dict[str, Any]:
    """A whole progress document (the shape of ``ops.is_progress`` plus the key allowlist)."""
    if not isinstance(document, Mapping):
        raise ReportError("progress_not_object")
    if set(document) - {"phase", "step", "steps", "counts"}:
        raise ReportError("progress_key_unknown")
    clean: dict[str, Any] = {}
    if "phase" in document:
        clean["phase"] = check_code(document["phase"], what="phase")
    for part in ("step", "steps"):
        if part in document:
            clean[part] = check_count(document[part])
    if "step" in clean and "steps" in clean and clean["step"] > clean["steps"]:
        raise ReportError("step_after_steps")
    if "counts" in document:
        clean["counts"] = check_counts(document["counts"], allowed)
    if len(clean.get("counts", {})) + len(clean) > MAX_KEYS:
        raise ReportError("too_many_keys")
    if len(json.dumps(clean, separators=(",", ":"))) > MAX_DOCUMENT_BYTES:
        raise ReportError("document_too_large")
    return clean


class Reporter:
    """Writes one run's progress and log lines to ``phi_ops`` (see the module doc)."""

    def __init__(
        self,
        run_id: int,
        counter_keys: Iterable[str],
        connect: Callable[[], Any],
        *,
        clock: Callable[[], float] = time.monotonic,
        min_interval: float = MIN_INTERVAL_SECONDS,
    ) -> None:
        if type(run_id) is not int or run_id < 1:
            raise ValueError("run_id must be a positive integer")
        keys = tuple(counter_keys)
        if not all(isinstance(k, str) and COUNT_KEY.fullmatch(k) for k in keys):
            raise ValueError("bad counter key")
        self.run_id = run_id
        self.allowed = frozenset(keys) | {DROPPED_KEY}
        self._connect = connect
        self._clock = clock
        self._min_interval = min_interval
        self._conn: Any = None
        self._progress: dict[str, Any] = {}
        self._pending = False
        self._last_write: float | None = None
        self._seq = 0
        self.dropped = 0
        self.failures = 0
        self.closed = False

    # ------------------------------------------------------------------ construction

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        connect: Callable[[], Any] | None = None,
        **kwargs: Any,
    ) -> Reporter | None:
        """The reporter the worker set up for this child, or ``None`` outside a worker run."""
        env = os.environ if environ is None else environ
        raw_id = env.get(ENV_RUN_ID)
        if not raw_id:
            return None
        if not raw_id.isascii() or not raw_id.isdigit() or len(raw_id) > 18:
            raise ValueError(f"{ENV_RUN_ID} is not a run id")
        keys = [k for k in env.get(ENV_COUNTER_KEYS, "").split(",") if k]
        if connect is None:
            from . import ops_store

            target = ops_store.OpsTarget.from_env(env)

            def connect() -> Any:
                return ops_store.connect(target, "phi-job-reporter")

        return cls(int(raw_id), keys, connect, **kwargs)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ API

    def progress(
        self,
        *,
        phase: str | None = None,
        step: int | None = None,
        steps: int | None = None,
        counts: Mapping[str, int] | None = None,
        force: bool = False,
    ) -> None:
        """Update the run's progress; written now if 2 s passed since the last write."""
        merged = dict(self._progress)
        if phase is not None:
            merged["phase"] = phase
        if step is not None:
            merged["step"] = step
        if steps is not None:
            merged["steps"] = steps
        if counts is not None:
            merged["counts"] = {**self._progress.get("counts", {}),
                                **check_counts(counts, self.allowed)}
        self._progress = check_progress(merged, self.allowed)
        self._pending = True
        now = self._clock()
        if force or self._last_write is None or now - self._last_write >= self._min_interval:
            self.flush()

    def log(self, code: str, counts: Mapping[str, int] | None = None, *, level: str = "info"
            ) -> None:
        """One ``job_log`` line: a code and integer counts."""
        check_code(code)
        if level not in LEVELS:
            raise ReportError("level_unknown")
        clean = check_counts(counts, self.allowed)
        if self._seq >= MAX_LOG_LINES - 1:
            self.dropped += 1
            return
        self._seq += 1
        self._write_log(self._seq, level, code, clean)

    def flush(self) -> None:
        if not self._pending or self.closed:
            return
        from psycopg.types.json import Jsonb

        self._last_write = self._clock()
        self._pending = False
        self._execute(
            "UPDATE ops.job_run SET progress = %s, heartbeat_at = greatest(heartbeat_at, now()) "
            "WHERE id = %s AND finished_at IS NULL",
            (Jsonb(self._progress), self.run_id),
        )

    def close(self) -> None:
        if self.closed:
            return
        self.flush()
        if self.dropped:
            self._write_log(MAX_LOG_LINES, "warn", DROPPED_CODE,
                            {DROPPED_KEY: min(self.dropped, MAX_COUNT)})
        self.closed = True
        if self._conn is not None:
            with contextlib.suppress(Exception):  # closing must not raise into the job
                self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ database

    def _write_log(self, seq: int, level: str, code: str, counts: dict[str, int]) -> None:
        from psycopg.types.json import Jsonb

        self._execute(
            "INSERT INTO ops.job_log (run_id, seq, at, level, code, counts) "
            "VALUES (%s, %s, now(), %s, %s, %s)",
            (self.run_id, seq, level, code, Jsonb(counts)),
        )

    def _execute(self, statement: str, params: tuple[Any, ...]) -> None:
        import psycopg

        from .ops_store import OpsStoreError

        try:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
            self._conn.execute(statement, params)
        except (psycopg.Error, OpsStoreError, OSError, ValueError):
            # OpsStoreError: an unreadable password file (review L4) is a lost write too.
            # A refused document is a defect the checks above should have caught; a lost
            # connection is retried on the next write. Neither ends the job.
            self.failures += 1
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
            self._conn = None
