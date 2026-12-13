"""RESEARCH-TIMEBOX end to end over the synthetic sources of test_job.py.

Run with ``--postgres --qdrant``. A fake clock stands in for a slow run: once the first Qdrant
batch has used up the vectors' share of the time budget, the real Indexer stops between
batches, the summaries still run, the run closes itself as `done` with the cap `time-budget`,
and the next run vectorises the rest. Likewise a summary step that reaches its deadline leaves
the rest queued for the next run. Synthetic data only; nothing leaves the PC.
"""

from __future__ import annotations

import dataclasses
import functools

import pytest
from test_job import Harness
from test_job import wipe as wipe_qdrant

from api.research import config, index
from api.research import job as job_module

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]
DEADLINES = job_module.stage_deadlines(config.JobConfig.max_minutes)  # the default 85 minutes
CONTINUES = "run limit reached: time-budget; the next run continues from here"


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
    # One summary at a time, so the summary deadline cuts the queue at a known place.
    return Harness(research_db, job_qdrant, home, ai=config.AiSettings(concurrency=1))


class Clock:
    """The job's monotonic clock in seconds; the test moves it on."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds

    def at(self, minutes: float) -> None:
        self.seconds = minutes * 60


def run(harness: Harness, clock=None) -> tuple[job_module.Report, dict]:
    deps = harness.deps()
    if clock is not None:
        deps = dataclasses.replace(deps, clock=clock)
    report = job_module.Job(harness.cfg(), deps).run()
    counts = harness.query(
        "SELECT counts FROM research.fetch_run WHERE run_id = %s", (report.run_id,)
    )[0][0]
    return report, counts


def waiting(harness: Harness) -> int:
    return harness.query("SELECT count(*) FROM research.chunk WHERE indexed_build IS NULL")[0][0]


def test_vectors_stop_at_the_reserve_the_summaries_run_and_the_next_run_continues(
    harness, monkeypatch
):
    clock = Clock()
    real = index.Indexer
    upsert = real._upsert

    def slow_upsert(self, *args, **kwargs):
        upsert(self, *args, **kwargs)
        clock.at(DEADLINES["vectors"])  # this batch used up the vectors' share of the budget

    monkeypatch.setattr(real, "_upsert", slow_upsert)
    monkeypatch.setattr(index, "Indexer", functools.partial(real, batch=2))
    report, counts = run(harness, clock)
    progress, batch = counts["progress"], counts["batch"]
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert report.outcome == "done" and report.error_codes == []
    assert batch["capped"] is True and batch["reasons"] == [job_module.TIME_BUDGET]
    assert batch["time_paused"] == ["vectors"] and batch["max_minutes"] == 85
    assert progress["vectors_upserted"] == 2 == harness.points()
    assert progress["vectors_time_budget"] == 1 and progress["capped"] == 1
    assert progress["chunks_time_budget"] == 0 and progress["summaries_time_budget"] == 0
    left = waiting(harness)
    assert left == progress["vectors_queue"] - 2 > 0
    # The summaries had their own time after the vectors stopped.
    assert progress["summaries_written"] > 0
    assert CONTINUES in report.notices
    index_run = harness.query(
        "SELECT outcome, counts ->> 'time_limited' FROM research.index_run"
        " ORDER BY run_id DESC LIMIT 1"
    )[0]
    assert index_run == ("done", "true")

    monkeypatch.undo()  # a run with time to spare
    report, counts = run(harness)
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert counts["progress"]["vectors_upserted"] == left
    assert counts["batch"]["capped"] is False and counts["batch"]["time_paused"] == []
    assert counts["progress"]["vectors_time_budget"] == 0
    assert waiting(harness) == 0
    assert harness.points() == harness.query("SELECT count(*) FROM research.chunk")[0][0]


def test_summaries_stop_at_their_deadline_and_the_next_run_writes_the_rest(harness, monkeypatch):
    clock = Clock()
    summarise = job_module.ai_summary.summarise

    def slow_summarise(*args, **kwargs):
        outcome = summarise(*args, **kwargs)
        clock.at(DEADLINES["summaries"])  # this one used up the summaries' time
        return outcome

    monkeypatch.setattr(job_module.ai_summary, "summarise", slow_summarise)
    report, counts = run(harness, clock)
    progress, batch = counts["progress"], counts["batch"]
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert report.error_codes == [] and batch["reasons"] == [job_module.TIME_BUDGET]
    assert batch["time_paused"] == ["summaries"] and progress["summaries_time_budget"] == 1
    assert progress["summaries_written"] + progress["summaries_rejected"] == 1
    queued = counts["summaries"]["queue_after"]
    assert queued == progress["summaries_queue"] - 1 > 0
    assert "AI summaries paused: run time budget" in report.notices
    # The vectors were not held back, and the finish (retention, the run record) ran.
    assert progress["vectors_upserted"] == harness.points() > 0
    assert "retention" in counts

    monkeypatch.undo()
    report, counts = run(harness)
    assert report.exit_code == job_module.EXIT_DONE, report.as_json()
    assert counts["summaries"]["queue_after"] == 0 and counts["batch"]["capped"] is False
    progress = counts["progress"]
    assert progress["summaries_written"] + progress["summaries_rejected"] == queued
