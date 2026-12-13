"""The PostgreSQL ProfileStore against the SQLite one (STORAGE-08).

Acceptance (docs/architecture/LOCAL_STORAGE.md 2.5, 4.2 and section 9): ``get`` and ``save``
payloads are identical to the SQLite store; measurement history is appended only on change; an
empty save clears everything in the profile; the count limits stay in Python. The goal-planning
``update`` is covered too, because the plan lives in the same tables. The training preference is
never touched.

Every parity test drives both stores with the same input, built by the same validators the
routes use (``personal_profile._profile_fields``, ``goal_planning.validate_*`` and
``merge_day_goals``), and with the same frozen clock.

The real ``0004`` is not written yet and the runner refuses a gap, so the migrations are copied
into a scratch directory and the missing version is filled from ``schema_fixtures/``, as in
``test_schema.py``. Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only.
"""

from __future__ import annotations

import inspect
import io
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi import HTTPException
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api import goal_planning, personal_profile
from api.localdb import migrate
from api.localdb import profile_store as profile_store_module
from api.localdb.config import PostgresSettings
from api.localdb.contracts import ProfileStoreContract, StorageRejected
from api.localdb.identity import make_key_check
from api.localdb.pool import WRITE_LOCK_KEYS, LocalPool
from api.localdb.profile_store import ProfileStore
from api.personal_profile import MAX_GOALS
from api.personal_profile import ProfileStore as SqliteProfileStore

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE.parents[2] / "src" / "api" / "localdb" / "migrations"
PLACEHOLDERS = HERE / "schema_fixtures"
STORE_KEY = bytes(range(7, 39))
CANARY = "synthetic_canary_p8d2"
PROFILE_TABLES = (
    "owner_profile",
    "body_measurement",
    "daily_goal",
    "weekly_routine",
    "training_plan_day",
    "day_goal",
)
T0 = datetime(2026, 3, 1, 8, 0, 0, 123456, tzinfo=UTC)
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def details(**changes) -> dict:
    """Validated profile fields, exactly as the PUT /v1/profile route passes them."""
    raw = {
        "name": "Synthetic Owner",
        "dob": "1985-06-15",
        "location": "Testville",
        "weight_kg": 72.5,
        "height_cm": 178,
        "goal_steps": 9000,
        "goal_sleep_hours": 7.5,
    }
    raw.update(changes)
    return personal_profile._profile_fields(raw)


def empty_details() -> dict:
    return personal_profile._profile_fields({})


def week_routine() -> dict:
    return goal_planning.validate_routine(
        {
            day: {
                "day_type": "work" if day not in {"sat", "sun"} else "free",
                "wake": "06:45" if day not in {"sat", "sun"} else None,
                "bed": "23:00" if day != "mon" else "22:30",
            }
            for day in goal_planning.WEEKDAYS
        }
    )


def week_plan() -> dict:
    sessions = {
        "mon": {"type": "run", "minutes": 40, "intensity": "moderate"},
        "tue": {"type": "rest"},
        "wed": {"type": "strength", "minutes": 45, "intensity": None},
        "thu": {"type": "rest"},
        "fri": {"type": "cycle", "minutes": 60, "intensity": "easy"},
        "sat": {"type": "hiit", "minutes": 25, "intensity": "hard"},
        "sun": {"type": "walk", "minutes": 90},
    }
    return goal_planning.validate_training_plan(sessions)


def day_goal_change(current: dict, changes: dict) -> dict:
    today = date.today()
    checked = goal_planning.validate_day_goal_changes(changes, today)
    return {"day_goals": goal_planning.merge_day_goals(current, checked, today)}


def in_days(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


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
    return assemble(tmp_path_factory.mktemp("profile-schema") / "migrations")


@pytest.fixture(scope="module")
def profile_template(postgres_server, postgres_roles, schema_dir) -> Iterator[str]:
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

    def counts(self) -> dict[str, int]:
        with self.admin() as conn:
            return {
                table: conn.execute(
                    sql.SQL("SELECT count(*) FROM health.{}").format(sql.Identifier(table))
                ).fetchone()[0]
                for table in PROFILE_TABLES
            }

    def measurements(self) -> list[tuple]:
        with self.admin() as conn:
            return conn.execute(
                "SELECT kind, value, recorded_at FROM health.body_measurement "
                "ORDER BY measurement_id"
            ).fetchall()


@pytest.fixture
def pg(postgres_server, postgres_roles, profile_template, schema_dir) -> Iterator[Pg]:
    database = postgres_server.create_database(template=profile_template)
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
        application_name="phi-test-profile",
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
    """One frozen instant shared by both stores."""

    def __init__(self) -> None:
        self.current = T0
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.current.astimezone(tz) if tz is not None else clock.current

        self.datetime = Frozen

    def now(self) -> datetime:
        return self.current

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)


