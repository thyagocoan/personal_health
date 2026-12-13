"""The legacy migration framework (CONT-13a; CONTAINER_PLATFORM.md 9.2 phases A to D and F).

Every legacy profile here is a temporary directory filled with synthetic data through the legacy
stores' own APIs; nothing reads a real profile, contacts a running service or a network. Tests
that need PostgreSQL (``--postgres``) use the disposable ``phi_test_*`` databases of
``tests/unit/localdb_support.py`` (health) and ``conftest.py`` (ops).

Covered: the three job kinds (``web_allowed=false``, one exclusive group, the mode parameter, the
registry and the scratch start hook and counter); the count-key allowlists ``init`` seeds and the
``ops.migration_step`` log as ``phi_ops_health``; phase A (archive written and verified, tamper
and wrong-key detection, ``backups/`` left out, names outside backup retention); phase B (the
private copy and ``legacy_changed``); phase F (scratch emptied, the System page warning); the dry
run and apply over the Apple store with resume and refusals; the command line reports codes and
integers only.
"""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.localdb import maintenance
from api.platform import intervals_jobspec, jobs, legacy_import, ops_store, roles
from api.platform.legacy_import import (
    KIND_BACKUP,
    KIND_IMPORT,
    KIND_VERIFY,
    Context,
    MemoryStepLog,
    MigrationError,
)
from api.sync_store import SyncStore as SqliteSyncStore

UNIT_TESTS = Path(__file__).resolve().parents[2] / "unit"
if str(UNIT_TESTS) not in sys.path:
    sys.path.insert(0, str(UNIT_TESTS))

import localdb_support

STORE_KEY = localdb_support.STORE_KEY
# The PostgreSQL fixtures, bound by name so pytest finds them here.
local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template

MIGRATOR, DASHBOARD, RESEARCH, HEALTH, RECEIVER = roles.OPS_ROLES
BACKUP_KEY = bytes(range(101, 133))
CANARY = "synthetic_canary_l13f"
STAMP = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)
postgres = pytest.mark.postgres


def reading(value: int, minute: int = 0) -> dict:
    return {
        "kind": "metric",
        "name": "heart_rate",
        "value": value,
        "unit": "count/min",
        "start": f"2026-10-04T08:{minute:02d}:00+11:00",
        "source": CANARY,
    }


@pytest.fixture
def profile(tmp_path) -> Path:
    """A synthetic legacy profile: an Apple store, settings, a backups folder to leave out."""
    home = tmp_path / "legacy-profile"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    store = SqliteSyncStore(home)
    store.initialize()
    store.save("apple", [reading(60), reading(61, 5)])
    (home / "settings.json").write_text(json.dumps({"synthetic": True}), encoding="utf-8")
    (home / "nested").mkdir()
    (home / "nested" / "note.txt").write_text("synthetic", encoding="utf-8")
    (home / "backups").mkdir()
    (home / "backups" / "old.sqlite3").write_bytes(b"synthetic backup, never archived")
    return home


@pytest.fixture
def dirs(tmp_path):
    scratch = tmp_path / "scratch"
    backups = tmp_path / "backups-root"
    scratch.mkdir()
    backups.mkdir()
    return scratch, backups


def backup(profile: Path, backups: Path, moment: datetime = STAMP) -> Path:
    legacy_import.legacy_backup(profile, backups, BACKUP_KEY, now=lambda: moment)
    return legacy_import.newest_legacy_manifest(backups)


# --------------------------------------------------------------------------- job kinds


def test_job_kinds_are_never_web_allowed_and_share_the_storage_group():
    specs = {spec.kind: spec for spec in legacy_import.JOBS}
    assert set(specs) == {KIND_BACKUP, KIND_IMPORT, KIND_VERIFY}
    for spec in specs.values():
        assert spec.worker == "health" and spec.web_allowed is False
        assert spec.exclusive_group == "storage" and not spec.schedulable
        assert spec.argv[0] == "api.platform.legacy_import"
    assert specs[KIND_IMPORT].db_roles == specs[KIND_VERIFY].db_roles == ("phi_app",)
    assert specs[KIND_BACKUP].secret_names == ("backup-key",)
    argv = jobs.build_argv(specs[KIND_IMPORT], {"mode": "apply"}, python="python")
    assert argv[-3:] == ["sqlite-import", "--mode", "apply"]
    with pytest.raises(jobs.ParamsError):
        jobs.validate_params(specs[KIND_IMPORT], {"mode": "drop_everything"})
    with pytest.raises(jobs.SpecError):
        jobs.JobSpec(
            kind="migration.sneaky",
            worker="health",
            argv=("api.platform.x",),
            max_minutes=5,
            web_allowed=True,
        )


