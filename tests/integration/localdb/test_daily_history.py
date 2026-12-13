"""SyncStore.daily_history on PostgreSQL against SQLite (HEALTH-02, HEALTH_PAGE_AND_CHAT.md 2.3).

Acceptance (HEALTH_PAGE_AND_CHAT.md 12.2): the PostgreSQL ``daily_history`` equals HEALTH-01's
SQLite result for the same synthetic uploads across three zones and two DST boundaries; the label
optimisation equals the unoptimised path; the read is one ``REPEATABLE READ, READ ONLY``
transaction; the SQL is parameterised; storage errors leave through ``map_error``.

Both stores receive the same records through ``save`` and ``mark_daily_totals``. The inputs cover
labelled totals that win, a later label that replaces an earlier one, a backfilled label, labels
that do not win (an unknown unit, a negative value, a reading that does not start at local
midnight), readings across midnight, two sources on one day, a recorded zero, unit conversions,
sleep segments over DST nights, sleep summaries with a revision, and workouts near midnight.
Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only.
"""

from __future__ import annotations

import inspect
import io
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api import sync_store as sqlite_module
from api.localdb import history, migrate
from api.localdb.config import PostgresSettings
from api.localdb.contracts import LocalStorageError, LocalStorageUnavailable, SyncStoreContract
from api.localdb.identity import make_key_check
from api.localdb.pool import LocalPool
from api.localdb.sync_store import SyncStore
from api.sync_store import MAX_HISTORY_DAYS
from api.sync_store import SyncStore as SqliteSyncStore

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE.parents[2] / "src" / "api" / "localdb" / "migrations"
STORE_KEY = bytes(range(21, 53))
UPLOAD_CLOCK = datetime(2026, 11, 6, 1, 30, tzinfo=UTC)
ZONES = [ZoneInfo("Australia/Sydney"), ZoneInfo("America/New_York"), ZoneInfo("Asia/Kolkata")]
# Sydney moves to +11:00 on 4 October 2026; New York to -05:00 on 1 November 2026.
FIRST, LAST = date(2026, 9, 26), date(2026, 11, 5)
WATCH, PHONE = "Synthetic Watch", "Synthetic Phone"
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def reading(name, start, end, value, unit="count", source=WATCH) -> dict:
    record = {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit}
    if end is not None:
        record["end"] = end
    if source is not None:
        record["source"] = source
    return record


def sydney(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo("Australia/Sydney"))


def iso(moment: datetime) -> str:
    # The fixed offset the upload parsers keep (an aware ISO string).
    return moment.isoformat()


def hourly_steps() -> list[dict]:
    records = []
    for offset in range(15):
        day = date(2026, 9, 27) + timedelta(days=offset)
        for hour in range(8, 21):
            start = sydney(day, hour)
            records.append(reading("step_count", iso(start), iso(start + timedelta(hours=1)),
                                   100 + offset))
    return records


def segment(stage, start, end, source=WATCH) -> dict:
    return {"kind": "sleep", "name": "sleep_analysis", "stage": stage, "start": start,
            "end": end, "source": source}


def workout(identifier, start, minutes=40) -> dict:
    begin = datetime.fromisoformat(start)
    return {"kind": "workout", "id": identifier, "name": "Synthetic walk", "start": start,
            "end": (begin + timedelta(minutes=minutes)).isoformat(),
            "duration_seconds": minutes * 60}


