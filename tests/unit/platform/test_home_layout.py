"""Container home layout and host-path checks (CONTAINER_PLATFORM.md 2.4, 2.5, 3.2, M2, M3; CONT-05).

Every file is synthetic and lives under pytest's temporary directory.
"""

import json
import os
import shutil
import stat

import pytest

from api.localdb import config as storage_config
from api.localdb.config import StorageConfigError, load_root_key, load_storage_config
from api.platform import home_layout
from api.platform.home_layout import HomeLayoutError, Layout, build_home, check_backup_root

CONTAINER = {"PHI_RUNTIME": "container"}
STORE_KEY = bytes(range(32))
PROFILE = {"bind": "192.168.50.10", "network": "192.168.50.0/24", "port": 8743}


def storage_settings(**postgres):
    return {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "postgres",
            "port": 5432,
            "database": "phi_local",
            "migrator_role": "phi_migrator",
            "migrator_password_file": "migrator-password",
            "app_role": "phi_app",
            "app_password_file": "app-password",
            **postgres,
        },
        "qdrant": {
            "url": "http://qdrant:6333",
            "api_key_file": "qdrant-api-key",
            "read_key_file": "qdrant-read-key",
        },
        "backup": {"root": "/var/lib/phi/backups", "key_file": "backup-key"},
    }


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


@pytest.fixture
def layout(tmp_path):
    """The mounted volumes of a synthetic dashboard and receiver."""
    run = tmp_path / "run"
    run.mkdir()
    layout = Layout(
        home=run / "home",
        config_system=tmp_path / "config-system",
        secrets=tmp_path / "secrets",
        spool=tmp_path / "spool",
    )
    write(layout.config_system / "profile.json", json.dumps(PROFILE))
    write(layout.config_system / "storage.json", json.dumps(storage_settings()))
    for service, files in {
        "dashboard": {
            "store-key": STORE_KEY,
            "upload-token": "synthetic-token\n",
            "sync-ca.cer": b"\x30\x82synthetic-ca",
        },
        "receiver": {
            "store-key": STORE_KEY,
            "upload-token": "synthetic-token\n",
            "server.pem": "synthetic certificate",
            "server-key.pem": "synthetic key",
        },
    }.items():
        for name, data in files.items():
            write(layout.core(service) / name, data)
        write(layout.generated(service) / "app-password", f"synthetic-{service}-password\n")
        write(layout.generated(service) / f"ops-{service}-password", "synthetic-ops\n")
    write(layout.generated("dashboard") / "qdrant-read-key", "synthetic-read-key\n")
    layout.spool.mkdir()
    return layout


