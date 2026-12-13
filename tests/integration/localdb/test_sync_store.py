"""The PostgreSQL SyncStore against the SQLite one (STORAGE-06).

Acceptance (docs/architecture/LOCAL_STORAGE.md 2.6, 4.2, 4.4 and 9.1 M1, M2): the section 4.2
methods return the SQLite store's payloads; uploads are idempotent as section 4.4 describes;
every projection rule of 2.6 holds; every CHECK of ``0002`` is mirrored before a write; a
database refusal carries the SQLSTATE and constraint name only.

Parity tests drive both stores with the same records and the same frozen clock and compare the
whole result, key order included. Known differences, by design, are kept out of these inputs:
workouts must satisfy ``workout_duration_check`` (the SQLite fixtures elsewhere use zero-length
workouts), the ECG count is never withheld, and ``unmapped_workout_names`` stays 0 until the
workout-detail migration (so no workout here is followed by a derivable original).

The real ``0004`` is not written yet and the runner refuses a gap, so the migrations are copied
into a scratch directory and the missing version is filled from ``schema_fixtures/``, as in
``test_schema.py``. Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only.
"""

from __future__ import annotations

import inspect
import io
import json
import re
import shutil
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api import sync_store as sqlite_module
from api.apple_full_export import parse_full_export
from api.localdb import migrate
from api.localdb import projection as projection_module
from api.localdb import sync_store as store_module
from api.localdb.config import PostgresSettings
from api.localdb.contracts import (
    LocalStorageError,
    LocalStorageUnavailable,
    StorageRejected,
    SyncStoreContract,
)
from api.localdb.identity import make_key_check
from api.localdb.pool import LocalPool
from api.localdb.sync_store import SyncStore, parse_upload
from api.sync_store import SyncStore as SqliteSyncStore

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE.parents[2] / "src" / "api" / "localdb" / "migrations"
PLACEHOLDERS = HERE / "schema_fixtures"
STORE_KEY = bytes(range(11, 43))
CANARY = "synthetic_canary_s6q4"
ZONE = ZoneInfo("Australia/Sydney")
DAY = date(2026, 10, 4)
NOW = datetime(2026, 10, 4, 2, 0, tzinfo=UTC)
OPTIONS = {"require_interval_consistency": True, "include_metric_trend": True, "now": NOW}
UPLOAD_CLOCK = datetime(2026, 10, 4, 1, 30, 0, 250000, tzinfo=UTC)
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def reading(name, start, value, unit="count/min", **extra) -> dict:
    return {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit, **extra}


def distance(value, start="2026-10-04T00:00:00+10:00", **extra) -> dict:
    return reading("walking_running_distance", start, value, "km", **extra)


def workout(identifier, name="Synthetic walk", start="2026-10-03T08:00:00+10:00", **extra):
    begin = datetime.fromisoformat(start)
    return {
        "kind": "workout",
        "id": identifier,
        "name": name,
        "start": start,
        "end": (begin + timedelta(minutes=30)).isoformat(),
        "duration_seconds": 1800,
        **extra,
    }


def ecg(identifier, start="2026-10-03T16:00:00+00:00") -> dict:
    record = {
        "kind": "apple_detail",
        "section": "ecg",
        "name": "Synthetic ECG",
        "detail": {"id": identifier},
    }
    if start:
        record["start"] = start
    return record


def segment(stage, start, end, source="Synthetic Watch") -> dict:
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start,
        "end": end,
        "source": source,
    }


# --------------------------------------------------------------------------- database


def assemble(directory: Path) -> Path:
    """Copy the real migrations and fill each missing version from the placeholders."""
    directory.mkdir(parents=True, exist_ok=True)
    found = {int(path.name[:4]): path for path in MIGRATIONS.glob("*.sql")}
    for version in range(1, max(found) + 1):
        if version in found:
            shutil.copyfile(found[version], directory / found[version].name)
            continue
        placeholders = sorted(PLACEHOLDERS.glob(f"{version:04d}_*.sql"))
        assert len(placeholders) == 1, f"no placeholder for missing version {version:04d}"
        shutil.copyfile(placeholders[0], directory / placeholders[0].name)
    return directory


def give_to_migrator(server, name: str, roles) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(roles.migrator)
            )
        )


@pytest.fixture(scope="module")
def schema_dir(tmp_path_factory) -> Path:
    return assemble(tmp_path_factory.mktemp("sync-schema") / "migrations")


@pytest.fixture(scope="module")
def sync_template(postgres_server, postgres_roles, schema_dir) -> Iterator[str]:
    """Every migration applied by the runner, with a ``test`` identity for STORE_KEY."""

    def init(database) -> None:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        target = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                schema_dir,
                expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)
                ),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@dataclass
class Pg:
    pool: LocalPool
    database: object = field(repr=False)

    def admin(self) -> psycopg.Connection:
        return self.database.connect(autocommit=True)

    def one(self, query: str, *params):
        with self.admin() as conn:
            return conn.execute(query, params).fetchone()

    def all(self, query: str, *params) -> list[tuple]:
        with self.admin() as conn:
            return conn.execute(query, params).fetchall()


