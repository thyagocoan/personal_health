"""`scripts.local_storage init` and the static shape of compose.local-health.yaml.

Synthetic temp profiles only; no Docker and no network.
"""

import importlib
import json
import os
import re
import stat
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
COMPOSE = CHECKOUT / "compose.local-health.yaml"


@pytest.fixture
def tool(monkeypatch):
    # The tools import from the checkout root, as `python -m scripts.<name>` does.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    return importlib.import_module("scripts.local_storage")


@pytest.fixture
def home(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    return profile


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def run(tool, home, *arguments):
    return tool.main(["--home", str(home), "init", *map(str, arguments)])


def secret_values(storage: Path) -> list[bytes]:
    return [path.read_bytes() for path in (storage / "secrets").iterdir()]


def test_init_creates_private_credentials_and_settings(tool, home, capsys):
    assert run(tool, home) == 0
    storage = home / "storage"
    secrets_dir = storage / "secrets"
    assert sorted(p.name for p in secrets_dir.iterdir()) == sorted(tool.SECRET_FILES)
    assert sorted(p.name for p in storage.iterdir()) == ["compose.env", "secrets", "storage.json"]

    passwords = [(secrets_dir / name).read_bytes() for name in tool.PASSWORD_FILES]
    assert all(len(value) >= 48 for value in passwords)
    assert all(re.fullmatch(rb"[A-Za-z0-9_-]+", value) for value in passwords)
    assert len(set(passwords)) == len(passwords)
    assert len((secrets_dir / "backup-key").read_bytes()) == 32

    env = tool._read_env(storage / "compose.env")
    assert env == {
        "PHI_LOCAL_PG_PORT": "5442",
        "PHI_LOCAL_QDRANT_PORT": "6343",
        "PHI_LOCAL_SECRET_ROOT": secrets_dir.resolve().as_posix(),
        "PHI_LOCAL_BACKUP_ROOT": (home / "backups").resolve().as_posix(),
    }
    settings = json.loads((storage / "storage.json").read_text(encoding="utf-8"))
    assert settings["data_class"] == "real"
    assert settings["postgres"] == {
        "host": "127.0.0.1",
        "port": 5442,
        "database": "phi_local",
        "migrator_role": "phi_migrator",
        "migrator_password_file": "secrets/migrator-password",
        "app_role": "phi_app",
        "app_password_file": "secrets/app-password",
    }
    assert settings["qdrant"]["url"] == "http://127.0.0.1:6343"
    for relative in (
        settings["postgres"]["migrator_password_file"],
        settings["postgres"]["app_password_file"],
        settings["qdrant"]["api_key_file"],
        settings["qdrant"]["read_key_file"],
        settings["backup"]["key_file"],
    ):
        assert (storage / relative).is_file()
    # The backup directory is STORAGE-12's to create.
    assert not (home / "backups").exists()
    assert not list(home.glob(".storage-*"))

    output = capsys.readouterr()
    for value in secret_values(storage):
        assert value.decode("latin-1") not in output.out + output.err
    assert "compose.env" in output.out

    if os.name == "posix":
        assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(storage.stat().st_mode) == 0o700
        for path in [*secrets_dir.iterdir(), storage / "compose.env", storage / "storage.json"]:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_custom_ports_and_backup_root(tool, home, tmp_path):
    backups = tmp_path / "elsewhere" / "backups"
    assert run(tool, home, "--pg-port", 5543, "--qdrant-port", 6443, "--backup-root", backups) == 0
    storage = home / "storage"
    env = tool._read_env(storage / "compose.env")
    assert env["PHI_LOCAL_PG_PORT"] == "5543"
    assert env["PHI_LOCAL_QDRANT_PORT"] == "6443"
    assert env["PHI_LOCAL_BACKUP_ROOT"] == backups.resolve().as_posix()
    settings = json.loads((storage / "storage.json").read_text(encoding="utf-8"))
    assert settings["postgres"]["port"] == 5543
    assert settings["qdrant"]["url"] == "http://127.0.0.1:6443"


def test_second_run_changes_nothing(tool, home, capsys):
    assert run(tool, home, "--pg-port", 5543) == 0
    before = snapshot(home)
    capsys.readouterr()

    assert run(tool, home) == 0
    assert run(tool, home, "--pg-port", 5543) == 0
    assert snapshot(home) == before
    assert "Nothing was changed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments",
    [("--pg-port", 5544), ("--qdrant-port", 6444), ("--backup-root", "{tmp}/other")],
)
def test_different_settings_are_refused_without_change(tool, home, tmp_path, capsys, arguments):
    assert run(tool, home, "--pg-port", 5543) == 0
    before = snapshot(home)
    capsys.readouterr()

    arguments = [str(value).format(tmp=tmp_path) for value in arguments]
    assert run(tool, home, *arguments) == 1
    assert snapshot(home) == before
    error = capsys.readouterr().err
    assert "different settings" in error
    for value in secret_values(home / "storage"):
        assert value.decode("latin-1") not in error


