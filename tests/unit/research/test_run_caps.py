"""RESEARCH-BATCH without a database: research.json's per-run caps, the `research.daily` params
and command-line flags, the window and cap bookkeeping of the sources step, and the per-document
rates. The whole-run halves (cap respected, cursor resume, vectorise cap, byte cap) are in
tests/integration/research/test_run_caps_live.py.
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.platform import jobs, research_jobs
from api.research import config, job
from api.research.egress import FetchError

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import research_daily

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)
DATABASE = config.Database("127.0.0.1", 5432, "phi_research", "phi_research_job", Path("pw"))
SPECS = {spec.kind: spec for spec in research_jobs.JOBS}


def parse(run: dict) -> config.JobConfig:
    home = Path(__file__).resolve().parent / "research-home-not-created"
    return config.parse_config(home, {"version": 1, "run": run}, DATABASE)


# --------------------------------------------------------------------------- research.json


def test_the_caps_are_off_by_default_and_the_download_budget_is_the_design_one():
    cfg = parse({})
    assert cfg.max_new_items_per_run is None and cfg.max_vectorise_per_run is None
    assert cfg.max_download_mb == 512 and cfg.max_download_bytes == 512 * 1024 * 1024
    cfg = parse({"max_new_items_per_run": 200, "max_vectorise_per_run": 5000,
                 "max_download_mb": 64})  # fmt: skip
    assert (cfg.max_new_items_per_run, cfg.max_vectorise_per_run, cfg.max_download_mb) == (
        200, 5000, 64)  # fmt: skip
    assert parse({"max_new_items_per_run": None}).max_new_items_per_run is None


@pytest.mark.parametrize(
    ("run", "code"),
    [({"max_new_items_per_run": 0}, "config-invalid:run.max_new_items_per_run"),
     ({"max_new_items_per_run": 100_001}, "config-invalid:run.max_new_items_per_run"),
     ({"max_new_items_per_run": "50"}, "config-invalid:run.max_new_items_per_run"),
     ({"max_new_items_per_run": True}, "config-invalid:run.max_new_items_per_run"),
     ({"max_vectorise_per_run": 0}, "config-invalid:run.max_vectorise_per_run"),
     ({"max_vectorise_per_run": 1_000_001}, "config-invalid:run.max_vectorise_per_run"),
     ({"max_download_mb": 513}, "config-invalid:run.max_download_mb"),
     ({"max_download_mb": 0}, "config-invalid:run.max_download_mb"),
     ({"max_download_mb": None}, "config-invalid:run.max_download_mb"),
     ({"max_new_items": 5}, "config-unknown-key:run")],
)  # fmt: skip
def test_bad_caps_are_refused_with_a_code(run, code):
    with pytest.raises(config.ConfigError) as caught:
        parse(run)
    assert caught.value.code == code


# --------------------------------------------------------------------------- params and flags


def test_the_daily_kind_takes_the_caps_as_validated_params():
    spec = SPECS["research.daily"]
    assert research_jobs.MAX_NEW_ITEMS == config.MAX_NEW_ITEMS_PER_RUN
    assert research_jobs.MAX_VECTORISE == config.MAX_VECTORISE_PER_RUN
    assert spec.params["max_new_items"].schema() == {"type": "int", "min": 1, "max": 100_000}
    assert spec.params["max_vectorise"].schema() == {"type": "int", "min": 1, "max": 1_000_000}
    assert jobs.validate_params(spec, {"max_new_items": 50, "max_vectorise": 500}) == {
        "max_new_items": 50, "max_vectorise": 500}  # fmt: skip
    for params, code in (
        ({"max_new_items": 0}, "param_range"), ({"max_new_items": 100_001}, "param_range"),
        ({"max_vectorise": 1_000_001}, "param_range"), ({"max_new_items": True}, "param_type"),
        ({"max_new_items": 5.0}, "param_type"), ({"max_new_items": "5"}, "param_type"),
        ({"max_papers": 5}, "param_unknown"),
    ):  # fmt: skip
        with pytest.raises(jobs.ParamsError) as caught:
            jobs.validate_params(spec, params)
        assert caught.value.code == code, params
    argv = jobs.build_argv(spec, {"max_new_items": 50, "max_vectorise": 500}, python="py")
    assert argv[-4:] == ["--max-new-items", "50", "--max-vectorise", "500"]


def test_the_command_line_takes_the_same_bounds_and_passes_them_to_the_run(monkeypatch):
    parser = research_daily.build_parser()
    args = parser.parse_args(["run", "--max-new-items", "50", "--max-vectorise", "7"])
    assert (args.max_new_items, args.max_vectorise) == (50, 7)
    args = parser.parse_args(["run"])
    assert (args.max_new_items, args.max_vectorise) == (None, None)
    for bad in (["--max-new-items", "0"], ["--max-new-items", "100001"],
                ["--max-vectorise", "-1"], ["--max-new-items", "1e3"]):  # fmt: skip
        with pytest.raises(SystemExit) as caught:
            parser.parse_args(["run", *bad])
        assert caught.value.code == job.EXIT_CONFIG, bad


# --------------------------------------------------------------------------- the job


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self) -> float:
        return self.now


def make_job(cfg: config.JobConfig | None = None, clock: Clock | None = None) -> job.Job:
    cfg = cfg or config.JobConfig(home=Path("."), database=DATABASE)
    return job.Job(cfg, job.Deps(clock=clock or Clock(), now=lambda: NOW))


class FakeStore:
    """Upserts: new unless the key was stored before; cursors recorded."""

    def __init__(self, known=()):
        self.known = set(known)
        self.cursors: list[tuple] = []

    def exists(self, item):
        return item.key in self.known

    def upsert(self, item, run_id, now):
        state = "unchanged" if item.key in self.known else "new"
        self.known.add(item.key)
        return SimpleNamespace(item_id=item.key, state=state, kind="article", flagged=False)

    def set_cursor(self, source, key, until):
        self.cursors.append((source, key, until))

    def save_details(self, item_id, authors, sponsor, now, *, backfill=False):
        return True  # RESEARCH-LIBRARY-DETAILS: every store also saves authors and sponsor


def item(key: str):
    return SimpleNamespace(key=key, status="active", doi=None, pmid=None, kind="article",
                           authors=(), sponsor=None)  # fmt: skip


def test_the_new_papers_cap_cuts_the_window_and_keeps_its_cursor():
    run = make_job(config.JobConfig(home=Path("."), database=DATABASE, max_new_items_per_run=3))
    run.store = FakeStore(known={"k0"})  # type: ignore[assignment]

    def window(keys, until):
        def work():
            run._store_items("pubmed", [item(k) for k in keys])
            run._set_cursor("pubmed", "exam:x", until)

        return work

    assert run._pair("pubmed:exam:x", window(["k0", "k1", "k2"], 1)) is True
    assert run.store.cursors == [("pubmed", "exam:x", 1)] and not run.capped
    # Two new papers fit; the rest of the window is not stored, and its cursor stays.
    assert run._pair("pubmed:exam:x", window(["k3", "k4", "k5", "k0"], 2)) is True
    assert run._new_count == 3 and run.capped == {job.NEW_ITEMS_CAP}
    assert run.store.cursors == [("pubmed", "exam:x", 1)]
    assert run.counts["pubmed"]["skipped_new_cap"] == 2
    assert run.counts["pubmed"]["items_unchanged"] == 2  # known papers are still updated
    # The next window that brings new papers is skipped without a request; corrections are not.
    assert run._skip_window(new_items=True) is True
    assert run._skip_window(new_items=False) is False
    progress = run._run_progress()
    assert progress["capped"] == 1 and progress["new_items_cap"] == 3
    assert progress["windows_done"] == 1 and progress["sources_skipped_cap"] == 2
    assert progress["sources_failed"] == 0 and run.errors == []


def test_a_window_refused_by_the_download_budget_is_skipped_not_failed():
    run = make_job()

    def refused():
        raise FetchError("run-byte-cap")

    def broken():
        raise FetchError("http-500")

    assert run._pair("pubmed:exam:x", refused) is True  # the caller goes on to skip the rest
    assert run.capped == {"run-byte-cap"} and run.errors == []
    assert run._skip_window(new_items=False) is True  # even corrections: no request left
    assert run._pair("pubmed:exam:y", broken) is False
    run._pair("openalex:lookup", refused, window=False)  # enrichment: not a source window
    progress = run._run_progress()
    assert progress["sources_skipped_cap"] == 2 and progress["sources_failed"] == 1
    assert progress["windows_done"] == 1 and progress["capped"] == 1
    assert run.errors == ["pubmed:exam:y:http-500"]
    assert run._outcome() == "partial"  # because of the real failure only
    run.errors.clear()
    assert run._outcome() == "done"  # a cap alone is not a failure


def test_stage_times_and_per_document_rates():
    clock = Clock()
    run = make_job(clock=clock)
    run.counts["pubmed"]["items_new"] += 4
    with run._timed("sources"):
        clock.now += 10.0
        # Mid-stage, the live counters include the time so far.
        assert run._run_progress()["stage_seconds_sources"] == 10
    with run._timed("vectors"):
        clock.now += 3.0
        run.live["index_written"] = 12
    run.counts["index"]["chunks_written"] += 12
    run.live["index_written"] = 0
    with run._timed("summaries"):
        clock.now += 0.5
    progress = run._run_progress()
    assert progress["stage_seconds_sources"] == 10 and progress["stage_seconds_vectors"] == 3
    assert progress["stage_seconds_chunks"] == 0 and progress["stage_seconds_summaries"] == 0
    assert progress["ms_per_new_item"] == 2500  # 10 s over 4 new papers
    assert progress["ms_per_vector"] == 250  # 3 s over 12 chunks
    assert "ms_per_summary" not in progress  # none attempted: not measured, not zero
    assert progress["download_cap_bytes"] == 512 * 1024 * 1024
    assert all(type(value) is int and value >= 0 for value in progress.values())


def test_the_run_takes_its_caps_from_the_command_before_research_json():
    cfg = config.JobConfig(home=Path("."), database=DATABASE, max_new_items_per_run=10,
                           max_vectorise_per_run=20)  # fmt: skip
    run = make_job(cfg)
    seen = Counter()

    def stop(*_args, **_kwargs):
        seen["topics"] += 1
        raise job.JobError("topic-file-invalid", job.EXIT_CONFIG)

    run._topics = stop  # type: ignore[method-assign]
    run.run(max_new_items=2, max_vectorise=3)
    assert (run.max_new_items, run.max_vectorise) == (2, 3) and seen["topics"] == 1
    other = make_job(cfg)
    other._topics = stop  # type: ignore[method-assign]
    other.run()
    assert (other.max_new_items, other.max_vectorise) == (10, 20)


# --------------------------------------------------------------------------- enrichment (BATCH-2)


def test_the_enrichment_cap_is_a_setting_and_a_param():
    assert parse({}).max_enrich_per_run is None
    assert parse({"max_enrich_per_run": 300}).max_enrich_per_run == 300
    for bad in (0, 100_001, "5", True):
        with pytest.raises(config.ConfigError) as caught:
            parse({"max_enrich_per_run": bad})
        assert caught.value.code == "config-invalid:run.max_enrich_per_run"
    spec = SPECS["research.daily"]
    assert research_jobs.MAX_ENRICH == config.MAX_ENRICH_PER_RUN
    assert spec.params["max_enrich"].schema() == {"type": "int", "min": 1, "max": 100_000}
    with pytest.raises(jobs.ParamsError):
        jobs.validate_params(spec, {"max_enrich": 0})
    assert jobs.build_argv(spec, {"max_enrich": 9}, python="py")[-2:] == ["--max-enrich", "9"]
    args = research_daily.build_parser().parse_args(["run", "--max-enrich", "9"])
    assert args.max_enrich == 9
    with pytest.raises(SystemExit):
        research_daily.build_parser().parse_args(["run", "--max-enrich", "100001"])


def test_enrichment_limits_follow_the_caps():
    run = make_job()
    assert run._enrich_limit(20_000) == 20_000 and run.enrich_cap == 0  # no cap: built-in max
    run.max_new_items = 100
    run._new_count = 40
    assert run._enrich_limit(20_000) == 100  # new papers plus a backlog slice of 100
    run._new_count = 100
    assert run._enrich_limit(20_000) == 100
    run.max_new_items = 5_000
    run._new_count = 5_000
    assert run._enrich_limit(2_000) == 2_000  # never above the enricher's own maximum
    run.max_enrich = 30
    assert run._enrich_limit(20_000) == 30 and run.enrich_cap == 2_000


def test_selection_takes_new_papers_first_then_rotates_through_the_backlog():
    queue = list(range(1, 11))

    def backlog(limit, after):
        return [x for x in queue if after is None or x > after][:limit]

    run = make_job()
    assert run._select("europepmc", 4, [7], backlog) == [7, 1, 2, 3]
    assert run._enrich_next["europepmc"] == 3
    run.enrich_cursor = {"europepmc": 3}
    assert run._select("europepmc", 4, [], backlog) == [4, 5, 6, 7]
    run.enrich_cursor = {"europepmc": 8}
    # Past the end it wraps round to the start, never taking an item twice.
    assert run._select("europepmc", 5, [9], backlog) == [9, 10, 1, 2, 3]
    assert run._enrich_next["europepmc"] == 3
    run.enrich_cursor = {"europepmc": 3}
    assert run._select("europepmc", 2, [5, 6, 7], backlog) == [5, 6]  # new papers fill it
    assert run._enrich_next["europepmc"] == 3  # the backlog cursor stays
    assert run._select("openalex", 3, [], lambda limit, after: []) == []
    assert run._enrich_next["openalex"] is None  # empty queue: start again next time
    assert run._clean_cursors({"europepmc": "5", "openalex": "10.1/x", "ctgov": 7}) == {
        "openalex": "10.1/x"}  # fmt: skip


def test_enrichment_batches_report_progress_and_stop_at_the_download_budget():
    clock = Clock()
    seen: list[tuple[str, int, int]] = []
    run = job.Job(
        config.JobConfig(home=Path("."), database=DATABASE),
        job.Deps(clock=clock, now=lambda: NOW,
                 progress=lambda code, counts: seen.append(
                     (code, counts["enrich_done"], counts["enrich_total"]))),
    )  # fmt: skip
    run.enrich_total = 250
    handled: list[list[int]] = []

    def handle(batch):
        clock.now += 2.0  # slower than the report limit, so every batch reports
        handled.append(batch)
        if len(handled) == 2:
            raise FetchError("run-byte-cap")

    run._enrich_batches("europepmc:enrich", list(range(250)), 100, handle)
    assert [len(b) for b in handled] == [100, 100]
    assert run.enrich_done == 100 and run.capped == {"run-byte-cap"} and run.errors == []
    assert ("sources.enrich", 100, 250) in seen
    # A handler that says stop (OpenAlex's budget) ends that enricher after its batch.
    other = make_job()
    calls: list[int] = []
    other._enrich_batches("openalex:lookup", list(range(120)), 50,
                          lambda batch: calls.append(len(batch)) or False)  # fmt: skip
    assert calls == [50] and other.enrich_done == 50
