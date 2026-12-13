"""Exec-only recovery-key reset and status (security review L-2, CONT-18-FIX-A).

``recovery reset`` refuses without the typed confirmation and queues nothing; the job clears the
active and pending public keys and the hand-off files, writes one audit log line and leaves the
backup sets alone; ``recovery status`` never prints key material. Synthetic keys only.
"""

from __future__ import annotations

import io
import json
import secrets
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path

import pytest

from api.platform import backup_jobs as bj
from api.platform import cli, jobs, ops_store, recovery_admin

T0 = datetime(2026, 12, 6, 13, 0, tzinfo=UTC)


class FakeControl:
    def __init__(self) -> None:
        self.acks: dict[tuple[str, str], str] = {}
        self.rejected: list[tuple[tuple[str, ...], str]] = []
        self.pending = 0
        self.reject_error: Exception | None = None

    def reject_pending(self, kinds, code):
        if self.reject_error is not None:
            raise self.reject_error
        self.rejected.append((tuple(kinds), code))
        found, self.pending = self.pending, 0
        return found

    def ack(self, channel, file_id, code):
        if (channel, file_id) in self.acks:
            return False
        self.acks[(channel, file_id)] = code
        return True

    def acknowledged(self, channel):
        return {f for (c, f) in self.acks if c == channel}


def runtime(tmp_path: Path) -> tuple[bj.Runtime, list]:
    folders = {}
    for name in ("core", "receiver", "dashboard", "recovery", "handoff", "keyin", "ledger", "b"):
        folders[name] = tmp_path / name
        folders[name].mkdir(exist_ok=True)
    layout = bj.Layout(
        core=folders["core"], receiver=folders["receiver"], dashboard=folders["dashboard"],
        recovery=folders["recovery"], handoff=folders["handoff"], keyin=folders["keyin"],
        ledger_dir=folders["ledger"], backups=folders["b"], worker_uid=None, dashboard_uid=None,
    )  # fmt: skip
    logged: list = []
    rt = bj.Runtime(
        layout=layout,
        stores={},
        control=FakeControl(),
        clock=lambda: T0,
        log=lambda code, counts=None, level="info": logged.append((code, counts, level)),
    )
    return rt, logged


def confirmed_key(rt: bj.Runtime) -> str:
    """Issue and confirm a synthetic key the way the web flow does; returns its text."""
    bj.issue_recovery_key(rt, handoff_id="a" * 32)
    text = bj.parse_handoff(
        bj.consume_oneshot(
            rt.layout.handoff, "a" * 32, "handoff_reveal", expected_uid=None, ack=rt.control.ack
        )
    )
    bj.write_oneshot(rt.layout.keyin, "b" * 32, bj.keyin_content("keyin_confirm", text))
    assert bj.confirm_recovery_key(rt, file_id="b" * 32)["replaced"] is False
    return text


# --------------------------------------------------------------------------- spec


def test_the_reset_kind_is_exec_only_and_serialised_with_the_recovery_jobs():
    registry = jobs.load_registry()
    spec = registry.get(recovery_admin.KIND)
    assert spec is not None and spec.web_allowed is False
    assert (spec.worker, spec.exclusive_group) == ("health", bj.STORAGE_GROUP)
    assert registry.get("recovery.issue").exclusive_group == spec.exclusive_group
    # The dashboard treats kinds whose name part starts with "reset" as store resets and
    # appends to the Ask me deletion ledger first (C13): this kind must never look like one.
    assert not spec.kind.split(".", 1)[1].startswith("reset")
    assert spec.secret_names == () and spec.db_roles == ()
    assert jobs.build_argv(spec, {"confirm": recovery_admin.CONFIRM_VALUE})[2:] == [
        "api.platform.recovery_admin", "revoke", "--confirm", "reset-recovery-key",
    ]  # fmt: skip
    with pytest.raises(jobs.ParamsError):
        jobs.validate_params(spec, {"confirm": "yes"})
    # The web path is refused in code before any database call (the row policy and trigger
    # repeat it; see tests/integration/platform/test_recovery_reset.py).
    with pytest.raises(ops_store.NotAllowed) as refused:
        ops_store.queue_job_command(
            None, registry, recovery_admin.KIND, "run_now",
            {"confirm": recovery_admin.CONFIRM_VALUE}, source="web",
        )  # fmt: skip
    assert refused.value.code == "web_not_allowed"


