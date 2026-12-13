"""`migrate apply --home` takes the pre-migration backup through maintenance (STORAGE-10).

Acceptance: a profile target (storage.json) backs up before the first pending file, under the
migration lock; a backup that cannot be taken refuses the run (exit 4) and applies nothing;
``--no-backup`` skips it. The dump itself is replaced by a recorder: these tests check the
wiring, and ``test_maintenance.py`` covers the dump. Synthetic data only; ``pytest --postgres``.
"""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.localdb import maintenance, migrate

from . import test_sync_store as sync_tests

schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
postgres = pytest.mark.postgres


@pytest.fixture
def profile(pg, postgres_server, postgres_roles, schema_dir, tmp_path, monkeypatch):
    """A synthetic profile pointing at the test database, one migration behind."""
    home = tmp_path / "profile"
    storage = home / "storage" / "secrets"
    storage.mkdir(parents=True)
    (home / "store-key").write_bytes(sync_tests.STORE_KEY)
    for name, role in (("app", postgres_roles.app), ("migrator", postgres_roles.migrator)):
        (storage / f"{name}-password").write_text(postgres_roles.passwords[role])
    settings = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": postgres_server.host,
            "port": postgres_server.port,
            "database": pg.database.name,
            "migrator_role": postgres_roles.migrator,
            "migrator_password_file": "secrets/migrator-password",
            "app_role": postgres_roles.app,
            "app_password_file": "secrets/app-password",
        },
        "qdrant": {
            "url": "http://127.0.0.1:1",
            "api_key_file": "secrets/qdrant-api-key",
            "read_key_file": "secrets/qdrant-read-key",
        },
        "backup": {"root": str(tmp_path / "backups"), "key_file": "secrets/backup-key"},
    }
    (home / "storage" / "storage.json").write_text(json.dumps(settings), encoding="utf-8")
    directory = tmp_path / "migrations"
    shutil.copytree(schema_dir, directory)
    newest = max(int(path.name[:4]) for path in directory.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    (directory / f"{newest + 1:04d}_synthetic_future.sql").write_text(
        "CREATE TABLE health.synthetic_future (id integer);\n", encoding="utf-8"
    )
    calls: list[dict] = []

    def backup_database(source, *, backup_key, root, kind, stamp):
        with pg.admin() as conn:
            exists = conn.execute(
                "SELECT to_regclass('health.synthetic_future') IS NOT NULL"
            ).fetchone()[0]
        calls.append({"database": source.database, "kind": kind, "applied": exists})
        return SimpleNamespace(path=Path(root) / "synthetic-pre-migration.phbak")

    monkeypatch.setattr(maintenance, "read_backup_key", lambda _path: bytes(32))
    monkeypatch.setattr(maintenance, "check_backup_root", lambda root, *_a, **_k: Path(root))
    monkeypatch.setattr(maintenance, "backup_database", backup_database)
    monkeypatch.setattr(migrate.shutil, "which", lambda _name: "docker")
    return SimpleNamespace(home=home, directory=directory, calls=calls, pg=pg)


def apply(profile, *more: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = migrate.main(
        ["apply", "--home", str(profile.home), "--migrations-dir", str(profile.directory), *more],
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def applied(profile) -> bool:
    return profile.pg.one("SELECT to_regclass('health.synthetic_future') IS NOT NULL")[0]


@postgres
def test_a_profile_apply_backs_up_before_the_first_pending_file(profile):
    code, out, err = apply(profile)
    assert code == migrate.EXIT_OK, err
    assert profile.calls == [
        {"database": profile.pg.database.name, "kind": "pre-migration", "applied": False}
    ]
    assert "pre-migration backup synthetic-pre-migration.phbak" in out
    assert applied(profile)
    # Nothing pending: no second backup.
    assert apply(profile)[0] == migrate.EXIT_OK
    assert len(profile.calls) == 1


@postgres
def test_a_failed_backup_refuses_the_run_and_applies_nothing(profile, monkeypatch):
    def failing(*_args, **_kwargs):
        raise maintenance.MaintenanceError("synthetic dump failure")

    monkeypatch.setattr(maintenance, "backup_database", failing)
    code, _, err = apply(profile)
    assert code == migrate.EXIT_REFUSED
    assert "pre-migration backup failed" in err and "nothing was changed" in err
    assert not applied(profile)
    monkeypatch.setattr(migrate.shutil, "which", lambda _name: None)
    code, _, err = apply(profile)
    assert code == migrate.EXIT_REFUSED and "Docker CLI" in err
    assert not applied(profile)


@postgres
def test_no_backup_skips_the_profile_backup(profile):
    code, out, err = apply(profile, "--no-backup")
    assert code == migrate.EXIT_OK, err
    assert profile.calls == [] and "pre-migration backup" not in out
    assert applied(profile)