@dataclass
class Pair:
    sqlite: SqliteProfileStore
    postgres: ProfileStore
    clock: Clock

    def same(self, method: str, *args, order: bool = True):
        left = getattr(self.sqlite, method)(*args)
        right = getattr(self.postgres, method)(*args)
        assert right == left
        if left is not None and order:
            assert list(right) == list(left), "key order differs"
            if left.get("day_goals"):
                assert list(right["day_goals"]) == list(left["day_goals"])
        return right

    def get(self, *, order: bool = True):
        return self.same("get", order=order)

    def save(self, fields: dict):
        result = self.same("save", fields)
        self.get()
        return result

    def update(self, change):
        # Both stores pass their current profile; `change` must not keep state between calls.
        result = self.same("update", change, order=False)
        self.get(order=False)
        return result


@pytest.fixture
def pair(pg, tmp_path, monkeypatch) -> Pair:
    home = tmp_path / "sqlite-profile"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    clock = Clock()
    monkeypatch.setattr(personal_profile, "datetime", clock.datetime)
    return Pair(SqliteProfileStore(home), ProfileStore(pg.pool, clock=clock.now), clock)


# --------------------------------------------------------------------------- without a database


def test_postgres_store_satisfies_the_contract_and_keeps_the_sqlite_signatures():
    assert isinstance(ProfileStore.__new__(ProfileStore), ProfileStoreContract)
    for name in ("get", "save", "update", "plan_revisions"):
        wanted = inspect.signature(getattr(SqliteProfileStore, name)).parameters
        actual = inspect.signature(getattr(ProfileStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ], name


def test_store_never_names_the_training_preference():
    source = inspect.getsource(profile_store_module).casefold()
    # The module docstring says the preference is out of scope; the code must not name it.
    code = source.replace(profile_store_module.__doc__.casefold(), "")
    assert "preference" not in code


LOWEST = {metric: low for metric, (low, _high, _name) in personal_profile.GOAL_LIMITS.items()}


def test_count_limits_are_enforced_by_the_python_validators():
    goals = [(f"goal_{metric}", low) for metric, low in LOWEST.items()]
    with pytest.raises(HTTPException) as caught:
        personal_profile._profile_fields(dict(goals[: MAX_GOALS + 1]))
    assert caught.value.status_code == 422
    accepted = personal_profile._profile_fields(dict(goals[:MAX_GOALS]))
    assert sum(value is not None for value in accepted.values()) == MAX_GOALS

    day = in_days(1)
    metrics = list(LOWEST)
    with pytest.raises(HTTPException) as caught:
        day_goal_change({}, {day: {metric: LOWEST[metric] for metric in metrics[: MAX_GOALS + 1]}})
    assert caught.value.status_code == 422
    # 0 is "no goal that date" and does not count towards the limit.
    allowed = {metric: LOWEST[metric] for metric in metrics[:MAX_GOALS]}
    allowed.update({metric: 0 for metric in metrics[MAX_GOALS:]})
    assert len(day_goal_change({}, {day: allowed})["day_goals"][day]) == len(metrics)


# --------------------------------------------------------------------------- get and save


@postgres
def test_no_profile_reads_none_and_an_empty_first_save_writes_nothing(pair, pg):
    assert pair.get() is None
    assert pair.save(empty_details()) is None
    assert pg.counts() == dict.fromkeys(PROFILE_TABLES, 0)


@postgres
def test_save_and_get_payloads_match_sqlite(pair, pg):
    saved = pair.save(details())
    assert saved["weight_at"] == saved["height_at"] == T0.isoformat()
    assert saved["goal_steps"] == 9000.0 and saved["goal_exercise_minutes"] is None
    assert saved["routine"] is None and saved["training_plan"] is None
    assert saved["day_goals"] == {}

    pair.clock.advance(hours=1)
    # Other details and goals change; measurements do not.
    changed = pair.save(
        details(
            name="Other Synthetic",
            dob=None,
            location=None,
            goal_steps=None,
            goal_exercise_minutes=30,
            goal_basal_energy_kcal=1500,
        )
    )
    assert changed["weight_at"] == T0.isoformat()
    assert changed["goal_steps"] is None and changed["goal_exercise_minutes"] == 30.0

    pair.clock.advance(hours=1)
    pair.save(
        details(
            weight_kg=None,
            height_cm=181.5,
            goal_steps=12000,
            goal_distance_km=5,
            goal_active_energy_kcal=600,
        )
    )
    pair.clock.advance(days=1)
    pair.save(details(weight_kg=70.25))
    with pg.admin() as conn:
        goals = dict(conn.execute("SELECT metric, target FROM health.daily_goal"))
    assert goals == {"steps": 9000.0, "sleep_hours": 7.5}


@postgres
def test_measurement_history_is_appended_only_on_change(pair, pg):
    pair.save(details())
    assert [(kind, value) for kind, value, _ in pg.measurements()] == [
        ("weight_kg", 72.5),
        ("height_cm", 178.0),
    ]

    for _ in range(2):
        pair.clock.advance(minutes=5)
        unchanged = pair.save(details(name="Renamed"))
        assert unchanged["weight_at"] == unchanged["height_at"] == T0.isoformat()
    assert len(pg.measurements()) == 2

    pair.clock.advance(minutes=5)
    later = pair.clock.current
    moved = pair.save(details(weight_kg=73))
    assert moved["weight_at"] == later.isoformat() and moved["height_at"] == T0.isoformat()

    pair.clock.advance(minutes=5)
    cleared = pair.save(details(weight_kg=None))
    assert cleared["weight_kg"] is None and cleared["weight_at"] is None
    pair.clock.advance(minutes=5)
    pair.save(details(weight_kg=None))  # still cleared: nothing new

    pair.clock.advance(minutes=5)
    back = pair.clock.current
    restored = pair.save(details(weight_kg=73))  # same value as before the clear: a change
    assert restored["weight_at"] == back.isoformat()

    rows = pg.measurements()
    assert [(kind, value) for kind, value, _ in rows] == [
        ("weight_kg", 72.5),
        ("height_cm", 178.0),
        ("weight_kg", 73.0),
        ("weight_kg", None),
        ("weight_kg", 73.0),
    ]
    assert [recorded_at for *_, recorded_at in rows][-1] == back
    # Ties on recorded_at resolve to the newest row, as the index orders them.
    pair.save(details(weight_kg=74))
    pair.save(details(weight_kg=75))
    assert pair.get()["weight_kg"] == 75.0


@postgres
def test_empty_save_clears_everything_in_the_profile(pair, pg):
    pair.save(details(goal_exercise_minutes=30))
    pair.clock.advance(minutes=1)
    pair.save(details(weight_kg=80, goal_exercise_minutes=30))
    assert pg.counts() == {
        "owner_profile": 1,
        "body_measurement": 3,
        "daily_goal": 3,
        "weekly_routine": 0,
        "training_plan_day": 0,
        "day_goal": 0,
    }
    assert pair.save(empty_details()) is None
    assert pair.get() is None
    assert pg.counts() == dict.fromkeys(PROFILE_TABLES, 0)

    # A new profile starts a new history.
    pair.clock.advance(minutes=1)
    again = pair.save(details())
    assert again["weight_at"] == pair.clock.current.isoformat()
    assert len(pg.measurements()) == 2


@postgres
def test_empty_save_with_a_plan_keeps_the_plan_and_clears_the_details(pair, pg):
    pair.save(details())
    pair.update(lambda _: {"routine": week_routine()})
    pair.update(lambda _: {"training_plan": week_plan()})
    pair.update(lambda profile: day_goal_change(profile["day_goals"], {in_days(2): {"steps": 0}}))
    pair.clock.advance(minutes=1)
    kept = pair.save(empty_details())
    assert kept["routine"] == week_routine() and kept["training_plan"] == week_plan()
    assert kept["day_goals"] == {in_days(2): {"steps": 0.0}}
    assert all(kept[field] is None for field in profile_store_module.DETAIL_FIELDS)
    assert kept["weight_at"] is None and kept["height_at"] is None
    counts = pg.counts()
    assert counts["daily_goal"] == 0 and counts["weekly_routine"] == 7
    assert counts["training_plan_day"] == 7 and counts["day_goal"] == 1
    # The clear is recorded in the history; the rows stay until the profile is deleted.
    assert [(kind, value) for kind, value, _ in pg.measurements()][-2:] == [
        ("weight_kg", None),
        ("height_cm", None),
    ]


# --------------------------------------------------------------------------- plan (update)


@postgres
def test_plan_updates_match_sqlite(pair, pg):
    # A plan before any details creates the profile, as with SQLite.
    created = pair.update(lambda _: {"routine": week_routine()})
    assert created["name"] is None and created["routine"]["mon"] == {
        "day_type": "work",
        "wake": "06:45",
        "bed": "22:30",
    }
    pair.save(details())
    pair.update(lambda _: {"training_plan": week_plan()})
    rest = {"type": "rest", "minutes": None, "intensity": None, "start_time": None}
    assert pair.get()["training_plan"]["tue"] == rest

    first, second, third = in_days(0), in_days(3), in_days(10)
    pair.update(
        lambda p: day_goal_change(
            p["day_goals"],
            {
                third: {"steps": 11000, "sleep_hours": 8},
                first: {
                    "exercise_minutes": 0,
                    "steps": 7000,
                    "active_energy_kcal": 500,
                    "sleep_hours": 7,
                    "distance_km": 0,
                    "basal_energy_kcal": 1600,
                },
            },
        )
    )
    pair.update(lambda p: day_goal_change(p["day_goals"], {second: {"steps": 0}}))
    pair.update(lambda p: day_goal_change(p["day_goals"], {third: {"steps": None}}))
    profile = pair.get()
    assert list(profile["day_goals"]) == [first, second, third]
    assert profile["day_goals"][third] == {"sleep_hours": 8.0}
    assert profile["day_goals"][first]["exercise_minutes"] == 0.0

    changed = week_routine()
    changed["sun"] = {"day_type": "work", "wake": "05:00", "bed": "21:15"}
    pair.update(lambda _: {"routine": changed})
    assert pg.counts()["weekly_routine"] == 7
    pair.update(lambda _: {"routine": None})
    pair.update(lambda p: day_goal_change(p["day_goals"], {third: {"sleep_hours": None}}))
    counts = pg.counts()
    assert counts["weekly_routine"] == 0 and counts["training_plan_day"] == 7
    assert counts["day_goal"] == 7


@postgres
def test_clearing_the_last_plan_without_details_deletes_the_profile(pair, pg):
    pair.update(lambda _: {"training_plan": week_plan()})
    pair.update(lambda p: day_goal_change(p["day_goals"], {in_days(1): {"steps": 5000}}))
    pair.update(lambda _: {"training_plan": None})
    cleared = pair.update(lambda p: day_goal_change(p["day_goals"], {in_days(1): {"steps": None}}))
    assert cleared is None
    assert pair.get() is None
    assert pg.counts() == dict.fromkeys(PROFILE_TABLES, 0)


@postgres
def test_update_refuses_detail_fields_and_rolls_back_when_change_raises(pair, pg):
    pair.save(details())
    pair.update(lambda _: {"routine": week_routine()})
    before = pg.counts()
    with pytest.raises(ValueError, match="Only plan fields"):
        pair.postgres.update(lambda _: {"routine": None, "name": "x"})

    def refuse(profile):
        raise HTTPException(422, "Choose up to 4 goals")

    with pytest.raises(HTTPException):
        pair.postgres.update(refuse)
    with pytest.raises(ValueError, match="Only profile details"):
        pair.postgres.save({**details(), "routine": None})
    assert pg.counts() == before
    assert pair.postgres.get() == pair.sqlite.get()


@postgres
def test_count_limits_are_not_database_constraints(pair, pg):
    """The schema stores more than MAX_GOALS goals; only the Python validators refuse them."""
    every_goal = {f"goal_{metric}": float(low) for metric, low in LOWEST.items()}
    fields = {**empty_details(), **every_goal}
    saved = pair.save(fields)
    assert sum(saved[key] is not None for key in every_goal) == len(every_goal) > MAX_GOALS

    day = in_days(1)
    six = {metric: float(low) for metric, low in LOWEST.items()}
    pair.update(lambda _: {"day_goals": {day: dict(six)}})
    assert pg.counts()["day_goal"] == len(six)


# --------------------------------------------------------------------------- errors, locking


@postgres
def test_a_value_the_database_refuses_carries_the_constraint_only(pair, pg):
    pair.save(details())
    before = pair.postgres.get()
    too_long = {**details(), "name": CANARY + "x" * 160}
    with pytest.raises(StorageRejected) as caught:
        pair.postgres.save(too_long)
    assert caught.value.sqlstate == "23514"
    assert caught.value.constraint == "owner_profile_display_name_check"
    assert CANARY not in str(caught.value) and CANARY not in repr(caught.value.public_body())
    assert caught.value.__cause__ is None and caught.value.__suppress_context__

    with pytest.raises(StorageRejected) as caught:
        pair.postgres.save({**details(), "weight_kg": 5000.0})
    assert caught.value.constraint == "body_measurement_value_check"
    six_days = {day: v for day, v in week_routine().items() if day != "sun"}
    with pytest.raises(StorageRejected) as caught:
        pair.postgres.update(lambda _: {"routine": six_days})
    assert caught.value.constraint == "weekly_routine_full_week"
    assert pair.postgres.get() == before


@postgres
def test_writes_wait_for_the_profile_write_lock(pair, pg):
    finished = threading.Event()
    with pg.admin() as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (WRITE_LOCK_KEYS["profile"],))
        worker = threading.Thread(
            target=lambda: (pair.postgres.save(details()), finished.set()), daemon=True
        )
        worker.start()
        assert not finished.wait(1.0)
        assert pair.postgres.get() is None  # reads do not take the lock
        holder.execute("SELECT pg_advisory_unlock(%s)", (WRITE_LOCK_KEYS["profile"],))
        worker.join(10)
    assert finished.is_set()
    assert pair.postgres.get()["name"] == "Synthetic Owner"