# --------------------------------------------------------------------------- the job


def test_reset_clears_active_pending_and_hand_off_state_and_logs_an_audit_line(tmp_path):
    rt, logged = runtime(tmp_path)
    confirmed_key(rt)
    keys = bj.RecoveryKeys(rt.layout.recovery)
    # A second reveal in flight: a pending key and an unread hand-off file.
    (rt.layout.recovery / bj.PENDING_FILE).write_bytes(
        (rt.layout.recovery / bj.ACTIVE_FILE).read_bytes()
    )
    bj.write_oneshot(rt.layout.handoff, "c" * 32, bj.handoff_content(
        bj.encode_recovery_key(secrets.token_bytes(32))))  # fmt: skip
    (rt.layout.recovery / bj.RESTORE_STATE_FILE).write_text("{}\n")
    backup = rt.layout.backups / "synthetic-set.keys.enc"
    backup.write_bytes(b"sealed to the old key")
    assert keys.read("active") is not None and keys.read("pending") is not None
    rt.control.pending = 2  # an undecided recovery.issue and recovery.confirm

    counts = recovery_admin.revoke(rt)

    # Two hand-off files: the acknowledged first reveal the sweep has not deleted yet, and the
    # unread one.
    assert counts == {
        "active_removed": 1, "pending_removed": 1, "handoff_removed": 2, "commands_cancelled": 2,
    }  # fmt: skip
    assert rt.control.rejected == [(("recovery.issue", "recovery.confirm"), "recovery_reset")]
    assert keys.reset_marked()
    assert keys.read("active") is None and keys.read("pending") is None
    assert bj.list_oneshots(rt.layout.handoff) == []
    assert [line for line in logged if line[0] == "recovery_key_reset"] == [
        ("recovery_key_reset", counts, "warn")
    ]
    # Backups and the restore state are not touched.
    assert backup.read_bytes() == b"sealed to the old key"
    assert (rt.layout.recovery / bj.RESTORE_STATE_FILE).exists()
    # Idempotent, and a fresh first issuance needs no current key afterwards.
    assert recovery_admin.revoke(rt) == {
        "active_removed": 0, "pending_removed": 0, "handoff_removed": 0, "commands_cancelled": 0,
    }  # fmt: skip
    bj.issue_recovery_key(rt, handoff_id="d" * 32)
    assert keys.read("pending") is not None


def test_reset_without_the_volumes_refuses(tmp_path):
    rt, logged = runtime(tmp_path)
    rt.layout.handoff.rmdir()
    with pytest.raises(bj.BackupJobError) as refused:
        recovery_admin.revoke(rt)
    assert refused.value.code == "recovery_volume_missing"
    assert logged == [] and rt.control.rejected == []


@pytest.mark.parametrize("broken", ["error", "no_control"])
def test_reset_changes_nothing_when_pending_commands_cannot_be_cancelled(tmp_path, broken):
    """FIX-D 3: the undecided issue/confirm commands are rejected first, or nothing happens."""
    rt, logged = runtime(tmp_path)
    confirmed_key(rt)
    bj.write_oneshot(rt.layout.handoff, "c" * 32, bj.handoff_content(
        bj.encode_recovery_key(secrets.token_bytes(32))))  # fmt: skip
    if broken == "error":
        rt.control.reject_error = OSError("ops down")
    else:
        rt.control = None
    with pytest.raises(bj.BackupJobError) as refused:
        recovery_admin.revoke(rt)
    assert (refused.value.code, refused.value.exit_code) == ("ops_unavailable", 4)
    keys = bj.RecoveryKeys(rt.layout.recovery)
    assert keys.read("active") is not None and not keys.reset_marked()
    assert len(bj.list_oneshots(rt.layout.handoff)) == 2
    assert [line for line in logged if line[0] == "recovery_key_reset"] == []