@pytest.fixture
def pg(postgres_server, postgres_roles, sync_template, schema_dir) -> Iterator[Pg]:
    database = postgres_server.create_database(template=sync_template)
    give_to_migrator(postgres_server, database.name, postgres_roles)
    settings = PostgresSettings(
        host=postgres_server.host,
        port=postgres_server.port,
        database=database.name,
        role=postgres_roles.app,
        password=postgres_roles.passwords[postgres_roles.app],
    )
    pool = LocalPool(
        settings,
        root_key=STORE_KEY,
        expected_class="test",
        application_name="phi-test-sync",
        migrations_dir=schema_dir,
        max_size=3,
        timeout=10.0,
    ).open()
    try:
        yield Pg(pool, database)
    finally:
        pool.close()
        postgres_server.drop_database(database.name)


class Clock:
    """One frozen upload clock shared by both stores."""

    def __init__(self) -> None:
        self.current = UPLOAD_CLOCK
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.current.astimezone(tz) if tz is not None else clock.current

        self.datetime = Frozen

    def now(self) -> datetime:
        return self.current


@dataclass
class Pair:
    sqlite: SqliteSyncStore
    postgres: SyncStore
    clock: Clock

    def save(self, provider: str, records: list[dict], **options) -> dict:
        left = self.sqlite.save(provider, json.loads(json.dumps(records)), **options)
        right = self.postgres.save(provider, json.loads(json.dumps(records)), **options)
        assert right == left
        assert list(right) == list(left), "key order differs"
        return right

    def mark(self, records: list[dict], **options) -> int:
        left = self.sqlite.mark_daily_totals(records, **options)
        right = self.postgres.mark_daily_totals(records, **options)
        assert right == left
        return right

    def refused(self, method: str, *args, **options) -> str:
        with pytest.raises(ValueError) as left:
            getattr(self.sqlite, method)(*args, **options)
        with pytest.raises(ValueError) as right:
            getattr(self.postgres, method)(*args, **options)
        assert str(right.value) == str(left.value)
        return str(right.value)

    def status(self, zone=ZONE, day=DAY, **options) -> dict:
        options = {"now": NOW, **options}
        left = self.sqlite.status(zone, day, **options)
        right = self.postgres.status(zone, day, **options)
        assert right == left
        assert list(right) == list(left), "key order differs"
        if "metric_trend" in left:
            assert list(right["metric_trend"]) == list(left["metric_trend"])
        return right

    def export(self, section: str) -> list[bytes]:
        left = sorted(self.sqlite.export_details(section))
        right = list(self.postgres.export_details(section))
        assert sorted(right) == left
        return right


@pytest.fixture
def pair(pg, tmp_path, monkeypatch) -> Pair:
    home = tmp_path / "sqlite-sync"
    home.mkdir()
    clock = Clock()
    monkeypatch.setattr(sqlite_module, "datetime", clock.datetime)
    sqlite = SqliteSyncStore(home, root_key=STORE_KEY)
    sqlite.initialize()
    store = SyncStore(pg.pool, root_key=STORE_KEY, clock=clock.now)
    store.initialize()
    return Pair(sqlite, store, clock)


# --------------------------------------------------------------------------- without a database


