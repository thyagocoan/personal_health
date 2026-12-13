"""CONT-17: the 9.4 cutover runbook rehearsed end to end on synthetic data (CONTAINER_PLATFORM.md 14).

Opt-in and slow: it builds the platform images, starts a throwaway Compose project and moves a
synthetic legacy profile of ``PHI_REHEARSAL_SAMPLES`` Apple samples (default two million, the
design's scale) into it. Run it only on request, with Docker Desktop running::

    $env:PHI_TEST_COMPOSE = "1"
    uv run --locked pytest -q -s tests/integration/platform/test_migration_rehearsal.py

Without ``PHI_TEST_COMPOSE=1`` it is skipped (``pyproject`` collects only ``tests/unit`` anyway).

What it does, in the runbook's order (9.4 step numbers in brackets):

* builds a legacy profile with ``tests/fixtures/legacy_profile/generate.py`` in a new temporary
  folder outside the checkout, and records the SHA-256 of every file;
* builds ``phi-core``, ``phi-web`` and ``phi-ocr`` under the rehearsal revision
  :data:`REVISION` **before** the downtime starts (the runbook builds before step 4);
* **downtime starts** [6]: ``up -d --wait postgres qdrant pg-drill init health-worker dashboard``
  with ``compose.platform.migrate.yaml`` and ``compose.platform.test.yaml``; checks ``init``
  exited 0 and only the dashboard publishes a port;
* issues and confirms a recovery key through ``/v1/system`` on the rehearsal dashboard, as the
  owner does on ``/system`` (without it the backup and drill of step 11 end ``partial``);
* [7] ``migration.legacy_backup``; [8] the dry run; [9] apply, first interrupted by a cancel
  (injected failure), then resumed; a second dry run must refuse ``target_not_empty``;
* [10] ``migration.verify`` (every ``digest_matches`` equal to ``digest_total``), then the L7 key
  copy with a **synthetic** key through stdin into ``secret set openrouter-lab-key``, with the
  egress proxy stopped so nothing leaves the PC (expected ``stored`` then ``unreachable``);
* [11] ``backup.manual`` and ``backup.restore_drill``;
* **downtime ends** [12]: ``up -d --wait`` without the migrate overlay; the
  ``migration-scratch`` volume is removed; only the dashboard and the relay publish;
* [13] one synthetic upload over TLS through the relay is stored, and the same upload again
  stores nothing; [15] the legacy profile's hashes are unchanged;
* rollback [9.5]: ``stop`` the project, then the host-mode SQLite store opens the untouched
  legacy profile and answers ``status`` exactly as before the rehearsal. (The host-mode HTTP
  app is not started: its research runtime could read the owner's research home.)

Downtime is reported twice: as measured, and "clean" without the injected interruption, the
refusal check and the key-copy check, which a real cutover does not run.

Every host port is ephemeral (never 3110, 8743 or 8745); the network prefix is ``10.250.31``
(``PHI_REHEARSAL_NET_PREFIX`` to change it); the process environment's ``PHI_*`` and
``COMPOSE_*`` variables are dropped so nothing of the owner's shell reaches Compose; the
checkout ``.env`` is never loaded (``--env-file`` replaces it). ``down -v`` removes the project,
its volumes and networks in ``finally``; the images are removed unless
``PHI_REHEARSAL_KEEP_IMAGES=1``; the temporary folder unless ``PHI_REHEARSAL_KEEP=1``.
``PHI_REHEARSAL_PG_SETTING`` (for example ``max_locks_per_transaction=1024``) rehearses one extra
PostgreSQL server setting through a temporary Compose file, without editing the committed ones.
A JSON report of the measurements is written to ``%TEMP%\\phi-cont17-rehearsal-report.json``.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Self
from zoneinfo import ZoneInfo

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("PHI_TEST_COMPOSE") != "1",
    reason="migration rehearsal: set PHI_TEST_COMPOSE=1 (needs Docker, takes long)",
)

CHECKOUT = Path(__file__).resolve().parents[3]
FIXTURE = CHECKOUT / "tests" / "fixtures" / "legacy_profile"
#: Hex, as ``ops.job_run.image_revision`` requires, and never a real commit's short hash.
REVISION = "c017c017c017"
OWNER_PORTS = frozenset({3110, 8743, 8745})
NET_PREFIX = os.environ.get("PHI_REHEARSAL_NET_PREFIX", "10.250.31")
ZONE = "Australia/Sydney"
SYNTHETIC_KEY = "sk-or-v1-" + "rehearsal0" * 4
INTERRUPT_AFTER_SECONDS = float(os.environ.get("PHI_REHEARSAL_INTERRUPT_AFTER", "20"))
#: A PostgreSQL server setting to rehearse (for example ``max_locks_per_transaction=1024``).
PG_SETTING = os.environ.get("PHI_REHEARSAL_PG_SETTING", "")
REPORT = Path(tempfile.gettempdir()) / "phi-cont17-rehearsal-report.json"
COMPOSE_FILES = ("compose.platform.yaml", "compose.platform.test.yaml")
MIGRATE_FILE = "compose.platform.migrate.yaml"
STEP6_SERVICES = ("postgres", "qdrant", "pg-drill", "init", "health-worker", "dashboard")
LONG = 4 * 3600


def _samples() -> int:
    if str(FIXTURE) not in sys.path:
        sys.path.insert(0, str(FIXTURE))
    import generate

    return int(os.environ.get("PHI_REHEARSAL_SAMPLES", generate.DESIGN_SAMPLES))


def free_port() -> int:
    while True:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in OWNER_PORTS:
            return port


def clean_environment() -> dict[str, str]:
    """The process environment without anything that could steer Compose to real data."""
    return {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("PHI_", "COMPOSE_")) and name.upper() != "APT_REFRESH"
    }


class Timeline:
    def __init__(self) -> None:
        self.steps: dict[str, float] = {}

    @contextlib.contextmanager
    def step(self, name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.steps[name] = round(time.perf_counter() - started, 1)


class MemorySampler:
    """Peak memory of a few containers, sampled with ``docker stats`` every few seconds."""

    UNITS: ClassVar[dict[str, int]] = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}

    def __init__(self, containers: dict[str, str]) -> None:
        self.containers = containers
        self.peaks = dict.fromkeys(containers, 0)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(5):
            ids = list(self.containers.values())
            done = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.ID}} {{.MemUsage}}", *ids],
                capture_output=True, text=True, check=False, timeout=60,
            )  # fmt: skip
            for line in done.stdout.splitlines():
                match = re.match(r"(\w+) ([\d.]+)(B|KiB|MiB|GiB)", line)
                if not match:
                    continue
                for name, ident in self.containers.items():
                    if ident.startswith(match.group(1)):
                        used = int(float(match.group(2)) * self.UNITS[match.group(3)])
                        self.peaks[name] = max(self.peaks[name], used)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=90)


class Stack:
    """One throwaway Compose project of the platform with the test (and migrate) overlay."""

    def __init__(self, project: str, env_file: Path) -> None:
        self.project = project
        self.env_file = env_file
        self.environment = clean_environment()
        #: Extra files after the overlays (the PostgreSQL setting under trial, if any).
        self.extra: list[Path] = []

    def compose(self, *args: str, migrate: bool = True, timeout: float = 1800, check: bool = True,
                stdin: str | None = None) -> subprocess.CompletedProcess:  # fmt: skip
        files = [*COMPOSE_FILES[:1], *([MIGRATE_FILE] if migrate else []), *COMPOSE_FILES[1:]]
        command = ["docker", "compose", "-p", self.project, "--env-file", str(self.env_file)]
        for name in [*files, *map(str, self.extra)]:
            command += ["-f", name]
        done = subprocess.run(
            [*command, *args], cwd=CHECKOUT, env=self.environment, capture_output=True,
            text=True, timeout=timeout, check=False, input=stdin,
        )  # fmt: skip
        if check and done.returncode != 0:
            raise AssertionError(
                f"compose {' '.join(args[:3])} exited {done.returncode}: {done.stderr[-2000:]}"
            )
        return done

    def cli(self, *args: str, service: str = "health-worker", migrate: bool = True,
            stdin: str | None = None) -> tuple[int, list[dict]]:  # fmt: skip
        done = self.compose(
            "exec", "-T", service, "python", "-m", "api.platform.cli", *args,
            migrate=migrate, timeout=LONG, check=False, stdin=stdin,
        )  # fmt: skip
        documents = []
        for line in done.stdout.splitlines():
            with contextlib.suppress(ValueError):
                documents.append(json.loads(line))
        return done.returncode, documents

    def trial_postgres_setting(self, setting: str, folder: Path) -> None:
        """Append ``-c <setting>`` to the PostgreSQL command, through one extra file.

        For rehearsing a proposed server setting (``PHI_REHEARSAL_PG_SETTING``) without editing
        the committed Compose files. Compose replaces ``command`` lists from later files.
        """
        rendered = json.loads(self.compose("config", "--format", "json").stdout)
        command = [*rendered["services"]["postgres"]["command"], "-c", setting]
        override = folder / "postgres-setting.yaml"
        override.write_text(json.dumps({"services": {"postgres": {"command": command}}}))
        self.extra.append(override)

    def ps(self, *, migrate: bool = True, all_: bool = False) -> list[dict]:
        args = ["ps", "--format", "json", *(["-a"] if all_ else [])]
        out = self.compose(*args, migrate=migrate).stdout.strip()
        if out.startswith("["):
            return json.loads(out)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def published(self, *, migrate: bool = True) -> set[tuple[str, str, int]]:
        found = set()
        for row in self.ps(migrate=migrate):
            for publisher in row.get("Publishers") or []:
                if publisher.get("PublishedPort"):
                    found.add((row["Service"], publisher["URL"], publisher["PublishedPort"]))
        return found

    def container_id(self, service: str) -> str:
        return self.compose("ps", "-q", service).stdout.strip()


class Owner:
    """The ``/v1/system`` calls the owner's browser makes, on the rehearsal dashboard."""

    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {
            "Origin": f"http://127.0.0.1:{self.port}",
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/json",
        }
        try:
            raw = None if body is None else json.dumps(body).encode()
            connection.request(method, path, body=raw, headers=headers)
            response = connection.getresponse()
            data = response.read()
        finally:
            connection.close()
        try:
            return response.status, json.loads(data or b"{}")
        except ValueError:
            return response.status, {}


