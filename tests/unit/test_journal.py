"""Journal store and routes (EXT-12) with synthetic notes."""

import json
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from test_personal_clinical import request

from api.journal import (
    InvalidJournalEntry,
    JournalStore,
    UnreadableJournalEntry,
    create_journal_router,
    validate,
)
from api.localdb.contracts import JournalStoreContract, RevisionConflict

TODAY = date(2026, 12, 11)
CANARY = "Qwyxlent canary note 4410"
NOTE = {"entry_date": "2026-12-10", "time": "21:15", "text": "Synthetic walk note", "tags": []}
FIRST, LAST = date(2026, 1, 1), date(2026, 12, 31)
WINDOW = {"first": "2026-01-01", "last": "2026-12-31"}
SRC = Path(__file__).resolve().parents[2] / "src" / "api"


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return tmp_path


@pytest.fixture
def store(home):
    return JournalStore(home, today=lambda: TODAY)


@pytest.fixture
def app(store):
    app = FastAPI()
    app.include_router(create_journal_router(store))
    return app


def note(**changes):
    return {**NOTE, **changes}


def body(response):
    return json.loads(response[2])


def test_store_satisfies_the_contract(store):
    assert isinstance(store, JournalStoreContract)


def test_create_list_and_payload_shape(store):
    created = store.create(note(tags=["Sleep", "left knee"]))
    assert set(created) == {"id", "revision", "entry_date", "time", "text", "tags", "updated_at"}
    assert created["revision"] == 1 and len(created["id"]) == 32
    assert created["tags"] == ["Sleep", "left knee"]
    assert store.list(FIRST, LAST, None, None, 50) == {"entries": [created], "next_before": None}


def test_list_is_newest_first_windowed_and_paged(store):
    rows = [
        ("2026-03-01", None),
        ("2026-03-01", "09:00"),
        ("2026-03-02", "07:00"),
        ("2025-12-31", "10:00"),
        ("2026-02-10", None),
    ]
    for day, time in rows:
        store.create(note(entry_date=day, time=time, text=f"Synthetic {day} {time}"))
    first = store.list(FIRST, LAST, None, None, 2)
    assert [(item["entry_date"], item["time"]) for item in first["entries"]] == [
        ("2026-03-02", "07:00"),
        ("2026-03-01", "09:00"),
    ]
    second = store.list(FIRST, LAST, None, first["next_before"], 2)
    assert [(item["entry_date"], item["time"]) for item in second["entries"]] == [
        ("2026-03-01", None),
        ("2026-02-10", None),
    ]
    assert second["next_before"] is None
    narrow = store.list(date(2026, 3, 1), date(2026, 3, 1), None, None, 100)
    assert len(narrow["entries"]) == 2
    for bad in ("nope", "2026-13-01||" + "a" * 32):
        with pytest.raises(InvalidJournalEntry):
            store.list(FIRST, LAST, None, bad, 2)
    for limit in (0, 101):
        with pytest.raises(InvalidJournalEntry):
            store.list(FIRST, LAST, None, None, limit)
    assert store.list(date(2017, 1, 1), date(2027, 1, 8), None, None, 1)  # 3,660 days
    with pytest.raises(ValueError, match="3,660"):
        store.list(date(2017, 1, 1), date(2027, 1, 9), None, None, 1)
    with pytest.raises(ValueError):
        store.list(LAST, FIRST, None, None, 1)