def test_store_satisfies_the_contract_and_keeps_the_sqlite_signatures():
    assert isinstance(SyncStore.__new__(SyncStore), SyncStoreContract)
    for name in ("initialize", "save", "mark_daily_totals", "export_details", "status"):
        wanted = inspect.signature(getattr(SqliteSyncStore, name)).parameters
        actual = inspect.signature(getattr(SyncStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ], name


def test_status_queries_resolve_metric_ids_first_and_never_use_a_subquery_in_any():
    queries = {
        name: value
        for name, value in vars(projection_module).items()
        if name.isupper() and isinstance(value, str) and "SELECT" in value
    }
    assert "TOTAL_ROWS" in queries and "UNION" in queries["TOTAL_ROWS"]
    for name, query in queries.items():
        assert not re.search(r"ANY\s*\(\s*SELECT", query, re.IGNORECASE), name
        if name != "METRIC_IDS":
            # Samples are never joined to the metric dimension by name.
            assert "m.name =" not in query and "name = ANY" not in query, name
    for name in ("TOTAL_ROWS", "SAMPLES_BETWEEN", "TREND", "MAX_SPAN"):
        assert "%(metric_ids)s::int[]" in queries[name] or "%s::int[]" in queries[name], name


GOOD_WORKOUT = workout("w-1")


@pytest.mark.parametrize(
    ("provider", "record", "daily"),
    [
        pytest.param("garmin", reading("heart_rate", NOW.isoformat(), 60), False, id="provider"),
        pytest.param("apple", {"kind": "steps"}, False, id="unknown-kind"),
        pytest.param("apple", {**reading("heart_rate", NOW.isoformat(), 60), "x": 1}, False,
                     id="unknown-field"),
        pytest.param("apple", reading("Heart Rate", NOW.isoformat(), 60), False,
                     id="metric_name_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, "u" * 201), False,
                     id="unit_label_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, "\x00"), False,
                     id="unit-only-nul"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, source=""), False,
                     id="source_label_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 2e12), False,
                     id="health_sample_value_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), float("nan")), False,
                     id="value-nan"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), True), False,
                     id="value-bool"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, minimum=50), False,
                     id="health_sample_range_pair_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, minimum=61,
                                      maximum=70), False, id="health_sample_range_order_check"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60, minimum=-2e12,
                                      maximum=70), False, id="health_sample_minimum_check"),
        pytest.param("apple", reading("heart_rate", "2026-10-04T08:00:00+10:00", 60,
                                      end="2026-10-04T07:59:59+10:00"), False,
                     id="health_sample_interval_check"),
        pytest.param("apple", reading("heart_rate", "2026-10-04T08:00:00", 60), False,
                     id="naive-time"),
        pytest.param("apple", reading("heart_rate", "2026-10-04T08:00:00+10:00:30", 60), False,
                     id="health_sample_start_offset_check"),
        pytest.param("apple", segment("dozing", "2026-10-04T01:00:00+10:00",
                                      "2026-10-04T02:00:00+10:00"), False,
                     id="sleep_segment_stage_check"),
        pytest.param("apple", segment("core", "2026-10-04T01:00:00+10:00",
                                      "2026-10-04T01:00:00+10:00"), False,
                     id="sleep_segment_interval_check"),
        pytest.param("apple", {**GOOD_WORKOUT, "end": GOOD_WORKOUT["start"]}, False,
                     id="workout_interval_check"),
        pytest.param("apple", {**GOOD_WORKOUT, "duration_seconds": 0}, False,
                     id="workout_duration_check-zero"),
        pytest.param("apple", {**GOOD_WORKOUT, "duration_seconds": 1801.5}, False,
                     id="workout_duration_check-long"),
        pytest.param("apple", {**GOOD_WORKOUT, "name": "n" * 201}, False,
                     id="workout_name_check"),
        pytest.param("apple", {**GOOD_WORKOUT, "id": ""}, False, id="workout_external_id_check"),
        pytest.param("apple", {**ecg("e"), "section": "notes"}, False,
                     id="apple_archive_record_section_check"),
        pytest.param("apple", {**ecg("e"), "start": "2026-10-04T08:00:00+10:00:30"}, False,
                     id="apple_archive_record_start_offset_check"),
        pytest.param("strava", distance(5), True, id="daily-totals-not-apple"),
        pytest.param("apple", reading("heart_rate", NOW.isoformat(), 60), True,
                     id="daily-totals-none"),
    ],
)
def test_every_check_is_mirrored_before_anything_is_written(provider, record, daily):
    with pytest.raises(ValueError) as caught:
        parse_upload(provider, [record], daily_totals=daily)
    assert CANARY not in str(caught.value)


def test_a_workout_within_one_second_of_its_elapsed_time_is_accepted():
    parse_upload("apple", [{**GOOD_WORKOUT, "duration_seconds": 1801}])


def test_nul_is_stripped_before_the_identity_is_computed():
    clean = reading("heart_rate", NOW.isoformat(), 60, source="Synthetic Watch")
    dirty = {**clean, "source": "Synthetic\x00 Watch", "unit": "count/\x00min"}
    assert parse_upload("apple", [dirty]).samples[0] == parse_upload("apple", [clean]).samples[0]


def test_conflicting_daily_totals_in_one_batch_are_refused():
    with pytest.raises(ValueError, match="Conflicting Apple daily totals"):
        parse_upload("apple", [distance(10, source="A"), distance(8, source="B")],
                     daily_totals=True)


def test_initialize_reports_an_unreachable_database_as_starting(tmp_path, schema_dir):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = PostgresSettings("127.0.0.1", port, "phi_test_none", "phi_app", "synthetic")
    pool = LocalPool(
        settings, root_key=STORE_KEY, expected_class="test", application_name="phi-test-sync",
        migrations_dir=schema_dir, timeout=0.5,
    ).open()
    try:
        with pytest.raises(LocalStorageUnavailable) as caught:
            SyncStore(pool, root_key=STORE_KEY).initialize(verify_key=True)
        assert caught.value.reason == "starting"
    finally:
        pool.close()


# --------------------------------------------------------------------------- uploads


