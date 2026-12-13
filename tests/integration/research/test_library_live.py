"""RESEARCH-LIVE over a real research database: the live run row, the library counts, the run
lock as the dashboard sees it, the Indexer's batch callback and `GET /v1/research/library`.

Run with ``--postgres`` (and ``--qdrant`` for the index, route and whole-run tests). Synthetic
data only: the benchmark corpus of test_index.py and the fake sources of test_job.py; the
dashboard side connects as `phi_research_ui`. Nothing leaves the PC.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_index import FAKE, NOW, job, qdrant_clients, seed
from test_job import Harness
from test_job import wipe as wipe_qdrant
from test_routes import fill, write_profile

from api.research import config, index, normalise, routes, run_progress, store, topics, ui_store
from api.research import job as job_module
from api.research.store import RUN_LOCK_KEY, Store

JOB, UI = "phi_research_job", "phi_research_ui"
postgres_only = pytest.mark.postgres
services = [pytest.mark.postgres, pytest.mark.qdrant]


def live_counts(**values) -> dict[str, int]:
    return {key: values.get(key, 0) for key in run_progress.RUN_PROGRESS_KEYS}


# --------------------------------------------------------------------------- the job's store


@postgres_only
def test_an_upsert_flags_a_new_retraction_once_and_live_rows_touch_open_runs_only(research_db):
    topic_set = topics.load_topics()
    with research_db.connect(JOB) as conn:
        target = Store(conn)
        target.sync_sources([source.row() for source in topics.SOURCES])
        rows = topic_set.rows(())
        target.sync_topics(rows)
        run_id = target.open_run(NOW)
        item = normalise.Item(
            kind="article", source_id="pubmed", title="Synthetic live-status paper",
            record_revision="v1", pmid=39900001, topics=frozenset({rows[0]["topic_key"]}),
        )  # fmt: skip
        first = target.upsert(item, run_id, NOW)
        assert (first.state, first.flagged) == ("new", False)
        retracted = normalise.Item(
            kind="article", source_id="pubmed", title="Synthetic live-status paper",
            record_revision="v2", pmid=39900001, status="retracted",
            status_sources=("pubmed",), topics=item.topics,
        )  # fmt: skip
        second = target.upsert(retracted, run_id, NOW)
        assert (second.state, second.flagged) == ("changed", True)
        again = target.upsert(retracted, run_id, NOW)
        assert again.flagged is False  # already retracted: not flagged twice

        live = {"stage": "sources", "updated_at": NOW.isoformat(), "counts": live_counts(fetched=2)}
        target.save_run_progress(run_id, live)
        assert conn.execute(
            "SELECT counts FROM research.fetch_run WHERE run_id = %s", (run_id,)
        ).fetchone()[0] == {"live": live}
        target.close_run(run_id, finished_at=NOW, outcome="done", counts={"progress": {}},
                         error_codes=[])  # fmt: skip
        target.save_run_progress(run_id, {"stage": "chunks"})  # closed: never touched
        assert conn.execute(
            "SELECT counts FROM research.fetch_run WHERE run_id = %s", (run_id,)
        ).fetchone()[0] == {"progress": {}}


# --------------------------------------------------------------------------- library counts


@postgres_only
def test_library_totals_count_kinds_states_chunks_summaries_and_papers_used(research_db):
    ids = seed(research_db)
    fill(research_db, ids)  # one passed summary of the current version, one rejected
    first, second = ids["pmid:39100004"], ids["pmid:39100001"]
    with research_db.connect() as admin:
        base = dict(admin.execute(
            "SELECT kind, count(*) FROM research.item GROUP BY kind").fetchall())  # fmt: skip
        chunks = admin.execute("SELECT count(*) FROM research.chunk").fetchone()[0]
        admin.execute(
            "UPDATE research.chunk SET indexed_build = %s WHERE item_id = %s",
            (index.COLLECTION, first),
        )
        vectorised = admin.execute(
            "SELECT count(*) FROM research.chunk WHERE item_id = %s", (first,)
        ).fetchone()[0]
        third = admin.execute(
            "SELECT item_id FROM research.item WHERE status = 'active' AND item_id <> ALL(%s)"
            " ORDER BY item_id LIMIT 1",
            ([first, second],),
        ).fetchone()[0]
        admin.execute("UPDATE research.item SET status = 'retracted' WHERE item_id = %s", (third,))
        removed, removed_chunks = admin.execute(
            "SELECT count(DISTINCT i.item_id), count(c.chunk_id) FROM research.item i"
            " LEFT JOIN research.chunk c USING (item_id)"
            " WHERE i.status IN ('retracted', 'withdrawn')"
        ).fetchone()
        admin.execute("INSERT INTO research.owner_mark (item_id, mark) VALUES (%s, 'hidden')",
                      (second,))  # fmt: skip
        insert = (
            "INSERT INTO research.model_request (at, feature, model, item_count, item_ids,"
            " includes_owner_question, question_chars, outcome)"
            " VALUES (%s, %s, 'synthetic/model', %s, %s, true, 20, 'ok')"
        )
        admin.execute(insert, (NOW - timedelta(days=1), "answer", 2, [first, second]))
        admin.execute(insert, (NOW - timedelta(days=2), "chat_answer", 1, [first]))
        admin.execute(insert, (NOW - timedelta(days=40), "answer", 1, [third]))
        admin.execute(insert, (NOW - timedelta(days=1), "rerank", 1, [third]))  # not an answer
        admin.execute(insert, (NOW - timedelta(days=1), "askme_answer", 3, []))  # no IDs (M3)
    with research_db.connect(UI) as conn:
        totals = ui_store.library_totals(conn, now=NOW)
    items = totals["items"]
    assert items["total"] == sum(base.values())
    assert {kind: items[kind] for kind in base} == base
    assert items["hidden"] == 1 and items["retracted"] == removed >= 1
    assert items["searchable"] == items["total"] - 1 - removed
    assert totals["chunks"] == {
        "total": chunks, "vectorised": vectorised, "waiting": chunks - vectorised - removed_chunks
    }  # fmt: skip
    assert totals["summaries"]["written"] == 1
    assert totals["summaries"]["waiting"] >= 0
    assert totals["used"] == {
        "days": 30, "papers_30d": 2, "papers_total": 3, "answers_30d": 2,
        "counted": ["ask_ai", "chat"], "not_counted": ["askme"],
    }  # fmt: skip
    assert "Synthetic" not in json.dumps(totals)


@postgres_only
def test_library_runs_tell_running_from_interrupted_and_read_the_final_counters(research_db):
    with research_db.connect(JOB) as conn, research_db.connect(UI) as ui:
        target = Store(conn)
        assert ui_store.library_runs(ui, now=NOW) == {"current_run": None, "last_run": None}
        old = target.open_run(NOW - timedelta(days=2))
        target.close_run(old, finished_at=NOW - timedelta(days=2), outcome="partial",
                         counts={"pubmed": {"items_new": 3}}, error_codes=["x"])  # fmt: skip
        last = ui_store.library_runs(ui, now=NOW)["last_run"]
        assert last["state"] == "partial" and last["counts"] is None  # closed before LIVE

        done = target.open_run(NOW - timedelta(hours=3))
        target.close_run(done, finished_at=NOW - timedelta(hours=2), outcome="done",
                         counts={"progress": {**live_counts(fetched=40), "title": 1}},
                         error_codes=[])  # fmt: skip
        assert target.try_lock()
        run_id = target.open_run(NOW - timedelta(minutes=5))
        target.save_run_progress(run_id, {
            "stage": "vectors", "updated_at": (NOW - timedelta(seconds=2)).isoformat(),
            "counts": {**live_counts(fetched=12, vectors_queue=30, vectors_upserted=8),
                       "note": "dropped"},
        })  # fmt: skip
        runs = ui_store.library_runs(ui, now=NOW)
        current = runs["current_run"]
        assert current == {
            "state": "running",
            "started_at": (NOW - timedelta(minutes=5)).isoformat(), "finished_at": None,
            "updated_at": (NOW - timedelta(seconds=2)).isoformat(), "elapsed_seconds": 300,
            "stage": "vectors",
            "counts": live_counts(fetched=12, vectors_queue=30, vectors_upserted=8),
        }  # fmt: skip
        last = runs["last_run"]
        assert last["state"] == "done" and "run_id" not in last  # no run ID (review L3)
        assert last["started_at"] == (NOW - timedelta(hours=3)).isoformat()
        assert last["elapsed_seconds"] == 3600 and last["counts"] == live_counts(fetched=40)
        # The process ended without closing its run: the lock is gone, the row is still open.
        target.unlock()
        assert ui_store.library_runs(ui, now=NOW)["current_run"]["state"] == "interrupted"
        # Another advisory lock in the database is not the run lock.
        conn.execute("SELECT pg_advisory_lock(%s)", (RUN_LOCK_KEY + 1,))
        assert ui_store.library_runs(ui, now=NOW)["current_run"]["state"] == "interrupted"
        # A row whose live part is not what the job writes shows no counts and no stage text.
        conn.execute(
            "UPDATE research.fetch_run SET counts = %s WHERE run_id = %s",
            (Jsonb({"live": {"stage": "<b>", "counts": [1], "updated_at": 5}}), run_id),
        )
        current = ui_store.library_runs(ui, now=NOW)["current_run"]
        assert current["stage"] == "starting" and current["counts"] is None
        assert current["updated_at"] is None


@postgres_only
def test_closing_a_stale_run_keeps_its_last_live_counters_as_progress(research_db):
    with research_db.connect(JOB) as conn, research_db.connect(UI) as ui:
        target = Store(conn)
        with_live = target.open_run(NOW - timedelta(hours=2))
        live = {"stage": "vectors", "updated_at": NOW.isoformat(),
                "counts": live_counts(fetched=9, vectors_upserted=4)}  # fmt: skip
        target.save_run_progress(with_live, live)
        bare = target.open_run(NOW - timedelta(hours=1))  # killed before its first report
        assert target.close_stale_runs(NOW) == 2
        rows = dict(conn.execute(
            "SELECT run_id, counts FROM research.fetch_run ORDER BY run_id").fetchall())  # fmt: skip
        assert rows == {with_live: {"progress": live["counts"]}, bare: {}}
        last = ui_store.library_runs(ui, now=NOW)
        assert last["current_run"] is None
        assert last["last_run"]["state"] == "failed" and last["last_run"]["counts"] is None
        with research_db.connect() as admin:
            admin.execute("DELETE FROM research.fetch_run WHERE run_id = %s", (bare,))
        last = ui_store.library_runs(ui, now=NOW)["last_run"]
        assert last["counts"] == live["counts"]  # the interrupted run's last counters


@postgres_only
def test_a_command_that_takes_the_lock_closes_a_stale_run_first(research_db, tmp_path):
    # Review M1: a stale open row must not read as "running" while resummarise holds the lock.
    with research_db.connect(JOB) as conn:
        stale = Store(conn).open_run(NOW - timedelta(hours=5))
        Store(conn).save_run_progress(stale, {"stage": "summaries", "counts": live_counts()})
    home = tmp_path / "research-home"
    home.mkdir()
    harness = Harness(research_db, None, home, ai=config.AiSettings(enabled=False))
    seen: list[dict] = []

    def hook(code, counts):
        with research_db.connect(UI) as ui:  # while resummarise holds the run lock
            seen.append(ui_store.library_runs(ui, now=NOW))

    deps = harness.deps()
    deps.progress = hook
    report = job_module.Job(harness.cfg(), deps).resummarise()
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert len(seen) == 1 and seen[0]["current_run"] is None
    assert seen[0]["last_run"]["state"] == "failed"
    assert seen[0]["last_run"]["counts"] == live_counts()
    assert harness.query(
        "SELECT outcome, error_codes FROM research.fetch_run WHERE run_id = %s", (stale,)
    ) == [("failed", ["interrupted"])]


# --------------------------------------------------------------------------- Qdrant


@pytest.fixture
def qdrant(qdrant_server):
    yield from qdrant_clients(qdrant_server)


@pytest.mark.postgres
@pytest.mark.qdrant
def test_the_indexer_reports_every_written_batch(research_db, qdrant):
    seed(research_db)
    calls: list[dict] = []
    report = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW, batch=8,
                           progress=calls.append).run()  # fmt: skip
    written = report.counts["chunks_written"]
    assert written > 8 and len(calls) == -(-written // 8)
    assert [c["chunks_written"] for c in calls] == sorted({c["chunks_written"] for c in calls})
    assert calls[-1] == {"chunks_written": written, "chunks_pending": written}
    assert index.count_points(qdrant.read) == written  # the read-only key may count

    def broken(counts):
        raise RuntimeError("callback")

    with research_db.connect() as admin:
        admin.execute("UPDATE research.chunk SET indexed_build = NULL")
    again = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW,
                          progress=broken).run()  # fmt: skip
    assert again.outcome == "done"  # a failing callback never stops the index run


@pytest.mark.postgres
@pytest.mark.qdrant
def test_the_library_route_end_to_end(research_db, qdrant, tmp_path):
    ids = seed(research_db)
    report = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW).run()
    fill(research_db, ids)
    profile = write_profile(tmp_path, research_db, qdrant)
    runtime = routes.ResearchRuntime(profile, embedder=FAKE, now=lambda: NOW)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(profile, owner_check=lambda: None, runtime=runtime)
    )
    with TestClient(app) as client:
        response = client.get("/v1/research/library")
    assert response.status_code == 200, response.text
    body = response.json()
    written = report.counts["chunks_written"]
    assert body["qdrant"] == {"state": "ok", "collection": "public_literature", "points": written}
    # The research home has no model files: meaning search is off, keywords still work.
    assert body["search"] == {"mode": "sparse_only", "model": "missing"}
    assert body["chunks"]["vectorised"] == written and body["chunks"]["waiting"] == 0
    assert body["summaries"]["written"] == 1
    # seed() leaves its run open and holds no lock: an interrupted run, not a running one.
    assert body["current_run"]["state"] == "interrupted" and body["current_run"]["counts"] is None
    assert body["last_run"]["state"] == "partial" and body["last_run"]["counts"] is None
    with research_db.connect() as admin:
        titles = [row[0] for row in admin.execute("SELECT title FROM research.item")]
    assert titles and not any(title in response.text for title in titles)


# --------------------------------------------------------------------------- a whole run


@pytest.fixture
def job_qdrant(qdrant_server):
    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    wipe_qdrant(write)
    yield write
    wipe_qdrant(write)


class Ticking:
    """A monotonic clock that moves 0.4 s at each reading, so some batch reports pass."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.4
        return self.now


