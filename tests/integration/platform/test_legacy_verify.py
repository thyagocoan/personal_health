"""Phase E of the legacy migration: verification in memory (CONT-13d; CONTAINER_PLATFORM.md 9.3).

Run with ``--postgres``. One synthetic legacy profile goes through every legacy write path of
every store, reusing the fills of the CONT-13a/b/c suites (``test_legacy_apple``,
``test_legacy_clinical``, ``test_legacy_records``): Apple samples, sleep, workouts with details,
daily-total labels and conflicts; clinical documents, reviews, a cross-check through a fake
transport (no network), results, checklist items, sends, a reminder, calendar entries and exam
plans; the profile with its plan, revisions and training preference; medicines and doses;
journal notes; nutrition planning. It is backed up (phase A), imported (phases B and D) into a
disposable ``phi_test_*`` database, and verified (phases B and E).

Covered: a clean import verifies with every unit equal and each known difference named and
counted; one changed field in each store (Apple sample, workout, clinical result, document
bytes, profile, training plan day, medicine dose, journal entry, planning row) is detected and
fails only its store; an extra or missing row and an unlisted difference fail; a store with no
legacy file is skipped only when its target is empty; a wrong key never verifies as equal;
verification writes nothing to ``phi_local``; the reporting zone across a DST change; the
``ops.migration_step`` rows as ``phi_ops_health``; reports, codes and step rows hold counts only.
"""

from __future__ import annotations

import http.client
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from api import (
    medicines,
    openrouter_client,
    panel_crosscheck,
    personal_clinical,
    personal_profile,
    training_preferences,
)
from api import sync_store as sqlite_sync
from api.localdb.clinical_store import ClinicalStore
from api.localdb.journal_store import JournalStore
from api.personal_profile import ProfileStore as SqliteProfileStore
from api.platform import intervals_jobspec, jobs, legacy_import, legacy_verify, ops_store, roles
from api.platform.legacy_import import Context, MemoryStepLog

HERE = Path(__file__).resolve().parent
UNIT_TESTS = HERE.parents[1] / "unit"
for folder in (UNIT_TESTS, HERE):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import localdb_support
import test_legacy_apple as apple_case
import test_legacy_clinical as clinical_case
import test_legacy_records as records_case

STORE_KEY = localdb_support.STORE_KEY
# The PostgreSQL fixtures, bound by name so pytest finds them here.
local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template
env_file = clinical_case.env_file

pytestmark = pytest.mark.postgres

MIGRATOR, DASHBOARD, RESEARCH, HEALTH, RECEIVER = roles.OPS_ROLES
T0 = datetime(2025, 3, 1, 8, 0, 0, 125000, tzinfo=UTC)
VERIFY_AT = datetime(2026, 10, 4, 2, 0, tzinfo=UTC)  # 13:00 in Sydney, the day DST starts
BACKUP_KEY = bytes(range(61, 93))
CANARY = "synthetic_canary_l13d"
ALL = legacy_import.STORES
RECORD_STORES = ("clinical", "profile", "medicines", "journal", "planning")


class Clock:
    """One clock for every legacy store's writes, the import and the verification.

    With ``ticking`` every reading moves it on by a millisecond, as a real clock moves between
    the legacy and the target read of one check.
    """

    def __init__(self) -> None:
        self.current = T0
        self.ticking = False
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                current = clock.now()
                return current.astimezone(tz) if tz is not None else current

        self.datetime = Frozen

    def now(self) -> datetime:
        if self.ticking:
            self.current += timedelta(milliseconds=1)
        return self.current

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)

    def tick(self) -> None:
        self.current += timedelta(minutes=7, microseconds=11)