@postgres
def test_unchanged_save_does_not_touch_rows(pair, pg):
    pair.save(details())
    with pg.admin() as conn:
        stamps = conn.execute(
            "SELECT (SELECT updated_at FROM health.owner_profile), "
            "(SELECT array_agg(updated_at ORDER BY metric) FROM health.daily_goal)"
        ).fetchone()
    pair.clock.advance(minutes=1)
    pair.save(details())
    with pg.admin() as conn:
        again = conn.execute(
            "SELECT (SELECT updated_at FROM health.owner_profile), "
            "(SELECT array_agg(updated_at ORDER BY metric) FROM health.daily_goal)"
        ).fetchone()
    assert again == stamps
    assert len(pg.measurements()) == 2


# --------------------------------------------------------------------------- training preference


@postgres
def test_only_profile_tables_hang_off_the_profile_row(pg):
    """A later table (TRAINING-05's workout_preference) must not cascade from owner_profile."""
    with pg.admin() as conn:
        referencing = {
            row[0]
            for row in conn.execute(
                "SELECT conrelid::regclass::text FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'health.owner_profile'::regclass"
            )
        }
    # 0009 adds the plan revisions (EXT-01), which go with the profile by design (7.1).
    assert referencing == {f"health.{table}" for table in PROFILE_TABLES[1:]} | {
        "health.training_plan_revision"
    }