RAW = [
    *hourly_steps(),
    # Across local midnight in Sydney: marks both days incomplete there.
    reading("step_count", "2026-10-02T23:30:00+10:00", "2026-10-03T00:30:00+10:00", 50),
    # A second source on one day: no total for it.
    reading("step_count", "2026-10-06T12:30:00+11:00", "2026-10-06T12:40:00+11:00", 30,
            source=PHONE),
    # Two days long, either side of the backfilled 10 October total: read once, not twice.
    reading("step_count", "2026-10-09T12:00:00+11:00", "2026-10-11T12:00:00+11:00", 5000),
    # A recorded zero.
    reading("step_count", "2026-10-12T09:00:00+11:00", "2026-10-12T10:00:00+11:00", 0),
    # Energy in kJ, dietary Calories and an unknown unit; basal energy; distance in metres.
    reading("active_energy", "2026-10-01T09:00:00+10:00", "2026-10-01T10:00:00+10:00", 418.4,
            "kJ"),
    reading("active_energy", "2026-10-02T09:00:00+10:00", "2026-10-02T10:00:00+10:00", 120,
            "Cal"),
    reading("active_energy", "2026-10-03T09:00:00+10:00", "2026-10-03T10:00:00+10:00", 3,
            "furlong"),
    reading("active_energy", "2026-10-09T09:00:00+11:00", "2026-10-09T10:00:00+11:00", 80,
            "kcal"),
    reading("basal_energy_burned", "2026-10-08T00:00:00+11:00", "2026-10-08T12:00:00+11:00",
            900, "kcal"),
    reading("walking_running_distance", "2026-10-05T07:00:00+11:00",
            "2026-10-05T07:30:00+11:00", 2500, "m"),
    reading("apple_exercise_time", "2026-10-07T07:00:00+11:00", "2026-10-07T07:30:00+11:00",
            30, "min"),
    # New York's repeated hour on 1 November, and a point reading.
    reading("step_count", "2026-11-01T01:10:00-04:00", "2026-11-01T01:50:00-04:00", 400),
    reading("step_count", "2026-11-01T01:10:00-05:00", "2026-11-01T01:50:00-05:00", 300),
    reading("step_count", "2026-11-03T12:00:00-05:00", None, 75),
    # Sleep: the Sydney DST night, two sources on one night, New York's DST night, a night
    # outside the window's margin.
    segment("core", "2026-10-03T23:00:00+10:00", "2026-10-04T01:30:00+10:00"),
    segment("rem", "2026-10-04T03:30:00+11:00", "2026-10-04T06:00:00+11:00"),
    segment("awake", "2026-10-04T06:00:00+11:00", "2026-10-04T06:10:00+11:00"),
    segment("in_bed", "2026-10-03T22:30:00+10:00", "2026-10-04T06:15:00+11:00"),
    segment("deep", "2026-10-10T23:00:00+11:00", "2026-10-11T05:00:00+11:00"),
    segment("asleep", "2026-10-10T23:30:00+11:00", "2026-10-11T04:00:00+11:00", PHONE),
    segment("core", "2026-11-01T00:30:00-04:00", "2026-11-01T01:30:00-05:00"),
    segment("deep", "2026-07-01T00:00:00+10:00", "2026-07-01T05:00:00+10:00"),
    reading("sleep_total", "2026-10-06T00:00:00+11:00", None, 7.25, "hr"),
    reading("sleep_total", "2026-10-07T00:00:00+11:00", None, 6.5, "hr"),
    reading("sleep_total", "2026-10-08T00:00:00+11:00", None, 420, "min"),
    reading("sleep_total", "2026-10-11T00:00:00+11:00", None, 9.0, "hr"),
    # Workouts near midnight in each zone, and one long before the window.
    workout("w-1", "2026-10-03T23:50:00+10:00"),
    workout("w-2", "2026-10-31T23:30:00-04:00"),
    workout("w-3", "2026-11-01T01:30:00-05:00"),
    workout("w-4", "2026-09-26T00:10:00+05:30"),
    workout("w-5", "2026-01-01T09:00:00+00:00"),
]
# Uploaded later: a revised sleep summary for 7 October wins over the first.
LATER = [reading("sleep_total", "2026-10-07T00:00:00+11:00", None, 7.0, "hr")]
# Daily-route uploads, one per batch (labels with ranks 1, 2, ...).
DAILY = [
    [reading("step_count", "2026-10-01T00:00:00+10:00", "2026-10-02T00:00:00+10:00", 12345)],
    [reading("step_count", "2026-10-05T00:00:00+11:00", "2026-10-06T00:00:00+11:00", 9, "furlong")],
    [reading("active_energy", "2026-10-09T00:00:00+11:00", "2026-10-10T00:00:00+11:00", -5,
             "kcal")],
    [reading("step_count", "2026-10-03T06:00:00+10:00", "2026-10-03T07:00:00+10:00", 777)],
    [reading("step_count", "2026-10-01T00:00:00+10:00", "2026-10-02T00:00:00+10:00", 13000,
             source=PHONE)],
    [reading("distance_walking_running", "2026-09-01T00:00:00+10:00",
             "2026-09-02T00:00:00+10:00", 4.2, "km")],
    [reading("step_count", "2026-11-02T00:00:00-05:00", "2026-11-03T00:00:00-05:00", 6000)],
]
# Saved as a plain reading, then backfilled as a daily total (a negative rank).
BACKFILL = [reading("step_count", "2026-10-10T00:00:00+11:00", "2026-10-11T00:00:00+11:00", 9000)]


# --------------------------------------------------------------------------- database


def give_to_migrator(server, name: str, roles) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
            sql.Identifier(name), sql.Identifier(roles.migrator)))


