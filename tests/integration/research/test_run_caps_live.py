"""RESEARCH-BATCH end to end: the per-run caps over the synthetic sources of test_job.py.

Run with ``--postgres --qdrant``. A cap stops part of a run cleanly: the new-papers cap and the
download budget leave the cut windows' cursors where they were, so later runs carry on and end
with exactly the library an uncapped run builds; the vectorise cap leaves the rest of the
backlog for the next run. Synthetic data only; nothing leaves the PC.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from test_job import JOB_ROLE, TODAY, TOPIC_DATA, TOPIC_SET, Harness
from test_job import wipe as wipe_qdrant

from api.research import config, index, normalise, store, topics
from api.research import job as job_module
from api.research.egress import EgressError
from api.research.sources import europepmc, openalex

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]
WORLD_ITEMS = 7  # build_world(): four articles, one trial, two preprints


@pytest.fixture
def job_qdrant(qdrant_server):
    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    wipe_qdrant(write)
    yield write
    wipe_qdrant(write)


@pytest.fixture
def harness(research_db, job_qdrant, tmp_path) -> Harness:
    home = tmp_path / "research-home"
    home.mkdir()
    return Harness(research_db, job_qdrant, home)


def run(harness: Harness, **kwargs) -> tuple[job_module.Report, dict]:
    report = job_module.Job(harness.cfg(), harness.deps()).run(**kwargs)
    counts = harness.query(
        "SELECT counts FROM research.fetch_run WHERE run_id = %s", (report.run_id,)
    )[0][0]
    return report, counts


def items(harness: Harness) -> int:
    return harness.query("SELECT count(*) FROM research.item")[0][0]


def all_cursors_today(harness: Harness) -> bool:
    cursors = harness.cursors()
    expected = [(source, key) for source in ("pubmed", "ctgov") for key in TOPIC_DATA["topics"]]
    expected += [("biorxiv", "*"), ("pubmed", "*"), ("crossref", "*")]
    return all(cursors.get(pair) == TODAY for pair in expected)


def test_the_new_papers_cap_holds_and_later_runs_resume_to_the_full_library(harness):
    stored = []
    for _ in range(8):
        before = items(harness)
        report, counts = run(harness, max_new_items=2)
        assert report.exit_code == job_module.EXIT_DONE, report.as_json()
        progress, batch = counts["progress"], counts["batch"]
        assert items(harness) - before == progress["new_items"] <= 2
        assert progress["new_items_cap"] == 2 and batch["max_new_items"] == 2
        assert progress["sources_failed"] == 0 and report.error_codes == []
        stored.append(progress["new_items"])
        if not batch["capped"]:
            break
        assert progress["capped"] == 1 and batch["reasons"] == [job_module.NEW_ITEMS_CAP]
        assert progress["sources_skipped_cap"] >= 1
        assert (
            progress["windows_done"] + progress["sources_skipped_cap"] <= progress["windows_total"]
        )
        assert not all_cursors_today(harness)  # a cut window's cursor did not move
    assert stored[0] == 2 and len(stored) > 2
    assert items(harness) == WORLD_ITEMS and all_cursors_today(harness)
    final = run(harness)[1]["progress"]  # an uncapped run now finds nothing new
    assert final["new_items"] == 0 and final["capped"] == 0
    assert final["windows_done"] == final["windows_total"] > 0


def test_the_download_budget_skips_windows_without_failing_and_the_next_run_resumes(
    harness, monkeypatch
):
    # A budget smaller than the synthetic responses (the setting itself is whole MiB).
    monkeypatch.setattr(config.JobConfig, "max_download_bytes", property(lambda self: 2500))
    report, counts = run(harness, max_new_items=3)
    progress = counts["progress"]
    assert report.exit_code == job_module.EXIT_DONE and report.error_codes == []
    assert "run-byte-cap" in counts["batch"]["reasons"]
    assert progress["sources_skipped_cap"] > 0 and progress["sources_failed"] == 0
    assert progress["download_cap_bytes"] == 2500
    assert progress["download_bytes"] >= 2500  # the request that crossed it was the last one
    assert progress["windows_done"] + progress["sources_skipped_cap"] == progress["windows_total"]
    assert any("run-byte-cap" in notice for notice in report.notices)
    assert items(harness) < WORLD_ITEMS and not all_cursors_today(harness)
    monkeypatch.undo()
    for _ in range(6):  # both caps off: carries on from the cursors
        report, counts = run(harness)
        if not counts["batch"]["capped"]:
            break
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert items(harness) == WORLD_ITEMS and all_cursors_today(harness)


def test_the_vectorise_cap_leaves_the_backlog_for_the_next_run(harness):
    report, counts = run(harness, max_vectorise=3)
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    progress = counts["progress"]
    assert progress["vectors_upserted"] == 3 == harness.points()
    assert progress["vectorise_cap"] == 3 and progress["vectors_queue"] > 3
    assert counts["batch"]["reasons"] == [job_module.VECTORISE_CAP]
    assert progress["ms_per_vector"] >= 0 and progress["stage_seconds_vectors"] >= 0
    waiting = harness.query("SELECT count(*) FROM research.chunk WHERE indexed_build IS NULL")
    assert waiting[0][0] == progress["vectors_queue"] - 3
    # Summaries are not held back by the vectorise cap.
    assert progress["summaries_written"] > 0
    report, counts = run(harness)
    assert counts["progress"]["vectors_upserted"] == waiting[0][0]
    assert counts["batch"]["capped"] is False
    chunks = harness.query("SELECT count(*) FROM research.chunk")[0][0]
    assert harness.points() == chunks


def test_research_json_caps_apply_to_scheduled_runs(harness, monkeypatch):
    cfg = dataclasses.replace(harness.cfg(), max_new_items_per_run=1, max_vectorise_per_run=2)
    monkeypatch.setattr(Harness, "cfg", lambda self: cfg)
    progress = run(harness)[1]["progress"]
    assert progress["new_items"] == 1 and progress["new_items_cap"] == 1
    assert progress["vectors_upserted"] <= 2 and progress["vectorise_cap"] == 2


# --------------------------------------------------------------------------- enrichment (BATCH-2)

BACKLOG = 450  # stored articles Europe PMC never answers for (as in the owner's first run)


def seed_backlog(harness: Harness, count: int = BACKLOG) -> None:
    """Recent articles with no licence or open-access flag: every one is in the Europe PMC
    and (with a DOI) OpenAlex queues, and none gets an answer from the synthetic services."""
    with harness.db.connect(JOB_ROLE) as conn:
        target = store.Store(conn)
        target.sync_sources([source.row() for source in topics.SOURCES])
        target.sync_topics(TOPIC_SET.rows(()))
        run_id = target.open_run(harness.now - timedelta(days=1))
        topic = next(iter(TOPIC_DATA["topics"]))
        for n in range(count):
            item = normalise.Item(
                kind="article", source_id="pubmed", title=f"Synthetic backlog paper {n}",
                record_revision="v1", pmid=98000000 + n, doi=f"10.5555/backlog.{n:04d}",
                topics=frozenset({topic}),
            )  # fmt: skip
            assert target.upsert(item, run_id, harness.now - timedelta(days=1)).state == "new"
        target.close_run(run_id, finished_at=harness.now - timedelta(days=1), outcome="done",
                         counts={}, error_codes=[])  # fmt: skip


def sent_to(harness: Harness, host: str, since: int) -> int:
    return sum(1 for request in harness.world.sent[since:] if request.host == host)


@pytest.fixture
def quiet(research_db, job_qdrant, tmp_path) -> Harness:
    # AI off: the backlog's synthetic titles have no canned summary.
    home = tmp_path / "research-home"
    home.mkdir()
    return Harness(research_db, job_qdrant, home, ai=config.AiSettings(enabled=False))


def test_a_capped_run_bounds_enrichment_and_reaches_chunks_and_vectors(quiet):
    seed_backlog(quiet)
    report, counts = run(quiet, max_new_items=2)
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    progress = counts["progress"]
    # Europe PMC: this run's new papers plus a slice of 100, one request per 100, not 5+.
    assert progress["enrich_cap"] == 100
    assert sent_to(quiet, europepmc.HOST, 0) <= 2
    assert progress["enrich_done"] == progress["enrich_total"] <= 3 * 100 + 1
    assert progress["vectors_upserted"] > 0 and progress["chunks_written"] > 0
    first = counts["enrich_cursor"]
    assert isinstance(first["europepmc"], int) and isinstance(first["openalex"], str)
    # The next run carries on after the cursor instead of asking for the same papers again.
    mark = len(quiet.world.sent)
    report, counts = run(quiet, max_new_items=2)
    second = counts["enrich_cursor"]
    assert second["europepmc"] != first["europepmc"] and second["openalex"] != first["openalex"]
    assert sent_to(quiet, europepmc.HOST, mark) <= 2


def test_an_explicit_enrichment_cap_and_the_live_enrich_stage(quiet):
    seed_backlog(quiet, 120)
    stages: list[str] = []
    original = store.Store.save_run_progress

    def record(self, run_id, live):
        stages.append(live["stage"])
        return original(self, run_id, live)

    store.Store.save_run_progress = record
    try:
        deps = quiet.deps()
        ticks = iter(range(10**6))
        deps.clock = lambda: next(ticks) * 0.4  # some batch reports pass the 1 s limit
        report = job_module.Job(quiet.cfg(), deps).run(max_enrich=10)
    finally:
        store.Store.save_run_progress = original
    progress = quiet.query(
        "SELECT counts FROM research.fetch_run WHERE run_id = %s", (report.run_id,)
    )[0][0]["progress"]
    assert progress["enrich_cap"] == 10
    assert sent_to(quiet, europepmc.HOST, 0) == 1  # 10 papers: one batch
    assert "enrich" in stages and stages.index("enrich") < stages.index("chunks")


def test_the_download_budget_during_enrichment_still_lets_chunks_and_vectors_run(
    quiet, monkeypatch
):
    seed_backlog(quiet, 150)

    def refused(client, pmids):
        raise EgressError("run-byte-cap")

    monkeypatch.setattr(europepmc, "enrich", refused)
    report, counts = run(quiet)
    assert report.exit_code == job_module.EXIT_DONE and report.error_codes == []
    assert counts["batch"]["reasons"] == ["run-byte-cap"]
    progress = counts["progress"]
    # Only the CT.gov refresh (one known trial) was checked before the budget ran out.
    assert progress["enrich_done"] == 1 < progress["enrich_total"]
    assert progress["sources_failed"] == 0
    assert sent_to(quiet, openalex.HOST, 0) == 0  # the budget is spent: no more requests
    assert progress["chunks_written"] > 0 and progress["vectors_upserted"] > 0
    assert progress["vectors_upserted"] == quiet.points()