@postgres
def test_saving_or_clearing_the_profile_leaves_other_tables_alone(pair, pg):
    with pg.admin() as conn:
        conn.execute(
            "CREATE TABLE health.preference_standin (slot boolean PRIMARY KEY, data bytea NOT NULL)"
        )
        conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON health.preference_standin TO phi_app")
        conn.execute("INSERT INTO health.preference_standin VALUES (true, '\\x0102')")
    pair.save(details())
    pair.update(lambda _: {"routine": week_routine()})
    pair.update(lambda _: {"routine": None})
    assert pair.save(empty_details()) is None
    with pg.admin() as conn:
        rows = conn.execute("SELECT slot, data FROM health.preference_standin").fetchall()
    assert rows == [(True, b"\x01\x02")]


# --------------------------------------------------------------------------- plan revisions (EXT-15)

REVISION_TABLES = ("training_plan_revision", "training_plan_revision_day")


def revision_counts(pg: Pg) -> dict[str, int]:
    with pg.admin() as conn:
        return {
            table: conn.execute(
                sql.SQL("SELECT count(*) FROM health.{}").format(sql.Identifier(table))
            ).fetchone()[0]
            for table in REVISION_TABLES
        }


def other_plan() -> dict:
    plan = week_plan()
    plan["tue"] = {"type": "swim", "minutes": 30, "intensity": "easy"}
    return goal_planning.validate_training_plan(plan)