@postgres
def test_upload_accounting_and_replay_match_sqlite(pair, pg):
    assert pair.status()["last_upload_result"] is None
    start = "2026-10-03 08:00:00 +1000"
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "bpm",
                    "note": "synthetic descriptor",
                    "data": [
                        {"date": start, "qty": 66},
                        {"date": "not a timestamp", "qty": 67},
                        {"date": start},
                    ],
                },
                {"name": "blood_pressure", "units": "mmHg", "data": [{"date": start}]},
                {"name": "height", "units": "cm", "data": []},
            ],
            "workouts": [
                {"id": "synthetic", "name": "Running", "start": start, "end": start, "duration": 5}
            ],
            "ecg": [{"startDate": start}],
        }
    }
    records = parse_full_export(json.dumps(payload).encode())
    assert pair.save("apple", records) == {
        "received": 8, "stored": 8, "projected": 1, "unprojected": 4,
    }
    status = pair.status(**OPTIONS)
    assert status["last_upload"] == UPLOAD_CLOCK.isoformat()
    assert status["last_upload_result"] == {"received": 8, "projected": 1, "unprojected": 4}
    assert pair.save("apple", records)["stored"] == 0
    pair.export("metrics")
    pair.export("workouts")
    assert len(pair.export("ecg")) == 1

    pair.clock.current += timedelta(minutes=5)
    pair.save("apple", [reading("heart_rate", "2026-10-03T09:00:00+10:00", 70)])
    # Other providers do not report as an Apple Health upload.
    pair.save("strava", [workout("synthetic-other")])
    status = pair.status(**OPTIONS)
    assert status["last_upload_result"]["received"] == 1
    assert status["last_upload"] == (UPLOAD_CLOCK + timedelta(minutes=5)).isoformat()
    batches = pg.all("SELECT provider_id, route, received, stored, archive_new, samples_new"
                     " FROM health.upload_batch ORDER BY batch_id")
    assert batches == [
        (1, "detail", 8, 8, 8, 1), (1, "detail", 8, 0, 0, 0),
        (1, "detail", 1, 1, 0, 1), (2, "detail", 1, 1, 0, 0),
    ]


@postgres
def test_identical_records_in_one_batch_are_stored_once(pair, pg):
    hr = reading("heart_rate", "2026-10-04T08:00:00+11:00", 66)
    same_instant = {**hr, "start": "2026-10-03T21:00:00+00:00"}
    assert pair.save("apple", [hr, hr, same_instant])["stored"] == 1
    assert pair.save("apple", [workout("w"), workout("w")])["stored"] == 1
    assert pair.save("apple", [ecg("e"), ecg("e")]) == {
        "received": 2, "stored": 1, "projected": 0, "unprojected": 0,
    }
    pair.status(**OPTIONS)
    assert pg.one("SELECT sample_count FROM health.sample_stat") == (1,)
    assert pg.one("SELECT record_count FROM health.archive_stat") == (1,)


@postgres
def test_workout_conflicts_accumulate_distinct_workouts_across_uploads(pair, pg):
    pair.save("apple", [workout("first"), workout("second"), workout("third")])
    assert pair.status()["workout_conflicts"] == 0
    assert pair.save("apple", [workout("first", "Changed")])["conflicts"] == 1
    assert pair.save("apple", [workout("second", "Changed"), workout("third")])["conflicts"] == 1
    assert pair.status()["workout_conflicts"] == 2
    pair.save("apple", [workout("first", "Changed again"), workout("third")])
    pair.save("apple", [workout("fourth")])
    assert pair.status()["workout_conflicts"] == 2
    # A changed resend inside one batch: the first occurrence is saved, the second conflicts.
    assert pair.save("apple", [workout("fifth"), workout("fifth", "Changed")])["conflicts"] == 1
    assert pair.status()["workout_conflicts"] == 3
    # The saved summary is kept.
    names = dict(pg.all("SELECT external_id, name FROM health.workout"))
    assert names["first"] == names["fifth"] == "Synthetic walk"
    batches = pg.all("SELECT first_batch_id, last_batch_id FROM health.workout_conflict c"
                     " JOIN health.workout w USING (workout_id) WHERE w.external_id = 'first'")
    assert batches == [(2, 4)]
    # Strava conflicts are reported for the upload but are not Apple conflicts.
    pair.save("strava", [workout("first")])
    assert pair.save("strava", [workout("first", "Changed")])["conflicts"] == 1
    assert pair.status()["workout_conflicts"] == 3


@postgres
def test_workout_links_the_original_that_follows_it(pair, pg):
    run = workout("run-1", "Running")
    original = {"kind": "apple_detail", "section": "workouts", "name": "Running",
                "detail": {"id": "run-1"}, "start": run["start"]}
    pair.save("apple", [run, original, workout("run-2")])
    linked = pg.all("SELECT w.external_id, a.section FROM health.workout w"
                    " LEFT JOIN health.apple_archive_record a USING (archive_id)"
                    " ORDER BY w.workout_id")
    assert linked == [("run-1", "workouts"), ("run-2", None)]


@postgres
def test_nul_in_text_is_stripped_end_to_end(pair):
    clean = reading("heart_rate", "2026-10-04T08:00:00+11:00", 66, source="Synthetic Watch")
    stored = pair.postgres.save("apple", [{**clean, "source": "Synthetic\x00 Watch"}])
    assert stored["stored"] == 1
    assert pair.postgres.save("apple", [clean])["stored"] == 0
    latest = pair.postgres.status(ZONE, DAY, now=NOW)["latest"]["heart_rate"]
    assert latest["source"] == "Synthetic Watch"


