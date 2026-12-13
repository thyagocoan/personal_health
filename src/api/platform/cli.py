"""Platform commands run inside a worker container (CONTAINER_PLATFORM.md 4.2 M6, 9.4; CONT-04).

Run through ``docker compose exec <worker> python -m api.platform.cli ...``. Commands written here
carry ``source = 'exec'``, the only source a ``migration.*`` kind accepts (M6): the web cannot
start them.

  run <kind> [--<param> <value> ...] [--no-wait] [--timeout-minutes N]
      Queue ``run_now`` for a kind of this container's worker and, unless ``--no-wait``, wait for
      the run to finish. Parameters are checked against the kind's in-code allowlist first (the
      worker checks them again). Example: ``run migration.sqlite_import --mode dry_run``.
  cancel <kind> | pause <kind> | resume <kind>
      Queue that command and wait for the worker's decision.
  status [--kind KIND] [--limit N]
      The latest runs: ids, kinds, states, exit codes and error codes.
  secret set <name>
      In the dashboard container only (4.10 L7, CONT-09): store an owner-entered key such as
      ``openrouter-job`` from ONE line on stdin, then check it with ``GET /api/v1/key``. A value
      on the command line is refused unread. Prints one result code per line and nothing else
      (``stored`` or a refusal, then ``verified``, ``unauthorised``, ``no_credit`` or
      ``unreachable``); it never echoes the value. Exit codes: 0 stored and verified, 2 stored
      but not verified, 3 refused, 4 the key volume is unavailable. Example:
      ``docker compose exec -T dashboard python -m api.platform.cli secret set openrouter-job``
  recovery reset --confirm "reset recovery key"
      In the health-worker container only (security review L-2): queue the exec-only
      ``recovery.revoke`` job and wait for it. It deletes the active and pending recovery public
      keys and every unread hand-off file, so ``/system`` offers a fresh first issuance; existing
      backup sets keep their envelopes, which open only with the key they were sealed to (see
      ``api.platform.recovery_admin``). Without the exact phrase it refuses
      (``confirmation_required``, exit 3) and queues nothing. ``run recovery.revoke`` is refused
      (``use_recovery_reset``).
  recovery status
      In the health-worker container only: ``state`` (active or none), ``pending``,
      ``issued_at`` and ``fingerprint_prefix`` (8 hex characters of the public-key fingerprint).
      Never key material.

The role is the container's (``PHI_WORKER_ROLE``, or ``--role``). Output is one JSON document of
codes, integers and times, never a value from data.

Exit codes: 0 accepted and, when waiting, the run succeeded; 2 partial or cancelled; 3 refused
(unknown kind, parameters, not allowed, command rejected or expired); 4 the database or the worker
is unavailable (no decision in time) or the run was unavailable or skipped; 1 the run failed
otherwise (``failed_internal``, ``interrupted``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from . import jobs, ops_store

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PARTIAL = 2
EXIT_REFUSED = 3
EXIT_UNAVAILABLE = 4

ROLE_ENV = "PHI_WORKER_ROLE"
#: Kinds that ``run`` refuses because a dedicated command (with its own checks) queues them.
OWN_COMMAND_KINDS = {"recovery.revoke": "use_recovery_reset"}
DECISION_TIMEOUT_SECONDS = 60
POLL_SECONDS = 1.0

STATE_EXIT = {
    "succeeded": EXIT_OK,
    "partial": EXIT_PARTIAL,
    "cancelled": EXIT_PARTIAL,
    "failed_config": EXIT_REFUSED,
    "unavailable": EXIT_UNAVAILABLE,
    "skipped_locked": EXIT_UNAVAILABLE,
    "failed_internal": EXIT_FAILED,
    "interrupted": EXIT_FAILED,
}


def _emit(out: Any, document: dict[str, Any]) -> None:
    print(json.dumps(document, sort_keys=True), file=out, flush=True)


def parse_params(spec: jobs.JobSpec, tokens: Sequence[str]) -> dict[str, int | str]:
    """``--name value`` pairs (dashes or underscores) checked against the in-code allowlist."""
    params: dict[str, Any] = {}
    items = list(tokens)
    if len(items) % 2:
        raise jobs.ParamsError("param_value_missing")
    for flag, raw in zip(items[0::2], items[1::2], strict=True):
        if not flag.startswith("--"):
            raise jobs.ParamsError("param_unknown")
        name = flag[2:].replace("-", "_")
        param = spec.params.get(name)
        if param is None or name in params:
            raise jobs.ParamsError("param_unknown")
        if isinstance(param, jobs.IntParam):
            if not raw.isascii() or not raw.isdigit() or len(raw) > 16:
                raise jobs.ParamsError("param_type")
            params[name] = int(raw)
        else:
            params[name] = raw
    return jobs.validate_params(spec, params)


def _wait(
    poll: Callable[[], dict[str, Any] | None],
    done: Callable[[dict[str, Any]], bool],
    *,
    timeout: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any] | None:
    deadline = clock() + timeout
    while True:
        current = poll()
        if current is not None and done(current):
            return current
        if clock() >= deadline:
            return None
        sleep(POLL_SECONDS)


def run(
    argv: Sequence[str] | None = None,
    *,
    registry: jobs.Registry | None = None,
    connect: Callable[[], Any] | None = None,
    out: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    environ: dict[str, str] | None = None,
    stdin: BinaryIO | None = None,
    secret_files: Any = None,
    key_checker: Any = None,
    record_secret: Callable[[Any], None] | None = None,
    recovery_dir: Path | None = None,
) -> int:
    out = out if out is not None else sys.stdout
    env = os.environ if environ is None else environ
    words = list(sys.argv[1:] if argv is None else argv)
    recovery_words = words[2:] if words[:1] == ["--role"] else words
    if recovery_words[:1] == ["recovery"]:
        role = words[1] if words[:1] == ["--role"] and len(words) > 1 else env.get(ROLE_ENV)
        return _recovery(
            recovery_words[1:], role=role, out=out, registry=registry, connect=connect,
            sleep=sleep, clock=clock, directory=recovery_dir,
        )  # fmt: skip
    if words[:1] == ["secret"]:
        # Handled before argparse, so a value typed on the command line is never parsed,
        # echoed in a usage message or kept (L7).
        return _secret(
            words[1:],
            out=out,
            stdin=stdin,
            files=secret_files,
            checker=key_checker,
            record=record_secret,
        )
    parser = argparse.ArgumentParser(prog="api.platform.cli")
    parser.add_argument("--role", choices=jobs.WORKERS, default=env.get(ROLE_ENV))
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("kind")
    run_parser.add_argument("--no-wait", action="store_true")
    run_parser.add_argument("--timeout-minutes", type=int, default=None)
    for action in ("cancel", "pause", "resume"):
        commands.add_parser(action).add_argument("kind")
    status = commands.add_parser("status")
    status.add_argument("--kind")
    status.add_argument("--limit", type=int, default=10)
    args, extra = parser.parse_known_args(argv)
    if args.command != "run" and extra:
        _emit(out, {"command": args.command, "outcome": "refused", "code": "usage"})
        return EXIT_REFUSED
    if args.role not in jobs.WORKERS:
        _emit(out, {"command": args.command, "outcome": "refused", "code": "role_unknown"})
        return EXIT_REFUSED
    registry = registry or jobs.load_registry()
    if connect is None:
        target = ops_store.OpsTarget.container(ops_store.WORKER_ROLES[args.role])

        def connect() -> Any:
            return ops_store.connect(target, "phi-platform-cli")

    import psycopg

    try:
        with connect() as conn:
            if args.command == "status":
                return _status(conn, registry, args, out)
            return _command(conn, registry, args, extra, out, sleep=sleep, clock=clock)
    except (psycopg.Error, ops_store.OpsStoreError, OSError) as exc:
        _emit(out, {"command": args.command, "outcome": "unavailable",
                    "sqlstate": ops_store.sqlstate(exc) or "none"})
        return EXIT_UNAVAILABLE


def _command(conn: Any, registry: jobs.Registry, args: Any, extra: Sequence[str], out: Any, *,
             sleep: Callable[[float], None], clock: Callable[[], float],
             label: str | None = None) -> int:
    spec = registry.get(args.kind)
    base = {"command": label or args.command, "kind": args.kind}
    if spec is None or spec.worker != args.role:
        _emit(out, {**base, "outcome": "refused", "code": "unknown_kind"})
        return EXIT_REFUSED
    if label is None and args.kind in OWN_COMMAND_KINDS:
        # Only its own command, with the typed confirmation, queues it (L-2).
        _emit(out, {**base, "outcome": "refused", "code": OWN_COMMAND_KINDS[args.kind]})
        return EXIT_REFUSED
    action = "run_now" if args.command == "run" else args.command
    try:
        params = parse_params(spec, extra) if action == "run_now" else {}
        command_id = ops_store.queue_job_command(conn, registry, spec.kind, action, params,
                                                 source="exec")
    except jobs.ParamsError as exc:
        _emit(out, {**base, "outcome": "refused", "code": exc.code})
        return EXIT_REFUSED
    except ops_store.OpsStoreError as exc:
        _emit(out, {**base, "outcome": "refused", "code": exc.code})
        return EXIT_REFUSED
    decided = _wait(lambda: ops_store.job_command(conn, command_id),
                    lambda c: c["outcome"] is not None and (c["run_id"] is not None
                                                            or c["outcome"] != "accepted"
                                                            or action != "run_now"
                                                            or c["outcome_code"] == "queued"),
                    timeout=DECISION_TIMEOUT_SECONDS, sleep=sleep, clock=clock)
    if decided is None:
        _emit(out, {**base, "command_id": command_id, "outcome": "no_decision"})
        return EXIT_UNAVAILABLE
    result = {**base, "command_id": command_id, "outcome": decided["outcome"],
              "code": decided["outcome_code"], "run_id": decided["run_id"]}
    if decided["outcome"] != "accepted":
        _emit(out, result)
        return EXIT_REFUSED
    if action != "run_now" or args.no_wait:
        _emit(out, result)
        return EXIT_OK
    minutes = args.timeout_minutes or spec.max_minutes + 5
    finished = _wait(lambda: _run_of(conn, command_id),
                     lambda r: r.get("finished_at") is not None,
                     timeout=minutes * 60, sleep=sleep, clock=clock)
    if finished is None:
        _emit(out, {**result, "state": "waiting"})
        return EXIT_UNAVAILABLE
    _emit(out, {**result, "run_id": finished["id"], "state": finished["state"],
                "exit_code": finished["exit_code"], "error_codes": finished["error_codes"]})
    return STATE_EXIT.get(finished["state"], EXIT_FAILED)


def _run_of(conn: Any, command_id: int) -> dict[str, Any] | None:
    command = ops_store.job_command(conn, command_id)
    if command is None or command["run_id"] is None:
        return None
    return ops_store.run_detail(conn, command["run_id"], log_limit=1)


def _status(conn: Any, registry: jobs.Registry, args: Any, out: Any) -> int:
    kinds = [args.kind] if args.kind else sorted(
        spec.kind for spec in registry.for_worker(args.role))
    runs = []
    for kind in kinds:
        runs.extend(ops_store.job_runs(conn, kind, limit=max(1, min(args.limit, 50))))
    runs.sort(key=lambda r: (r["started_at"], r["id"]), reverse=True)
    keep = ("id", "kind", "trigger", "state", "started_at", "finished_at", "exit_code",
            "error_codes")
    _emit(out, {"command": "status", "runs": [{k: r[k] for k in keep} for r in runs]})
    return EXIT_OK


def _recovery(
    words: Sequence[str],
    *,
    role: str | None,
    out: Any,
    registry: jobs.Registry | None,
    connect: Callable[[], Any] | None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    directory: Path | None,
) -> int:
    """``recovery status`` and ``recovery reset --confirm "reset recovery key"`` (L-2)."""
    from . import recovery_admin

    if list(words) == ["status"]:
        return recovery_admin.cli_status(out, directory)
    if words[:1] != ["reset"]:
        _emit(out, {"command": "recovery", "outcome": "refused", "code": "usage"})
        return EXIT_REFUSED
    label = "recovery reset"
    refusal = recovery_admin.parse_reset(words[1:])
    if refusal is not None:
        # Nothing is queued and the typed text is not echoed.
        _emit(out, {"command": label, "outcome": "refused", "code": refusal})
        return EXIT_REFUSED
    if role != "health":
        _emit(out, {"command": label, "outcome": "refused", "code": "health_worker_only"})
        return EXIT_REFUSED
    registry = registry or jobs.load_registry()
    if connect is None:
        target = ops_store.OpsTarget.container(ops_store.WORKER_ROLES[role])

        def connect() -> Any:
            return ops_store.connect(target, "phi-platform-cli")

    import psycopg

    args = argparse.Namespace(
        command="run", kind=recovery_admin.KIND, role=role, no_wait=False, timeout_minutes=None
    )
    extra = ("--confirm", recovery_admin.CONFIRM_VALUE)
    try:
        with connect() as conn:
            return _command(conn, registry, args, extra, out, sleep=sleep, clock=clock, label=label)
    except (psycopg.Error, ops_store.OpsStoreError, OSError) as exc:
        code = ops_store.sqlstate(exc) or "none"
        _emit(out, {"command": label, "outcome": "unavailable", "sqlstate": code})
        return EXIT_UNAVAILABLE


def _record_secret_set(spec: Any) -> None:
    """``ops.secret_status.set_at`` for a key the CLI stored (names and dates only, 5.3)."""
    target = ops_store.OpsTarget.container(ops_store.DASHBOARD_ROLE)
    with ops_store.connect(target, "phi-platform-cli") as conn:
        conn.execute(
            "INSERT INTO ops.secret_status (name, set_at) VALUES (%s, %s) ON CONFLICT (name) "
            "DO UPDATE SET set_at = EXCLUDED.set_at, verified_at = NULL, verify_code = NULL, "
            "limit_remaining_usd = NULL",
            (spec.name, datetime.now(UTC)),
        )


def _secret(
    words: Sequence[str],
    *,
    out: Any,
    stdin: BinaryIO | None,
    files: Any,
    checker: Any,
    record: Callable[[Any], None] | None,
) -> int:
    from . import secrets_api

    if words[:1] != ["set"]:
        print("usage", file=out, flush=True)
        return EXIT_REFUSED
    return secrets_api.cli_secret_set(
        words[1:],
        stdin=stdin,
        out=out,
        files=files,
        checker=checker,
        record=_record_secret_set if record is None else record,
    )


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