def sessions(plan: dict) -> dict:
    """A plan as a revision records it: without start times (NUT-07)."""
    return {
        day: {key: value for key, value in session.items() if key != "start_time"}
        for day, session in plan.items()
    }


def timed_plan(**start_times) -> dict:
    """week_plan() with session start times, validated as the route does."""
    plan = week_plan()
    for day, clock in start_times.items():
        plan[day] = {**plan[day], "start_time": clock}
    return goal_planning.validate_training_plan(plan)


@postgres
def test_session_start_times_match_sqlite(pair, pg):
    """NUT-07: start_time round-trips as "HH:MM" or None, identically on both backends."""
    plan = pair.update(lambda _: {"training_plan": timed_plan(mon="07:30", sat="23:59")})
    assert plan["training_plan"]["mon"] == {
        "type": "run", "minutes": 40, "intensity": "moderate", "start_time": "07:30"
    }
    profile = pair.get()
    assert profile["training_plan"] == timed_plan(mon="07:30", sat="23:59")
    assert [list(day) for day in profile["training_plan"].values()] == [
        ["type", "minutes", "intensity", "start_time"]
    ] * 7
    with pg.admin() as conn:
        stored = dict(
            conn.execute("SELECT weekday, start_time FROM health.training_plan_day").fetchall()
        )
    assert stored == {
        **dict.fromkeys(goal_planning.WEEKDAYS), "mon": time(7, 30), "sat": time(23, 59)
    }

    # A start-time-only change, then clearing it: both are plan changes on both backends.
    pair.clock.advance(minutes=1)
    pair.update(lambda _: {"training_plan": timed_plan(mon="00:00")})
    pair.clock.advance(minutes=1)
    pair.update(lambda _: {"training_plan": week_plan()})
    pair.update(lambda _: {"training_plan": week_plan()})  # unchanged: nothing new
    assert pair.get()["training_plan"]["mon"]["start_time"] is None
    revisions = pair.same("plan_revisions", order=False)
    # Revision history does not record start times: training_plan_revision_day has no column.
    assert [item["plan"] for item in revisions] == [sessions(week_plan())] * 3
    assert revision_counts(pg) == {"training_plan_revision": 3, "training_plan_revision_day": 21}


