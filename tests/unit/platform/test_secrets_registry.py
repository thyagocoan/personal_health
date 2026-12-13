"""CONT-06: the secret registry agrees with every module that names a secret file.

Data only: no file, database or network is touched.
"""

from __future__ import annotations

import pytest

from api.platform import backup_jobs, home_layout, jobs, ops_store, roles, secrets_api
from api.platform import secrets_registry as registry


def test_core_secrets_are_the_key_envelope_members():
    assert registry.CORE_NAMES == backup_jobs.CORE_SECRETS
    for name in registry.CORE_NAMES:
        assert registry.BY_NAME[name].volumes == ("core",)
        assert registry.BY_NAME[name].legacy_required


def test_seeded_copies_come_from_core():
    for names in (backup_jobs.RECEIVER_SECRETS, backup_jobs.DASHBOARD_SECRETS):
        assert set(names) <= set(registry.CORE_NAMES)
    assert set(home_layout.CORE_FILES["receiver"]) == set(backup_jobs.RECEIVER_SECRETS)
    assert set(home_layout.CORE_FILES["dashboard"]) == set(backup_jobs.DASHBOARD_SECRETS)
    assert set(registry.SEEDED_VOLUMES).isdisjoint(registry.INIT_VOLUMES)
    for secret in registry.SECRETS:
        assert set(secret.volumes).isdisjoint(registry.SEEDED_VOLUMES), secret.name


def test_owner_keys_match_the_secrets_api():
    assert set(registry.OWNER_NAMES) == {spec.file_name for spec in secrets_api.OWNER_SECRETS}
    for spec in secrets_api.OWNER_SECRETS:
        secret = registry.BY_NAME[spec.file_name]
        assert secret.secret_class == registry.OWNER
        assert secret.volumes == (spec.volume,)
        mount = str(secrets_api.DEFAULT_ROOTS[spec.volume]).replace("\\", "/")
        assert str(registry.VOLUMES[spec.volume].mount) == mount


def test_role_passwords_match_every_reader():
    for role, name in jobs.DB_ROLE_SECRETS.items():
        assert registry.ROLE_SECRETS[role] == name
    for role, name in roles.PASSWORD_FILES.items():
        assert registry.ROLE_SECRETS[role] == name
    for role, path in ops_store.CONTAINER_PASSWORD_FILES.items():
        name = registry.ROLE_SECRETS[role]
        assert path in {str(p) for p in registry.BY_NAME[name].paths()}, role
    for name in (*backup_jobs.PASSWORD_SECRETS.values(), backup_jobs.DRILL_PASSWORD_SECRET):
        assert "health" in registry.BY_NAME[name].volumes  # health-worker reads them
    assert set(roles.OPS_ROLES) | set(roles.HEALTH_ROLES) | set(roles.RESEARCH_ROLES) <= set(
        registry.ROLE_SECRETS
    )


def test_storage_json_names_are_mounted_where_home_layout_reads_them():
    from api.platform import init

    storage = init.storage_document(init.Settings.from_env({
        "PHI_RECEIVER_IP": "192.168.50.20", "PHI_DATA_CLASS": "real"}), init.Databases())  # fmt: skip
    names = {storage[section][key] for section, key in home_layout.STORAGE_FILE_KEYS}
    assert names <= set(registry.BY_NAME)
    for service in ("dashboard", "receiver"):
        assert "app-password" in registry.in_volume(f"{service}-gen")
    assert "qdrant-read-key" in registry.in_volume("dashboard-gen")


def test_every_job_secret_is_mounted_for_its_worker():
    registry_ = jobs.load_registry()
    for spec in registry_.jobs.values():
        for name in spec.secrets:
            assert registry.worker_can_read(spec.worker, name), (spec.kind, name)


def test_volumes_follow_the_dockerfile_owners():
    assert set(registry.INIT_VOLUMES) == {
        "postgres", "qdrant", "research", "health", "drill", "dashboard-gen", "receiver-gen"
    }  # fmt: skip
    for key in registry.INIT_VOLUMES:
        assert registry.VOLUMES[key].owner == registry.INIT_UID
    core = registry.VOLUMES["core"]
    assert (core.owner, core.group, core.mode) == (10004, 10004, 0o2770)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Bad_Name", "secret_class": "generated", "kind": "password",
         "volumes": ("health",)},
        {"name": "x-key", "secret_class": "core", "kind": "key32", "volumes": ("health",)},
        {"name": "x-key", "secret_class": "generated", "kind": "password",
         "volumes": ("receiver",)},
        {"name": "x-key", "secret_class": "generated", "kind": "password",
         "volumes": ("health",), "legacy": ("profile", "../store-key")},
        {"name": "x-key", "secret_class": "generated", "kind": "nope", "volumes": ("health",)},
    ],
)  # fmt: skip
def test_bad_registry_entries_are_refused(kwargs):
    with pytest.raises(ValueError):
        registry.Secret(consumers=("init",), **kwargs)
