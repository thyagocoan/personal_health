"""CONT-20: the old host tooling cannot recreate the storage project the container platform owns.

`scripts.local_storage start` refuses when the platform owns the project, compose.local-health.yaml
carries a refusal header, and health.cmd / scripts/health_system.ps1 only start or stop the two
legacy sign-in tasks, behind -Legacy, for rollback. Synthetic temp profiles and a fake Docker
CLI only: no container, task or port of the owner's system is touched.
"""

import importlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
COMPOSE = CHECKOUT / "compose.local-health.yaml"
HEALTH_CMD = CHECKOUT / "health.cmd"
HEALTH_PS1 = CHECKOUT / "scripts" / "health_system.ps1"
PROJECT = "phi-test-cont20"


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKOUT))
    return importlib.import_module("scripts.local_storage")


def completed(stdout: str = "", returncode: int = 0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


class FakeDocker:
    """Answers `docker info`, `ps`, `volume ls` and `compose`; records every call."""

    def __init__(self, services=(), volumes=(), *, list_fails=False):
        self.services = list(services)
        self.volumes = list(volumes)
        self.list_fails = list_fails
        self.calls: list[list[str]] = []

    def __call__(self, command, **_kwargs):
        self.calls.append(list(command))
        verb = command[1:3]
        if verb[0] == "info":
            return completed("29.1.0\n")
        if verb[0] == "ps" or verb == ["volume", "ls"]:
            if self.list_fails:
                return completed(returncode=1)
            names = self.services if verb[0] == "ps" else self.volumes
            return completed("".join(f"{name}\n" for name in names))
        if verb[0] == "compose":
            return completed(returncode=17)  # the refusal must come before any compose call
        raise AssertionError(f"unexpected docker call {command}")

    def compose_calls(self):
        return [call for call in self.calls if call[1] == "compose"]


def test_markers_name_platform_services_and_volumes(tool, monkeypatch):
    fake = FakeDocker(
        services=["postgres", "qdrant", "health-worker", "dashboard"],
        volumes=[f"{PROJECT}_pgdata", f"{PROJECT}_qdrant", f"{PROJECT}_secrets-core"],
    )
    monkeypatch.setattr(tool, "_run", fake)
    assert tool.platform_markers("docker", PROJECT) == [
        "service dashboard",
        "service health-worker",
        "volume secrets-core",
    ]
    ps, volumes = fake.calls
    assert ps[ps.index("--filter") + 1] == f"label=com.docker.compose.project={PROJECT}"
    # A Go raw string: no quote that a shell or argv conversion could drop (the old
    # health_system.ps1 bug, `function "com" not defined`).
    assert ps[ps.index("--format") + 1] == "{{.Label `com.docker.compose.service`}}"
    assert volumes[volumes.index("--filter") + 1] == f"label=com.docker.compose.project={PROJECT}"


def test_markers_are_empty_for_the_old_storage_alone(tool, monkeypatch):
    fake = FakeDocker(
        services=["postgres", "qdrant"],
        volumes=[f"{PROJECT}_pgdata", f"{PROJECT}_qdrant", f"{PROJECT}_qdrant-snapshots"],
    )
    monkeypatch.setattr(tool, "_run", fake)
    assert tool.platform_markers("docker", PROJECT) == []


def test_markers_are_unknown_when_docker_cannot_list(tool, monkeypatch):
    monkeypatch.setattr(tool, "_run", FakeDocker(list_fails=True))
    assert tool.platform_markers("docker", PROJECT) is None


@pytest.fixture
def profile(tool, tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir()
    assert tool.main(["--home", str(home), "init"]) == 0
    monkeypatch.setattr(tool, "_docker_cli", lambda: "docker")
    return home


def start(tool, home):
    return tool.main(
        ["--home", str(home), "start", "--wait-seconds", "0", "--project", PROJECT]
    )


@pytest.mark.parametrize(
    "fake",
    [
        FakeDocker(services=["postgres", "qdrant", "init"]),
        FakeDocker(volumes=[f"{PROJECT}_pgdata", f"{PROJECT}_keys-dashboard"]),
        FakeDocker(list_fails=True),
    ],
    ids=["platform-container", "platform-volume-only", "docker-cannot-list"],
)
def test_start_refuses_before_any_compose_call(tool, profile, monkeypatch, capsys, fake):
    monkeypatch.setattr(tool, "_run", fake)
    assert start(tool, profile) == tool.EXIT_FAILED
    assert fake.compose_calls() == []
    error = capsys.readouterr().err
    assert error.startswith("Refused:")
    assert "Nothing was changed" in error


def test_start_names_the_platform_and_the_system_page(tool, profile, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_run", FakeDocker(services=["postgres", "health-worker"]))
    assert start(tool, profile) == tool.EXIT_FAILED
    error = capsys.readouterr().err
    assert "container platform" in error
    assert "service health-worker" in error
    assert tool.PLATFORM_URL in error


def test_start_still_runs_compose_for_the_old_storage_alone(tool, profile, monkeypatch, capsys):
    fake = FakeDocker(services=["postgres", "qdrant"], volumes=[f"{PROJECT}_pgdata"])
    monkeypatch.setattr(tool, "_run", fake)
    # The fake `compose up` fails, which proves the refusal check let it through.
    assert start(tool, profile) == tool.EXIT_FAILED
    (up,) = fake.compose_calls()
    assert up[up.index("-p") + 1] == PROJECT
    assert up[-3:] == ["up", "--detach", "--wait"]
    assert "docker compose up failed (exit 17)" in capsys.readouterr().err


def test_legacy_sets_match_the_compose_file(tool):
    text = COMPOSE.read_text(encoding="utf-8")
    services_block = text.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    services = re.findall(r"^  ([\w-]+):$", services_block, flags=re.MULTILINE)
    assert sorted(services) == sorted(tool.LEGACY_SERVICES)
    volumes_block = text.split("\nvolumes:\n", 1)[1].split("\n\n", 1)[0]
    assert set(re.findall(r"^  ([\w-]+):", volumes_block, flags=re.MULTILINE)) == set(
        tool.LEGACY_VOLUMES
    )


def test_compose_file_carries_the_refusal_header():
    text = COMPOSE.read_text(encoding="utf-8")
    assert text.startswith("# RETIRED FOR THE REAL PROJECT (CONT-20")
    # A top-level extension field, so `docker compose config` shows it too.
    assert re.search(r"^x-retired: >-\n  RETIRED for the real project personal-health-local",
                     text, flags=re.MULTILINE)


# --------------------------------------------------------------------------- health.cmd


def test_health_cmd_only_forwards_to_the_script():
    lines = HEALTH_CMD.read_bytes().split(b"\r\n")
    commands = [line for line in lines if line and not line.lower().startswith((b"rem", b"@echo"))]
    assert commands == [
        b'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\\health_system.ps1" %*',
        b"exit /b %ERRORLEVEL%",
    ]


def test_health_script_cannot_start_storage_or_mobile():
    text = HEALTH_PS1.read_text(encoding="ascii")
    for retired in ("-m scripts.local_storage", "compose.local-health.yaml", "& docker compose",
                    "& docker $verb", "& docker start", "& docker stop", "Start-Storage",
                    "Stop-Storage", "Set-Mobile"):
        assert retired not in text, retired
    # Only the two legacy app tasks are started or stopped.
    started = re.findall(r"(?:Start|Stop)-ScheduledTask -TaskPath '\\' -TaskName (\S+)", text)
    assert started == ["$app.Task", "$app.Task"]
    assert "receiver  = @{ Task = 'Personal Health Receiver'" in text
    assert "dashboard = @{ Task = 'Personal Health Dashboard'" in text
    # The docker templates use Go raw strings for dotted label names.
    assert '.Label "' not in text
    assert "{{.Label `com.docker.compose.service`}}" in text


POWERSHELL = shutil.which("powershell") if os.name == "nt" else None
needs_powershell = pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell only")


def health(*arguments: str):
    """health.cmd's own command line. Only paths that return before any task is read run here."""
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HEALTH_PS1),
         *arguments],
        capture_output=True, text=True, timeout=120, check=False,
    )


