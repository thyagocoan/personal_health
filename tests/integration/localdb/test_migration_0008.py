"""0008 on a database that already holds a profile (STORAGE-10b). Synthetic data only.

Acceptance: applying 0008 after 0001-0007 keeps every existing profile row and value; existing
rows read in the save order and in GOAL_LIMITS order (``plan_last`` false, ``metric_order``
NULL); the file's statements can run again without error. Needs ``pytest --postgres``.
"""

from __future__ import annotations

import io
import shutil
from datetime import date

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from api.localdb import migrate
from api.localdb.identity import make_key_check
from api.localdb.profile_store import ProfileStore

from .test_sync_store import STORE_KEY, give_to_migrator

postgres = pytest.mark.postgres
MIGRATIONS = migrate.MIGRATIONS_DIR
ORDER_FILE = "0008_profile_key_order.sql"


def apply(conninfo: str, directory, *, first: bool = False) -> None:
    out = io.StringIO()
    initialize = (
        migrate.InitializeIdentity("test", lambda instance: make_key_check(STORE_KEY, instance))
        if first
        else None
    )
    with psycopg.connect(conninfo, autocommit=True, connect_timeout=10) as conn:
        code = migrate.apply(
            conn, directory, expect_class="test", initialize=initialize, no_backup=True, out=out
        )
    assert code == migrate.EXIT_OK, out.getvalue()


@postgres
def test_0008_keeps_existing_profile_rows_and_their_order(
    postgres_server, postgres_roles, tmp_path
):
    database = postgres_server.create_database()
    try:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        migrator = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        before = tmp_path / "before"
        before.mkdir()
        for path in MIGRATIONS.glob("*.sql"):
            if int(path.name[:4]) < 8:
                shutil.copyfile(path, before / path.name)
        apply(migrator, before, first=True)
        day = date(2026, 3, 2)
        with psycopg.connect(migrator, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO health.owner_profile (display_name) VALUES ('Synthetic Owner')"
            )
            conn.execute("INSERT INTO health.daily_goal (metric, target) VALUES ('steps', 9000)")
            conn.execute(
                "INSERT INTO health.day_goal (goal_date, metric, target) VALUES"
                " (%s, 'sleep_hours', 7.5), (%s, 'steps', 0)",
                (day, day),
            )
            rows_before = conn.execute(
                "SELECT goal_date, metric, target FROM health.day_goal ORDER BY metric"
            ).fetchall()

        apply(migrator, MIGRATIONS)
        with psycopg.connect(migrator, autocommit=True) as conn:
            assert conn.execute(
                "SELECT display_name, plan_last FROM health.owner_profile"
            ).fetchall() == [("Synthetic Owner", False)]
            assert conn.execute(
                "SELECT goal_date, metric, target FROM health.day_goal ORDER BY metric"
            ).fetchall() == rows_before
            assert conn.execute(
                "SELECT count(*) FROM health.day_goal WHERE metric_order IS NOT NULL"
            ).fetchone() == (0,)
            # Additive and idempotent: the statements run again without error or change.
            conn.execute((MIGRATIONS / ORDER_FILE).read_text(encoding="utf-8"))
            # The read the store runs, on this connection (it uses no pool state).
            profile = ProfileStore.__new__(ProfileStore)._read(conn)
        assert profile["name"] == "Synthetic Owner" and profile["goal_steps"] == 9000.0
        assert list(profile)[:3] == ["routine", "training_plan", "day_goals"]
        assert list(profile["day_goals"][day.isoformat()]) == ["steps", "sleep_hours"]
    finally:
        postgres_server.drop_database(database.name)