@postgres
def test_the_database_refuses_a_start_time_on_a_rest_day_or_with_seconds(pair, pg):
    """The validator refuses these first; the 0011 CHECKs are the second line."""
    pair.update(lambda _: {"training_plan": timed_plan(mon="07:30")})
    before = pair.postgres.get()
    for day, clock, constraint in (
        ("tue", "07:30", "training_plan_day_start_rest_check"),
        ("mon", "07:30:15", "training_plan_day_start_time_check"),
    ):
        plan = timed_plan()
        plan[day] = {**plan[day], "start_time": clock}
        with pytest.raises(StorageRejected) as caught:
            pair.postgres.update(lambda _, plan=plan: {"training_plan": plan})
        assert caught.value.constraint == constraint
    assert pair.postgres.get() == before
    with pytest.raises(HTTPException) as caught:
        goal_planning.validate_training_plan(
            {**timed_plan(), "tue": {"type": "rest", "start_time": "07:30"}}
        )
    assert caught.value.status_code == 422


@postgres
def test_plan_revisions_match_sqlite(pair, pg):
    assert pair.same("plan_revisions", order=False) == []
    pair.update(lambda _: {"training_plan": week_plan()})
    pair.clock.advance(minutes=1)
    pair.update(lambda _: {"training_plan": week_plan()})  # unchanged: nothing new
    pair.update(lambda _: {"routine": week_routine()})  # another field: nothing new
    pair.save(details())  # the profile form: nothing new
    pair.clock.advance(minutes=1)
    pair.update(lambda _: {"training_plan": other_plan()})
    pair.clock.advance(minutes=1)
    pair.update(lambda _: {"training_plan": None})
    revisions = pair.same("plan_revisions", order=False)
    assert [(item["plan"], item["seeded"]) for item in revisions] == [
        (sessions(week_plan()), False),
        (sessions(other_plan()), False),
        (None, False),
    ]
    assert [item["saved_at"] for item in revisions] == [
        T0.isoformat(),
        (T0 + timedelta(minutes=2)).isoformat(),
        (T0 + timedelta(minutes=3)).isoformat(),
    ]
    assert [list(item) for item in revisions] == [["saved_at", "plan", "seeded"]] * 3
    assert revision_counts(pg) == {"training_plan_revision": 3, "training_plan_revision_day": 14}