def test_the_registry_takes_the_module_with_its_hook_and_counter():
    registry = jobs.build_registry([intervals_jobspec, legacy_import])
    assert {KIND_BACKUP, KIND_IMPORT, KIND_VERIFY} <= set(registry.jobs)
    assert [hook.name for hook in registry.start_hooks if hook.worker == "health"] == [
        "migration_scratch"
    ]
    assert "migration_scratch_entries" in registry.count_keys()["counters:health-worker"]


def test_count_key_allowlists_cover_every_store_and_importer():
    keys = legacy_import.MIGRATION_COUNT_KEYS
    assert set(keys) == {f"migration:{s}" for s in (*legacy_import.STORES, "secrets")}
    pattern = ops_store.COUNT_KEY if hasattr(ops_store, "COUNT_KEY") else None
    for scope, names in keys.items():
        # CUTOVER-FIX-1: the refusal reasons take the allowlist past 64 keys; one step document
        # still holds at most 64 (``_allowed_counts`` fits the reasons into what is left).
        plain = [name for name in names if not name.startswith(("refused_", "dropped_"))]
        assert len(names) == len(set(names)) and len(plain) <= 64, scope
        assert {"files", "file_bytes", "present", "target_rows"} <= set(names)
        if pattern is not None:
            assert all(pattern.fullmatch(name) for name in names), scope
    importers = legacy_import.importers()
    for store, importer in importers.items():
        assert set(importer.count_keys) <= set(keys[f"migration:{store}"])
    assert set(legacy_import.RECORD_SECTIONS["clinical"]) <= set(keys["migration:clinical"])
    # CONT-13e D3: phase E's counts are kept in every store's rows, never in the secrets scope.
    from api.platform import legacy_verify

    for store in legacy_import.STORES:
        assert set(legacy_verify.COUNT_KEYS) <= set(keys[f"migration:{store}"]), store
    assert set(legacy_verify.COUNT_KEYS) & set(keys["migration:secrets"]) <= {"present"}


def test_verify_counts_reach_the_step_log():
    """CONT-13e D3: ``_allowed_counts`` keeps the verify counts (integers only)."""
    log = MemoryStepLog()
    log.record(
        "apple",
        "e",
        "done",
        {"digest_total": 7, "digest_matches": 7, "conflict_floor": 4, "checks": True, "x": 1},
        digest_matches=7,
        digest_total=7,
    )
    assert log.rows[("apple", "e")]["counts"] == {
        "digest_total": 7,
        "digest_matches": 7,
        "conflict_floor": 4,
    }


class RecordingReporter:
    def __init__(self, allowed) -> None:
        self.allowed = frozenset(allowed)
        self.updates: list[dict] = []
        self.lines: list[tuple[str, str]] = []

    def progress(self, *, phase, step, steps, counts, force):
        if set(counts) - self.allowed:
            raise ValueError("count_key_unknown")  # as progress.check_counts
        self.updates.append(dict(counts))

    def log(self, code, counts=None, *, level="info"):
        self.lines.append((code, level))


def _context(tmp_path, reporter=None) -> Context:
    return Context(
        legacy_profile=tmp_path / "profile",
        scratch=tmp_path / "scratch",
        backup_root=tmp_path / "backups",
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        reporter=reporter,
    )


