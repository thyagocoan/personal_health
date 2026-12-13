"""Exec-only recovery-key reset and status (security review L-2, CONT-18-FIX-A).

There is no login on ``/system`` (the owner declined one on 12 Dec 2026), so a local program acting
as the owner could reveal and confirm the **first** recovery key before the owner does. After that
the web refuses a new key without the current one (``current_key_required``, 7.4 M-1). This module
gives the owner a way back that the web cannot reach:

``docker compose exec health-worker python -m api.platform.cli recovery reset --confirm "reset
recovery key"`` queues the ``recovery.revoke`` job (``source = 'exec'``). The kind is not
``web_allowed``, so the dashboard's row policy, the ``job_command_rules`` trigger and the worker all
refuse it from the web. Its name part deliberately does not start with ``reset``: the dashboard
treats such kinds as store resets and writes an Ask me deletion-ledger entry first.

What the job does, on ``health-worker`` inside the ``storage`` exclusive group (so it never runs
next to a backup, ``recovery.issue`` or ``recovery.confirm``):

1. rejects every undecided ``recovery.issue`` and ``recovery.confirm`` command with the code
   ``recovery_reset`` (CONT-18-FIX-D), so none queued before the reset runs after it; it stops
   with ``ops_unavailable`` before changing anything when ``phi_ops`` cannot be reached;
2. writes ``recovery-reset.json`` (only the reset time): the next confirmed key is treated like a
   rotation, so a backup set sealed to it is taken at once (``recovery_key_after_reset``);
3. deletes every one-shot hand-off file in ``handoff`` (an in-flight reveal can no longer be read);
4. deletes the pending public key (``recovery-public-key.pending.json``);
5. deletes the active public key (``recovery-public-key.json``);
6. writes one ``recovery_key_reset`` log line (level ``warn``) with the counts.

``/system`` then reports no active key once the health-worker heartbeat refreshes (about 30 s) and
offers a fresh first issuance. Nothing else changes: core secrets, ``restore-state.json`` and the
typed-key files in ``keyin`` (dashboard-owned; they expire within 10 minutes) are left alone. The
dashboard sets its ``recovery_key`` setup step back to ``todo`` once the heartbeat shows no active
key.

**Existing backup sets are not touched and cannot be re-sealed.** Each set's key envelope is sealed
to the public key that was active when the set was taken, and its recipient fingerprint is inside
the set's signed manifest. Those sets still open, but only with the recovery key they were sealed
to. Sets taken after the reset and before a new key is confirmed have **no** envelope
(``backup.envelope_absent``). The confirmation of the next key takes a set sealed to it.

``recovery status`` reads the ``recovery`` volume and prints only whether a key is active or
pending, when the active key was issued and the first 8 hex characters of its fingerprint (a hash
of the public key). It never prints key material.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC
from pathlib import Path
from typing import Any

from . import backup_jobs as bj
from .jobs import EXIT_CONFIG, EXIT_INTERNAL, EXIT_OK, EXIT_UNAVAILABLE, EnumParam, JobSpec

KIND = "recovery.revoke"
MODULE = "api.platform.recovery_admin"
COMMAND = "revoke"
#: What the owner types (``--confirm "reset recovery key"``).
CONFIRM_PHRASE = "reset recovery key"
#: The job parameter the CLI sends once the phrase matched (enum values cannot hold spaces).
CONFIRM_VALUE = "reset-recovery-key"
LOG_CODE = "recovery_key_reset"
COUNT_KEYS = ("active_removed", "pending_removed", "handoff_removed", "commands_cancelled")
#: The undecided commands the reset rejects, and the code it gives them (FIX-D).
CANCEL_KINDS = ("recovery.issue", "recovery.confirm")
CANCEL_CODE = "recovery_reset"
FINGERPRINT_PREFIX = 8

JOBS: tuple[JobSpec, ...] = (
    JobSpec(
        kind=KIND,
        worker="health",
        argv=(MODULE, COMMAND),
        max_minutes=5,
        exclusive_group=bj.STORAGE_GROUP,
        params={"confirm": EnumParam((CONFIRM_VALUE,), flag="--confirm")},
        progress_keys=COUNT_KEYS,
        web_allowed=False,
    ),
)


def revoke(rt: bj.Runtime) -> dict[str, int]:
    """Cancel pending key commands, then clear the hand-off files and both public keys.

    Idempotent. Raises :class:`backup_jobs.BackupJobError` ``recovery_volume_missing`` when the
    ``recovery`` or ``handoff`` volume is not mounted (any other container than
    ``health-worker``), and ``ops_unavailable`` when the pending commands cannot be cancelled;
    both before anything is changed.
    """
    layout = rt.layout
    for folder in (layout.recovery, layout.handoff):
        path = Path(folder)
        if not path.is_dir() or path.is_symlink():
            raise bj.BackupJobError("recovery_volume_missing", EXIT_UNAVAILABLE)
    control = rt.require_control()
    try:
        commands_cancelled = int(control.reject_pending(CANCEL_KINDS, CANCEL_CODE))
    except Exception:  # noqa: BLE001 - psycopg or grant errors: nothing changed yet
        raise bj.BackupJobError("ops_unavailable", EXIT_UNAVAILABLE) from None
    keys = bj.RecoveryKeys(layout.recovery)
    try:
        keys.mark_reset(rt.clock())
    except OSError:
        raise bj.BackupJobError("file_unwritable", EXIT_UNAVAILABLE) from None
    handoff_removed = 0
    for file_id, _mtime in bj.list_oneshots(layout.handoff, ops=rt.ops):
        handoff_removed += bj.remove_oneshot(layout.handoff, file_id, ops=rt.ops)
    try:
        pending_removed = int(keys.remove("pending"))
        active_removed = int(keys.remove("active"))
    except OSError:
        raise bj.BackupJobError("file_unwritable", EXIT_UNAVAILABLE) from None
    counts = {
        "active_removed": active_removed,
        "pending_removed": pending_removed,
        "handoff_removed": handoff_removed,
        "commands_cancelled": commands_cancelled,
    }
    rt.log(LOG_CODE, counts, "warn")
    return counts


def status(directory: Path) -> dict[str, Any]:
    """Facts about the ``recovery`` volume: never the key, only times and a fingerprint prefix."""
    path = Path(directory)
    if not path.is_dir() or path.is_symlink():
        raise bj.BackupJobError("recovery_volume_missing", EXIT_UNAVAILABLE)
    keys = bj.RecoveryKeys(path)
    active = keys.read("active")
    pending = keys.read("pending")
    return {
        "state": "active" if active is not None else "none",
        "issued_at": None if active is None else active.created_at.astimezone(UTC).isoformat(),
        "fingerprint_prefix": None if active is None else active.fingerprint[:FINGERPRINT_PREFIX],
        "pending": pending is not None,
    }


# --------------------------------------------------------------------------- job child


def main(argv: Sequence[str] | None = None, *, runtime: bj.Runtime | None = None) -> int:
    """``python -m api.platform.recovery_admin revoke --confirm reset-recovery-key`` (worker child).

    Prints one JSON line: command, exit code and error codes."""
    from . import progress

    parser = argparse.ArgumentParser(prog=MODULE)
    parser.add_argument("command", choices=(COMMAND,))
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    reporter = None
    try:
        if args.confirm != CONFIRM_VALUE:
            raise bj.BackupJobError("confirmation_required")
        rt = runtime or bj.Runtime.container()
        reporter = progress.Reporter.from_env() if runtime is None else None
        if reporter is not None:
            rt.log = lambda code, counts=None, level="info": reporter.log(
                code, dict(counts or {}), level=level
            )
        revoke(rt)
        code, codes = EXIT_OK, []
    except bj.BackupJobError as exc:
        code, codes = exc.exit_code, [exc.code]
    except Exception:  # noqa: BLE001 - mapped to a fixed code, never echoed
        code, codes = EXIT_INTERNAL, ["internal"]
    finally:
        if reporter is not None:
            reporter.close()
    report: dict[str, Any] = {"command": args.command, "exit_code": code, "error_codes": codes}
    if reporter is not None and reporter.failures:
        report["reporter_failures"] = reporter.failures  # counted by the worker
    print(json.dumps(report))
    return code


# --------------------------------------------------------------------------- CLI (cli.py)


def cli_status(out: Any, directory: Path | None = None) -> int:
    """``recovery status``: one JSON document of facts; exit 0, or 4 when the volume is missing
    or 3 when a public-key file is unreadable."""
    folder = Path(bj.CONTAINER_PATHS["recovery"]) if directory is None else Path(directory)
    try:
        facts = status(folder)
    except bj.BackupJobError as exc:
        _emit(out, {"command": "recovery status", "outcome": "refused", "code": exc.code})
        return EXIT_UNAVAILABLE if exc.exit_code == EXIT_UNAVAILABLE else EXIT_CONFIG
    _emit(out, {"command": "recovery status", **facts})
    return EXIT_OK


def parse_reset(words: Sequence[str]) -> str | None:
    """``None`` when ``reset --confirm "reset recovery key"`` was typed exactly, else the code."""
    items = list(words)
    if items != ["--confirm", CONFIRM_PHRASE] and items != [f"--confirm={CONFIRM_PHRASE}"]:
        return "confirmation_required"
    return None


def _emit(out: Any, document: Mapping[str, Any]) -> None:
    print(json.dumps(dict(document), sort_keys=True), file=out, flush=True)


if __name__ == "__main__":
    sys.exit(main())