@pytest.fixture(scope="module")
def history_template(postgres_server, postgres_roles) -> Iterator[str]:
    def init(database) -> None:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        target = make_conninfo(database.conninfo, user=postgres_roles.migrator,
                               password=postgres_roles.passwords[postgres_roles.migrator])
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn, MIGRATIONS, expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)),
                out=out)
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def pool(postgres_server, postgres_roles, history_template) -> Iterator[LocalPool]:
    database = postgres_server.create_database(template=history_template)
    give_to_migrator(postgres_server, database.name, postgres_roles)
    settings = PostgresSettings(
        host=postgres_server.host, port=postgres_server.port, database=database.name,
        role=postgres_roles.app, password=postgres_roles.passwords[postgres_roles.app])
    opened = LocalPool(settings, root_key=STORE_KEY, expected_class="test",
                       application_name="phi-test-history", migrations_dir=MIGRATIONS,
                       max_size=3, timeout=10.0).open()
    try:
        yield opened
    finally:
        opened.close()
        postgres_server.drop_database(database.name)


@dataclass
class Pair:
    sqlite: SqliteSyncStore
    postgres: SyncStore

    def save(self, records: list[dict], **options) -> None:
        left = self.sqlite.save("apple", json.loads(json.dumps(records)), **options)
        right = self.postgres.save("apple", json.loads(json.dumps(records)), **options)
        assert right == left

    def history(self, zone: ZoneInfo, first: date, last: date) -> list[dict]:
        left = self.sqlite.daily_history(zone, first, last)
        right = self.postgres.daily_history(zone, first, last)
        assert right == left
        assert [list(row) for row in right] == [list(row) for row in left], "key order differs"
        return right


@pytest.fixture
def pair(pool, tmp_path, monkeypatch) -> Pair:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return UPLOAD_CLOCK.astimezone(tz) if tz is not None else UPLOAD_CLOCK

    monkeypatch.setattr(sqlite_module, "datetime", Frozen)
    home = tmp_path / "sqlite-sync"
    home.mkdir()
    sqlite = SqliteSyncStore(home, root_key=STORE_KEY)
    sqlite.initialize()
    store = SyncStore(pool, root_key=STORE_KEY, clock=lambda: UPLOAD_CLOCK)
    store.initialize()
    return Pair(sqlite, store)


def load(pair: Pair) -> None:
    pair.save(RAW)
    pair.save(LATER)
    for batch in DAILY:
        pair.save(batch, daily_totals=True)
    pair.save(BACKFILL)
    assert pair.sqlite.mark_daily_totals(json.loads(json.dumps(BACKFILL))) == 1
    assert pair.postgres.mark_daily_totals(json.loads(json.dumps(BACKFILL))) == 1


# --------------------------------------------------------------------------- without a database


def test_the_method_keeps_the_contract_and_the_sqlite_signature():
    # The whole-protocol isinstance check waits for EXT-06 (metric_history and friends).
    contract = inspect.signature(SyncStoreContract.daily_history).parameters
    wanted = inspect.signature(SqliteSyncStore.daily_history).parameters
    assert list(wanted) == list(contract)
    actual = inspect.signature(SyncStore.daily_history).parameters
    assert [(p.name, p.kind, p.default) for p in actual.values()] == [
        (p.name, p.kind, p.default) for p in wanted.values()]


def test_the_queries_are_parameterised():
    queries = {name: value for name, value in vars(history).items()
               if name.isupper() and isinstance(value, str) and "SELECT" in value}
    assert {"LABELLED_DAYS", "RUN_SAMPLES", "MAX_SPANS", "SUMMARIES", "SEGMENTS",
            "WORKOUTS"} <= set(queries)
    for name, query in queries.items():
        # Values travel only as driver parameters; nothing is formatted into the text.
        assert "{" not in query and "%%" not in query, name
        assert re.search(r"%\((\w+)\)s|%s", query) or name == "MAX_SPAN", name
    source = inspect.getsource(history.daily_history_rows) + inspect.getsource(
        history.daily_history)
    assert ".format(" not in source and 'f"SELECT' not in source and "% (" not in source


# --------------------------------------------------------------------------- parity