@pytest.fixture(autouse=True)
def no_network(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    for module in (
        personal_clinical,
        panel_crosscheck,
        personal_profile,
        training_preferences,
        medicines,
        sqlite_sync,
    ):
        monkeypatch.setattr(module, "datetime", clock.datetime)
    return clock


@pytest.fixture
def home(tmp_path) -> Path:
    path = tmp_path / "legacy-profile"
    path.mkdir()
    (path / "store-key").write_bytes(STORE_KEY)
    return path


@pytest.fixture
def pool(local_store):
    opened = local_store.pool().open()
    try:
        yield opened
    finally:
        opened.close()


def fill(home: Path, clock: Clock, env: Path, stores=ALL) -> None:
    """The legacy stores named, filled through their own APIs with synthetic records."""
    if "profile" in stores:
        records_case.fill_profile(home, clock)
    if "medicines" in stores:
        records_case.fill_medicines(home, clock)
    if "journal" in stores:
        records_case.fill_journal(home, clock)
    if "planning" in stores:
        records_case.fill_planning(home, clock)
    if "clinical" in stores:
        clinical_case.fill(home, env, clock)
    if "apple" in stores:
        apple_case.fill(apple_case.Legacy(home, clock))


def migrate(home: Path, tmp_path: Path, pool, clock: Clock, stores=ALL) -> Context:
    """Phase A, then phases B and D into the test database; scratch emptied as phase F does."""
    scratch, backups = tmp_path / "scratch", tmp_path / "backups-root"
    scratch.mkdir()
    backups.mkdir()
    legacy_import.legacy_backup(home, backups, BACKUP_KEY, now=lambda: VERIFY_AT)
    clock.current = VERIFY_AT
    context = Context(
        legacy_profile=home,
        scratch=scratch,
        backup_root=backups,
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        pool=pool,
        now=clock.now,
        stores=tuple(stores),
    )
    report = legacy_import.apply(context)
    assert report.exit_code == 0, report.error_codes
    legacy_import.clean_scratch(scratch)
    return context


def run(context: Context, **options) -> legacy_import.Report:
    """Phases B and E as the job runs them, then phase F."""
    try:
        if options:
            legacy_import._copy_phase(context, legacy_import.Report())
            return legacy_verify.verify(context, **options)
        return legacy_import.run_verify(context)
    finally:
        assert not (context.scratch / "store-key").exists()
        legacy_import.clean_scratch(context.scratch)


def assert_counts_only(report: legacy_import.Report, steps) -> None:
    document = json.dumps(report.document("verify"), sort_keys=True)
    assert CANARY not in document
    for code in report.error_codes:
        assert all(c.isalnum() or c in "_:-" for c in code), "codes only"
    for store, counts in report.stores.items():
        assert store in ALL
        assert all(type(value) is int and value >= 0 for value in counts.values())
    if isinstance(steps, MemoryStepLog):
        for (_, phase), row in steps.rows.items():
            assert CANARY not in json.dumps(row, default=str)
            if phase == "e" and row["state"] != "running":
                assert type(row["digest_total"]) is int
                assert 0 <= row["digest_matches"] <= row["digest_total"]


def table_snapshot(local_store) -> dict[str, list]:
    """Every row of every table of the six stores (identity and history tables aside)."""
    from api.localdb.maintenance import RESET_SCOPES

    tables = sorted({table for scope in ALL for table in RESET_SCOPES[scope]})
    found = {}
    for table in tables:
        rows = local_store.rows(f"SELECT * FROM health.{table}")  # noqa: S608, RUF100
        found[table] = sorted(repr(row) for row in rows)
    return found


# --------------------------------------------------------------------------- equal stores


def test_a_clean_import_verifies_equal_with_each_known_difference_counted(
    home, tmp_path, pool, clock, env_file, local_store
):
    fill(home, clock, env_file)
    context = migrate(home, tmp_path, pool, clock)
    before = table_snapshot(local_store)
    clock.ticking = True
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    assert report.error_codes == []
    for store in ALL:
        counts = report.stores[store]
        assert counts["present"] == 1, store
        assert counts["digest_total"] == counts["digest_matches"] > 0, store
        assert counts["differences"] == counts["checks_failed"] == 0, store
        assert context.steps.state(store, "e") == "done", store
        row = context.steps.rows[(store, "e")]
        assert row["digest_matches"] == row["digest_total"] == counts["digest_total"]
    apple, clinical = report.stores["apple"], report.stores["clinical"]
    # 400 days of status, every family's history, records, labels, originals, workouts.
    assert apple["digest_total"] > legacy_verify.STATUS_DAYS
    assert apple["workout_refs"] == 3  # strength, indoor walk, plain walk (Strava has none)
    assert clinical["followup_ids_rekeyed"] >= 2 and clinical["calendar_uids_rekeyed"] == 2
    assert clinical["followup_orphans"] == 1  # the deleted request's checklist item
    assert clinical["document_date_source"] >= 1  # the owner-dated lab report
    for store in ("profile", "medicines", "journal", "planning"):
        assert not set(report.stores[store]) & {"workout_refs", "followup_ids_rekeyed"}
    # Verification reads only: every write a read makes (calendar stamps) is rolled back.
    assert table_snapshot(local_store) == before
    assert_counts_only(report, context.steps)


def test_the_reporting_zone_across_a_dst_change_verifies_equal(
    home, tmp_path, pool, clock, env_file
):
    fill(home, clock, env_file, ("apple", "medicines"))
    context = migrate(home, tmp_path, pool, clock, ("apple", "medicines"))
    report = run(context, zone=ZoneInfo("Australia/Sydney"))
    assert report.exit_code == 0, report.error_codes
    assert all(
        report.stores[s]["digest_matches"] == report.stores[s]["digest_total"]
        for s in context.stores
    )


class FakeReporter:
    """The run's progress and log lines, with the verify JobSpec's declared keys."""

    def __init__(self) -> None:
        self.allowed = frozenset(
            jobs.build_registry([legacy_import]).jobs[legacy_import.KIND_VERIFY].counter_keys
        )
        self.updates: list[dict] = []
        self.lines: list[tuple[str, str]] = []

    def progress(self, *, phase, step, steps, counts, force):
        assert set(counts) <= self.allowed  # a real reporter refuses the whole update otherwise
        self.updates.append({"phase": phase, "step": step, "steps": steps, **counts})

    def log(self, code, counts=None, *, level="info"):
        self.lines.append((code, level))


def set_conflict_floor(home: Path, floor: int) -> None:
    """The count-only ``workout_conflicts`` an older SQLite version wrote, sealed as it did."""
    import sqlite3
    from contextlib import closing

    store = sqlite_sync.SyncStore(home)
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        connection.execute(
            "INSERT INTO metadata VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET data=excluded.data",
            store._sealed_metadata("workout_conflicts", str(floor)),
        )


def test_the_older_conflict_floor_is_a_named_counted_allowance(
    home, tmp_path, pool, clock, env_file, local_store
):
    """CONT-13e D1: SQLite's ``status`` reports ``max(floor, identities)``; the floor's
    conflicts have no identity to carry, so the legacy figure is excused by the difference."""
    fill(home, clock, env_file, ("apple",))
    set_conflict_floor(home, 5)
    legacy = sqlite_sync.SyncStore(home)
    assert len(conflict_ids(home)) == 1
    assert legacy.status(ZoneInfo("UTC"))["workout_conflicts"] == 5
    context = migrate(home, tmp_path, pool, clock, ("apple",))
    context.reporter = FakeReporter()
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    counts = report.stores["apple"]
    assert counts["digest_matches"] == counts["digest_total"]
    assert counts["conflict_floor"] == 4  # 5 counted, 1 with an identity carried
    # D3: the ops row keeps the verify counts, the allowance with them.
    row = context.steps.rows[("apple", "e")]
    assert row["counts"]["conflict_floor"] == 4
    assert row["counts"]["digest_total"] == counts["digest_total"]
    # D2: the run's progress carries the digest pair.
    last = context.reporter.updates[-1]
    assert (last["digest_total"], last["digest_matches"]) == (
        counts["digest_total"],
        counts["digest_matches"],
    )
    # The floor excuses no conflict that has an identity: losing it still fails.
    assert _execute(local_store, "DELETE FROM health.workout_conflict") == 1
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert {"apple:differs:conflicts", "apple:differs:count:conflicts"} <= set(report.error_codes)
    assert "apple:differs:status" in report.error_codes


def plant_legacy_drafts(home: Path, change) -> str:
    """Rewrite the AI drafts of the legacy lab report (the one with a cross-check) in place,
    sealed as the SQLite store seals metadata; returns its id."""
    import sqlite3
    from contextlib import closing

    store = personal_clinical.ClinicalStore(home)
    lab = next(doc for doc in store.export_all()["documents"] if doc["fields"].get("_crosscheck"))
    fields = lab["fields"]
    fields["_model_drafts"] = change(fields["_model_drafts"])
    sealed = store._seal(personal_clinical._encoded(fields), f"metadata:{lab['id']}")
    with closing(sqlite3.connect(home / "clinical.sqlite3")) as connection, connection:
        connection.execute("UPDATE entries SET metadata = ? WHERE id = ?", (sealed, lab["id"]))
    return lab["id"]


def broken_drafts(drafts: list[dict]) -> list[dict]:
    """The stored drafts, then one of an older shape (no ``outcome``, an empty flag, a None
    range), one over the value limit, a copy of the first and an unrecognised name without its
    name mapping (converted, CUTOVER-FIX-3)."""
    model_only = next(draft for draft in drafts if draft["outcome"] == "model_only")
    older = {k: v for k, v in model_only.items() if k != "outcome"}
    older.update(name="Older shape", value="7,1", printed_flag="", reference_range=None)
    long_value = {**model_only, "name": "Long value", "value": "9" * 81}
    unmapped = {
        **model_only,
        "outcome": "unrecognised",
        "exam_key": None,
        "name": "Unmapped " + CANARY,
    }
    unmapped.pop(panel_crosscheck.NAME_MAPPING, None)
    return [*drafts, older, long_value, dict(drafts[0]), unmapped]


def test_invalid_ai_drafts_are_left_out_and_verify_equal_under_the_allowance(
    home, tmp_path, pool, clock, env_file, local_store
):
    """CUTOVER-FIX-2: a document whose AI drafts break a ``model_draft`` rule is imported with
    its review, cross-check and results; only those drafts are left out, an older-shaped one
    and an unmarked unrecognised one are converted, and verify counts both as a named
    allowance and reads equal."""
    fill(home, clock, env_file, ("clinical",))
    stored = len(
        next(
            doc
            for doc in personal_clinical.ClinicalStore(home).export_all()["documents"]
            if doc["fields"].get("_crosscheck")
        )["fields"]["_model_drafts"]
    )
    lab = plant_legacy_drafts(home, broken_drafts)
    legacy = personal_clinical.ClinicalStore(home)
    assert any(row.get("name") == "Long value" for row in legacy.review(lab)["candidates"])
    # The dry run: nothing refused, each left-out draft counted by reason.
    scratch, backups = tmp_path / "dry-scratch", tmp_path / "dry-backups"
    scratch.mkdir()
    backups.mkdir()
    legacy_import.legacy_backup(home, backups, BACKUP_KEY, now=lambda: VERIFY_AT)
    dry = Context(
        legacy_profile=home,
        scratch=scratch,
        backup_root=backups,
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        pool=pool,
        now=clock.now,
        stores=("clinical",),
    )
    checked = legacy_import.dry_run(dry)
    assert checked.exit_code == 0, checked.error_codes
    found = checked.stores["clinical"]
    assert found["refused"] == 0 and found["clinical_document"] == found["documents"]
    assert found["drafts_dropped"] == 2 and found["drafts_converted"] == 2
    assert found["model_draft"] == stored + 2
    assert {k: v for k, v in found.items() if k.startswith("dropped_")} == {
        "dropped_draft_value_too_long": 1,
        "dropped_draft_match_key_duplicate": 1,
    }
    step = dry.steps.rows[("clinical", "c")]["counts"]
    assert step["drafts_dropped"] == 2 and step["dropped_draft_value_too_long"] == 1
    legacy_import.clean_scratch(scratch)
    # The apply: the document, its results and every valid draft are written.
    context = migrate(home, tmp_path, pool, clock, ("clinical",))
    applied = context.steps.rows[("clinical", "d")]["counts"]
    assert applied["drafts_dropped"] == 2 and applied["refused"] == 0
    (tmp_path / "pg-read").mkdir()
    target = ClinicalStore(pool, home=tmp_path / "pg-read", root_key=STORE_KEY)
    names = [row["name"] for row in target.review(lab)["candidates"] if row["source"] == "model"]
    assert "Older shape" in names and "Long value" not in names
    assert any(name.startswith("Unmapped ") for name in names)
    assert target.document(lab) is not None and target.results()
    # Verify: equal under the allowance, which is counted.
    clock.ticking = True
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    counts = report.stores["clinical"]
    assert counts["digest_total"] == counts["digest_matches"]
    assert counts["drafts_dropped"] == 2 and counts["drafts_converted"] == 2
    assert context.steps.rows[("clinical", "e")]["counts"]["drafts_dropped"] == 2
    assert_counts_only(report, context.steps)


def test_the_draft_allowance_excuses_no_other_draft_change(
    home, tmp_path, pool, clock, env_file, local_store
):
    """A valid draft changed after the import still fails verify, allowance or not."""
    fill(home, clock, env_file, ("clinical",))
    plant_legacy_drafts(home, broken_drafts)
    context = migrate(home, tmp_path, pool, clock, ("clinical",))
    assert (
        _execute(
            local_store,
            "UPDATE health.model_draft SET value_text = %s WHERE (document_id, ordinal) ="
            " (SELECT document_id, max(ordinal) FROM health.model_draft GROUP BY document_id"
            " LIMIT 1)",
            "1234",
        )
        == 1
    )
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert "clinical:digest_mismatch" in report.error_codes
    assert report.stores["clinical"]["drafts_dropped"] == 2


def test_no_conflict_floor_counts_nothing(home, tmp_path, pool, clock, env_file):
    fill(home, clock, env_file, ("apple",))
    set_conflict_floor(home, 1)  # not above the identities: SQLite's status is unchanged
    context = migrate(home, tmp_path, pool, clock, ("apple",))
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    assert "conflict_floor" not in report.stores["apple"]


def conflict_ids(home: Path) -> list[bytes]:
    from api.platform import legacy_apple

    return legacy_apple._conflict_ids(legacy_apple.LegacyApple(home, STORE_KEY).metadata())


def test_an_old_profile_without_goal_keys_or_measurement_times_verifies_equal(
    home, tmp_path, pool, clock, env_file
):
    legacy = SqliteProfileStore(home)
    record = records_case.details()
    record.pop("goal_exercise_minutes", None)
    record.pop("goal_active_energy_kcal", None)
    record = {**record, "weight_at": None, "height_at": "2025-02-01T07:00:00+00:00"}
    with legacy._connect() as connection:
        legacy._write(connection, record, {})
    assert "goal_exercise_minutes" not in legacy.get()
    context = migrate(home, tmp_path, pool, clock, ("profile",))
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    counts = report.stores["profile"]
    assert counts["digest_matches"] == counts["digest_total"]
    assert counts["goal_keys_absent"] == 2
    assert counts["measurement_time_missing"] == 1
    # The ops row keeps the allow-listed counts only, with the digest pair.
    row = context.steps.rows[("profile", "e")]
    assert row["counts"].get("measurement_time_missing") == 1
    assert set(row["counts"]) <= set(legacy_import.MIGRATION_COUNT_KEYS["migration:profile"])


def test_a_plan_not_read_since_revisions_existed_verifies_while_the_clock_moves(
    home, tmp_path, pool, clock
):
    """Both stores seed the revision on their first read, each "now"; that is not a change."""
    legacy = SqliteProfileStore(home)
    plan = records_case.goal_planning.validate_training_plan(records_case.PLAN)
    record = {"routine": None, "training_plan": plan, "day_goals": {}, **records_case.details()}
    stamp = "2025-02-01T07:00:00+00:00"
    with legacy._connect() as connection:
        legacy._write(connection, {**record, "weight_at": stamp, "height_at": stamp}, {})
    context = migrate(home, tmp_path, pool, clock, ("profile",))
    assert SqliteProfileStore(home).export_all()["training_plan_revision"] == []
    clock.ticking = True
    report = run(context)
    assert report.exit_code == 0, report.error_codes
    counts = report.stores["profile"]
    assert counts["digest_matches"] == counts["digest_total"]


def make_value_text(home: Path, name: str, start: str) -> None:
    """Re-seal one legacy reading with its value as text, as an old or damaged store might hold.

    The record multiset compares ``float(value)``, so only reads that add the value differ.
    """
    import sqlite3
    from contextlib import closing

    store = sqlite_sync.SyncStore(home, root_key=STORE_KEY)
    with closing(sqlite3.connect(home / "records.sqlite3")) as connection, connection:
        for key, data in connection.execute("SELECT id, data FROM records").fetchall():
            row = json.loads(store.decrypt(data, key))
            if row.get("name") == name and row.get("start") == start:
                row["value"] = str(row["value"])
                connection.execute(
                    "UPDATE records SET data = ? WHERE id = ?",
                    (store.encrypt(sqlite_sync._encoded(row), key), key),
                )
                return
    raise AssertionError("reading not found")


def test_a_legacy_status_scan_that_raises_falls_back_to_each_day_alone(
    home, tmp_path, pool, clock, env_file, monkeypatch
):
    """CONT-17-FIX L3: an activity value the legacy ``status`` cannot add, on one day.

    ``status`` raises for the seven days whose window holds that day and answers the others.
    The chunk's single scan raises too, so its 100 days are read one by one: every day's legacy
    outcome is exactly what ``status`` alone gives (the pre-chunk behaviour), the other chunks
    still come from one scan each, and ``status_fallback`` counts the days read alone.
    """
    fill(home, clock, env_file, ("apple",))
    start = "2026-09-20T10:00:00+00:00"
    apple_case.Legacy(home, clock).save(
        "apple",
        [apple_case.reading("step_count", start, 12, "count", end="2026-09-20T11:00:00+00:00")],
    )
    context = migrate(home, tmp_path, pool, clock, ("apple",))

    seen: list = []
    pair = legacy_verify._Tally.pair

    def spy(self, check, legacy, target, normalise=None):
        if check != "status":
            return pair(self, check, legacy, target, normalise)

        def recorded():
            try:
                value = legacy()
            except Exception as exc:
                seen.append(legacy_verify._Failed(type(exc).__name__))
                raise
            seen.append(value)
            return value

        return pair(self, check, recorded, target, normalise)

    monkeypatch.setattr(legacy_verify._Tally, "pair", spy)
    scans = []
    status_days = sqlite_sync.SyncStore.status_days

    def counted(self, *args, **kwargs):
        scans.append(1)
        return status_days(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_sync.SyncStore, "status_days", counted)
    zone = ZoneInfo("UTC")
    # Phase B copies the legacy files (checked against the phase A backup); the value is made
    # text in that private copy, which is what phase E reads.
    legacy_import._copy_phase(context, legacy_import.Report())
    make_value_text(context.scratch, "step_count", start)
    try:
        report = legacy_verify.verify(context, zone=zone)
        legacy = sqlite_sync.SyncStore(context.scratch, root_key=STORE_KEY)
        today = VERIFY_AT.date()
        options = {
            "now": VERIFY_AT,
            "require_interval_consistency": True,
            "include_metric_trend": True,
        }
        expected = [
            legacy_verify._outcome(lambda day=day: legacy.status(zone, day, **options))
            for day in (
                today - timedelta(days=offset) for offset in range(legacy_verify.STATUS_DAYS)
            )
        ]
    finally:
        legacy_import.clean_scratch(context.scratch)

    counts = report.stores["apple"]
    assert counts["status_fallback"] == legacy_verify.STATUS_CHUNK_DAYS
    assert len(scans) == -(-legacy_verify.STATUS_DAYS // legacy_verify.STATUS_CHUNK_DAYS)
    assert "apple:differs:status" in report.error_codes
    assert counts["read_failures"] >= 7
    assert_counts_only(report, context.steps)
    # Each day's legacy outcome is what ``status`` alone answers (payload or exception class).
    assert len(seen) == len(expected) == legacy_verify.STATUS_DAYS
    assert [legacy_verify._digest(value, True) for value in seen] == [
        legacy_verify._digest(value, True) for value in expected
    ]
    failed = [value for value in seen if isinstance(value, legacy_verify._Failed)]
    assert failed == [legacy_verify._Failed("TypeError")] * 7


# --------------------------------------------------------------------------- planted differences


def _first(local_store, query: str):
    return local_store.rows(query)[0][0]


def _execute(local_store, query: str, *params) -> int:
    with local_store.admin() as connection:
        return connection.execute(query, params).rowcount


def plant_sample(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.health_sample SET value = value + 1 WHERE sample_id ="
        " (SELECT min(sample_id) FROM health.health_sample WHERE minimum IS NULL)",
    )


def plant_workout(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.workout SET name = %s WHERE workout_id ="
        " (SELECT min(workout_id) FROM health.workout WHERE provider_id = 1)",
        CANARY,
    )


def plant_result(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.lab_result SET value_text = %s WHERE result_id ="
        " (SELECT result_id FROM health.lab_result ORDER BY created_at LIMIT 1)",
        CANARY,
    )


def plant_document_bytes(local_store, pool, tmp_path):
    identifier = _first(
        local_store, "SELECT document_id FROM health.clinical_document ORDER BY created_at LIMIT 1"
    )
    (tmp_path / "pg-home").mkdir(exist_ok=True)
    store = ClinicalStore(pool, home=tmp_path / "pg-home", root_key=STORE_KEY)
    sealed = store._seal(clinical_case.pdf(CANARY), UUID(str(identifier)).hex)
    return _execute(
        local_store,
        "UPDATE health.clinical_document_content SET content_enc = %s WHERE document_id = %s",
        sealed,
        identifier,
    )


def plant_profile(local_store, pool, tmp_path):
    return _execute(local_store, "UPDATE health.owner_profile SET location = %s", CANARY)


def plant_training_day(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.training_plan_day SET minutes = minutes + 5 WHERE weekday = 'mon'",
    )


def plant_dose(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.medicine_dose SET taken_on = taken_on - 1 WHERE dose_id ="
        " (SELECT dose_id FROM health.medicine_dose ORDER BY created_at LIMIT 1)",
    )


def plant_journal(local_store, pool, tmp_path):
    return _execute(
        local_store,
        "UPDATE health.journal_entry SET entry_date = entry_date - 1 WHERE entry_id ="
        " (SELECT entry_id FROM health.journal_entry ORDER BY created_at LIMIT 1)",
    )


def plant_planning(local_store, pool, tmp_path):
    return _execute(
        local_store, "UPDATE health.safety_bound SET low = low + 1 WHERE nutrient = 'protein_g'"
    )


PLANTS = [
    pytest.param("apple", plant_sample, "records", id="apple-sample"),
    pytest.param("apple", plant_workout, "records", id="workout"),
    pytest.param("clinical", plant_result, "results", id="clinical-result"),
    pytest.param("clinical", plant_document_bytes, "document_bytes", id="document-bytes"),
    pytest.param("profile", plant_profile, "profile", id="profile"),
    pytest.param("profile", plant_training_day, "profile", id="training-plan-day"),
    pytest.param("medicines", plant_dose, "doses", id="medicine-dose"),
    pytest.param("journal", plant_journal, "list", id="journal-entry"),
    pytest.param("planning", plant_planning, "bounds", id="planning-row"),
]


@pytest.mark.parametrize(("store", "plant", "check"), PLANTS)
def test_one_changed_field_is_detected(
    home, tmp_path, pool, clock, env_file, local_store, store, plant, check
):
    fill(home, clock, env_file, (store,))
    context = migrate(home, tmp_path, pool, clock, (store,))
    assert plant(local_store, pool, tmp_path) == 1
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert f"{store}:digest_mismatch" in report.error_codes
    assert f"{store}:differs:{check}" in report.error_codes
    counts = report.stores[store]
    assert 0 < counts["differences"] == counts["digest_total"] - counts["digest_matches"]
    assert counts["digest_matches"] > 0  # everything else still matched
    assert context.steps.state(store, "e") == "failed"
    assert_counts_only(report, context.steps)


def test_a_change_in_one_store_fails_only_that_store(
    home, tmp_path, pool, clock, env_file, local_store
):
    stores = ("apple", "journal", "planning")
    fill(home, clock, env_file, stores)
    context = migrate(home, tmp_path, pool, clock, stores)
    assert plant_journal(local_store, pool, tmp_path) == 1
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert {code.split(":")[0] for code in report.error_codes} == {"journal"}
    assert context.steps.state("apple", "e") == context.steps.state("planning", "e") == "done"
    assert context.steps.state("journal", "e") == "failed"


def test_an_extra_or_a_missing_row_fails(home, tmp_path, pool, clock, env_file, local_store):
    stores = ("medicines", "journal")
    fill(home, clock, env_file, stores)
    context = migrate(home, tmp_path, pool, clock, stores)
    JournalStore(pool, root_key=STORE_KEY, clock=clock.now).create(
        {"entry_date": "2025-02-28", "text": "Synthetic extra note", "tags": []}
    )
    assert _execute(
        local_store,
        "DELETE FROM health.medicine_dose WHERE dose_id ="
        " (SELECT dose_id FROM health.medicine_dose ORDER BY created_at DESC LIMIT 1)",
    ) == 1  # fmt: skip
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert "journal:differs:count:journal_entry" in report.error_codes
    assert "medicines:differs:count:medicine_dose" in report.error_codes
    assert "medicines:differs:doses" in report.error_codes


def test_the_date_source_allowance_excuses_no_other_document_field(
    home, tmp_path, pool, clock, env_file, local_store
):
    """Only the raw ``date_source`` PostgreSQL lacks is excused; a changed title is not."""
    fill(home, clock, env_file, ("clinical",))
    context = migrate(home, tmp_path, pool, clock, ("clinical",))
    clean = run(context)
    assert clean.exit_code == 0 and clean.stores["clinical"]["document_date_source"] >= 1
    assert (
        _execute(
            local_store,
            "UPDATE health.clinical_document SET title = %s WHERE document_id ="
            " (SELECT document_id FROM health.clinical_document ORDER BY created_at LIMIT 1)",
            CANARY,
        )
        == 1
    )
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert "clinical:differs:document" in report.error_codes
    assert_counts_only(report, context.steps)


def test_a_derived_id_left_unkeyed_is_not_excused(
    home, tmp_path, pool, clock, env_file, local_store
):
    """The re-keyed ids must be exactly those PostgreSQL derives, not merely different."""
    fill(home, clock, env_file, ("clinical",))
    legacy = personal_clinical.ClinicalStore(home)
    derived = next(row for row in legacy.export_all()["followup"] if row["origin"] == "request")
    context = migrate(home, tmp_path, pool, clock, ("clinical",))
    (tmp_path / "pg-home").mkdir()
    target = ClinicalStore(pool, home=tmp_path / "pg-home", root_key=STORE_KEY)
    rekeyed = target._followup_id(derived["document_id"], derived["exam_key"])
    assert rekeyed != derived["id"]
    # The legacy identifier kept as it was: a difference, though "re-keyed" ids differ anyway.
    changed = _execute(
        local_store,
        "UPDATE health.followup_item SET item_id = %s WHERE item_id = %s",
        UUID(hex=derived["id"]),
        UUID(hex=rekeyed),
    )
    assert changed == 1
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert "clinical:digest_mismatch" in report.error_codes


# --------------------------------------------------------------------------- absent and unreadable


def test_a_store_without_a_legacy_file_is_skipped_only_while_its_target_is_empty(
    home, tmp_path, pool, clock, local_store
):
    context = migrate(home, tmp_path, pool, clock, ("journal",))
    report = run(context)
    assert report.exit_code == 0 and report.stores["journal"]["present"] == 0
    assert context.steps.state("journal", "e") == "skipped"
    JournalStore(pool, root_key=STORE_KEY, clock=clock.now).create(
        {"entry_date": "2025-02-28", "text": "Synthetic stray note", "tags": []}
    )
    report = run(context)
    assert report.exit_code == jobs.EXIT_CONFIG
    assert report.error_codes == ["journal:digest_mismatch", "journal:differs:target_rows"]
    assert context.steps.state("journal", "e") == "failed"


def test_a_wrong_key_never_verifies_as_equal(home, tmp_path, pool, clock, env_file):
    stores = ("apple", "journal")
    fill(home, clock, env_file, stores)
    context = migrate(home, tmp_path, pool, clock, stores)
    legacy_import._copy_phase(context, legacy_import.Report())
    context.root_key = bytes(32)
    try:
        report = legacy_verify.verify(context)
    finally:
        legacy_import.clean_scratch(context.scratch)
    assert report.exit_code == jobs.EXIT_CONFIG
    for store in stores:
        assert context.steps.state(store, "e") == "failed", store
        counts = report.stores[store]
        assert counts["digest_matches"] < counts["digest_total"], store
        assert any(code.startswith(f"{store}:") for code in report.error_codes), store
    assert_counts_only(report, context.steps)


# --------------------------------------------------------------------------- no writes


def test_reads_that_stamp_are_rolled_back_on_the_target(pool, local_store, clock):
    guarded = legacy_verify._NoWritePool(pool)
    created = JournalStore(guarded, root_key=STORE_KEY, clock=clock.now).create(
        {"entry_date": "2025-02-28", "text": "Synthetic note", "tags": []}
    )
    assert created["id"]
    assert local_store.rows("SELECT count(*) FROM health.journal_entry") == [(0,)]


# --------------------------------------------------------------------------- ops rows


def test_phase_e_rows_land_in_ops_as_the_health_role(
    home, tmp_path, pool, clock, env_file, local_store, ops_db, ops_cluster
):
    stores = ("journal", "medicines")
    fill(home, clock, env_file, stores)
    context = migrate(home, tmp_path, pool, clock, stores)
    assert plant_dose(local_store, pool, tmp_path) == 1
    ops_cluster.reset()
    registry = jobs.build_registry([intervals_jobspec, legacy_import])
    with ops_db.connect(MIGRATOR) as conn:
        ops_store.seed_catalogue(
            conn, registry, extra_count_keys=legacy_import.MIGRATION_COUNT_KEYS
        )
    with ops_db.connect(HEALTH) as conn:
        context.steps = legacy_import.OpsStepLog(conn)
        report = run(context)
        rows = conn.execute(
            "SELECT store, state, counts, digest_matches, digest_total"
            " FROM ops.migration_step WHERE phase = 'e' ORDER BY store"
        ).fetchall()
    assert report.exit_code == jobs.EXIT_CONFIG
    assert [(store, state) for store, state, *_ in rows] == [
        ("journal", "done"),
        ("medicines", "failed"),
    ]
    for store, _, counts, matches, total in rows:
        assert counts == {
            k: v
            for k, v in report.stores[store].items()
            if k in legacy_import.MIGRATION_COUNT_KEYS[f"migration:{store}"]
        }
        assert (matches, total) == (
            report.stores[store]["digest_matches"],
            report.stores[store]["digest_total"],
        )
    assert rows[0][3] == rows[0][4] and rows[1][3] < rows[1][4]
    # CONT-13e D3: the verify counts are allow-listed, so the rows keep them.
    for store, _, counts, _, total in rows:
        assert counts["digest_total"] == total and "checks" in counts, store
    assert CANARY not in json.dumps([row[2] for row in rows])