def run_ok(stack: Stack, timeline: Timeline, name: str, *args: str, expect: int = 0) -> dict:
    with timeline.step(name):
        code, documents = stack.cli(*args)
    assert documents, f"{name}: no JSON from the CLI (exit {code})"
    result = documents[-1]
    assert code == expect, f"{name}: exit {code}, {result}"
    return {"exit": code, "state": result.get("state"), "error_codes": result.get("error_codes")}


def wait_run(stack: Stack, kind: str, *, after_id: int = 0, timeout: float = LONG) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, documents = stack.cli("status", "--kind", kind, "--limit", "1")
        runs = (documents[-1] if documents else {}).get("runs") or []
        if runs and runs[0]["id"] > after_id and runs[0]["finished_at"] is not None:
            return runs[0]
        time.sleep(5)
    raise AssertionError(f"{kind}: no finished run in time")


def issue_recovery_key(stack: Stack, owner: Owner) -> None:
    status, _ = owner.request("POST", "/v1/system/setup/recovery-key/reveal", {})
    assert status in (200, 202), status
    deadline = time.monotonic() + 300
    key = None
    while time.monotonic() < deadline:
        status, body = owner.request("POST", "/v1/system/setup/recovery-key/handoff", {})
        if status == 200:
            key = body["recovery_key"]
            break
        assert status == 404, (status, body.get("code"))
        time.sleep(2)
    assert key, "the recovery key hand-off never became ready"
    status, _ = owner.request("POST", "/v1/system/setup/recovery-key/confirm", {"key": key})
    del key
    assert status in (200, 202), status
    run = wait_run(stack, "recovery.confirm", timeout=600)
    assert run["state"] == "succeeded", run