@postgres
def test_a_plan_saved_before_revisions_is_seeded_as_sqlite_does(pair, pg):
    pair.update(lambda _: {"training_plan": week_plan()})
    # As before 0009 / EXT-14: a saved plan and no revision on either backend.
    with pg.admin() as conn:
        # Superuser only: skips the deferred completeness triggers for this direct delete.
        conn.execute("SET session_replication_role = replica")
        conn.execute("DELETE FROM health.training_plan_revision_day")
        conn.execute("DELETE FROM health.training_plan_revision")
    with closing(sqlite3.connect(pair.sqlite._path)) as conn, conn:
        conn.execute("DELETE FROM training_plan_revision")
    pair.clock.advance(hours=1)
    first = pair.same("plan_revisions", order=False)
    assert [(item["plan"], item["seeded"]) for item in first] == [(sessions(week_plan()), True)]
    assert pair.same("plan_revisions", order=False) == first
    pair.clock.advance(hours=1)
    pair.update(lambda _: {"training_plan": other_plan()})
    assert [(r["plan"], r["seeded"]) for r in pair.same("plan_revisions", order=False)] == [
        (sessions(week_plan()), True),
        (sessions(other_plan()), False),
    ]


@postgres
def test_a_change_before_any_read_seeds_the_earlier_plan_first(pair, pg):
    pair.update(lambda _: {"training_plan": week_plan()})
    with pg.admin() as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("DELETE FROM health.training_plan_revision_day")
        conn.execute("DELETE FROM health.training_plan_revision")
    with closing(sqlite3.connect(pair.sqlite._path)) as conn, conn:
        conn.execute("DELETE FROM training_plan_revision")
    pair.clock.advance(minutes=5)
    pair.update(lambda _: {"training_plan": other_plan()})
    revisions = pair.same("plan_revisions", order=False)
    assert [(item["plan"], item["seeded"]) for item in revisions] == [
        (sessions(week_plan()), True),
        (sessions(other_plan()), False),
    ]


@postgres
def test_revisions_cascade_with_the_profile_and_roll_back_with_the_update(pair, pg):
    pair.save(details())
    pair.update(lambda _: {"training_plan": week_plan()})

    def refuse(profile):
        raise HTTPException(422, "Choose up to 4 goals")

    with pytest.raises(HTTPException):
        pair.postgres.update(refuse)
    # A plan change whose transaction fails at commit leaves no revision behind.
    six_days = {day: value for day, value in week_plan().items() if day != "sun"}
    with pytest.raises(StorageRejected):
        pair.postgres.update(lambda _: {"training_plan": six_days})
    assert revision_counts(pg) == {"training_plan_revision": 1, "training_plan_revision_day": 7}
    pair.update(lambda _: {"training_plan": None})
    assert revision_counts(pg)["training_plan_revision"] == 2
    assert pair.save(empty_details()) is None  # no details and no plan: the profile goes
    assert revision_counts(pg) == {"training_plan_revision": 0, "training_plan_revision_day": 0}
    assert pair.same("plan_revisions", order=False) == []


@postgres
def test_plan_revisions_seed_under_the_profile_lock(pair, pg):
    pair.update(lambda _: {"training_plan": week_plan()})
    with pg.admin() as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("DELETE FROM health.training_plan_revision_day")
        conn.execute("DELETE FROM health.training_plan_revision")
    finished = threading.Event()
    with pg.admin() as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (WRITE_LOCK_KEYS["profile"],))
        worker = threading.Thread(
            target=lambda: (pair.postgres.plan_revisions(), finished.set()), daemon=True
        )
        worker.start()
        assert not finished.wait(1.0)
        holder.execute("SELECT pg_advisory_unlock(%s)", (WRITE_LOCK_KEYS["profile"],))
        worker.join(10)
    assert finished.is_set()
    assert revision_counts(pg)["training_plan_revision"] == 1