def test_the_digest_pair_reaches_the_verify_runs_progress(tmp_path):
    """CONT-13e D2: the verify JobSpec declares the pair and ``Context.progress`` passes it."""
    registry = jobs.build_registry([legacy_import])
    verify_keys = registry.jobs[KIND_VERIFY].counter_keys
    assert {"digest_total", "digest_matches"} <= set(verify_keys)
    reporter = RecordingReporter(verify_keys)
    counts = {"stores": 2, "stores_done": 1, "digest_total": 9, "digest_matches": 8}
    _context(tmp_path, reporter).progress("migration.verify", 1, 2, {**counts, "other": 1})
    assert reporter.updates == [counts]
    # A run whose spec lacks the pair (the import) still gets the rest of the update.
    reporter = RecordingReporter(registry.jobs[KIND_IMPORT].counter_keys)
    _context(tmp_path, reporter).progress("migration.apply", 1, 2, counts)
    assert reporter.updates == [{"stores": 2, "stores_done": 1}]


@pytest.mark.parametrize(
    ("environ", "expected", "configured"),
    [
        ({"PHI_TZ": "Australia/Sydney"}, "Australia/Sydney", True),
        ({}, "UTC", False),
        ({"PHI_TZ": "Not/AZone"}, "UTC", False),
        ({"PHI_TZ": "../etc/passwd"}, "UTC", False),
    ],
)
def test_the_verify_zone_is_the_owners_phi_tz(environ, expected, configured):
    zone, used = legacy_import.verify_zone(environ)
    assert (zone.key, used) == (expected, configured)


@pytest.mark.parametrize(
    ("environ", "expected", "lines"),
    [
        ({"PHI_TZ": "Europe/London"}, "Europe/London", []),
        ({}, "UTC", [("verify_zone_utc", "warn")]),
    ],
)
def test_run_verify_passes_the_zone_and_logs_the_utc_fallback(
    tmp_path, monkeypatch, environ, expected, lines
):
    """CONT-13e: the verify reads use ``PHI_TZ``; without it, UTC and a ``job_log`` code."""
    from api.platform import legacy_verify

    seen = []
    monkeypatch.setattr(legacy_import, "check_target", lambda pool: None)
    monkeypatch.setattr(legacy_import, "_copy_phase", lambda context, report: {})
    monkeypatch.setattr(
        legacy_verify, "verify", lambda context, *, zone: seen.append(zone.key) or "report"
    )
    reporter = RecordingReporter(())
    assert legacy_import.run_verify(_context(tmp_path, reporter), environ=environ) == "report"
    assert seen == [expected]
    assert reporter.lines == lines


# --------------------------------------------------------------------------- phase F


def test_scratch_is_emptied_but_kept_and_warned_about(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "records.sqlite3").write_bytes(b"synthetic")
    (scratch / "folder").mkdir()
    (scratch / "folder" / "inner").write_bytes(b"synthetic")
    assert legacy_import.scratch_entries(scratch) == 2
    assert legacy_import.scratch_warnings({"migration_scratch_entries": 2}) == [
        "migration_scratch_not_empty"
    ]
    assert legacy_import.clean_scratch(scratch) == 2
    assert scratch.is_dir() and legacy_import.scratch_entries(scratch) == 0
    assert legacy_import.scratch_warnings({"migration_scratch_entries": 0}) == []
    assert legacy_import.scratch_warnings({}) == []
    assert legacy_import.scratch_warnings({"migration_scratch_entries": True}) == []
    assert legacy_import.scratch_entries(tmp_path / "absent") == 0
    # The worker's start hook and heartbeat counter use the container mount point.
    monkeypatch.setattr(legacy_import, "SCRATCH", scratch)
    (scratch / "left-over").write_bytes(b"synthetic")
    (source,) = legacy_import.COUNTER_SOURCES
    assert source.read() == {"migration_scratch_entries": 1}
    (hook,) = legacy_import.START_HOOKS
    hook.run()
    assert source.read() == {"migration_scratch_entries": 0}


def test_scratch_that_is_a_link_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep").write_bytes(b"synthetic")
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links need privileges here")
    with pytest.raises(MigrationError) as caught:
        legacy_import.clean_scratch(link)
    assert caught.value.code == "scratch_invalid"
    assert (real / "keep").exists()


# --------------------------------------------------------------------------- phase A


