"""RESEARCH-TIMEBOX without a database: the run's time budget (`run.max_minutes`) is split so
that vectors stop between batches at the later steps' reserve, the summaries still run and stop
at their own deadline, the finish keeps its time, and a stop is a `time-budget` cap (outcome
`done`), never a failure. The job's budget stays well inside the platform's limit.

A fake clock drives every step; nothing is embedded, sent or stored. The whole-run half (real
Indexer, PostgreSQL, Qdrant, the next run continuing) is in
tests/integration/research/test_run_caps_live.py.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.platform import research_jobs
from api.research import config, job, run_progress

DATABASE = config.Database("127.0.0.1", 5432, "phi_research", "phi_research_job", Path("pw"))
SPECS = {spec.kind: spec for spec in research_jobs.JOBS}
TIME_KEYS = (
    "sources_time_budget",
    "chunks_time_budget",
    "vectors_time_budget",
    "summaries_time_budget",
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def minutes(self, value: float) -> None:
        self.now += value * 60


def make_job(clock: Clock, **cfg) -> job.Job:
    settings = config.JobConfig(
        home=Path("."), database=DATABASE, ai=config.AiSettings(concurrency=1), **cfg
    )
    run = job.Job(settings, job.Deps(clock=clock, embedder=object()))
    run._started = clock.now
    run._paper = lambda item_id: item_id  # type: ignore[method-assign]
    return run


# --------------------------------------------------------------------------- the split


def test_the_default_budget_leaves_the_summaries_and_the_finish_their_time():
    deadlines = job.stage_deadlines(85)
    # Summaries keep max(10 min, 20 %) = 17 min, the finish 5 min.
    assert deadlines == {"budget": 85.0, "fetch": 63.0, "vectors": 63.0, "summaries": 80.0,
                         "intervals": 80.0}  # fmt: skip
    # With the interval reading on, it keeps max(5 min, 10 %) = 8.5 min before the finish.
    on = job.stage_deadlines(85, intervals=True)
    assert on["vectors"] == pytest.approx(54.5) and on["summaries"] == pytest.approx(71.5)
    assert on["intervals"] == 80.0
    # The 10-minute floor holds for a short budget.
    assert job.stage_deadlines(40)["summaries"] - job.stage_deadlines(40)["vectors"] == 10.0


@pytest.mark.parametrize("minutes", [5, 6, 12, 20, 30, 85, 150, 151, 600, 1440])
@pytest.mark.parametrize("intervals", [False, True])
def test_the_deadlines_are_ordered_and_inside_the_budget(minutes, intervals):
    d = job.stage_deadlines(minutes, intervals=intervals)
    assert d["budget"] == min(minutes, job.MAX_RUN_MINUTES)
    assert 0 < d["vectors"] <= d["summaries"] <= d["intervals"] < d["budget"]
    assert d["fetch"] == d["vectors"]
    # The reserves never take more than half the budget, so the early steps always get time.
    assert d["vectors"] >= d["budget"] * (1 - job.RESERVE_MAX_SHARE) - 1e-9


def test_the_job_closes_itself_well_inside_the_platform_limits():
    # research.json allows up to 1440 minutes; the job never plans past 150, which leaves 30
    # minutes of the platform's 180 for the start-up, requests in flight and closing the run.
    assert job.stage_deadlines(24 * 60)["budget"] == job.MAX_RUN_MINUTES == 150
    assert job.MAX_RUN_MINUTES + 30 <= SPECS["research.daily"].max_minutes
    assert job.MAX_RUN_MINUTES + 30 <= SPECS["research.resummarise"].max_minutes
    # The default 85 minutes (§3.1, inside the task's 90) are not clamped.
    default = config.JobConfig(home=Path("."), database=DATABASE).max_minutes
    assert job.stage_deadlines(default)["budget"] == default == 85


def test_the_fetch_time_never_reaches_into_the_later_steps_reserves():
    clock = Clock()
    run = make_job(clock, max_minutes=85, fetch_minutes=80)
    assert run._fetch_minutes() == 63.0
    clock.minutes(62.9)
    assert run._fetch_time_left() is True
    clock.minutes(0.2)
    assert run._fetch_time_left() is False
    assert make_job(Clock())._fetch_minutes() == 45.0  # the default 45 is inside it already


def test_the_fetch_time_budget_is_a_cap_and_the_windows_left_keep_their_cursors(monkeypatch):
    # Round 2 (lead decision): `fetch-time-budget` was an error, so a long fetch made the run
    # partial. It is now the `time-budget` cap like the other steps' stops; outcome `done`.
    clock = Clock()
    run = make_job(clock)
    run.store = FakeStore()  # type: ignore[assignment]
    run.store.cursors = []  # type: ignore[attr-defined]
    run.store.set_cursor = lambda *args: run.store.cursors.append(args)  # type: ignore[attr-defined]
    run.enabled = {job.pubmed.SOURCE_ID}
    windows = [SimpleNamespace(end=n) for n in range(3)]
    monkeypatch.setattr(run, "_topic_windows", lambda *args: [("exam:x", None, windows)])
    sent: list = []
    monkeypatch.setattr(run, "_pair", lambda name, work, **_: sent.append(name) or True)
    clock.minutes(45)  # the default fetch_minutes
    run._pubmed(client=None, topic_set=None, cursors={})  # type: ignore[arg-type]
    assert sent == [] and run.store.cursors == []  # nothing fetched, no cursor moved
    assert run.capped == {job.TIME_BUDGET} and run.time_paused == {"sources"}
    assert run.errors == [] and "fetch-time-budget" not in run.errors
    assert run._outcome() == "done" and run._exit_code("done") == job.EXIT_DONE
    progress = run._run_progress()
    assert progress["sources_time_budget"] == 1 and progress["capped"] == 1
    assert progress["failures"] == 0 and progress["sources_failed"] == 0


def test_the_new_counters_are_run_progress_keys_on_both_sides():
    assert set(TIME_KEYS) <= set(run_progress.RUN_PROGRESS_KEYS)
    assert research_jobs.RUN_PROGRESS_KEYS == run_progress.RUN_PROGRESS_KEYS
    assert set(TIME_KEYS) <= set(SPECS["research.daily"].progress_keys)


# --------------------------------------------------------------------------- the steps


class FakeStore:
    """Chunks waiting, a summary queue and the run record; no database."""

    def __init__(self, pending: int = 100, summaries: int = 20):
        self.pending = pending
        self.queue = [f"item-{n}" for n in range(summaries)]
        self.saved: list[str] = []
        self.loaded: list = []
        self.closed: dict = {}

    def pending_chunks(self) -> int:
        return self.pending

    def items_to_chunk(self, size, skipped):
        return ["item-a", "item-b"]

    def load_item(self, item_id):
        self.loaded.append(item_id)  # nothing stored: the job reads None

    def summary_queue(self, want, *, rejected_only=False, offset_after=(), **_):
        return [i for i in self.queue if i not in offset_after and i not in self.saved][:want]

    def queue_length(self, **_):
        return len(self.queue) - len(self.saved)

    def save_summary(self, row):
        self.saved.append(row["item_id"])
        return True

    def save_run_progress(self, run_id, live):
        pass

    def close_run(self, run_id, **kwargs):
        self.closed = kwargs


class FakeIndexer:
    """Writes `batch` chunks a batch, `minutes` each, asking `stop` before each batch as the
    real Indexer does; the clock and the store are the test's."""

    def __init__(self, clock: Clock, store: FakeStore, batch: int = 10, minutes: float = 3.0):
        self.clock, self.store, self.batch, self.minutes = clock, store, batch, minutes
        self.stop_checks = 0

    def __call__(self, connect, qdrant, *, progress=None, **_):
        self.progress = progress
        return self

    def run(self, *, mode="incremental", limit=None, stop=None):
        written, time_limited = 0, False
        while self.store.pending:
            self.stop_checks += 1
            if stop is not None and stop():
                time_limited = True
                break
            self.clock.minutes(self.minutes)
            done = min(self.batch, self.store.pending)
            self.store.pending -= done
            written += done
            self.progress({"chunks_written": written})
        counts = {"chunks_written": written, "limited": False, "time_limited": time_limited}
        return SimpleNamespace(outcome="done", counts=counts, error_codes=[])