@pytest.mark.postgres
@pytest.mark.qdrant
def test_a_daily_run_reports_live_counters_the_page_reads(research_db, job_qdrant, tmp_path,
                                                         monkeypatch):  # fmt: skip
    home = tmp_path / "research-home"
    home.mkdir()
    harness = Harness(research_db, job_qdrant, home)
    reports: list[tuple[str, dict]] = []
    seen_by_page: dict[str, dict] = {}
    saved: list[dict] = []
    original = store.Store.save_run_progress

    def record(self, run_id, live):
        saved.append(json.loads(json.dumps(live)))
        return original(self, run_id, live)

    monkeypatch.setattr(store.Store, "save_run_progress", record)

    def hook(code, counts):
        reports.append((code, dict(counts)))
        if code in ("run.sources", "run.summaries"):
            # What the dashboard sees now: the previous live write, while the lock is held.
            with research_db.connect(UI) as ui:
                seen_by_page[code] = ui_store.library_runs(ui, now=NOW)["current_run"]

    deps = harness.deps()
    deps.progress = hook
    deps.clock = Ticking()
    result = job_module.Job(harness.cfg(), deps).run()
    assert result.exit_code == job_module.EXIT_DONE, result.as_json()

    codes = [code for code, _ in reports]
    for step in job_module.RUN_PROGRESS_CODES:
        assert step in codes
    assert "sources.batch" in codes
    keys = set(job_module.RUN_PROGRESS_KEYS)
    rates = {"ms_per_new_item", "ms_per_vector", "ms_per_summary"}  # once measured
    assert all(keys - rates <= set(counts) <= keys
               for code, counts in reports if not code.startswith("intervals."))  # fmt: skip
    stages = [live["stage"] for live in saved]
    order = [stage for i, stage in enumerate(stages) if i == 0 or stages[i - 1] != stage]
    assert order[0] == "sources" and order[-1] == "finishing"
    assert [s for s in run_progress.STAGES if s in order] == order  # never backwards
    assert seen_by_page["run.sources"]["state"] == "running"
    # Enrichment ends the sources step (RESEARCH-BATCH-2), unless its report was throttled.
    assert seen_by_page["run.sources"]["stage"] in ("sources", "enrich")
    # By the summary step the page has seen the index step's write.
    assert seen_by_page["run.summaries"]["stage"] == "summaries"
    assert seen_by_page["run.summaries"]["counts"]["chunks_written"] > 0

    final = harness.query(
        "SELECT counts FROM research.fetch_run WHERE run_id = %s", (result.run_id,)
    )[0][0]
    assert "live" not in final
    progress = final["progress"]
    assert progress == reports[-1][1]  # the run.done report
    assert progress["new_items"] > 0 and progress["fetched"] >= progress["new_items"]
    assert progress["vectors_upserted"] == result.counts["index"]["chunks_written"] > 0
    assert progress["vectors_upserted"] == harness.points()
    assert progress["chunks_written"] == result.counts["chunks"]["chunks"]
    assert progress["retractions_flagged"] >= 1  # OpenAlex retracts D in the synthetic world
    assert progress["summaries_written"] == result.counts["summaries"]["passed"]
    assert progress["summaries_queue"] >= progress["summaries_written"]
    assert progress["failures"] == 0 and progress["requests"] > 0
    with research_db.connect(UI) as ui:
        last = ui_store.library_runs(ui, now=NOW)["last_run"]
    assert last["state"] == "done" and last["counts"] == progress