def test_tags_match_case_folded_and_keep_the_first_spelling(home):
    # A clock that moves on by a second per write, so "first created" is well defined.
    ticks = iter(range(100))
    store = JournalStore(
        home,
        today=lambda: TODAY,
        now=lambda: datetime(2026, 12, 11, 9, 0, next(ticks), tzinfo=UTC),
    )
    store.create(note(text="Synthetic one", tags=["Left Knee", "sleep"]))
    store.create(note(text="Synthetic two", tags=["left knee", "Run"]))
    store.create(note(text="Synthetic three", tags=["SLEEP", "sleep", "Sleep"]))
    texts = [item["text"] for item in store.list(FIRST, LAST, "LEFT KNEE", None, 50)["entries"]]
    assert sorted(texts) == ["Synthetic one", "Synthetic two"]
    sleep = {
        item["text"]: item["tags"] for item in store.list(FIRST, LAST, "sleep", None, 50)["entries"]
    }
    # Repeats of a tag in another case are dropped within an entry; the first spelling stays.
    assert sleep == {"Synthetic one": ["Left Knee", "sleep"], "Synthetic three": ["SLEEP"]}
    assert store.tags() == [
        {"tag": "Left Knee", "count": 2},
        {"tag": "sleep", "count": 2},
        {"tag": "Run", "count": 1},
    ]


def test_replace_and_delete_compare_revision(store):
    created = store.create(note())
    replaced = store.replace(created["id"], note(text="Synthetic changed"), 1)
    assert (replaced["revision"], replaced["text"]) == (2, "Synthetic changed")
    with pytest.raises(RevisionConflict):
        store.replace(created["id"], note(), 1)
    with pytest.raises(RevisionConflict):
        store.delete(created["id"], 1)
    assert store.delete(created["id"], 2) is True
    assert store.delete(created["id"], 2) is False
    assert store.replace(created["id"], note(), 2) is None
    assert store.replace("not an id", note(), 1) is None


@pytest.mark.parametrize(
    "changes",
    [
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
        {"tags": ["<b>"]},
        {"tags": [3]},
        {"mood": "fine"},
    ],
)
def test_rules_have_fixed_messages(store, changes):
    with pytest.raises(InvalidJournalEntry) as error:
        store.create(note(**changes))
    for value in changes.values():
        if isinstance(value, str) and len(value) > 3:
            assert value not in str(error.value)


def test_rules_accept_edges_and_normalise():
    entry = validate(
        note(
            entry_date="2026-12-12",
            time=None,
            text="Line one\r\nLine two  ",
            tags=["  Joelho   esquerdo ", "pós-treino", "Lado 2"],
        ),
        TODAY,
    )
    assert entry["entry_date"] == "2026-12-12"
    assert entry["text"] == "Line one\nLine two"
    assert entry["tags"] == ["Joelho esquerdo", "pós-treino", "Lado 2"]
    assert validate({"entry_date": "2026-12-11", "text": "x"}, TODAY)["tags"] == []


def test_canary_text_is_absent_from_the_files(home, store):
    created = store.create(note(text=CANARY, tags=["Canarytag"]))
    store.replace(created["id"], note(text=CANARY + " again", tags=["Canarytag"]), 1)
    files = list(home.glob("journal.sqlite3*"))
    assert files
    for path in files:
        raw = path.read_bytes()
        assert CANARY.encode() not in raw
        assert b"Canarytag" not in raw
        assert b"2026-12-10" not in raw


def test_a_row_sealed_under_another_id_does_not_open(store):
    one = store.create(note())
    two = store.create(note(text="Synthetic other"))
    with closing(sqlite3.connect(store.path)) as connection, connection:
        data = connection.execute("SELECT data FROM journal_entry WHERE id = ?", (one["id"],))
        connection.execute(
            "UPDATE journal_entry SET data = ? WHERE id = ?", (data.fetchone()[0], two["id"])
        )
    with pytest.raises(UnreadableJournalEntry):
        store.list(FIRST, LAST, None, None, 50)
    with pytest.raises(UnreadableJournalEntry):
        store.tags()


# --------------------------------------------------------------------------- routes