def test_the_first_key_confirmed_after_a_reset_takes_a_backup_set(tmp_path, monkeypatch):
    """FIX-D 2: none -> active after a reset is treated like a rotation."""
    rt, logged = runtime(tmp_path)
    taken: list[str] = []
    monkeypatch.setattr(bj, "take_backup_set", lambda rt, kind: taken.append(kind) or "set-1")
    confirmed_key(rt)  # the very first key: no set (no reset happened)
    assert taken == []
    recovery_admin.revoke(rt)
    keys = bj.RecoveryKeys(rt.layout.recovery)
    assert keys.reset_marked()

    bj.issue_recovery_key(rt, handoff_id="d" * 32)
    text = bj.parse_handoff(bj.consume_oneshot(
        rt.layout.handoff, "d" * 32, "handoff_reveal", expected_uid=None, ack=rt.control.ack))  # fmt: skip
    bj.write_oneshot(rt.layout.keyin, "e" * 32, bj.keyin_content("keyin_confirm", text))
    result = bj.confirm_recovery_key(rt, file_id="e" * 32)

    assert result == {"replaced": False, "after_reset": True, "codes": [], "set": "set-1"}
    assert taken == ["manual"] and not keys.reset_marked()
    assert ("recovery_key_after_reset", None, "info") in logged
    # The mark is gone: a later rotation is a rotation, and nothing else takes a set.
    assert keys.read("active") is not None


def test_a_failed_backup_after_a_reset_keeps_the_key_and_reports_the_code(tmp_path, monkeypatch):
    rt, _logged = runtime(tmp_path)

    def refuse(rt, kind):
        raise bj.BackupJobError("backup_space")

    confirmed_key(rt)
    recovery_admin.revoke(rt)
    monkeypatch.setattr(bj, "take_backup_set", refuse)
    bj.issue_recovery_key(rt, handoff_id="d" * 32)
    text = bj.parse_handoff(bj.consume_oneshot(
        rt.layout.handoff, "d" * 32, "handoff_reveal", expected_uid=None, ack=rt.control.ack))  # fmt: skip
    bj.write_oneshot(rt.layout.keyin, "e" * 32, bj.keyin_content("keyin_confirm", text))
    result = bj.confirm_recovery_key(rt, file_id="e" * 32)
    assert result["codes"] == ["backup_space"] and result["after_reset"] is True
    keys = bj.RecoveryKeys(rt.layout.recovery)
    assert keys.read("active") is not None and not keys.reset_marked()


@pytest.mark.parametrize("argv", [["revoke"], ["revoke", "--confirm", "reset recovery key"]])
def test_the_job_child_refuses_without_the_confirmation_value(tmp_path, argv):
    rt, logged = runtime(tmp_path)
    confirmed_key(rt)
    out = io.StringIO()
    with redirect_stdout(out):
        code = recovery_admin.main(argv, runtime=rt)
    assert code == 3
    assert json.loads(out.getvalue()) == {
        "command": "revoke", "exit_code": 3, "error_codes": ["confirmation_required"],
    }  # fmt: skip
    assert bj.RecoveryKeys(rt.layout.recovery).read("active") is not None
    assert [line for line in logged if line[0] == "recovery_key_reset"] == []


def test_the_job_child_resets_with_the_confirmation_value(tmp_path):
    rt, _logged = runtime(tmp_path)
    confirmed_key(rt)
    out = io.StringIO()
    with redirect_stdout(out):
        code = recovery_admin.main(["revoke", "--confirm", "reset-recovery-key"], runtime=rt)
    assert (code, json.loads(out.getvalue())["error_codes"]) == (0, [])
    assert bj.RecoveryKeys(rt.layout.recovery).read("active") is None


# --------------------------------------------------------------------------- CLI


class NoConnect:
    def __call__(self):  # pragma: no cover - reaching it is the failure
        raise AssertionError("nothing may be queued")