def summaries(monkeypatch, clock: Clock, minutes: float = 2.0) -> None:
    def summarise(client, paper, **_):
        clock.minutes(minutes)
        record = SimpleNamespace(cost_usd=Decimal("0.001"), state="passed",
                                 as_row=lambda: {"item_id": paper})  # fmt: skip
        return SimpleNamespace(record=record)

    monkeypatch.setattr(job.ai_summary, "summarise", summarise)
    monkeypatch.setattr(job.ai_summary, "load_prompt", lambda: SimpleNamespace(version="p1"))


AI = SimpleNamespace(client=object(), paused=None)
NO_AI = SimpleNamespace(client=None, paused=None)


def test_vectors_stop_at_the_reserve_and_the_summaries_still_run(monkeypatch):
    clock = Clock()
    run = make_job(clock)  # 85 minutes: vectors until 63, summaries until 80
    run.store = FakeStore(pending=200, summaries=20)  # type: ignore[assignment]
    run.run_id = 7
    indexer = FakeIndexer(clock, run.store)
    monkeypatch.setattr(job.index, "Indexer", indexer)
    summaries(monkeypatch, clock)
    clock.minutes(30)  # the sources and chunks took half an hour
    with run._timed("vectors"):
        run._index(qdrant=None, ai=NO_AI)  # type: ignore[arg-type]
    # 30, 33, ... 63: eleven batches of 10, then the twelfth check finds no time left.
    assert run.store.pending == 90 and indexer.stop_checks == 12
    assert 63 <= run._elapsed_minutes() < 66
    assert run.capped == {job.TIME_BUDGET} and run.time_paused == {"vectors"}
    assert run.errors == [] and run.index_failed is False
    with run._timed("summaries"):
        run._summarise(AI)  # type: ignore[arg-type]
    # 63 to 80 minutes at 2 minutes a summary: the summaries had their own time.
    assert 8 <= len(run.store.saved) <= 9
    assert 80 <= run._elapsed_minutes() < 82  # one request in flight at most past the deadline
    assert run.time_paused == {"vectors", "summaries"}
    assert "AI summaries paused: run time budget" in run.notices
    assert run.counts["summaries"]["queue_after"] == 20 - len(run.store.saved)
    progress = run._run_progress()
    assert progress["capped"] == 1 and progress["failures"] == 0
    assert (progress["vectors_time_budget"], progress["summaries_time_budget"]) == (1, 1)
    assert progress["chunks_time_budget"] == 0 and progress["vectors_upserted"] == 110
    assert run._outcome() == "done" and run._exit_code("done") == job.EXIT_DONE
    run._close_run(run._outcome())
    batch = run.store.closed["counts"]["batch"]
    assert batch["capped"] is True and batch["reasons"] == [job.TIME_BUDGET]
    assert batch["time_paused"] == ["summaries", "vectors"] and batch["max_minutes"] == 85
    assert run.store.closed["outcome"] == "done" and run.store.closed["error_codes"] == []