@postgres
def test_a_database_refusal_names_the_constraint_and_no_value(pair, pg, monkeypatch):
    monkeypatch.setattr(store_module, "_duration_fits", lambda *args: True)
    bad = {**workout("w-1"), "name": CANARY, "duration_seconds": 3600}
    with pytest.raises(StorageRejected) as caught:
        pair.postgres.save("apple", [bad])
    error = caught.value
    assert (error.sqlstate, error.constraint) == ("23514", "workout_duration_check")
    assert error.__cause__ is None and error.__suppress_context__
    assert CANARY not in str(error) and CANARY not in repr(error)
    assert CANARY not in json.dumps(error.public_body())
    assert pg.one("SELECT count(*) FROM health.upload_batch") == (0,)


@postgres
def test_replayed_upload_keeps_its_receipt_time_and_spool_flag(pair, pg):
    received = datetime(2026, 10, 3, 23, 0, 0, 1, tzinfo=UTC)
    pair.postgres.store_upload(
        "apple", [reading("heart_rate", "2026-10-04T08:00:00+11:00", 66)],
        received_at=received, spooled=True,
    )
    assert pair.postgres.status(ZONE, DAY, now=NOW)["last_upload"] == received.isoformat()
    assert pg.one("SELECT spooled, received_at FROM health.upload_batch") == (True, received)
    with pytest.raises(ValueError):
        pair.postgres.store_upload("apple", [], received_at=datetime(2026, 10, 3))


@postgres
def test_large_batch_keeps_counters_equal_to_the_rows(pair, pg):
    base = datetime(2026, 9, 28, tzinfo=UTC)
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "count/min",
                    "data": [
                        {"date": (base + timedelta(minutes=3 * i)).isoformat(), "qty": 50 + i % 40,
                         "source": "Synthetic Watch" if i % 2 else "Synthetic Phone"}
                        for i in range(3000)
                    ],
                },
                {
                    "name": "step_count",
                    "units": "count",
                    "data": [
                        {"date": (base + timedelta(minutes=10 * i)).isoformat(),
                         "end": (base + timedelta(minutes=10 * i + 9)).isoformat(),
                         "qty": i % 90, "source": "Synthetic Phone"}
                        for i in range(900)
                    ],
                },
            ]
        }
    }
    records = parse_full_export(json.dumps(payload).encode())
    assert pair.save("apple", records)["stored"] == 3900
    assert pair.save("apple", records)["stored"] == 0
    pair.status(**OPTIONS)
    pair.status(ZoneInfo("UTC"), date(2026, 9, 30), **OPTIONS)
    assert pg.all(
        "SELECT st.metric_id, st.sample_count, st.max_span FROM health.sample_stat st"
        " ORDER BY 1"
    ) == pg.all(
        "SELECT metric_id, count(*), coalesce(max(end_at - start_at), interval '0')"
        " FROM health.health_sample GROUP BY 1 ORDER BY 1"
    )
    assert pg.all("SELECT section, record_count FROM health.archive_stat") == pg.all(
        "SELECT section, count(*) FROM health.apple_archive_record GROUP BY 1"
    )


# --------------------------------------------------------------------------- daily totals


def ranks(pg) -> list[int]:
    return [row[0] for row in pg.all("SELECT rank FROM health.daily_total_label ORDER BY rank")]


def totals(pair, zone=ZONE, day=DAY) -> dict:
    return pair.status(zone, day, require_interval_consistency=True)["daily"]


@postgres
def test_daily_total_overrides_raw_rows_and_converges_after_exact_replay(pair):
    daily = distance(10, end="2026-10-05T00:00:00+11:00")
    correction = {**daily, "value": 9}
    point = distance(0.4, "2026-10-04T08:00:00+11:00")
    archived = {
        "kind": "apple_detail",
        "section": "metrics",
        "name": daily["name"],
        "detail": {"metric": {"name": daily["name"]}, "sample": {"qty": 10}},
    }
    pair.save("apple", [point])
    pair.save("apple", [daily, archived], daily_totals=True)
    assert totals(pair)["distance_km"] == 10
    pair.save("apple", [correction], daily_totals=True)
    assert pair.save("apple", [daily, archived], daily_totals=True)["stored"] == 0
    assert totals(pair)["distance_km"] == 9
    assert pair.status()["counts"] == {daily["name"]: 3}
    assert len(pair.export("metrics")) == 1
    # In another zone the snapshot stays on the date it names; the reading falls the day before.
    assert totals(pair, ZoneInfo("UTC"))["distance_km"] == 9
    assert totals(pair, ZoneInfo("UTC"), date(2026, 10, 3))["distance_km"] == 0.4


@postgres
def test_snapshot_with_another_offset_keeps_its_date(pair):
    day = date(2026, 10, 10)
    pair.save("apple", [distance(10, "2026-10-10T00:00:00+10:00")], daily_totals=True)
    assert totals(pair, day=day)["distance_km"] == 10
    pair.save("apple", [distance(0.4, "2026-10-10T08:00:00+11:00")])
    assert totals(pair, day=day)["distance_km"] == 10
    assert totals(pair, day=date(2026, 10, 9))["distance_km"] is None


