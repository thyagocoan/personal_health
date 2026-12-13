"""RESEARCH-11b: hidden owner marks in the job, `verify`, `purge-ai`, the key check and the
two-year retention of run records (RESEARCH_LAYER §3.5, §6.6, §8; ADR-016 rollback).

Run with ``--postgres --qdrant``. Reuses the synthetic world of test_job.py: fake sources,
a fake OpenRouter router with a canary key, a word-hashing embedder. Nothing leaves the PC.
"""

from __future__ import annotations

import json
from datetime import timedelta

import psycopg
import pytest
from test_job import CANARY, NOW, Harness, text_of

from api.research import index, job, ui_store

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]

UI_ROLE = "phi_research_ui"


@pytest.fixture
def harness(research_db, qdrant_server, tmp_path) -> Harness:
    from test_job import wipe

    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    wipe(write)
    home = tmp_path / "research-home"
    home.mkdir()
    yield Harness(research_db, write, home)
    wipe(write)


def points_of(harness: Harness, item_id) -> int:
    body = {"exact": True, "filter": index._citation_filter([item_id])}
    return harness.qdrant.request("POST", f"/collections/{index.COLLECTION}/points/count", body)[
        "count"
    ]


def mark(harness: Harness, item_id, value) -> None:
    """As the dashboard does it: the UI role writes the mark."""
    with harness.db.connect(UI_ROLE) as conn:
        ui_store.set_mark(conn, item_id, value, now=harness.now)


def one(harness: Harness, statement: str, params=None):
    return harness.query(statement, params)[0][0]


# --------------------------------------------------------------------------- hidden marks