def test_routes_and_status_codes(app):
    created = request(app, "POST", "/v1/journal", data=note(tags=["Sleep"]))
    assert created[0] == 201
    entry = body(created)
    listed = request(app, "GET", "/v1/journal", query=WINDOW)
    assert body(listed) == {"entries": [entry], "next_before": None}
    tagged = request(app, "GET", "/v1/journal", query={**WINDOW, "tag": "sleep", "limit": 1})
    assert body(tagged)["entries"] == [entry]
    assert body(request(app, "GET", "/v1/journal/tags")) == {"tags": [{"tag": "Sleep", "count": 1}]}
    path = f"/v1/journal/{entry['id']}"
    replaced = request(app, "PUT", path, data={**note(text="Synthetic edit"), "revision": 1})
    assert replaced[0] == 200 and body(replaced)["revision"] == 2
    stale = request(app, "PUT", path, data={**note(), "revision": 1})
    assert stale[0] == 409
    assert body(stale) == {"detail": "Changed elsewhere", "code": "revision_conflict"}
    assert request(app, "DELETE", path, query={"revision": 1})[0] == 409
    assert request(app, "DELETE", path, query={"revision": 2})[0] == 204
    assert request(app, "DELETE", path, query={"revision": 2})[0] == 404
    assert request(app, "PUT", path, data={**note(), "revision": 2})[0] == 404
    assert request(app, "PUT", "/v1/journal/XYZ", data={**note(), "revision": 1})[0] == 404


def test_route_validation(app):
    for query in (
        {},
        {"first": "2026-01-01"},
        {**WINDOW, "limit": "0"},
        {**WINDOW, "limit": "x"},
        {**WINDOW, "before": "bad"},
        {**WINDOW, "tag": "bad!"},
        {"first": "2000-01-01", "last": "2026-12-31"},
        {"first": "2026-12-31", "last": "2026-01-01"},
    ):
        assert request(app, "GET", "/v1/journal", query=query)[0] == 422, query
    assert (
        request(app, "POST", "/v1/journal", data=note(), headers={"content-type": "text/plain"})[0]
        == 415
    )
    big = json.dumps(note(text="x" * 21000)).encode()
    assert request(app, "POST", "/v1/journal", data=big)[0] == 413
    assert request(app, "POST", "/v1/journal", data=b"{")[0] == 422
    assert request(app, "POST", "/v1/journal", data=note(id="0" * 32))[0] == 422
    invalid = request(app, "POST", "/v1/journal", data=note(text=CANARY + "\u0007"))
    assert invalid[0] == 422 and CANARY.encode() not in invalid[2]
    created = body(request(app, "POST", "/v1/journal", data=note()))
    path = f"/v1/journal/{created['id']}"
    assert request(app, "PUT", path, data=note())[0] == 422
    assert request(app, "DELETE", path)[0] == 422


def test_routes_are_owner_only(app):
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        assert request(app, "GET", "/v1/journal", query=WINDOW, **bad)[0] == 403
        assert request(app, "GET", "/v1/journal/tags", **bad)[0] == 403
        assert request(app, "POST", "/v1/journal", data=note(), **bad)[0] == 403
    assert request(app, "POST", "/v1/journal", data=note(), origin=None)[0] == 403
    assert body(request(app, "GET", "/v1/journal", query=WINDOW))["entries"] == []


def test_unreadable_rows_answer_503(app, store):
    request(app, "POST", "/v1/journal", data=note())
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE journal_entry SET data = X'0102'")
    for path, query in (("/v1/journal", WINDOW), ("/v1/journal/tags", None)):
        answer = request(app, "GET", path, query=query)
        assert answer[0] == 503
        assert body(answer) == {"detail": "Local storage unavailable"}


def test_no_ai_or_research_code_imports_the_journal():
    """5.3: research, OpenRouter and the lab cross-check have no import path to the journal."""
    paths = [*sorted((SRC / "research").glob("*.py"))]
    paths += [SRC / "openrouter_client.py", SRC / "panel_crosscheck.py"]
    pattern = re.compile(r"^\s*(?:from|import)\s+[.\w]*\bjournal\b", re.MULTILINE)
    for path in paths:
        if path.exists():
            assert not pattern.search(path.read_text(encoding="utf-8")), path.name