@pytest.mark.parametrize(
    "words",
    [
        ["recovery", "reset"],
        ["recovery", "reset", "--confirm"],
        ["recovery", "reset", "--confirm", "reset"],
        ["recovery", "reset", "--confirm", "Reset Recovery Key"],
        ["recovery", "reset", "--confirm", "reset recovery key", "--now"],
        ["recovery", "reset", "--confirm", "reset", "recovery", "key"],
    ],
)
def test_cli_reset_refuses_without_the_exact_confirmation_and_queues_nothing(words):
    out = io.StringIO()
    code = cli.run(words, out=out, environ={"PHI_WORKER_ROLE": "health"}, connect=NoConnect())
    assert code == cli.EXIT_REFUSED
    document = json.loads(out.getvalue())
    assert document == {
        "command": "recovery reset", "outcome": "refused", "code": "confirmation_required",
    }  # fmt: skip


def test_cli_reset_runs_only_in_the_health_worker():
    out = io.StringIO()
    words = ["recovery", "reset", "--confirm", "reset recovery key"]
    code = cli.run(words, out=out, environ={"PHI_WORKER_ROLE": "research"}, connect=NoConnect())
    assert code == cli.EXIT_REFUSED
    assert json.loads(out.getvalue())["code"] == "health_worker_only"
    out = io.StringIO()
    assert cli.run(words, out=out, environ={}, connect=NoConnect()) == cli.EXIT_REFUSED
    assert json.loads(out.getvalue())["code"] == "health_worker_only"


def test_cli_run_refuses_the_reset_kind_so_the_confirmation_cannot_be_skipped():
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):  # pragma: no cover - reaching it is the failure
            raise AssertionError("nothing may be queued")

    out = io.StringIO()
    code = cli.run(
        ["--role", "health", "run", "recovery.revoke", "--confirm", "reset-recovery-key"],
        out=out, environ={}, connect=Conn,
    )  # fmt: skip
    assert code == cli.EXIT_REFUSED
    assert json.loads(out.getvalue())["code"] == "use_recovery_reset"


def test_cli_status_shows_times_and_a_fingerprint_prefix_but_no_secret(tmp_path):
    rt, _ = runtime(tmp_path)
    out = io.StringIO()
    code = cli.run(["recovery", "status"], out=out, environ={}, recovery_dir=rt.layout.recovery)
    assert code == 0
    assert json.loads(out.getvalue()) == {
        "command": "recovery status", "state": "none", "issued_at": None,
        "fingerprint_prefix": None, "pending": False,
    }  # fmt: skip

    text = confirmed_key(rt)
    active = bj.RecoveryKeys(rt.layout.recovery).read("active")
    out = io.StringIO()
    code = cli.run(
        ["--role", "health", "recovery", "status"], out=out, environ={},
        recovery_dir=rt.layout.recovery,
    )  # fmt: skip
    printed = out.getvalue()
    document = json.loads(printed)
    assert code == 0
    assert document == {
        "command": "recovery status", "state": "active", "issued_at": T0.isoformat(),
        "fingerprint_prefix": active.fingerprint[:8], "pending": False,
    }  # fmt: skip
    raw = bj.decode_recovery_key(text)
    for secret in (text, text.replace("-", ""), raw.hex(), active.public.hex(), active.fingerprint):
        assert secret not in printed
    import base64

    assert base64.b64encode(active.public).decode() not in printed
    assert base64.b64encode(raw).decode() not in printed


def test_cli_status_outside_the_health_worker_exits_4(tmp_path):
    out = io.StringIO()
    code = cli.run(["recovery", "status"], out=out, environ={}, recovery_dir=tmp_path / "none")
    assert code == cli.EXIT_UNAVAILABLE
    assert json.loads(out.getvalue())["code"] == "recovery_volume_missing"


def test_cli_recovery_without_a_known_subcommand_is_usage():
    out = io.StringIO()
    assert cli.run(["recovery", "rotate"], out=out, environ={}) == cli.EXIT_REFUSED
    assert json.loads(out.getvalue())["code"] == "usage"