@needs_powershell
@pytest.mark.parametrize(
    ("arguments", "code"),
    [((), 0), (("status",), 2), (("start",), 2), (("stop", "-Only", "dashboard,receiver"), 2),
     (("restart", "-WhatIf"), 2)],
)
def test_without_legacy_it_only_points_to_the_containers(arguments, code):
    result = health(*arguments)
    assert result.returncode == code, result.stderr
    assert "now runs in containers" in result.stdout
    assert "http://127.0.0.1:3110/system" in result.stdout
    assert ".\\health -Legacy start -Only dashboard,receiver" in result.stdout
    assert "==" not in result.stdout  # no status or step output: nothing was looked at


@needs_powershell
@pytest.mark.parametrize(
    "arguments",
    [("start", "-Only", "storage"), ("stop", "-Only", "dashboard,storage"),
     ("restart", "-Only", "mobile"), ("start", "-Only", "mobile", "-WhatIf")],
)
def test_legacy_refuses_storage_and_mobile_actions(arguments):
    result = health("-Legacy", *arguments)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Refused:" in result.stdout
    assert "Nothing was changed" in result.stdout
    assert "==" not in result.stdout


@needs_powershell
def test_legacy_rejects_unknown_parts():
    result = health("-Legacy", "start", "-Only", "everything")
    assert result.returncode != 0
    assert "Unknown part 'everything'" in result.stdout + result.stderr