def upload(port: int, ca_der: bytes, token: str, body: bytes) -> dict:
    context = ssl.create_default_context(cadata=ca_der)
    connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=120, context=context)
    try:
        connection.request(
            "POST",
            "/v1/imports/apple-health-auto-export",
            body=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        data = response.read()
    finally:
        connection.close()
    assert response.status == 200, response.status
    return json.loads(data)


def host_status(profile: Path, copy: Path) -> str:
    """Host mode's read of the legacy profile (on a copy, so the profile stays untouched)."""
    from api.sync_store import SyncStore

    if copy.exists():
        shutil.rmtree(copy)
    shutil.copytree(profile, copy)
    try:
        status = SyncStore(copy).status(ZoneInfo(ZONE), datetime.now(ZoneInfo(ZONE)).date())
        return json.dumps(status, sort_keys=True, default=str)
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def leftovers(project: str) -> list[str]:
    found = []
    for kind in ("container", "volume", "network"):
        listing = ["docker", kind, "ls"] + (["-a"] if kind == "container" else [])
        done = subprocess.run(
            [*listing, "-q", "--filter", f"label=com.docker.compose.project={project}"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        found += [f"{kind}:{line}" for line in done.stdout.split()]
    return found


def write_env(path: Path, workspace: Path, dash_port: int, relay_port: int) -> None:
    posix = workspace.as_posix()
    values = {
        "PHI_REV": REVISION,
        "PHI_CHECKOUT": CHECKOUT.as_posix(),
        "PHI_TZ": ZONE,
        "PHI_DATA_CLASS": "test",
        "PHI_RECEIVER_IP": "127.0.0.1",
        "PHI_BACKUP_ROOT": f"{posix}/backups",
        "PHI_NET_PREFIX": NET_PREFIX,
        "PHI_TEST_DASHBOARD_PORT": str(dash_port),
        "PHI_TEST_RECEIVER_PORT": str(relay_port),
        "PHI_OCR_ENGINE": "none",
        "PHI_LEGACY_PROFILE": f"{posix}/legacy-profile",
        "PHI_LEGACY_RESEARCH_HOME": f"{posix}/legacy-research-home",
    }
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")


def test_cutover_runbook_rehearsal_at_scale():
    if str(FIXTURE) not in sys.path:
        sys.path.insert(0, str(FIXTURE))
    import generate

    samples = _samples()
    workspace = Path(tempfile.mkdtemp(prefix="phi-cont17-"))
    project = f"phi-cont17-{secrets.token_hex(3)}"
    dash_port, relay_port = free_port(), free_port()
    assert {dash_port, relay_port}.isdisjoint(OWNER_PORTS)
    env_file = workspace / "rehearsal.env"
    stack = Stack(project, env_file)
    timeline = Timeline()
    report: dict = {"project": project, "revision": REVISION, "samples_requested": samples}
    try:
        # ---------------------------------------------------------------- before downtime
        with timeline.step("generate_profile"):
            out = workspace / "generated"
            report["profile"] = generate.build(out, samples=samples, zone=ZONE)
        for name in (generate.PROFILE_DIR, generate.RESEARCH_DIR):
            (out / name).rename(workspace / name)
        out.rmdir()
        (workspace / "backups").mkdir()
        profile = workspace / generate.PROFILE_DIR
        hashes_before = generate.tree_digests(profile)
        with timeline.step("host_status_before"):
            status_before = host_status(profile, workspace / "host-copy")
        write_env(env_file, workspace, dash_port, relay_port)
        if PG_SETTING:
            stack.trial_postgres_setting(PG_SETTING, workspace)
            report["postgres_setting_under_trial"] = PG_SETTING
        with timeline.step("build_images"):
            stack.compose("build", timeout=LONG)

        # ---------------------------------------------------------------- downtime [6]-[12]
        downtime_started = time.perf_counter()
        with timeline.step("s06_up_with_migrate_overlay"):
            stack.compose("up", "-d", "--wait", *STEP6_SERVICES, timeout=3600)
        init = [r for r in stack.ps(all_=True) if r["Service"] == "init"]
        assert init and init[0].get("ExitCode") == 0, init
        published = stack.published()
        assert {(s, port) for s, _, port in published} == {("dashboard", dash_port)}, published
        assert all(url == "127.0.0.1" for _, url, _ in published)
        ids = {name: stack.container_id(name) for name in ("health-worker", "postgres")}
        owner = Owner(dash_port)
        with timeline.step("owner_recovery_key"):
            issue_recovery_key(stack, owner)
        with MemorySampler(ids) as memory:
            report["s07_legacy_backup"] = run_ok(
                stack, timeline, "s07_legacy_backup", "run", "migration.legacy_backup"
            )
            report["s08_dry_run"] = run_ok(
                stack, timeline, "s08_dry_run", "run", "migration.sqlite_import",
                "--mode", "dry_run",
            )  # fmt: skip

            # Injected failure: the apply is cancelled mid-run, then resumed.
            with timeline.step("s09_interrupted_apply"):
                code, documents = stack.cli(
                    "run", "migration.sqlite_import", "--mode", "apply", "--no-wait"
                )
                assert code == 0, documents
                run_id = documents[-1]["run_id"]
                time.sleep(INTERRUPT_AFTER_SECONDS)
                cancel_code, _ = stack.cli("cancel", "migration.sqlite_import")
                interrupted = wait_run(stack, "migration.sqlite_import", after_id=run_id - 1)
            report["s09_interrupted_apply"] = {
                "cancel_exit": cancel_code,
                "state": interrupted["state"],
                "error_codes": interrupted["error_codes"],
            }
            report["s09_apply"] = run_ok(
                stack, timeline, "s09_apply", "run", "migration.sqlite_import", "--mode", "apply"
            )
            refusal = run_ok(
                stack, timeline, "refusal_non_empty_target", "run", "migration.sqlite_import",
                "--mode", "dry_run", expect=3,
            )  # fmt: skip
            assert any("target_not_empty" in c for c in refusal["error_codes"] or []), refusal
            report["refusal_non_empty_target"] = refusal
            report["s10_verify"] = run_ok(stack, timeline, "s10_verify", "run", "migration.verify")
        report["peak_memory_bytes"] = memory.peaks

        # L7 key copy, rehearsed with a synthetic key and no route out.
        with timeline.step("s10_key_copy_check"):
            stack.compose("stop", "egress-proxy")
            done = stack.compose(
                "exec", "-T", "dashboard", "python", "-m", "api.platform.cli", "secret", "set",
                "openrouter-lab-key", stdin=SYNTHETIC_KEY + "\n", check=False,
            )  # fmt: skip
        assert done.stdout.split() == ["stored", "unreachable"], done.stdout
        assert done.returncode == 2
        assert SYNTHETIC_KEY not in done.stdout + done.stderr
        report["s10_key_copy_check"] = {"exit": done.returncode, "codes": done.stdout.split()}

        report["s11_backup_manual"] = run_ok(
            stack, timeline, "s11_backup_manual", "run", "backup.manual"
        )
        report["s11_restore_drill"] = run_ok(
            stack, timeline, "s11_restore_drill", "run", "backup.restore_drill"
        )
        with timeline.step("s12_up_without_overlay"):
            stack.compose("up", "-d", "--wait", migrate=False, timeout=3600)
        downtime = time.perf_counter() - downtime_started
        scratch_volume = f"{project}_migration-scratch"
        removed = subprocess.run(
            ["docker", "volume", "rm", scratch_volume], capture_output=True, text=True, check=False
        )
        assert removed.returncode == 0, removed.stderr
        published = stack.published(migrate=False)
        assert {(s, port) for s, _, port in published} == {
            ("dashboard", dash_port),
            ("receiver-relay", relay_port),
        }, published
        assert all(url == "127.0.0.1" for _, url, _ in published)

        # ---------------------------------------------------------------- after downtime
        status, _ = owner.request("GET", f"/v1/sync/status?timezone={ZONE}")
        assert status == 200, status
        token = (profile / "upload-token").read_text().strip()
        ca = (profile / "sync-ca.cer").read_bytes()
        moment = datetime.now(ZoneInfo(ZONE)) - timedelta(minutes=5)
        sample = {"date": moment.strftime("%Y-%m-%d %H:%M:%S %z"), "qty": 63, "source": "Synth"}
        body = json.dumps(
            {"data": {"metrics": [{"name": "heart_rate", "units": "count/min", "data": [sample]}]}}
        ).encode()
        first, again = upload(relay_port, ca, token, body), upload(relay_port, ca, token, body)
        assert first.get("stored", 0) >= 1 and again.get("stored") == 0, (first, again)
        report["s13_upload"] = {"first_stored": first["stored"], "again_stored": again["stored"]}
        assert generate.tree_digests(profile) == hashes_before
        report["s15_legacy_hashes_unchanged"] = len(hashes_before)

        logs = stack.compose("logs", "--no-color", migrate=False, timeout=600).stdout
        assert SYNTHETIC_KEY not in logs and token not in logs

        # Rollback (9.5): stop the project; host mode reads the untouched profile as before.
        with timeline.step("rollback_stop"):
            stack.compose("stop", migrate=False, timeout=900)
        assert host_status(profile, workspace / "host-copy") == status_before
        report["rollback_host_status_equal"] = True

        clean = downtime - sum(
            timeline.steps.get(name, 0.0)
            for name in ("s09_interrupted_apply", "refusal_non_empty_target", "s10_key_copy_check")
        )
        report["downtime_seconds_measured"] = round(downtime, 1)
        report["downtime_seconds_clean"] = round(clean, 1)
    finally:
        report["steps_seconds"] = timeline.steps
        if env_file.exists():
            # Twice: the overlay hides the receiver and relay behind a profile, and only the
            # overlay declares migration-scratch.
            for migrate in (False, True):
                stack.compose(
                    "down", "-v", "--remove-orphans", migrate=migrate, timeout=1800, check=False
                )
            subprocess.run(
                ["docker", "volume", "rm", f"{project}_migration-scratch"],
                capture_output=True, check=False,
            )  # fmt: skip
            report["leftovers"] = leftovers(project)
        if os.environ.get("PHI_REHEARSAL_KEEP_IMAGES") != "1":
            subprocess.run(
                ["docker", "image", "rm", *(f"{n}:{REVISION}" for n in ("phi-core", "phi-web",
                                                                         "phi-ocr"))],
                capture_output=True, check=False,
            )  # fmt: skip
        REPORT.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        print(json.dumps(report, indent=2, sort_keys=True))
        if os.environ.get("PHI_REHEARSAL_KEEP") != "1":
            shutil.rmtree(workspace, ignore_errors=True)
    assert not report.get("leftovers"), report["leftovers"]