@postgres
def test_labelled_total_dated_inside_the_window_but_starting_before_it(pair):
    # 00:00 at +14:00 is 10:00 UTC the day before, outside a UTC window that starts that day.
    early = "2026-09-28T00:00:00+14:00"
    pair.save("apple", [reading("step_count", early, 4321, "count")], daily_totals=True)
    trend = pair.status(ZoneInfo("UTC"), DAY, **OPTIONS)["trend"]
    assert trend[0]["day"] == "2026-09-28" and trend[0]["steps"] == 4321


@postgres
def test_backfilled_label_ranks_below_a_correction_already_received(pair, pg):
    first = distance(10)
    pair.save("apple", [first])
    pair.save("apple", [distance(9)], daily_totals=True)
    assert totals(pair)["distance_km"] == 9
    assert pair.mark([first]) == 1
    assert totals(pair)["distance_km"] == 9
    pair.save("apple", [distance(7)])
    assert pair.mark([distance(7)]) == 1
    assert totals(pair)["distance_km"] == 9
    pair.save("apple", [distance(8)], daily_totals=True)
    assert totals(pair)["distance_km"] == 8
    assert ranks(pg) == [-2, -1, 1, 2]
    routes = pg.all("SELECT route, received, stored, labels_new FROM health.upload_batch"
                    " WHERE route = 'backfill'")
    assert routes == [("backfill", 1, 1, 1), ("backfill", 1, 1, 1)]


@postgres
def test_mark_daily_totals_dry_run_and_missing_readings(pair, pg):
    daily = distance(10)
    raw = distance(1, "2026-10-04T08:00:00+11:00")
    pair.save("apple", [daily, raw])
    before = pair.status()
    assert totals(pair)["distance_km"] is None
    assert pair.mark([daily], dry_run=True) == 1
    missing = distance(6, "2026-10-05T00:00:00+11:00")
    assert "missing from the store" in pair.refused("mark_daily_totals", [daily, missing])
    assert "missing from the store" in pair.refused(
        "mark_daily_totals", [missing], dry_run=True
    )
    assert ranks(pg) == []
    assert pair.mark([daily]) == 1
    assert pair.mark([daily]) == pair.mark([daily], dry_run=True) == 0
    after = pair.status()
    assert after["daily"]["distance_km"] == 10
    for key in ("last_upload", "latest", "counts", "sections"):
        assert after[key] == before[key]
    assert pg.one("SELECT count(*) FROM health.upload_batch WHERE route = 'backfill'") == (1,)


@postgres
def test_newest_daily_total_wins_across_source_names(pair, pg):
    first = distance(10, source="A")
    second = distance(8, source="B")
    assert "Conflicting" in pair.refused("save", "apple", [first, second], daily_totals=True)
    assert pair.status()["counts"] == {}
    assert pg.one("SELECT count(*) FROM health.upload_batch") == (0,)
    pair.save("apple", [first], daily_totals=True)
    pair.save("apple", [second], daily_totals=True)
    assert totals(pair)["distance_km"] == 8
    pair.save("apple", [first], daily_totals=True)
    assert totals(pair)["distance_km"] == 8
    assert ranks(pg) == [1, 2]


