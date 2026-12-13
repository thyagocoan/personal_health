"""RESEARCH-LIBRARY-LIST over a real research database: `GET /v1/research/library/items` and
`ui_store.library_items` read as `phi_research_ui`.

Run with ``--postgres``. Synthetic data only: the benchmark corpus of test_index.py (items and
`c1` chunks) with the abstracts, summaries and run record of test_routes.py, plus records made
up here. No Qdrant is configured, so the routes never open an index connection; nothing leaves
the PC.

The expected processing states are worked out in Python from the raw rows (`expected_states`),
separately from the SQL under test.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
from test_index import NOW, seed
from test_routes import fill

from api.research import index, routes, ui_store

JOB, UI = "phi_research_job", "phi_research_ui"
pytestmark = pytest.mark.postgres
LIST = "/v1/research/library/items"
PERF_ITEMS = 20_000


# --------------------------------------------------------------------------- the world


def write_profile(tmp_path: Path, db) -> Path:
    """research-ui.json for the UI role, without Qdrant, research home or AI keys."""
    profile = tmp_path / "profile"
    secrets = profile / "storage" / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "research-ui-password").write_text(db.passwords[UI], encoding="ascii")
    params = conninfo_to_dict(db.conninfo)
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1", "port": int(params["port"]), "database": db.name,
            "role": UI, "password_file": "secrets/research-ui-password",
        },
    }  # fmt: skip
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return profile


def client_for(profile: Path) -> TestClient:
    runtime = routes.ResearchRuntime(profile, now=lambda: NOW)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(profile, owner_check=lambda: None, runtime=runtime)
    )
    return TestClient(app)


def shape(db, ids: dict) -> SimpleNamespace:
    """Spread the corpus over time and states: distinct added times, one retracted, one hidden,
    one saved, some vectors, a licence check, an older paper and a title with % and _."""
    items = fill(db, ids)
    with db.connect() as admin:
        rows = admin.execute("SELECT item_id FROM research.item ORDER BY canonical_key").fetchall()
        order = [row[0] for row in rows]
        for position, item_id in enumerate(order):
            admin.execute(
                "UPDATE research.item SET first_seen_at = %s, last_seen_at = %s WHERE item_id = %s",
                (NOW - timedelta(hours=position), NOW, item_id),
            )
        articles = [row[0] for row in admin.execute(
            "SELECT item_id FROM research.item WHERE kind = 'article' AND status = 'active'"
            " AND item_id <> ALL(%s)"
            " ORDER BY canonical_key", ([items.first, items.second],)).fetchall()]  # fmt: skip
        retracted, hidden, saved, licensed, old = articles[:5]
        admin.execute(
            "UPDATE research.item SET status = 'retracted', status_sources = '{crossref}'"
            " WHERE item_id = %s", (retracted,))  # fmt: skip
        admin.execute(
            "INSERT INTO research.owner_mark (item_id, mark) VALUES (%s, 'hidden'), (%s, 'saved')",
            (hidden, saved),
        )
        # Every chunk of the first item and one chunk of the licensed one are vectorised.
        admin.execute(
            "UPDATE research.chunk SET indexed_build = %s WHERE item_id = %s",
            (index.COLLECTION, items.first),
        )
        admin.execute(
            "UPDATE research.chunk SET indexed_build = %s WHERE chunk_id = (SELECT chunk_id"
            " FROM research.chunk WHERE item_id = %s ORDER BY ordinal LIMIT 1)",
            (index.COLLECTION, licensed),
        )
        admin.execute(
            "UPDATE research.item SET licence = 'cc by', is_open_access = true, title = %s"
            " WHERE item_id = %s", ("Synthetic 100% iron_status title", licensed))  # fmt: skip
        admin.execute(
            "UPDATE research.item SET first_seen_at = %s, published_date = NULL"
            " WHERE item_id = %s", (NOW - timedelta(days=90), old))  # fmt: skip
        admin.execute("DELETE FROM research.chunk WHERE item_id = %s", (old,))
        # Text for every record but the retracted one (its text was removed) and the old one.
        admin.execute(
            "INSERT INTO research.item_text (item_id, ordinal, part, body)"
            " SELECT i.item_id, 0, CASE WHEN i.kind = 'trial' THEN 'trial_summary'"
            " ELSE 'abstract' END, 'Synthetic abstract.' FROM research.item i"
            " WHERE i.item_id <> ALL(%s) AND NOT EXISTS (SELECT 1 FROM research.item_text t"
            " WHERE t.item_id = i.item_id)",
            ([retracted, old],),
        )
    return SimpleNamespace(
        **vars(items), retracted=retracted, hidden=hidden, saved=saved, licensed=licensed,
        old=old,
    )  # fmt: skip


@pytest.fixture
def world(research_db, tmp_path):
    ids = seed(research_db)
    marks = shape(research_db, ids)
    profile = write_profile(tmp_path, research_db)
    with client_for(profile) as client:
        yield SimpleNamespace(client=client, db=research_db, marks=marks, tmp=tmp_path)


def raw_rows(db) -> dict[str, dict]:
    with db.connect() as admin, admin.cursor(row_factory=psycopg.rows.dict_row) as cur:
        rows = cur.execute(
            "SELECT i.item_id, i.kind, i.status, i.licence, i.is_open_access, i.first_seen_at,"
            " i.published_date, i.title, i.preprint_server, i.source_id, i.journal, m.mark,"
            " (SELECT count(*) FROM research.chunk c WHERE c.item_id = i.item_id"
            "  AND c.chunking_version = 'c1') AS chunks,"
            " (SELECT count(*) FROM research.chunk c WHERE c.item_id = i.item_id"
            "  AND c.chunking_version = 'c1' AND c.indexed_build IS NOT NULL) AS vectors,"
            " (SELECT array_agg(s.state) FROM research.ai_summary s WHERE s.item_id = i.item_id"
            "  AND s.content_sha256 = i.content_sha256) AS summaries,"
            " EXISTS (SELECT 1 FROM research.item_text t WHERE t.item_id = i.item_id) AS text,"
            " EXISTS (SELECT 1 FROM research.item_text t WHERE t.item_id = i.item_id"
            "  AND t.part = 'abstract') AS abstract"
            " FROM research.item i LEFT JOIN research.owner_mark m USING (item_id)"
        ).fetchall()
    return {str(row["item_id"]): row for row in rows}


def expected_states(row: dict, *, now: datetime, skip: str | None) -> dict[str, str]:
    removed = row["status"] in ("retracted", "withdrawn")
    hidden = row["mark"] == "hidden"
    if row["text"]:
        downloaded = "done"
    else:
        downloaded = "text_removed" if removed else "no_text"
    if row["kind"] == "trial":
        licence = "not_applicable"
    elif row["kind"] == "preprint":
        licence = "from_source"
    elif row["licence"] is not None or row["is_open_access"] is not None:
        licence = "checked"
    elif not removed and row["first_seen_at"] >= now - timedelta(days=30):
        licence = "waiting"
    else:
        licence = "not_checked"
    if row["chunks"]:
        chunks = "done"
    else:
        chunks = "not_kept" if removed or hidden else "waiting"
    if not row["chunks"]:
        vectors = "no_chunks"
    elif row["vectors"] == row["chunks"]:
        vectors = "all"
    else:
        vectors = "some" if row["vectors"] else "none"
    states = set(row["summaries"] or ())
    if "passed" in states:
        summary = "written"
    elif "rejected" in states:
        summary = "refused"
    elif row["kind"] == "trial":
        summary = "not_applicable"
    elif removed:
        summary = "not_kept"
    elif not row["abstract"]:
        summary = "no_abstract"
    elif hidden or skip:
        summary = "skipped"
    else:
        summary = "waiting"
    searchable = "no" if removed or hidden or not row["vectors"] else "yes"
    return {"downloaded": downloaded, "licence": licence, "chunks": chunks, "vectors": vectors,
            "summary": summary, "searchable": searchable}  # fmt: skip


def all_pages(client: TestClient, params: str = "", limit: int = 3) -> list[dict]:
    items, cursor, pages = [], None, 0
    while True:
        query = f"{LIST}?limit={limit}" + (f"&{params}" if params else "")
        if cursor:
            query += f"&cursor={cursor}"
        response = client.get(query)
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["totals"] is None) == (cursor is not None)
        items += body["items"]
        cursor = body["next_cursor"]
        pages += 1
        assert pages < 200
        if cursor is None:
            return items


# --------------------------------------------------------------------------- the list


def test_every_record_is_listed_once_with_its_states_and_the_totals_match(world):
    raw = raw_rows(world.db)
    listed = all_pages(world.client)
    assert sorted(item["item_id"] for item in listed) == sorted(raw)
    first = world.client.get(LIST).json()
    assert first["enabled"] is True and first["page_size"] == 50 and first["sort"] == "added"
    assert first["title_match"] == "substring" and first["added_dates"] == "utc"
    # RESEARCH-LIBRARY-DETAILS (0009): everything is stored now; unread papers show null.
    assert first["not_stored"] == []
    # The run record of test_routes.fill says credits ran out: waiting, not skipped.
    assert first["summaries"] == {"skip": None, "paused": "no_credits"}
    totals = first["totals"]
    assert totals["exact"] is True and totals["items"] == len(raw)
    counted = {stage: dict.fromkeys(states, 0) for stage, states in ui_store.LIST_STAGES.items()}
    for item in listed:
        row = raw[item["item_id"]]
        want = expected_states(row, now=NOW, skip=None)
        got = {stage: value["state"] for stage, value in item["processing"].items()}
        assert got == want, (row["title"], got, want)
        for stage, state in got.items():
            counted[stage][state] += 1
        vectors = item["processing"]["vectors"]
        assert (vectors["vectorised"], vectors["chunks"]) == (row["vectors"], row["chunks"])
        assert item["processing"]["chunks"]["count"] == row["chunks"]
        assert item["processing"]["downloaded"]["at"] == row["first_seen_at"].isoformat()
        assert item["source"]["origin"] == (row["preprint_server"] or row["source_id"])
        assert item["responsible"]["journal"] == row["journal"]
        assert item["responsible"]["authors"] is None and item["responsible"]["sponsor"] is None
        assert item["hidden"] is (row["mark"] == "hidden") and item["mark"] == row["mark"]
        assert item["is_preprint"] is (row["kind"] == "preprint")
    assert totals["stages"] == counted


def test_states_carry_their_reasons_times_and_links(world):
    marks = world.marks
    by_id = {item["item_id"]: item for item in all_pages(world.client, limit=50)}
    first = by_id[str(marks.first)]["processing"]
    assert first["summary"]["state"] == "written" and first["summary"]["model"]
    assert first["summary"]["at"] == (NOW - timedelta(days=1)).isoformat()
    assert first["vectors"]["state"] == "all" and first["searchable"] == {"state": "yes",
                                                                         "reason": None}  # fmt: skip
    assert by_id[str(marks.second)]["processing"]["summary"]["state"] == "refused"
    retracted = by_id[str(marks.retracted)]
    assert retracted["status"] == "retracted" and retracted["status_sources"] == ["crossref"]
    assert retracted["processing"]["searchable"] == {"state": "no", "reason": "retracted"}
    assert retracted["processing"]["summary"] == {
        "state": "not_kept", "reason": "retracted", "at": None, "model": None}  # fmt: skip
    hidden = by_id[str(marks.hidden)]
    assert hidden["hidden"] is True
    assert hidden["processing"]["searchable"] == {"state": "no", "reason": "hidden"}
    licensed = by_id[str(marks.licensed)]
    assert licensed["processing"]["licence"] == {
        "state": "checked",
        "licence": "cc by",
        "is_open_access": True,
        "by": None,
        "at": None,
    }
    assert licensed["processing"]["vectors"]["state"] in ("some", "all")
    old = by_id[str(marks.old)]
    assert old["processing"]["licence"]["state"] == "not_checked"  # older than the look-back
    assert old["processing"]["chunks"] == {"state": "waiting", "reason": None, "count": 0,
                                           "at": None}  # fmt: skip
    assert old["processing"]["searchable"] == {"state": "no", "reason": "not_chunked"}
    assert old["published_date"] is None
    pubmed = next(item for item in by_id.values() if item["source"]["pmid"])
    assert pubmed["source"]["links"][0] == {
        "kind": "pubmed",
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pubmed['source']['pmid']}/",
    }
    trial = next(item for item in by_id.values() if item["kind"] == "trial")
    assert trial["source"]["origin"] == "ctgov"
    assert trial["source"]["links"][-1]["url"].startswith("https://clinicaltrials.gov/study/NCT")
    assert trial["processing"]["summary"]["state"] == "not_applicable"
    preprint = next(item for item in by_id.values() if item["kind"] == "preprint")
    assert preprint["source"]["origin"] in ("medrxiv", "biorxiv")
    assert preprint["processing"]["licence"]["state"] == "from_source"


@pytest.mark.parametrize("sort", ["added", "published", "title"])
def test_keyset_pages_follow_each_sort_without_gaps_or_repeats(world, sort):
    raw = raw_rows(world.db)
    listed = all_pages(world.client, f"sort={sort}", limit=2)
    got = [item["item_id"] for item in listed]
    assert len(got) == len(set(got)) == len(raw)

    def key(item_id: str):
        row = raw[item_id]
        if sort == "added":
            return (row["first_seen_at"], uuid.UUID(item_id))
        if sort == "published":
            return (row["published_date"] or date.min, uuid.UUID(item_id))
        return (row["title"].lower(), uuid.UUID(item_id))

    # Added and published run newest first; title A to Z. Titles here are plain ASCII, so the
    # database's collation and Python's order agree.
    expected = sorted(raw, key=key, reverse=sort != "title")
    if sort == "title":
        assert [raw[i]["title"].lower() for i in got] == [raw[i]["title"].lower() for i in expected]
    else:
        assert got == expected


def test_filters_narrow_the_list_and_the_totals(world):
    raw = raw_rows(world.db)
    marks = world.marks

    def ids(params: str) -> set[str]:
        return {item["item_id"] for item in all_pages(world.client, params, limit=50)}

    def where(test) -> set[str]:
        return {item_id for item_id, row in raw.items() if test(row)}

    assert ids("kind=trial") == where(lambda r: r["kind"] == "trial")
    assert ids("source=pubmed") == where(lambda r: r["source_id"] == "pubmed")
    assert ids("source=ctgov") == where(lambda r: r["source_id"] == "ctgov")
    servers = {r["preprint_server"] for r in raw.values() if r["preprint_server"]}
    for server in servers:
        assert ids(f"source={server}") == where(lambda r, s=server: r["preprint_server"] == s)
    gone = where(lambda r: r["status"] in ("retracted", "withdrawn"))
    assert str(marks.retracted) in gone and len(gone) >= 2
    assert ids("flag=retracted") == gone
    assert ids("flag=hidden") == {str(marks.hidden)}
    assert ids("flag=none") == set(raw) - gone - {str(marks.hidden)}
    # Title: a substring, any case, with % and _ taken literally.
    assert ids("title=100%25%20IRON_status") == {str(marks.licensed)}
    assert ids("title=100_") == set()
    assert ids("title=%25") == {str(marks.licensed)}
    # Added dates are UTC days; the old record was added 90 days before NOW.
    old_day = (NOW - timedelta(days=90)).date().isoformat()
    assert ids(f"added_from={old_day}&added_to={old_day}") == {str(marks.old)}
    since = (NOW - timedelta(days=1)).date().isoformat()
    assert ids(f"added_from={since}") == where(
        lambda r: r["first_seen_at"] >= datetime.combine(NOW.date() - timedelta(days=1),
                                                         datetime.min.time(), tzinfo=UTC))  # fmt: skip
    years = sorted({r["published_date"].year for r in raw.values() if r["published_date"]})
    year = years[len(years) // 2]
    assert ids(f"year_from={year}&year_to={year}") == where(
        lambda r: r["published_date"] is not None and r["published_date"].year == year
    )
    assert str(marks.old) not in ids(f"year_from={years[0]}")  # no date: out of a year filter
    # Stage filters use the same rules as the states, and page with the cursor too.
    for stage, states in ui_store.LIST_STAGES.items():
        for state in states:
            got = ids(f"stage={stage}:{state}")
            want = where(lambda r, st=stage, s=state: expected_states(
                r, now=NOW, skip=None)[st] == s)  # fmt: skip
            assert got == want, (stage, state)
    body = world.client.get(f"{LIST}?stage=searchable:no&kind=article&limit=5").json()
    shown = all_pages(world.client, "stage=searchable:no&kind=article", limit=5)
    assert body["totals"]["items"] == len(shown) > 5 and body["next_cursor"]
    assert body["totals"]["stages"]["searchable"] == {"yes": 0, "no": len(shown)}
    assert body["totals"]["stages"]["downloaded"]["done"] + body["totals"]["stages"][
        "downloaded"]["text_removed"] + body["totals"]["stages"]["downloaded"]["no_text"] == len(
        shown)  # fmt: skip
    assert body["filters"] == {
        "source": None, "kind": "article", "stage": "searchable:no", "flag": None,
        "added_from": None, "added_to": None, "year_from": None, "year_to": None, "title": None,
    }  # fmt: skip


def test_summaries_are_skipped_when_the_last_run_had_no_key_or_ai_was_off(world):
    for ai_state, skip in (({"enabled": True, "paused": "key-missing"}, "no_key"),
                           ({"enabled": True, "paused": "job-key-unreadable"}, "no_key"),
                           ({"enabled": False, "paused": "ai-disabled"}, "ai_off")):  # fmt: skip
        with world.db.connect() as admin:
            admin.execute(
                "INSERT INTO research.fetch_run (started_at, finished_at, outcome, counts)"
                " VALUES (%s, %s, 'done', %s)",
                (NOW - timedelta(minutes=30), NOW - timedelta(minutes=20),
                 Jsonb({"ai_state": ai_state})),
            )  # fmt: skip
        body = world.client.get(f"{LIST}?stage=summary:skipped").json()
        assert body["summaries"] == {"skip": skip, "paused": None}
        raw = raw_rows(world.db)
        want = {i for i, r in raw.items() if expected_states(r, now=NOW, skip=skip)["summary"]
                == "skipped"}  # fmt: skip
        got = {item["item_id"]: item for item in body["items"]}
        assert set(got) == want and want
        for item_id, item in got.items():
            reason = "hidden" if raw[item_id]["mark"] == "hidden" else skip
            assert item["processing"]["summary"]["reason"] == reason
        assert world.client.get(f"{LIST}?stage=summary:waiting").json()["items"] == []


# --------------------------------------------------------------------------- requests


@pytest.mark.parametrize(
    ("query", "code"),
    [("?q=iron", "query-unknown-key"), ("?kind=article&kind=trial", "query-unknown-key"),
     ("?kind=book", "kind-invalid"), ("?source=scholar", "source-invalid"),
     ("?stage=summary", "stage-invalid"), ("?stage=summary:done", "stage-invalid"),
     ("?flag=saved", "flag-invalid"), ("?added_from=2026-13-01", "added-invalid"),
     ("?added_from=2026-12-02&added_to=2026-12-01", "added-invalid"),
     ("?year_from=26", "year-invalid"), ("?year_from=2020&year_to=2019", "year-invalid"),
     ("?title=" + "x" * 201, "title-invalid"), ("?title=a%00b", "title-invalid"),
     ("?sort=journal", "sort-invalid"), ("?cursor=nope", "cursor-invalid"),
     ("?sort=title&cursor=added.5e5e0000-0000-4000-8000-000000000001", "cursor-invalid"),
     ("?limit=51", "limit-invalid"), ("?limit=0", "limit-invalid")],
)  # fmt: skip
def test_bad_queries_are_422_with_a_code(world, query, code):
    response = world.client.get(LIST + query)
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "Invalid research request", "research": "invalid_request",
                               "code": code}  # fmt: skip


def test_a_cursor_for_a_record_that_is_gone_is_stale(world):
    response = world.client.get(f"{LIST}?cursor=added.5e5e0000-0000-4000-8000-000000000001")
    assert response.status_code == 422 and response.json()["code"] == "cursor-stale"


def test_empty_values_are_ignored_and_a_disabled_library_says_so(world):
    assert world.client.get(f"{LIST}?kind=&title=%20").status_code == 200
    path = world.tmp / "profile" / "storage" / "research-ui.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**document, "enabled": False}), encoding="utf-8")
    assert world.client.get(LIST).json() == {"enabled": False}


def test_the_ui_role_reads_the_list_without_writing(world):
    with world.db.connect(UI) as conn:
        listing = ui_store.library_items(conn, ui_store.ListQuery(limit=5), now=NOW)
        assert len(listing["items"]) == 5 and listing["next_cursor"].startswith("added.")
        # Nothing was left open or changed.
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "0"


def test_slow_totals_fall_back_to_a_labelled_estimate(world, monkeypatch):
    class Slow:
        """The UI connection, with the totals statement replaced by one that outlasts the
        time limit, so the server itself cancels it."""

        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, statement, params=None):
            text = statement.as_string(self.conn) if hasattr(statement, "as_string") else statement
            if "GROUPING SETS" in text:
                return self.conn.execute("SELECT pg_sleep(5)")
            return self.conn.execute(statement, params)

    monkeypatch.setattr(ui_store, "LIST_TOTALS_TIMEOUT_MS", 200)

    with world.db.connect(UI) as conn:
        listing = ui_store.library_items(Slow(conn), ui_store.ListQuery(kind="article"), now=NOW)
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    totals = listing["totals"]
    assert totals["exact"] is False and totals["stages"] is None
    assert isinstance(totals["items"], int) and totals["items"] >= 0
    assert listing["items"]  # the page itself is still shown


# --------------------------------------------------------------------------- 20,000 records


def fill_large(db, count: int) -> None:
    """`count` synthetic articles with an abstract and two chunks of about 1,500 characters each
    (the size of real ones; two thirds vectorised), a summary on every third and a hidden mark
    on every hundredth, written with set-based SQL."""
    with db.connect() as admin:
        admin.execute(
            "INSERT INTO research.source (source_id, host, terms_url, attribution,"
            " rights_reviewed_on) VALUES ('pubmed', 'eutils.ncbi.nlm.nih.gov',"
            " 'https://example.org/terms', 'Synthetic', %s) ON CONFLICT DO NOTHING",
            (NOW.date(),),
        )
        admin.execute(
            "INSERT INTO research.item (item_id, canonical_key, source_id, kind, pmid, title,"
            " journal, published_date, rights_class, record_revision, content_sha256,"
            " first_seen_at, last_seen_at, licence, is_open_access)"
            " SELECT md5('perf' || g)::uuid, 'pmid:' || (40000000 + g), 'pubmed', 'article',"
            " 40000000 + g, 'Synthetic performance paper ' || g, 'Synthetic Journal',"
            " DATE '2015-01-01' + (g %% 3650), 'abstract_only', 'v1', sha256(int4send(g)),"
            " %(now)s - g * interval '1 minute', %(now)s,"
            " CASE WHEN g %% 4 = 0 THEN 'cc by' END, CASE WHEN g %% 4 = 0 THEN true END"
            " FROM generate_series(1, %(count)s) g",
            {"now": NOW, "count": count},
        )
        admin.execute(
            "INSERT INTO research.item_text (item_id, ordinal, part, body)"
            " SELECT md5('perf' || g)::uuid, 0, 'abstract', repeat('Synthetic abstract. ', 80) || g"
            " FROM generate_series(1, %(count)s) g",
            {"count": count},
        )
        admin.execute(
            "INSERT INTO research.chunk (chunk_id, item_id, ordinal, locator, body,"
            " token_count, body_sha256, chunking_version, indexed_build)"
            " SELECT md5('chunk' || g || '-' || o)::uuid, md5('perf' || g)::uuid, o, 'abstract',"
            " repeat('Synthetic chunk text. ', 70) || g || ' ' || o, 400,"
            " sha256(int4send(g * 10 + o)), 'c1',"
            " CASE WHEN g %% 3 <> 0 THEN %(build)s END"
            " FROM generate_series(1, %(count)s) g, generate_series(0, 1) o",
            {"count": count, "build": index.COLLECTION},
        )
        admin.execute(
            "INSERT INTO research.ai_summary (item_id, content_sha256, model, prompt_version,"
            " created_at, state, plain_summary, basis, cost_usd)"
            " SELECT md5('perf' || g)::uuid, sha256(int4send(g)), 'synthetic/model', 's1',"
            " %(now)s, 'passed', 'Synthetic summary.', 'abstract', 0"
            " FROM generate_series(3, %(count)s, 3) g",
            {"now": NOW, "count": count},
        )
        admin.execute(
            "INSERT INTO research.owner_mark (item_id, mark)"
            " SELECT md5('perf' || g)::uuid, 'hidden' FROM generate_series(100, %(count)s, 100) g",
            {"count": count},
        )
        admin.execute("VACUUM ANALYZE")


def test_twenty_thousand_records_answer_quickly(research_db, tmp_path):
    fill_large(research_db, PERF_ITEMS)
    profile = write_profile(tmp_path, research_db)
    timings: dict[str, float] = {}
    with client_for(profile) as client:
        client.get(LIST)  # the identity and migration checks, once per process
        for name, query in (
            ("first page with totals", ""),
            ("second page", None),
            ("published sort", "?sort=published"),
            ("title filter", "?title=paper%201999"),
            ("stage filter", "?stage=summary:written"),
            ("stage filter, second page", "stage"),
        ):
            if query is None:
                query = "?cursor=" + client.get(LIST).json()["next_cursor"]
            elif query == "stage":
                cursor = client.get(f"{LIST}?stage=summary:written").json()["next_cursor"]
                query = f"?stage=summary:written&cursor={cursor}"
            started = time.perf_counter()
            response = client.get(LIST + query)
            timings[name] = time.perf_counter() - started
            assert response.status_code == 200, response.text
        body = client.get(LIST).json()
    assert body["totals"]["exact"] is True and body["totals"]["items"] == PERF_ITEMS
    assert body["totals"]["stages"]["summary"]["written"] == PERF_ITEMS // 3
    assert body["totals"]["stages"]["searchable"]["no"] == (
        PERF_ITEMS // 3 + PERF_ITEMS // 100 - PERF_ITEMS // 300
    )
    assert len(body["items"]) == 50
    print("library list timings (s):", {k: round(v, 3) for k, v in timings.items()})
    # The aim is about 300 ms; the bound here leaves room for a busy test machine.
    assert max(timings.values()) < 2.0, timings