def test_legacy_backup_is_written_verified_and_outside_retention(profile, dirs):
    _, backups = dirs
    counts = legacy_import.legacy_backup(profile, backups, BACKUP_KEY, now=lambda: STAMP)
    names = sorted(p.name for p in backups.iterdir())
    assert names == [
        "legacy-profile-20261212T093000Z.manifest.json",
        "legacy-profile-20261212T093000Z.tar.enc",
    ]
    assert not any(maintenance.BACKUP_NAME.fullmatch(name) for name in names)
    document = legacy_import.open_legacy_manifest(backups / names[0], BACKUP_KEY)
    files = {entry["name"] for entry in document["files"]}
    assert files == {"store-key", "records.sqlite3", "settings.json", "nested/note.txt"}
    assert counts["files"] == 4 and counts["file_bytes"] == sum(
        entry["size"] for entry in document["files"]
    )
    raw = (backups / names[1]).read_bytes()
    assert CANARY.encode() not in raw and b"synthetic backup" not in raw
    assert CANARY not in (backups / names[0]).read_text(encoding="utf-8")
    if os.name != "nt":
        assert (backups / names[1]).stat().st_mode & 0o777 == 0o600
    assert legacy_import.verify_legacy_backup(backups / names[0], BACKUP_KEY) == {
        "files": 4,
        "file_bytes": counts["file_bytes"],
    }
    with pytest.raises(MigrationError) as caught:
        legacy_import.legacy_backup(profile, backups, BACKUP_KEY, now=lambda: STAMP)
    assert caught.value.code == "legacy_backup_exists"


def test_a_tampered_archive_or_manifest_or_wrong_key_is_detected(profile, dirs):
    _, backups = dirs
    manifest = backup(profile, backups)
    archive = manifest.with_name(manifest.name.replace(".manifest.json", ".tar.enc"))
    with pytest.raises(MigrationError) as caught:
        legacy_import.verify_legacy_backup(manifest, bytes(32))
    assert caught.value.code == "legacy_manifest_invalid"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["files"][0]["size"] += 1
    forged = manifest.with_name("legacy-profile-20261212T093001Z.manifest.json")
    forged.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(MigrationError) as caught:
        legacy_import.verify_legacy_backup(forged, BACKUP_KEY)
    assert caught.value.code == "legacy_manifest_invalid"
    forged.unlink()
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 1
    archive.write_bytes(bytes(data))
    with pytest.raises(MigrationError) as caught:
        legacy_import.verify_legacy_backup(manifest, BACKUP_KEY)
    assert caught.value.code == "legacy_backup_invalid"


def test_missing_profile_backup_root_or_backup_are_refused(tmp_path, dirs):
    _, backups = dirs
    for args, code in (
        ((tmp_path / "absent", backups), "legacy_profile_missing"),
        ((tmp_path, tmp_path / "absent"), "backup_root_missing"),
    ):
        with pytest.raises(MigrationError) as caught:
            legacy_import.legacy_backup(*args, BACKUP_KEY)
        assert caught.value.code == code
    with pytest.raises(MigrationError) as caught:
        legacy_import.newest_legacy_manifest(backups)
    assert caught.value.code == "legacy_backup_missing"


# --------------------------------------------------------------------------- phase B


def test_private_copy_matches_the_manifest_or_is_refused(profile, dirs):
    scratch, backups = dirs
    manifest = legacy_import.open_legacy_manifest(backup(profile, backups), BACKUP_KEY)
    copied = legacy_import.private_copy(profile, scratch, manifest)
    assert copied["apple"]["present"] == 1 and copied["apple"]["files"] >= 1
    assert copied["clinical"] == {"present": 0, "files": 0, "file_bytes": 0}
    assert (scratch / "records.sqlite3").read_bytes() == (profile / "records.sqlite3").read_bytes()
    legacy_import.clean_scratch(scratch)
    # The legacy store changed after the archive: nothing may be imported from it.
    SqliteSyncStore(profile).save("apple", [reading(62, 10)])
    with pytest.raises(MigrationError) as caught:
        legacy_import.private_copy(profile, scratch, manifest)
    assert caught.value.code == "legacy_changed"
    legacy_import.clean_scratch(scratch)
    # A store file the archive does not hold.
    (profile / "journal.sqlite3").write_bytes(b"synthetic")
    manifest = legacy_import.open_legacy_manifest(
        backup(profile, backups, STAMP + timedelta(seconds=1)), BACKUP_KEY
    )
    (profile / "medicines.sqlite3").write_bytes(b"synthetic")
    with pytest.raises(MigrationError) as caught:
        legacy_import.private_copy(profile, scratch, manifest)
    assert caught.value.code == "legacy_changed"