def test_the_next_run_continues_the_backlog_with_its_own_budget(monkeypatch):
    clock = Clock()
    store = FakeStore(pending=90, summaries=0)
    run = make_job(clock)
    run.store = store  # type: ignore[assignment]
    indexer = FakeIndexer(clock, store)
    monkeypatch.setattr(job.index, "Indexer", indexer)
    clock.minutes(10)
    run._index(qdrant=None, ai=NO_AI)  # type: ignore[arg-type]
    assert store.pending == 0 and run._run_progress()["vectors_upserted"] == 90
    assert not run.capped and not run.time_paused
    assert run._run_progress()["vectors_time_budget"] == 0


def test_a_budget_already_spent_writes_no_vectors_and_is_still_a_cap(monkeypatch):
    clock = Clock()
    run = make_job(clock)
    run.store = FakeStore(pending=5)  # type: ignore[assignment]
    monkeypatch.setattr(job.index, "Indexer", FakeIndexer(clock, run.store))
    clock.minutes(70)
    run._index(qdrant=None, ai=NO_AI)  # type: ignore[arg-type]
    assert run.store.pending == 5 and run.capped == {job.TIME_BUDGET} and run.errors == []
    # Nothing waiting: no cap, whatever the time.
    idle = make_job(clock)
    idle.store = FakeStore(pending=0)  # type: ignore[assignment]
    monkeypatch.setattr(job.index, "Indexer", FakeIndexer(clock, idle.store))
    idle._index(qdrant=None, ai=NO_AI)  # type: ignore[arg-type]
    assert not idle.capped


def test_chunking_stops_between_batches_at_the_same_reserve():
    clock = Clock()
    run = make_job(clock)
    run.store = FakeStore()  # type: ignore[assignment]
    clock.minutes(63)
    run._chunk()
    assert run.store.loaded == []  # nothing read: the batch waits for the next run
    assert run.time_paused == {"chunks"} and run.capped == {job.TIME_BUDGET}
    assert run._run_progress()["chunks_time_budget"] == 1 and run.errors == []


def test_summaries_stop_at_their_deadline_and_leave_the_finish_its_time(monkeypatch):
    clock = Clock()
    run = make_job(clock, max_minutes=60)  # summaries until 60 - 5 = 55 minutes
    run.store = FakeStore(summaries=50)  # type: ignore[assignment]
    summaries(monkeypatch, clock, minutes=1.0)
    clock.minutes(40)
    run._summarise(AI)  # type: ignore[arg-type]
    assert len(run.store.saved) == 15 and run._elapsed_minutes() == pytest.approx(55)
    assert run.time_paused == {"summaries"} and run.errors == [] and run._outcome() == "done"


def test_a_summary_queue_emptied_is_no_cap_even_past_the_deadline(monkeypatch):
    clock = Clock()
    run = make_job(clock)
    run.store = FakeStore(summaries=1)  # type: ignore[assignment]
    summaries(monkeypatch, clock)
    clock.minutes(79)  # sent before the deadline, finished after it; nothing is left
    run._summarise(AI)  # type: ignore[arg-type]
    assert run.store.saved == ["item-0"] and run._elapsed_minutes() == pytest.approx(81)
    assert not run.capped and not run.time_paused
    assert "AI summaries paused: run time budget" not in run.notices


def test_resummarise_keeps_the_finish_reserve_too(monkeypatch):
    clock = Clock()
    run = make_job(clock, max_minutes=30)
    run.store = FakeStore(summaries=40)  # type: ignore[assignment]
    summaries(monkeypatch, clock, minutes=1.0)
    run._summarise(AI, resummarise=True)  # type: ignore[arg-type]
    assert len(run.store.saved) == 25 and run.time_paused == {"summaries"}