def can_symlink(tmp_path):
    try:
        (tmp_path / "probe-link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        return False
    (tmp_path / "probe-link").unlink()
    return True


def assert_code(code, name=None):
    def check(error):
        assert error.code == code
        assert error.name == name

    return check


# --------------------------------------------------------------------------- dashboard


def test_the_dashboard_home_holds_its_own_secrets_only(layout):
    home = build_home("dashboard", layout)
    assert home == layout.home
    assert json.loads((home / "profile.json").read_text()) == PROFILE
    assert (home / "store-key").read_bytes() == STORE_KEY
    assert (home / "upload-token").read_text() == "synthetic-token\n"
    assert (home / "sync-ca.cer").read_bytes() == b"\x30\x82synthetic-ca"
    assert not (home / "server-key.pem").exists() and not (home / "spool").exists()
    storage = home / "storage"
    assert sorted(p.name for p in storage.iterdir()) == [
        "app-password",
        "qdrant-read-key",
        "storage.json",
    ]
    settings = load_storage_config(home, environ=CONTAINER)
    assert (settings.host, settings.port, settings.qdrant_url) == (
        "postgres",
        5432,
        "http://qdrant:6333",
    )
    assert settings.postgres("app").password == "synthetic-dashboard-password"
    with pytest.raises(StorageConfigError):  # the migrator password is not mounted here
        settings.postgres("migrator")
    assert load_root_key(home) == STORE_KEY
    if os.name != "nt":
        assert stat.S_IMODE(home.stat().st_mode) == 0o700
        assert stat.S_IMODE(storage.stat().st_mode) == 0o700
        for path in (home / "store-key", storage / "app-password"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_rebuild_takes_rotated_secrets_and_leaves_no_temporary_file(layout):
    build_home("dashboard", layout)
    write(layout.core("dashboard") / "upload-token", "rotated-synthetic-token\n")
    home = build_home("dashboard", layout)
    assert (home / "upload-token").read_text() == "rotated-synthetic-token\n"
    assert not [p for p in home.rglob(".*.tmp")]


# --------------------------------------------------------------------------- receiver


def test_the_receiver_home_has_tls_files_and_the_spool_volume(layout, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("this Windows account cannot create symbolic links")
    home = build_home("receiver", layout)
    assert (home / "server.pem").read_text() == "synthetic certificate"
    assert (home / "server-key.pem").read_text() == "synthetic key"
    assert not (home / "sync-ca.cer").exists()
    assert (home / "spool").is_symlink() and (home / "spool").resolve() == layout.spool.resolve()
    assert sorted(p.name for p in (home / "storage").iterdir()) == ["app-password", "storage.json"]
    assert build_home("receiver", layout) == home  # idempotent, link kept
    layout.spool.rmdir()
    with pytest.raises(HomeLayoutError) as caught:
        build_home("receiver", layout)
    assert_code(home_layout.SPOOL_MISSING)(caught.value)


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("change", "code", "name"),
    [
        (lambda l: (l.core("dashboard") / "store-key").unlink(), "secret_missing", "store-key"),
        (
            lambda l: (l.core("dashboard") / "sync-ca.cer").write_bytes(b""),
            "secret_invalid",
            "sync-ca.cer",
        ),
        (
            lambda l: (l.core("dashboard") / "upload-token").write_bytes(b"x" * 70000),
            "secret_invalid",
            "upload-token",
        ),
        (
            lambda l: (l.generated("dashboard") / "app-password").unlink(),
            "secret_missing",
            "app-password",
        ),
        (lambda l: (l.config_system / "profile.json").unlink(), "config_missing", "profile.json"),
        (
            lambda l: (l.config_system / "profile.json").write_text("[]"),
            "config_invalid",
            "profile.json",
        ),
        (
            lambda l: (l.config_system / "profile.json").write_text(
                json.dumps({**PROFILE, "bind": "10.0.0.1"})
            ),
            "config_invalid",
            "profile.json",
        ),
        (lambda l: (l.config_system / "storage.json").unlink(), "config_missing", "storage.json"),
        (
            lambda l: (l.config_system / "storage.json").write_text("{"),
            "config_invalid",
            "storage.json",
        ),
        # M2: in container mode the hosts are the code constants, nothing else.
        (
            lambda l: (l.config_system / "storage.json").write_text(
                json.dumps(storage_settings(host="127.0.0.1"))
            ),
            "config_invalid",
            "storage.json",
        ),
        (
            lambda l: (l.config_system / "storage.json").write_text(
                json.dumps(storage_settings(host="db"))
            ),
            "config_invalid",
            "storage.json",
        ),
        (
            lambda l: (l.config_system / "storage.json").write_text(
                json.dumps(storage_settings(port=5433))
            ),
            "config_invalid",
            "storage.json",
        ),
        # Credential names are bare secret names, never paths.
        (
            lambda l: (l.config_system / "storage.json").write_text(
                json.dumps(storage_settings(app_password_file="../app-password"))
            ),
            "config_invalid",
            "storage.json",
        ),
        (
            lambda l: (l.config_system / "storage.json").write_text(
                json.dumps(storage_settings(app_password_file="gen/app-password"))
            ),
            "config_invalid",
            "storage.json",
        ),
        (
            lambda l: (l.core("dashboard") / "store-key").write_bytes(b"short"),
            "config_invalid",
            "storage.json",
        ),
    ],
)
def test_a_missing_or_invalid_input_refuses_with_a_fixed_code(layout, change, code, name):
    change(layout)
    with pytest.raises(HomeLayoutError) as caught:
        build_home("dashboard", layout)
    assert_code(code, name)(caught.value)
    assert "synthetic" not in str(caught.value)


def test_a_linked_source_or_home_is_refused(layout, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("this Windows account cannot create symbolic links")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(STORE_KEY)
    target = layout.core("dashboard") / "store-key"
    target.unlink()
    target.symlink_to(elsewhere)
    with pytest.raises(HomeLayoutError) as caught:
        build_home("dashboard", layout)
    assert_code("secret_invalid", "store-key")(caught.value)

    target.unlink()
    target.write_bytes(STORE_KEY)
    shutil.rmtree(layout.home)  # the refused build had started the home
    layout.home.symlink_to(elsewhere.parent, target_is_directory=True)
    with pytest.raises(HomeLayoutError) as caught:
        build_home("dashboard", layout)
    assert caught.value.code == home_layout.HOME_INVALID


def test_unknown_service_is_a_programming_error(layout):
    with pytest.raises(ValueError):
        build_home("ocr", layout)


# --------------------------------------------------------------------------- storage.json hosts


def test_service_host_names_are_accepted_only_in_container_mode(tmp_path):
    home = tmp_path / "profile"
    write(home / "storage" / "app-password", "synthetic\n")

    def settings(**postgres):
        data = storage_settings(**postgres)
        write(home / "storage" / "storage.json", json.dumps(data))
        return data

    settings()
    with pytest.raises(StorageConfigError, match="loopback"):
        load_storage_config(home, environ={})
    assert load_storage_config(home, environ=CONTAINER).host == "postgres"

    loopback = settings(host="127.0.0.1", port=55432)
    loopback["qdrant"]["url"] = "http://127.0.0.1:6333"
    write(home / "storage" / "storage.json", json.dumps(loopback))
    assert load_storage_config(home, environ={}).host == "127.0.0.1"
    with pytest.raises(StorageConfigError, match="container mode"):
        load_storage_config(home, environ=CONTAINER)

    for qdrant in (
        "http://qdrant:6334",
        "https://qdrant:6333",
        "http://qdrant:6333/",
        "http://127.0.0.1:6333",
    ):
        data = storage_settings()
        data["qdrant"]["url"] = qdrant
        write(home / "storage" / "storage.json", json.dumps(data))
        with pytest.raises(StorageConfigError, match="qdrant"):
            load_storage_config(home, environ=CONTAINER)
    data = storage_settings(port=True)
    write(home / "storage" / "storage.json", json.dumps(data))
    with pytest.raises(StorageConfigError):
        load_storage_config(home, environ=CONTAINER)
    assert storage_config.container_mode({"PHI_RUNTIME": "container"})
    assert not storage_config.container_mode({})


# --------------------------------------------------------------------------- backup root (M3)

CHECKOUT = "C:\\GitHub\\personal_health"
USERPROFILE = "C:\\Users\\x"


@pytest.mark.parametrize(
    "value",
    [
        "C:\\Users\\x\\OneDrive\\b",  # the design's unit case
        "C:/Users/x/OneDrive - Synthetic Org/backups",
        "c:\\users\\X\\onedrive\\b",
        "D:\\OneDriveCopy\\b",
        "C:\\Users\\x\\Dropbox\\b",
        "C:\\Users\\x\\Google Drive\\b",
        "C:\\Users\\x\\GoogleDrive\\b",
        "C:\\Users\\x\\iCloudDrive\\b",
        "C:\\Users\\x\\Box\\b",
        "C:\\Users\\x\\Box Sync\\b",
        "C:\\GitHub\\personal_health\\backups",  # inside the checkout
        "c:/github/PERSONAL_HEALTH",
        "backups",  # relative
        "\\\\server\\share\\b",  # not on this PC
        "//server/share/b",
        "C:\\",
        "C:\\a\\..\\b",
        "",
        "C:\\a\tb",
    ],
)
def test_a_cloud_synced_checkout_or_unusable_backup_root_is_refused(value):
    with pytest.raises(HomeLayoutError) as caught:
        check_backup_root(value, checkout=CHECKOUT, userprofile=USERPROFILE)
    assert caught.value.code == home_layout.BACKUP_ROOT_REFUSED
    assert str(caught.value) == "backup_root_refused"


@pytest.mark.parametrize(
    "value",
    [
        "C:/Users/x/AppData/Local/PersonalHealth/backups",
        "C:\\Users\\x\\AppData\\Local\\PersonalHealth\\backups",
        "D:/PersonalHealthBackupCopy",
        "C:\\Users\\x\\Inbox\\backups",  # "box" only as a whole folder name
        "C:\\GitHub\\personal_health_backups",  # a sibling, not inside the checkout
    ],
)
def test_a_local_backup_root_outside_the_checkout_is_accepted(value):
    check_backup_root(value, checkout=CHECKOUT, userprofile=USERPROFILE)


def test_backup_roots_from_the_environment_and_posix_rehearsal_paths():
    environ = {
        "PHI_BACKUP_ROOT": "C:/Users/x/AppData/Local/PersonalHealth/backups",
        "PHI_CHECKOUT": CHECKOUT,
        "USERPROFILE": USERPROFILE,
    }
    home_layout.check_backup_roots(environ)
    for copy in ("C:\\Users\\x\\OneDrive\\copy", "C:\\GitHub\\personal_health\\copy"):
        with pytest.raises(HomeLayoutError):
            home_layout.check_backup_roots({**environ, "PHI_BACKUP_COPY_ROOT": copy})
    home_layout.check_backup_roots({**environ, "PHI_BACKUP_COPY_ROOT": "E:/copy"})
    for missing in ("PHI_BACKUP_ROOT", "PHI_CHECKOUT"):
        with pytest.raises(HomeLayoutError):  # the check cannot be skipped
            home_layout.check_backup_roots({k: v for k, v in environ.items() if k != missing})
    # The container passes PHI_USERPROFILE (as backup_jobs reads it), not USERPROFILE.
    seen = []
    container = {k: v for k, v in environ.items() if k != "USERPROFILE"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(home_layout, "check_backup_root",
                      lambda value, **kw: seen.append(kw["userprofile"]))  # fmt: skip
        home_layout.check_backup_roots({**container, "PHI_USERPROFILE": USERPROFILE})
        home_layout.check_backup_roots(environ)
        home_layout.check_backup_roots({**environ, "PHI_USERPROFILE": "C:\\Users\\container"})
    assert seen == [USERPROFILE, USERPROFILE, "C:\\Users\\container"]
    check_backup_root("/srv/phi-backups", checkout="/home/ci/checkout", userprofile=None)
    with pytest.raises(HomeLayoutError):
        check_backup_root(
            "/home/ci/checkout/backups", checkout="/home/ci/checkout", userprofile=None
        )