# --------------------------------------------------------------------------- phases C and D


@pytest.fixture
def context(profile, dirs, local_store):
    scratch, backups = dirs
    backup(profile, backups)
    pool = local_store.pool().open()
    try:
        yield Context(
            legacy_profile=profile,
            scratch=scratch,
            backup_root=backups,
            backup_key=BACKUP_KEY,
            root_key=STORE_KEY,
            pool=pool,
            now=lambda: STAMP,
            stores=("apple", "journal"),
        )
    finally:
        pool.close()


@postgres
def test_dry_run_counts_and_writes_nothing(context, local_store):
    report = legacy_import.dry_run(context)
    assert report.exit_code == 0 and report.error_codes == []
    apple = report.stores["apple"]
    assert apple["records"] == 2 and apple["refused"] == apple["decrypt_failures"] == 0
    assert apple["target_rows"] == 0 and apple["estimated_seconds"] >= 1
    assert report.stores["journal"]["present"] == 0
    assert context.steps.state("apple", "b") == "done"
    assert context.steps.state("apple", "c") == "done"
    assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]
    assert CANARY not in json.dumps(report.document("sqlite_import"))


@postgres
def test_apply_imports_skips_done_stores_and_refuses_a_filled_target(context, local_store):
    report = legacy_import.apply(context)
    assert report.exit_code == 0, report.error_codes
    assert context.steps.state("apple", "d") == "done"
    assert context.steps.state("journal", "d") == "skipped"
    assert local_store.rows("SELECT count(*) FROM health.health_sample") == [(2,)]
    legacy_import.clean_scratch(context.scratch)
    # A re-run resumes: the done store is skipped, not imported twice.
    again = legacy_import.apply(context)
    assert again.exit_code == 0 and again.stores["apple"] == {"present": 1}
    assert local_store.rows("SELECT count(*) FROM health.health_sample") == [(2,)]
    legacy_import.clean_scratch(context.scratch)
    # Without the step log the filled target refuses the store; the run is partial.
    context.steps = MemoryStepLog()
    refused = legacy_import.apply(context)
    assert refused.exit_code == jobs.EXIT_PARTIAL
    assert refused.error_codes == ["apple:target_not_empty"]
    assert context.steps.state("apple", "d") == "failed"
    legacy_import.clean_scratch(context.scratch)
    dry = legacy_import.dry_run(context)
    assert dry.exit_code == jobs.EXIT_CONFIG and "apple:target_not_empty" in dry.error_codes


@postgres
def test_global_refusals_stop_apply_before_any_write(context, local_store):
    spool = context.legacy_profile / "spool"
    spool.mkdir()
    (spool / "20261212T093000123456Z-0123456789abcdef.spool").write_bytes(b"synthetic")
    (context.legacy_profile / "store-key").write_bytes(bytes(32))
    report = legacy_import.apply(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert report.error_codes == ["legacy_spool_not_empty", "store_key_differs"]
    assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]
    assert context.steps.state("apple", "d") is None


@postgres
def test_a_wrong_target_key_is_refused_by_the_pool_check(context, local_store):
    context.pool.close()
    context.pool = local_store.pool(root_key=bytes(32)).open()
    with pytest.raises(MigrationError) as caught:
        legacy_import.dry_run(context)
    assert caught.value.code == "key_mismatch"