@postgres
@pytest.mark.parametrize("zone", ZONES, ids=str)
def test_daily_history_equals_sqlite_across_zones_and_dst(pair, zone):
    load(pair)
    rows = pair.history(zone, FIRST, LAST)
    assert len(rows) == (LAST - FIRST).days + 1
    # Each path of the optimisation is exercised: the optimised rows read fewer readings.
    with pair.postgres._pool.transaction(snapshot=True) as connection:
        optimised = history.daily_history_rows(connection, zone, FIRST, LAST)
        plain = history.daily_history_rows(connection, zone, FIRST, LAST, optimise=False)
    assert len(optimised) < len(plain)
    for rows_read in (optimised, plain):
        readings = [order for order, record, _ in rows_read if record["kind"] == "metric"]
        assert len(readings) == len(set(readings))
    assert history.daily_history(pair.postgres._pool, zone, FIRST, LAST, optimise=False) == rows
    # A few anchors (Sydney), so a shared mistake in both stores is not invisible.
    if str(zone) == "Australia/Sydney":
        day = {row["day"]: row for row in rows}
        assert day["2026-10-01"]["steps"] == 13000  # the later label wins
        assert day["2026-10-05"]["steps"] == 1404  # an unconvertible label does not win
        assert day["2026-10-06"]["steps"] is None  # two sources
        assert day["2026-10-10"]["steps"] == 9000  # backfilled label
        assert day["2026-10-12"]["steps"] == 0  # a recorded zero
        assert day["2026-10-20"]["steps"] is None  # nothing recorded
        assert day["2026-10-01"]["active_energy_kcal"] == 100.0  # 418.4 kJ
        assert day["2026-10-03"]["active_energy_kcal"] is None  # unknown unit
        assert day["2026-10-09"]["active_energy_kcal"] == 80  # a negative label does not win
        assert day["2026-10-04"]["sleep_hours"] == 5.0  # 2.5 h + 2.5 h over the DST change
        assert day["2026-10-07"]["sleep_hours"] == 7.0  # the revised summary
        assert day["2026-10-08"]["sleep_hours"] == 7.0  # 420 min
        assert day["2026-10-03"]["workout_count"] == 1


@postgres
def test_window_edges_cache_and_refusals_match_sqlite(pair):
    load(pair)
    sydney_zone = ZONES[0]
    longest = pair.history(sydney_zone, LAST - timedelta(days=MAX_HISTORY_DAYS - 1), LAST)
    assert len(longest) == MAX_HISTORY_DAYS
    assert pair.history(sydney_zone, FIRST, FIRST)[0]["day"] == FIRST.isoformat()
    for args in (
        (sydney_zone, FIRST, FIRST + timedelta(days=MAX_HISTORY_DAYS)),
        (sydney_zone, LAST, FIRST),
        ("Australia/Sydney", FIRST, LAST),
        (sydney_zone, datetime(2026, 10, 1, tzinfo=UTC), LAST),
        (sydney_zone, date(1, 1, 1), date(1, 1, 2)),
    ):
        with pytest.raises(ValueError) as left:
            pair.sqlite.daily_history(*args)
        with pytest.raises(ValueError) as right:
            pair.postgres.daily_history(*args)
        assert str(right.value) == str(left.value)
    # Cached per change token: a copy is handed out, and a new upload is seen.
    first_read = pair.history(sydney_zone, FIRST, LAST)
    first_read[0]["steps"] = -1
    again = pair.history(sydney_zone, FIRST, LAST)
    assert again[0]["steps"] != -1
    pair.save([reading("step_count", "2026-10-20T09:00:00+11:00", "2026-10-20T10:00:00+11:00",
                       42)])
    changed = {row["day"]: row for row in pair.history(sydney_zone, FIRST, LAST)}
    assert changed["2026-10-20"]["steps"] == 42


# --------------------------------------------------------------------------- transaction and errors


@postgres
def test_one_read_only_repeatable_read_transaction(pair, monkeypatch):
    load(pair)
    pool = pair.postgres._pool
    seen = []
    real = pool.transaction

    @contextmanager
    def watched(**options):
        with real(**options) as connection:
            seen.append((
                options,
                connection.execute("SHOW transaction_isolation").fetchone()[0],
                connection.execute("SHOW transaction_read_only").fetchone()[0],
            ))
            yield connection

    monkeypatch.setattr(pool, "transaction", watched)
    pair.postgres.daily_history(ZONES[1], FIRST, LAST)
    assert seen == [({"snapshot": True}, "repeatable read", "on")]


@postgres
def test_storage_errors_leave_as_storage_errors_without_text(pair, monkeypatch):
    load(pair)
    monkeypatch.setattr(history, "MAX_SPANS", "SELECT metric_id, max_span FROM"
                        " health.synthetic_missing_table WHERE metric_id = ANY(%s::int[])")
    with pytest.raises(LocalStorageError) as excinfo:
        pair.postgres.daily_history(ZONES[2], FIRST, LAST)
    # 42P01 (an undefined table) reads as a schema that is behind; never a psycopg error.
    assert isinstance(excinfo.value, LocalStorageUnavailable)
    assert (excinfo.value.reason, excinfo.value.sqlstate) == ("schema_behind", "42P01")
    assert excinfo.value.__cause__ is None and excinfo.value.__suppress_context__
    assert "synthetic_missing_table" not in str(excinfo.value)
