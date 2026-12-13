"""The PostgreSQL JournalStore against the SQLite one (EXT-13, HEALTH_RECORD_EXTENSIONS.md 5).

Acceptance: every store method and every ``/v1/journal`` route answers with the SQLite store's
bytes for the same input, identifiers and frozen clock; the rules of ``tests/unit/test_journal.py``
hold on PostgreSQL (window, newest-first order, cursor ``entry_date|HH:MM|id``, case-folded tags,
first spelling, revisions); only ``entry_date`` is readable in the table and a ``pg_dump``; and a
sealed entry is bound to its row and revision.

Tests marked ``postgres`` need ``pytest --postgres``; they use the database of the STORAGE-06
tests. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
from datetime import date

import pytest
from fastapi import FastAPI

from api import journal
from api.localdb import journal_store as store_module
from api.localdb.config import KEY_PURPOSES
from api.localdb.contracts import JournalStoreContract, RevisionConflict
from api.localdb.journal_store import JournalStore

from . import test_sync_store as sync_tests
from .test_medicine_store import Clock, _call, encode, identifiers
from .test_sync_store import STORE_KEY

schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg

TODAY = date(2026, 12, 11)
CANARY = "Qwyxlent canary note 4410"
NOTE = {"entry_date": "2026-12-10", "time": "21:15", "text": "Synthetic walk note", "tags": []}
FIRST, LAST = date(2026, 1, 1), date(2026, 12, 31)
WINDOW = {"first": "2026-01-01", "last": "2026-12-31"}
postgres = pytest.mark.postgres


def note(**changes) -> dict:
    return {**NOTE, **changes}


class Pair:
    """Run one call on both stores; compare results (as bytes) or the error class and text."""

    def __init__(self, sqlite, postgres, clock: Clock):
        self.sqlite, self.postgres, self.clock = sqlite, postgres, clock

    def __call__(self, method: str, *args):
        outcomes = []
        for store in (self.sqlite, self.postgres):
            try:
                outcomes.append(("ok", getattr(store, method)(*args)))
            except (RevisionConflict, ValueError) as error:
                outcomes.append((type(error).__name__, str(error)))
        left, right = outcomes
        assert left[0] == right[0], (method, left, right)
        assert encode(right[1]) == encode(left[1]), method
        self.clock.tick()
        return right[1]


@pytest.fixture
def pair(pg, tmp_path, monkeypatch) -> Pair:
    (tmp_path / "store-key").write_bytes(STORE_KEY)
    clock = Clock()
    monkeypatch.setattr(journal, "datetime", clock.datetime)
    monkeypatch.setattr(journal, "secrets", identifiers())
    monkeypatch.setattr(store_module, "secrets", identifiers())
    sqlite = journal.JournalStore(tmp_path, today=lambda: TODAY)
    postgres = JournalStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now)
    return Pair(sqlite, postgres, clock)


@pytest.fixture
def store(pg) -> JournalStore:
    return JournalStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY)


# --------------------------------------------------------------------------- without a database


def test_postgres_store_satisfies_the_contract_with_the_sqlite_signatures():
    assert isinstance(JournalStore.__new__(JournalStore), JournalStoreContract)
    for name, member in vars(JournalStoreContract).items():
        if name.startswith("_") or not callable(member):
            continue
        wanted = inspect.signature(getattr(journal.JournalStore, name)).parameters
        actual = inspect.signature(getattr(JournalStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ], name


def test_key_purpose_is_its_own():
    assert store_module.KEY_PURPOSE == "pg journal v1" and store_module.KEY_PURPOSE in KEY_PURPOSES


# --------------------------------------------------------------------------- parity: store


@postgres
def test_list_window_order_and_pages_match_sqlite(pair):
    rows = [
        ("2026-03-01", None),
        ("2026-03-01", "09:00"),
        ("2026-03-02", "07:00"),
        ("2025-12-31", "10:00"),
        ("2026-02-10", None),
        ("2026-03-01", "09:00"),
        ("2026-03-01", "23:59"),
        ("2026-03-01", None),
        ("2026-12-12", "00:00"),
        ("2026-01-01", None),
    ]
    for day, time in rows:
        pair("create", note(entry_date=day, time=time, text=f"Synthetic {day} {time}"))
    for limit in (1, 2, 3, 4, 9, 10, 100):
        before = None
        while True:
            page = pair("list", FIRST, LAST, None, before, limit)
            before = page["next_before"]
            if before is None:
                break
    pair("list", date(2026, 3, 1), date(2026, 3, 1), None, None, 100)
    pair("list", date(2026, 3, 2), date(2026, 12, 31), None, f"2026-03-01||{'f' * 32}", 5)
    pair("list", FIRST, LAST, None, f"2026-03-01|09:30|{'0' * 32}", 3)
    pair("list", FIRST, LAST, None, f"2025-06-01||{'0' * 32}", 3)
    for bad in ("nope", "2026-13-01||" + "a" * 32):
        pair("list", FIRST, LAST, None, bad, 2)
    for limit in (0, 101, True):
        pair("list", FIRST, LAST, None, None, limit)
    pair("list", date(2017, 1, 1), date(2027, 1, 8), None, None, 1)
    pair("list", date(2017, 1, 1), date(2027, 1, 9), None, None, 1)
    pair("list", LAST, FIRST, None, None, 1)


@postgres
def test_tags_filters_and_first_spelling_match_sqlite(pair):
    pair("create", note(text="Synthetic one", tags=["Left Knee", "sleep"]))
    pair("create", note(text="Synthetic two", tags=["left knee", "Run"], time=None))
    pair("create", note(text="Synthetic three", tags=["SLEEP", "sleep", "Sleep"]))
    pair("create", note(entry_date="2026-02-01", text="Synthetic four", tags=["Pós-treino"]))
    for tag in ("LEFT KNEE", "sleep", "run", "pós-TREINO", "absent", "bad!", "x" * 33):
        for limit in (1, 2, 50):
            before = None
            while True:
                page = pair("list", FIRST, LAST, tag, before, limit)
                before = page.get("next_before") if isinstance(page, dict) else None
                if before is None:
                    break
    assert pair("tags") == [
        {"tag": "Left Knee", "count": 2},
        {"tag": "sleep", "count": 2},
        {"tag": "Pós-treino", "count": 1},
        {"tag": "Run", "count": 1},
    ]


@postgres
def test_replace_delete_and_rules_match_sqlite(pair):
    created = pair("create", note())
    pair("replace", created["id"], note(text="Synthetic changed", entry_date="2026-11-30"), 1)
    pair("replace", created["id"], note(), 1)
    pair("delete", created["id"], 1)
    pair("list", FIRST, LAST, None, None, 10)
    pair("delete", created["id"], 2)
    pair("delete", created["id"], 2)
    pair("replace", created["id"], note(), 2)
    pair("replace", "not an id", note(), 1)
    pair("delete", "not an id", 1)
    for changes in (
        {"entry_date": None},
        {"entry_date": "2026-12-13"},
        {"entry_date": "1899-12-31"},
        {"entry_date": "10/12/2026"},
        {"time": "7:00"},
        {"text": "  "},
        {"text": "x" * 4001},
        {"text": "Synthetic\u0000"},
        {"tags": "sleep"},
        {"tags": ["a"] * 9},
        {"tags": [""]},
        {"tags": ["x" * 33]},
        {"tags": ["sleep!"]},
        {"tags": [3]},
        {"mood": "fine"},
    ):
        pair("create", note(**changes))
    pair(
        "create",
        note(entry_date="2026-12-12", time=None, text="Line one\r\nLine two  ",
             tags=["  Joelho   esquerdo ", "pós-treino", "Lado 2"]),
    )
    pair("tags")


@postgres
def test_summary_counts_and_newest_date_match_sqlite(pair):
    # EXT-25: a count and one date for the Health page inventory, never text or tags.
    assert pair("summary") == {"entries": 0, "newest_date": None}
    first = pair("create", note(entry_date="2026-03-01", text=CANARY, tags=["Canarytag"]))
    pair("create", note(entry_date="2025-12-31", time=None))
    assert pair("summary") == {"entries": 2, "newest_date": "2026-03-01"}
    # Tomorrow is the latest date a note may have, and it is the newest.
    latest = pair("create", note(entry_date="2026-12-12"))
    pair("create", note(entry_date="2026-12-12", time="06:00"))
    assert pair("summary") == {"entries": 4, "newest_date": "2026-12-12"}
    pair("replace", first["id"], note(entry_date="2027-01-01"), 1)
    pair("replace", latest["id"], note(entry_date="2026-11-30"), 1)
    pair("delete", first["id"], 1)
    summary = pair("summary")
    assert summary == {"entries": 3, "newest_date": "2026-12-12"}
    assert CANARY not in json.dumps(summary) and "Canarytag" not in json.dumps(summary)


@postgres
def test_summary_counts_in_sql_without_opening_entries(store, pg):
    # The deliberate difference: the date is clear here, so a damaged entry is still counted.
    one = store.create(note())
    two = store.create(note(text="Synthetic other", entry_date="2026-12-09"))
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.journal_entry SET entry_enc = (SELECT entry_enc FROM"
            " health.journal_entry WHERE entry_id = %s) WHERE entry_id = %s",
            (one["id"], two["id"]),
        )
    with pytest.raises(journal.UnreadableJournalEntry):
        store.tags()
    assert store.summary() == {"entries": 2, "newest_date": "2026-12-10"}


@postgres
def test_routes_answer_with_the_same_bytes(pair):
    apps = []
    for store in (pair.sqlite, pair.postgres):
        app = FastAPI()
        app.include_router(journal.create_journal_router(store))
        apps.append(app)

    def same(method, path, **options):
        left, right = (asyncio.run(_call(app, method, path, **options)) for app in apps)
        assert right == left, (method, path, left, right)
        pair.clock.tick()
        return right[0], json.loads(right[1]) if right[1] else None

    status, created = same("POST", "/v1/journal", data=note(tags=["Sleep"]))
    assert status == 201
    same("POST", "/v1/journal", data=note(time=None, tags=["sleep", "Run"]))
    same("GET", "/v1/journal", query=WINDOW)
    status, page = same("GET", "/v1/journal", query={**WINDOW, "tag": "SLEEP", "limit": 1})
    assert status == 200 and page["next_before"] is not None
    same("GET", "/v1/journal", query={**WINDOW, "tag": "SLEEP", "before": page["next_before"]})
    same("GET", "/v1/journal", query={**WINDOW, "limit": 0})
    same("GET", "/v1/journal", query={"first": "2000-01-01", "last": "2026-12-31"})
    same("GET", "/v1/journal/tags")
    path = f"/v1/journal/{created['id']}"
    same("PUT", path, data={**note(text="Synthetic edited"), "revision": 1})
    assert same("PUT", path, data={**note(), "revision": 1})[0] == 409
    same("DELETE", path, query={"revision": 1})
    same("DELETE", path, query={"revision": 2})
    same("DELETE", path, query={"revision": 2})
    same("GET", "/v1/journal/tags")


# --------------------------------------------------------------------------- PostgreSQL only


@postgres
def test_only_the_date_is_readable(store, pg, postgres_server):
    created = store.create(note(text=CANARY, tags=["Canarytag"]))
    store.replace(created["id"], note(text=CANARY + " again", tags=["Canarytag"]), 1)
    columns = {
        column
        for (column,) in pg.all(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'health'"
            " AND table_name = 'journal_entry' AND data_type IN ('text', 'jsonb', 'json')"
        )
    }
    assert columns == set()
    assert pg.one("SELECT entry_date, revision FROM health.journal_entry") == (
        date(2026, 12, 10),
        2,
    )
    if postgres_server.container_id is None:
        pytest.skip("pg_dump runs inside the harness's own container")
    dump = subprocess.run(
        [
            os.environ.get("PHI_TEST_DOCKER", "docker"), "exec", postgres_server.container_id,
            "pg_dump", "--username", "postgres", "--data-only", "--schema", "health",
            "--dbname", pg.database.name,
        ],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    assert b"COPY health.journal_entry " in dump
    for text in (CANARY.encode(), b"Canarytag", b"21:15"):
        assert text not in dump


@postgres
def test_sealed_entries_are_bound_to_their_row_and_revision(store, pg):
    one = store.create(note())
    two = store.create(note(text="Synthetic other", entry_date="2026-12-09"))
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.journal_entry SET entry_enc = (SELECT entry_enc FROM"
            " health.journal_entry WHERE entry_id = %s) WHERE entry_id = %s",
            (one["id"], two["id"]),
        )
    for call in (
        lambda: store.list(FIRST, LAST, None, None, 50),
        store.tags,
        lambda: store.replace(two["id"], note(), 1),
        lambda: store.delete(two["id"], 1),
    ):
        with pytest.raises(journal.UnreadableJournalEntry):
            call()
    # A page whose days hold no damaged entry still opens (the deliberate difference).
    store.create(note(text="Synthetic same day", time="22:00"))
    assert store.list(FIRST, LAST, None, None, 1)["entries"][0]["text"] == "Synthetic same day"
    three = store.create(note(text="Synthetic three"))
    old = pg.one("SELECT entry_enc FROM health.journal_entry WHERE entry_id = %s", three["id"])[0]
    store.replace(three["id"], note(text="Synthetic three again"), 1)
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.journal_entry SET entry_enc = %s WHERE entry_id = %s",
            (old, three["id"]),
        )
    with pytest.raises(journal.UnreadableJournalEntry):
        store.delete(three["id"], 2)