@postgres
def test_step_log_rows_in_ops_as_the_health_role(ops_db, ops_cluster):
    ops_cluster.reset()
    registry = jobs.build_registry([intervals_jobspec, legacy_import])
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(
            conn, registry, extra_count_keys=legacy_import.MIGRATION_COUNT_KEYS
        )
    with ops_db.connect(HEALTH) as conn:
        log = legacy_import.OpsStepLog(conn)
        assert log.state("apple", "d") is None
        log.record("apple", "d", "running", {"files": 1, "records": 2, CANARY: 3, "rows": True})
        log.record("apple", "d", "done", {"files": 1, "records": 2, "samples_new": 2})
        log.record("clinical", "e", "done", {"rows": 4}, digest_matches=3, digest_total=3)
        assert log.state("apple", "d") == "done"
        rows = conn.execute(
            "SELECT store, phase, state, counts, digest_matches, digest_total"
            " FROM ops.migration_step ORDER BY store"
        ).fetchall()
    assert rows == [
        ("apple", "d", "done", {"files": 1, "records": 2, "samples_new": 2}, None, None),
        ("clinical", "e", "done", {"rows": 4}, 3, 3),
    ]


@postgres
def test_refusal_reasons_reach_ops_within_the_document_limits(ops_db, ops_cluster):
    """CUTOVER-FIX-1: init seeds every reason key; the trigger takes a dry run's reasons, and a
    document naming every allowed key at its largest value still fits (reasons give way)."""
    ops_cluster.reset()
    registry = jobs.build_registry([intervals_jobspec, legacy_import])
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(
            conn, registry, extra_count_keys=legacy_import.MIGRATION_COUNT_KEYS
        )
    found = {
        "documents": 13, "clinical_document": 12, "results": 76, "lab_result": 22,
        "refused": 55, "refused_document_content_duplicate": 1,
        "refused_result_document_refused": 54,
    }  # fmt: skip
    with ops_db.connect(HEALTH) as conn:
        log = legacy_import.OpsStepLog(conn)
        log.record("clinical", "c", "failed", found)
        for store in legacy_import.STORES[1:]:
            every = dict.fromkeys(
                legacy_import.MIGRATION_COUNT_KEYS[f"migration:{store}"], 2**53 - 1
            )
            log.record(store, "b", "done", every)  # the trigger refuses an oversized document
        rows = dict(
            conn.execute(
                "SELECT store, counts FROM ops.migration_step WHERE phase = 'c'"
            ).fetchall()
        )
        sizes = conn.execute(
            "SELECT max((SELECT count(*) FROM jsonb_object_keys(counts))),"
            " max(pg_column_size(counts)) FROM ops.migration_step WHERE phase = 'b'"
        ).fetchone()
    assert rows == {"clinical": found}
    assert sizes[0] <= legacy_import.STEP_MAX_KEYS and sizes[1] <= legacy_import.STEP_MAX_BYTES


# --------------------------------------------------------------------------- command line


def test_command_line_backup_reports_codes_and_empties_scratch(profile, dirs, monkeypatch):
    scratch, backups = dirs
    key = dirs[1].parent / "backup-key"
    key.write_bytes(BACKUP_KEY)
    monkeypatch.setenv(jobs.secret_env_name("backup-key"), str(key))
    (scratch / "left-over").write_bytes(b"synthetic")
    out = io.StringIO()
    code = legacy_import.main(
        [
            "legacy-backup",
            "--legacy-profile",
            str(profile),
            "--backup-root",
            str(backups),
            "--scratch",
            str(scratch),
        ],
        out=out,
    )
    document = json.loads(out.getvalue())
    assert code == 0 and document["error_codes"] == []
    assert document["stores"]["all"]["files"] == 4
    assert legacy_import.scratch_entries(scratch) == 0
    assert CANARY not in out.getvalue()


def test_command_line_without_keys_is_refused_by_code(profile, dirs, monkeypatch):
    scratch, backups = dirs
    monkeypatch.delenv(jobs.secret_env_name("backup-key"), raising=False)
    out = io.StringIO()
    code = legacy_import.main(
        [
            "sqlite-import",
            "--mode",
            "apply",
            "--legacy-profile",
            str(profile),
            "--backup-root",
            str(backups),
            "--scratch",
            str(scratch),
        ],
        out=out,
    )
    assert code == jobs.EXIT_CONFIG
    assert json.loads(out.getvalue())["error_codes"] == ["key_unreadable"]
    assert jobs.child_error_codes(out.getvalue()) == ["key_unreadable"]