@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_incomplete_storage_is_refused_without_change(tool, home, capsys, damage):
    assert run(tool, home) == 0
    target = home / "storage" / "secrets" / "app-password"
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(b"")
    before = snapshot(home)
    capsys.readouterr()

    assert run(tool, home) == 1
    assert snapshot(home) == before
    assert "incomplete" in capsys.readouterr().err


def test_storage_path_that_is_a_file_is_refused(tool, home):
    (home / "storage").write_text("not a directory", encoding="utf-8")
    assert run(tool, home) == 1
    assert (home / "storage").read_text(encoding="utf-8") == "not a directory"


@pytest.mark.parametrize(
    "arguments",
    [
        ("--pg-port", 3110),
        ("--pg-port", 8743),
        ("--qdrant-port", 8745),
        ("--pg-port", 80),
        ("--qdrant-port", 50000),
        ("--pg-port", 6343),
        ("--pg-port", 5600, "--qdrant-port", 5600),
    ],
)
def test_invalid_ports_are_refused(tool, home, capsys, arguments):
    assert run(tool, home, *arguments) == 1
    assert list(home.iterdir()) == []
    assert "port" in capsys.readouterr().err


def test_missing_profile_directory_is_refused(tool, tmp_path, capsys):
    missing = tmp_path / "missing"
    assert run(tool, missing) == 1
    assert not missing.exists()
    assert "does not exist" in capsys.readouterr().err


def test_profile_inside_checkout_is_refused(tool, capsys):
    assert run(tool, CHECKOUT / "src") == 1
    assert not (CHECKOUT / "src" / "storage").exists()
    assert "outside the checkout" in capsys.readouterr().err


def test_backup_root_inside_checkout_is_refused(tool, home):
    assert run(tool, home, "--backup-root", CHECKOUT / "backups") == 1
    assert list(home.iterdir()) == []


def test_failure_while_writing_leaves_nothing_behind(tool, home, monkeypatch):
    written = []
    original = tool.private_file

    def failing(path, data):
        if len(written) == 3:
            raise OSError("disk full (synthetic)")
        written.append(path)
        original(path, data)

    monkeypatch.setattr(tool, "private_file", failing)
    assert run(tool, home) == 1
    assert list(home.iterdir()) == []

    monkeypatch.setattr(tool, "private_file", original)
    assert run(tool, home) == 0


def test_existing_secret_file_is_never_reopened_for_writing(tool, tmp_path):
    target = tmp_path / "secret"
    tool.private_file(target, b"first")
    with pytest.raises(FileExistsError):
        tool.private_file(target, b"second")
    assert target.read_bytes() == b"first"


def test_help_documents_usage(tool, capsys):
    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    for phrase in ("init", "compose.local-health.yaml", "personal-health-local", "down -v"):
        assert phrase in text
    with pytest.raises(SystemExit) as exit_info:
        tool.main(["init", "--help"])
    assert exit_info.value.code == 0
    assert "--pg-port" in capsys.readouterr().out


def test_a_command_is_required(tool, capsys):
    with pytest.raises(SystemExit) as exit_info:
        tool.main([])
    assert exit_info.value.code == 2


# Static checks of the Compose file. `docker compose config` is exercised by hand in
# STORAGE-01's validation; these keep the security-relevant shape from regressing.


def compose_text() -> str:
    return COMPOSE.read_text(encoding="utf-8")


def test_compose_publishes_loopback_ports_only():
    published = re.findall(r'^\s*-\s*"([^"]*:\d+)"\s*$', compose_text(), flags=re.MULTILINE)
    assert len(published) == 2
    assert all(mapping.startswith("127.0.0.1:") for mapping in published)
    assert "6334" not in "".join(published)


def test_compose_pins_images_by_digest():
    images = re.findall(r"^\s*image:\s*(\S+)", compose_text(), flags=re.MULTILINE)
    assert len(images) == 2
    assert all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in images)


def test_compose_holds_no_credentials_and_disables_telemetry():
    text = compose_text()
    assert re.search(r'QDRANT__TELEMETRY_DISABLED:\s*"true"', text)
    assert re.search(r'QDRANT__SERVICE__ENABLE_CORS:\s*"false"', text)
    for setting in (
        "log_statement=none",
        "log_parameter_max_length=0",
        "log_parameter_max_length_on_error=0",
        "log_error_verbosity=terse",
        "log_min_error_statement=panic",
    ):
        assert re.search(rf"^\s*- {re.escape(setting)}$", text, flags=re.MULTILINE), setting
    assert "POSTGRES_PASSWORD:" not in text
    assert "API_KEY:" not in text
    assert "${PHI_LOCAL_SECRET_ROOT" in text
    assert "restart: unless-stopped" in text
    assert text.count("healthcheck:") == 2
    assert not re.search(r"^\s*depends_on:", text, flags=re.MULTILINE)


def test_compose_volumes_are_named_per_project():
    text = compose_text()
    volumes_block = text.split("\nvolumes:\n", 1)[1].split("\n\n", 1)[0]
    assert re.findall(r"^  ([\w-]+):", volumes_block, flags=re.MULTILINE) == [
        "pgdata",
        "qdrant",
        "qdrant-snapshots",
    ]
    # An explicit `name:` would make a test project share the real volume.
    assert "name:" not in volumes_block