@postgres
def test_concurrent_daily_uploads_take_distinct_ranks(pair, pg):
    barrier = threading.Barrier(4)
    errors = []

    def upload(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            pair.postgres.save(
                "apple", [distance(index + 1, f"2026-10-0{index + 1}T00:00:00+10:00")],
                daily_totals=True,
            )
        except Exception as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=upload, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert ranks(pg) == [1, 2, 3, 4]


@postgres
def test_strict_raw_projection_keeps_only_proven_non_overlapping_samples(pair):
    first = distance(0.5, "2026-10-04T08:00:00+11:00", end="2026-10-04T09:00:00+11:00")
    second = distance(0.5, "2026-10-04T09:00:00+11:00", end="2026-10-04T10:00:00+11:00")
    pair.save("apple", [first, second])
    assert totals(pair)["distance_km"] == 1
    pair.save("apple", [distance(10)])
    assert totals(pair)["distance_km"] is None


@postgres
def test_a_long_sample_starting_before_the_window_still_marks_its_days(pair):
    # Three days long: it ends inside the window, so 28 September is incomplete. Only the
    # max_span look-back finds it.
    pair.save("apple", [
        distance(9, "2026-09-26T00:00:00+10:00", end="2026-09-29T00:00:00+10:00"),
        distance(1, "2026-09-28T09:00:00+10:00"),
        distance(2, "2026-09-30T09:00:00+10:00"),
    ])
    trend = pair.status(**OPTIONS)["trend"]
    assert [entry["distance_km"] for entry in trend[:3]] == [None, None, 2]


# --------------------------------------------------------------------------- status


@postgres
def test_latest_ignores_future_readings_and_the_cache_follows_the_clock(pair):
    pair.save(
        "apple",
        [
            reading("heart_rate", "2026-10-03T08:00:00+10:00", 66),
            reading("heart_rate", "2026-10-05T01:00:00+00:00", 70),
            reading("heart_rate", "2031-01-01T00:00:00+00:00", 250),
            reading("weight_body_mass", "2031-01-01T00:00:00+00:00", 250, "kg"),
        ],
    )
    status = pair.status()
    assert status["latest"]["heart_rate"]["value"] == 70
    assert status["counts"] == {"heart_rate": 3, "weight_body_mass": 1}
    assert "weight_body_mass" not in status["latest"] and status["body"]["weight_kg"] is None
    assert pair.status(now=NOW - timedelta(hours=2))["latest"]["heart_rate"]["value"] == 66
    later = pair.status(now=datetime(2030, 12, 31, 0, 0, tzinfo=UTC))
    assert later["latest"]["heart_rate"]["value"] == 250 and later["body"]["weight_kg"] == 250
    assert pair.status() == status


@postgres
def test_projection_is_rebuilt_only_after_a_write_from_any_process(pair, pg, monkeypatch):
    calls = []
    project = projection_module.project
    monkeypatch.setattr(
        projection_module, "project", lambda *a, **k: calls.append(1) or project(*a, **k)
    )
    pair.save("apple", [reading("heart_rate", "2026-10-04T08:00:00+11:00", 66)])
    first = pair.postgres.status(ZONE, DAY, **OPTIONS)
    first["latest"].clear()
    assert pair.postgres.status(ZONE, DAY, **OPTIONS)["latest"]["heart_rate"]["value"] == 66
    assert len(calls) == 1
    # Another store object stands in for the receiver process writing to the same database.
    other = SyncStore(pg.pool, root_key=STORE_KEY)
    other.save("apple", [reading("heart_rate", "2026-10-04T09:00:00+11:00", 80)])
    changed = pair.postgres.status(ZONE, DAY, **OPTIONS)
    assert len(calls) == 2 and changed["latest"]["heart_rate"]["value"] == 80
    assert changed["metric_trend"]["2026-10-04"]["heart_rate"]["value"] == 73
    # A backfilled label is a change too.
    total = reading("step_count", "2026-10-04T00:00:00+10:00", 9000, "count")
    other.save("apple", [total])
    pair.postgres.status(ZONE, DAY, **OPTIONS)
    calls.clear()
    assert other.mark_daily_totals([total]) == 1
    pair.postgres.status(ZONE, DAY, **OPTIONS)
    pair.postgres.status(ZONE, DAY, **OPTIONS)
    assert len(calls) == 1


@postgres
def test_metric_trend_averages_intraday_metrics_and_counts_events(pair):
    pair.save(
        "apple",
        [
            reading("heart_rate", "2026-10-03T17:10:00+00:00", 73, source="Synthetic Watch"),
            reading("heart_rate", "2026-10-03T15:55:00+00:00", 70, source="Synthetic Watch"),
            reading("heart_rate", "2026-10-02T23:59:00+10:00", 68),
            reading("heart_rate", "2026-10-05T07:30:00+11:00", 77),
            reading("heart_rate", "2026-10-04T03:00:00+11:00", 1.2, "count/s"),
            reading("heart_rate", "2026-10-04T03:00:00+11:00", 1.3, "count/s"),
            reading("oxygen_saturation", "2026-10-04T05:00:00+11:00", 99, "%"),
            reading("oxygen_saturation", "2026-10-04T04:00:00+11:00", 96, "%"),
            reading("oxygen_saturation", "2026-10-04T03:00:00+11:00", 95.1, "%"),
            reading("respiratory_rate", "2026-10-04T05:00:00+11:00", 14.5),
            reading("hrv_sdnn", "2026-10-04T05:00:00+11:00", 42, "ms"),
            reading("hrv_sdnn", "2026-10-04T05:00:00+11:00", 44, "ms"),
            reading("resting_heart_rate", "2026-10-04T06:00:00+11:00", 52),
            reading("resting_heart_rate", "2026-10-04T05:00:00+11:00", 58),
            reading("step_count", "2026-10-04T06:00:00+11:00", 500, "count"),
            workout("walk-synthetic", start="2026-10-04T03:00:00+11:00"),
            workout("out-of-range", start="2026-09-27T09:00:00+10:00"),
            ecg("ecg-synthetic"),
            ecg("ecg-synthetic"),
            ecg("undated", None),
            ecg("out-of-range", "2026-09-27T09:00:00+10:00"),
        ],
    )
    pair.save("strava", [reading("heart_rate", "2026-10-04T06:00:00+11:00", 85)])
    regular = pair.status(now=NOW)
    expanded = pair.status(include_metric_trend=True)
    history = expanded.pop("metric_trend")
    assert expanded == regular
    assert history["2026-10-04"]["heart_rate"] == {
        "start": "2026-10-03T17:10:00+00:00", "value": 71.5, "unit": "count/min",
        "aggregate": "mean",
    }
    # Two readings at the same instant: the earlier arrival is the day's value, as SQLite.
    assert history["2026-10-04"]["hrv_sdnn"]["value"] == 42
    assert history["2026-10-04"]["workout_count"]["value"] == 1
    assert history["2026-10-04"]["ecg_count"]["value"] == 1
    assert regular["recent_workouts"][0]["duration_seconds"] == 1800


@postgres
def test_weight_window_history_and_unit_conversion(pair):
    first = date(2026, 8, 1)
    pair.save(
        "apple",
        [
            reading("weight_body_mass", f"{first + timedelta(days=i)}T08:00:00+10:00", 70 + i, "kg")
            for i in range(40)
        ]
        + [reading("height", "2026-08-01T08:00:00+10:00", 178, "cm")],
    )
    status = pair.status(ZONE, first + timedelta(days=6), include_metric_trend=True)
    assert status["metric_trend"][first.isoformat()]["weight_kg"] == {"value": 70, "unit": "kg"}
    assert len(pair.status()["body"]["history"]) == 30
    pair.save("apple", [reading("weight_body_mass", "2026-10-04T08:00:00+11:00", 154.3, "lb")])
    status = pair.status(include_metric_trend=True)
    assert status["body"]["weight_kg"] == 69.989 and status["body"]["bmi"] is not None


@postgres
def test_sleep_is_attributed_to_the_day_it_ends_with_the_summary_as_fallback(pair):
    pair.save(
        "apple",
        [
            segment("in_bed", "2026-10-01T22:30:00+10:00", "2026-10-02T07:00:00+10:00"),
            segment("asleep", "2026-10-01T23:00:00+10:00", "2026-10-02T02:00:00+10:00"),
            segment("awake", "2026-10-02T02:00:00+10:00", "2026-10-02T02:30:00+10:00"),
            segment("core", "2026-10-02T02:30:00+10:00", "2026-10-02T06:30:00+10:00"),
            segment("rem", "2026-10-02T14:00:00+10:00", "2026-10-02T15:00:00+10:00"),
            segment("deep", "2026-10-02T23:00:00+10:00", "2026-10-03T05:00:00+10:00"),
            segment("core", "2026-10-02T23:30:00+10:00", "2026-10-03T06:00:00+10:00",
                    source="Synthetic Ring"),
            segment("core", "2026-09-01T23:00:00+10:00", "2026-09-02T06:00:00+10:00"),
            reading("sleep_total", "2026-10-03T00:00:00+10:00", 6.5, "hr"),
        ],
    )
    pair.save("apple", [reading("sleep_total", "2026-10-03T00:00:00+10:00", 6.25, "hr")])
    trend = {entry["day"]: entry["sleep_hours"] for entry in pair.status(**OPTIONS)["trend"]}
    assert trend["2026-10-02"] == 8.0 and trend["2026-10-03"] == 6.25


@postgres
def test_export_streams_oldest_first_and_returns_its_connection(pair):
    pair.save("apple", [ecg(f"ecg-{index}", None) for index in range(5)])
    lines = pair.export("ecg")
    assert [json.loads(line)["detail"]["id"] for line in lines] == [f"ecg-{i}" for i in range(5)]
    assert list(pair.postgres.export_details("unknown")) == []
    # The pool holds three connections: abandoned streams must give theirs back.
    for _ in range(5):
        stream = pair.postgres.export_details("ecg")
        assert next(stream)
        stream.close()
    assert pair.postgres.status(ZONE, DAY, now=NOW)["sections"] == {"ecg": 5}


@postgres
def test_one_invalid_record_rejects_the_whole_batch(pair, pg):
    with pytest.raises(ValueError):
        pair.postgres.save("apple", [distance(5), {"kind": "steps"}], daily_totals=True)
    assert pg.one("SELECT count(*) FROM health.health_sample") == (0,)


# --------------------------------------------------------------------------- source_labels (ASKME-04)


def test_source_labels_is_the_ask_me_identifier_source_contract():
    from api.localdb.contracts import SourceLabelsContract

    assert isinstance(SyncStore.__new__(SyncStore), SourceLabelsContract)
    assert list(inspect.signature(SyncStore.source_labels).parameters) == ["self"]


@postgres
def test_source_labels_tell_none_recorded_from_could_not_read(pg):
    """ASK_ME.md 4.4 (M2): an empty set means none recorded; a failed read raises."""
    store = SyncStore(pg.pool, root_key=STORE_KEY)
    assert store.source_labels() == frozenset()
    store.save(
        "apple",
        [
            reading("heart_rate", "2026-10-04T08:00:00+10:00", 61, source="Synthetic Watch"),
            segment("asleep", "2026-10-03T23:00:00+10:00", "2026-10-04T06:00:00+10:00",
                    source=CANARY),
            reading("heart_rate", "2026-10-04T09:00:00+10:00", 62),
        ],
    )
    assert store.source_labels() == frozenset({"Synthetic Watch", CANARY})
    with pg.admin() as conn:
        conn.execute("REVOKE SELECT ON health.source FROM phi_app")
    with pytest.raises(LocalStorageError) as caught:
        store.source_labels()
    assert CANARY not in str(caught.value)