def test_a_hidden_item_loses_chunks_and_points_keeps_text_and_is_not_summarised_again(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    item = harness.item("pmid:99100001")["item_id"]
    chunks = one(harness, "SELECT count(*) FROM research.chunk WHERE item_id = %s", (item,))
    texts = one(harness, "SELECT count(*) FROM research.item_text WHERE item_id = %s", (item,))
    summaries = one(harness, "SELECT count(*) FROM research.ai_summary WHERE item_id = %s", (item,))
    assert chunks > 0 and points_of(harness, item) == chunks and texts > 0 and summaries == 1

    mark(harness, item, "hidden")
    # Its summary disappears too (as if the item were new and never summarised): hidden items
    # are not queued, so the run does not pay for it.
    harness.query("DELETE FROM research.ai_summary WHERE item_id = %s RETURNING 1", (item,))
    chats_before = harness.router.chats()
    harness.now = NOW + timedelta(days=1)
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert report.counts["hidden"]["items_unindexed"] == 1
    assert report.counts["hidden"]["chunks_deleted"] == chunks
    assert points_of(harness, item) == 0
    assert one(harness, "SELECT count(*) FROM research.chunk WHERE item_id = %s", (item,)) == 0
    assert one(harness, "SELECT count(*) FROM research.item_text WHERE item_id = %s", (item,)) == (
        texts
    )
    assert one(harness, "SELECT count(*) FROM research.ai_summary WHERE item_id = %s", (item,)) == 0
    assert harness.router.chats() == chats_before
    # Point parity still holds: the index has exactly the searchable, unhidden chunks.
    total = one(harness, "SELECT count(*) FROM research.chunk")
    assert harness.points() == total

    # Unhiding brings it back at the next run: chunked and indexed again, then summarised.
    mark(harness, item, None)
    harness.now = NOW + timedelta(days=2)
    assert harness.run().exit_code == job.EXIT_DONE
    assert points_of(harness, item) == chunks
    assert one(harness, "SELECT count(*) FROM research.ai_summary WHERE item_id = %s", (item,)) == 1


class FailingDeletes(index.QdrantClient):
    def request(self, method, path, body=None):
        if path.endswith("/points/delete?wait=true") and "citation_id" in json.dumps(body):
            raise index.QdrantError("unreachable")
        return super().request(method, path, body)


def test_a_qdrant_failure_keeps_the_chunks_and_makes_the_run_partial(harness, qdrant_server):
    assert harness.run().exit_code == job.EXIT_DONE
    item = harness.item("pmid:99100001")["item_id"]
    chunks = one(harness, "SELECT count(*) FROM research.chunk WHERE item_id = %s", (item,))
    mark(harness, item, "hidden")
    harness.qdrant = FailingDeletes(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    harness.now = NOW + timedelta(days=1)
    report = harness.run()
    assert report.exit_code == job.EXIT_PARTIAL
    assert "hidden:unreachable" in report.error_codes
    # No point is orphaned: the chunks stay until their points are gone.
    assert one(harness, "SELECT count(*) FROM research.chunk WHERE item_id = %s", (item,)) == (
        chunks
    )
    assert points_of(harness, item) == chunks


# --------------------------------------------------------------------------- key check, state


def test_the_run_record_keeps_the_key_limit_and_the_ai_state_without_the_key(harness):
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE
    counts = one(harness, "SELECT counts FROM research.fetch_run ORDER BY run_id DESC LIMIT 1")
    assert counts["openrouter_key"]["checked"] is True
    assert counts["openrouter_key"]["limit_remaining"] == 7.5
    assert "label" not in counts["openrouter_key"]
    assert counts["ai_state"] == {"enabled": True, "paused": None}
    assert CANARY not in json.dumps(counts)
    keys = [r for r in harness.router.requests if r.path == "/api/v1/key"]
    assert len(keys) == 1


# --------------------------------------------------------------------------- retention


def test_retention_deletes_two_year_old_run_records_through_the_definer_function(harness):
    old = NOW - timedelta(days=800)
    harness.query(
        "INSERT INTO research.model_request (at, feature, model, cost_usd, item_count,"
        " item_ids, includes_owner_question, outcome) VALUES"
        " (%s, 'summary', 'synthetic/model', 0, 0, '{}', false, 'ok'),"
        " (%s, 'summary', 'synthetic/model', 0, 0, '{}', false, 'ok') RETURNING 1",
        (old, NOW - timedelta(days=10)),
    )
    harness.query(
        "INSERT INTO research.fetch_run (started_at, finished_at, outcome) VALUES"
        " (%s, %s, 'done'), (%s, NULL, NULL) RETURNING 1",
        (old, old + timedelta(hours=1), old),
    )
    harness.query(
        "INSERT INTO research.index_run (build, mode, embedding_model, embedding_revision,"
        " dimensions, chunking_version, started_at, finished_at, outcome) VALUES"
        " ('public_literature__me5l1024__v1', 'incremental', 'synthetic/model', 'r1', 1024,"
        " 'c1', %s, %s, 'done') RETURNING 1",
        (old, old + timedelta(hours=1)),
    )
    report = harness.run()
    assert report.counts["retention"]["model_requests_deleted"] == 1
    assert report.counts["retention"]["fetch_runs_deleted"] == 1
    assert report.counts["retention"]["index_runs_deleted"] == 1
    assert one(harness, "SELECT count(*) FROM research.model_request WHERE at < %s", (NOW,)) >= 1
    # The open run of 800 days ago is not a closed record; it is kept (close_stale_runs
    # closes it first at the next run, and it goes two years after that).
    assert (
        one(harness, "SELECT count(*) FROM research.fetch_run WHERE started_at = %s", (old,)) == 1
    )

    # Only the job may call the function; the dashboard role may not.
    with harness.db.connect(UI_ROLE) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM research.prune_run_records()")


# --------------------------------------------------------------------------- verify


def verify(harness: Harness) -> job.Report:
    return job.Job(harness.cfg(), harness.deps()).verify()


def test_verify_passes_after_a_run_and_names_each_failed_check(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    report = verify(harness)
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    checks = report.details["checks"]
    assert checks["store"] == "ok" and checks["model_files"] == "ok"
    qdrant = checks["qdrant"]
    assert qdrant["build"] == index.COLLECTION and qdrant["validate"] == "ok"
    assert tuple(int(part) for part in qdrant["version"].split(".")) >= job.QDRANT_MIN_VERSION
    status = checks["status"]
    assert status["ai"]["key"]["limit_remaining"] == 7.5
    assert "summary_queue" in status and "rejection_codes" in status
    assert CANARY not in text_of(report)

    # A point removed behind the job's back breaks parity: exit 3, the check named.
    item = harness.item("pmid:99100001")["item_id"]
    harness.qdrant.request(
        "POST",
        f"/collections/{index.COLLECTION}/points/delete?wait=true",
        {"filter": index._citation_filter([item])},
    )
    report = verify(harness)
    assert report.exit_code == job.EXIT_CONFIG
    assert "qdrant-validate:point-count-mismatch" in report.error_codes


class OldQdrant(index.QdrantClient):
    def request(self, method, path, body=None):
        if path == "/telemetry":
            return {"app": {"name": "qdrant", "version": "1.20.2"}}
        return super().request(method, path, body)


def test_verify_refuses_an_old_qdrant_and_reports_an_unreachable_one(harness, qdrant_server):
    assert harness.run().exit_code == job.EXIT_DONE
    harness.qdrant = OldQdrant(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    report = verify(harness)
    assert report.exit_code == job.EXIT_CONFIG and "qdrant-version-old" in report.error_codes

    with __import__("socket").socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    harness.qdrant = index.QdrantClient(f"http://127.0.0.1:{port}", None)
    report = verify(harness)
    assert report.exit_code == job.EXIT_UNAVAILABLE and "qdrant-unavailable" in report.error_codes


# --------------------------------------------------------------------------- purge-ai


def test_purge_ai_counts_without_confirm_and_deletes_summaries_only_with_it(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    summaries = one(harness, "SELECT count(*) FROM research.ai_summary")
    requests = one(harness, "SELECT count(*) FROM research.model_request")
    assert summaries > 0

    report = job.Job(harness.cfg(), harness.deps()).purge_ai(confirm=False)
    assert report.exit_code == job.EXIT_CONFIG and report.error_codes == ["confirm-required"]
    assert sum(report.details["summaries"].values()) == summaries
    assert one(harness, "SELECT count(*) FROM research.ai_summary") == summaries

    report = job.Job(harness.cfg(), harness.deps()).purge_ai(confirm=True)
    assert report.exit_code == job.EXIT_DONE and report.details["deleted"] == summaries
    assert one(harness, "SELECT count(*) FROM research.ai_summary") == 0
    # The spend ledger is the record of what was sent and paid: it stays.
    assert one(harness, "SELECT count(*) FROM research.model_request") == requests
    assert any("next run summarises" in notice for notice in report.notices)
    assert report.details["queue_after"] > 0
