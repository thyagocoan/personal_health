"""RESEARCH-LIVE without a database: the daily run's live counters and their write rate, the
run row's live part, and `GET /v1/research/library` assembled from stubbed store reads.

The PostgreSQL and Qdrant halves (the SQL counts, the advisory lock, the Indexer callback and a
whole run's live rows) are in tests/integration/research/test_library_live.py.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.research import config, embedding, index, job, routes, run_progress, ui_store

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)
TITLE = "Synthetic paper title that must never appear"


# --------------------------------------------------------------------------- run_progress


def test_clean_counts_keeps_known_integer_keys_only():
    raw = {
        "fetched": 12, "new_items": 0, "vectors_upserted": 2**53 - 1,
        "failures": -1, "requests": 2.0, "chunks_written": True, "summaries_queue": "4",
        "title": 3, "spend_microusd": 2**53,
    }  # fmt: skip
    assert run_progress.clean_counts(raw) == {
        "fetched": 12, "new_items": 0, "vectors_upserted": 2**53 - 1
    }  # fmt: skip
    assert run_progress.clean_counts(None) is None
    assert run_progress.clean_counts(["fetched", 1]) is None
    assert run_progress.clean_counts({}) == {}


def test_every_progress_code_maps_to_a_stage_in_run_order():
    order = [run_progress.stage_of(code) for code in (
        "run.start", "sources.batch", "run.sources", "chunks.batch", "index.batch", "run.index",
        "summaries.item", "run.summaries", "intervals.item_batch", "run.done",
    )]  # fmt: skip
    assert order == ["sources", "sources", "chunks", "chunks", "vectors", "summaries",
                     "summaries", "intervals", "intervals", "finishing"]  # fmt: skip
    assert all(stage in run_progress.STAGES for stage in order)
    assert run_progress.stage_of("resummarise.done") is None
    assert run_progress.clean_stage("vectors") == "vectors"
    assert run_progress.clean_stage("<script>") is None


def test_the_job_keys_are_the_shared_keys():
    assert job.RUN_PROGRESS_KEYS == run_progress.RUN_PROGRESS_KEYS
    assert len(set(job.RUN_PROGRESS_KEYS)) == len(job.RUN_PROGRESS_KEYS)
    assert set(job.BATCH_PROGRESS_CODES) == set(run_progress.BATCH_PROGRESS_CODES)


# --------------------------------------------------------------------------- the job's counters


class FakeStore:
    def __init__(self, fail: bool = False):
        self.saved: list[tuple[int, dict]] = []
        self.fail = fail

    def save_run_progress(self, run_id, live):
        if self.fail:
            raise RuntimeError(TITLE)
        self.saved.append((run_id, json.loads(json.dumps(live))))


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make_job(clock: Clock | None = None, store: FakeStore | None = None, hook=None) -> job.Job:
    cfg = config.JobConfig(home=Path("."), database=config.Database(
        "postgres", 5432, "phi_research", "phi_research_job", Path("pw")))  # fmt: skip
    deps = job.Deps(progress=hook, clock=clock or Clock(), now=lambda: NOW)
    run = job.Job(cfg, deps)
    run.store = store  # type: ignore[assignment]
    return run


def test_run_progress_derives_every_stage_counter_without_adding_report_sections():
    run = make_job()
    run.counts["pubmed"]["items_new"] += 3
    run.counts["pubmed"]["items_changed"] += 2
    run.counts["ctgov"]["items_unchanged"] += 4
    run.counts["biorxiv"]["items_tagged"] += 1
    run.counts["chunks"]["chunks"] += 9
    run.counts["index"]["chunks_written"] += 5
    run.counts["summaries"]["passed"] += 2
    run.counts["summaries"]["rejected"] += 1
    run.live.update(retractions_flagged=1, vectors_queue=14, index_written=3,
                    summaries_queue=6, summaries_skipped_no_key=0)  # fmt: skip
    run.ok_pairs, run.network_failures = 7, 1
    run._error("pubmed:exam_x:timeout")
    sections = set(run.counts)
    values = run._run_progress()
    assert set(values) == set(job.RUN_PROGRESS_KEYS)
    assert all(type(value) is int and value >= 0 for value in values.values())
    assert values["fetched"] == 10 and values["new_items"] == 3 and values["changed_items"] == 2
    assert values["known_items"] == 5 and values["retractions_flagged"] == 1
    assert values["chunks_written"] == 9
    # Vectors of the index run in progress are added to the ones already reported.
    assert values["vectors_upserted"] == 8 and values["chunks_indexed"] == 8
    assert values["vectors_queue"] == 14 and values["summaries_queue"] == 6
    assert values["summaries_written"] == 2 and values["summaries_rejected"] == 1
    assert values["sources_ok"] == 7 and values["sources_failed"] == 1
    assert values["failures"] == 1
    assert set(run.counts) == sections  # reading progress adds no report sections


def test_requests_are_read_live_from_the_egress_client_while_the_sources_run():
    run = make_job()
    run._egress = SimpleNamespace(
        counters=lambda: {
            "eutils.ncbi.nlm.nih.gov": {"requests": 4},
            "api.crossref.org": {"requests": 2},
        },
        bytes_in=4096,
    )
    assert run._run_progress()["requests"] == 6
    assert run._run_progress()["download_bytes"] == 4096
    run.counts["requests"]["eutils.ncbi.nlm.nih.gov"] += 4  # copied into the report after
    assert run._run_progress()["requests"] == 4


def test_batch_reports_are_written_at_most_once_a_second_and_steps_always():
    clock, store, seen = Clock(), FakeStore(), []
    run = make_job(clock, store, hook=lambda code, counts: seen.append(code))
    run.run_id = 41
    run._progress("run.start", run._run_progress())
    for _ in range(5):
        clock.now += 0.2
        run._progress("sources.batch", run._run_progress())
    clock.now += 0.2  # 1.2 s after the last write
    run._progress("sources.batch", run._run_progress())
    run._progress("run.sources", run._run_progress())  # a step code is never dropped
    run._progress("chunks.batch", run._run_progress())  # dropped: right after the step
    assert seen == ["run.start", "sources.batch", "run.sources"]
    assert [live["stage"] for _, live in store.saved] == ["sources", "sources", "chunks"]
    run_id, live = store.saved[-1]
    assert run_id == 41 and set(live) == {"stage", "updated_at", "counts"}
    assert live["updated_at"] == NOW.isoformat()
    rates = {"ms_per_new_item", "ms_per_vector", "ms_per_summary"}
    assert set(live["counts"]) == set(job.RUN_PROGRESS_KEYS) - rates  # nothing done: no rate
    assert run.notices == []


def test_live_rows_need_an_open_run_and_a_failing_write_never_stops_the_job():
    store = FakeStore()
    run = make_job(store=store)
    run._progress("summaries.item", run._run_progress())  # resummarise: no run row
    run._progress("resummarise.done", run._run_progress())
    assert store.saved == []
    failing = make_job(store=FakeStore(fail=True))
    failing.run_id = 3
    failing._progress("run.start", failing._run_progress())
    assert failing.notices == ["live progress record failed"]
    assert TITLE not in json.dumps(failing.notices)


def test_summaries_skipped_for_a_missing_key_count_the_queue():
    for reason, expected in (("key-missing", 7), ("job-key-unreadable", 7),
                             ("ai-disabled", 0), ("daily-cap", 0)):  # fmt: skip
        run = make_job()
        run.store = SimpleNamespace(queue_length=lambda **_: 7)  # type: ignore[assignment]
        run._summarise(job._Ai(paused=reason))
        assert run._run_progress()["summaries_skipped_no_key"] == expected, reason


# --------------------------------------------------------------------------- embedding


def test_model_files_present_checks_sizes_only(tmp_path):
    pinned = (
        embedding.PinnedFile("a.bin", 3, "0" * 64),
        embedding.PinnedFile("b.txt", 2, "1" * 64),
    )
    assert embedding.model_files_present(tmp_path / "missing", pinned) is False
    (tmp_path / "a.bin").write_bytes(b"abc")
    assert embedding.model_files_present(tmp_path, pinned) is False
    (tmp_path / "b.txt").write_bytes(b"xyz")  # wrong size
    assert embedding.model_files_present(tmp_path, pinned) is False
    (tmp_path / "b.txt").write_bytes(b"xy")
    assert embedding.model_files_present(tmp_path, pinned) is True  # digests are not read


# --------------------------------------------------------------------------- Qdrant count


class FakeQdrant:
    def __init__(self, answer):
        self.answer = answer
        self.calls: list[tuple] = []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_count_points_reads_the_alias_exactly():
    client = FakeQdrant({"count": 42})
    assert index.count_points(client) == 42  # type: ignore[arg-type]
    assert client.calls == [("POST", "/collections/public_literature/points/count",
                             {"exact": True})]  # fmt: skip
    assert index.count_points(FakeQdrant(index.QdrantError("not-found", 404))) is None
    for bad in ({"count": -1}, {"count": "3"}, {"count": True}, []):
        with pytest.raises(index.QdrantError):
            index.count_points(FakeQdrant(bad))  # type: ignore[arg-type]
    with pytest.raises(index.QdrantError):
        index.count_points(FakeQdrant({"count": 1}), "private_owner")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- the route


def ui_document(**overrides) -> dict:
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1", "port": 55432, "database": "phi_test_research",
            "role": "phi_research_ui", "password_file": "secrets/research-ui-password",
        },
    }  # fmt: skip
    document.update(overrides)
    return document


def profile_with(tmp_path: Path, document: dict) -> Path:
    profile = tmp_path / "profile"
    (profile / "storage" / "secrets").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "secrets" / "research-ui-password").write_text("pw", encoding="ascii")
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return profile


class Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


TOTALS = {
    "items": {"total": 5, "article": 3, "preprint": 1, "trial": 1, "searchable": 4,
              "hidden": 1, "retracted": 0},
    "chunks": {"total": 9, "vectorised": 7, "waiting": 2},
    "summaries": {"written": 2, "waiting": 3},
    "used": {"days": 30, "papers_30d": 2, "papers_total": 4, "answers_30d": 1,
             "counted": ["ask_ai", "chat"], "not_counted": ["askme"]},
}  # fmt: skip
RUNNING = {
    "state": "running", "started_at": (NOW - timedelta(minutes=3)).isoformat(),
    "finished_at": None, "updated_at": NOW.isoformat(), "elapsed_seconds": 180,
    "stage": "vectors", "counts": {"fetched": 12, "vectors_upserted": 0},
}  # fmt: skip


@pytest.fixture
def library(tmp_path, monkeypatch):
    calls = Counter()

    def totals(conn, *, now):
        calls["totals"] += 1
        return json.loads(json.dumps(TOTALS))

    def runs(conn, *, now):
        calls["runs"] += 1
        return {"current_run": dict(RUNNING), "last_run": None}

    monkeypatch.setattr(ui_store, "library_totals", totals)
    monkeypatch.setattr(ui_store, "library_runs", runs)
    clock = Clock()

    def build(document: dict | None = None, qdrant=None, ready=True):
        runtime = routes.ResearchRuntime(
            profile_with(tmp_path, document or ui_document()),
            connect=Conn, qdrant=qdrant, now=lambda: NOW, clock=clock,
        )  # fmt: skip
        if ready:
            runtime.ready = runtime.enabled_config  # no identity check without a database
        app = FastAPI()
        app.include_router(routes.create_research_router(
            runtime.profile, owner_check=lambda: None, runtime=runtime))  # fmt: skip
        return TestClient(app)

    return SimpleNamespace(build=build, calls=calls, clock=clock, tmp_path=tmp_path)


def test_the_library_status_has_the_documented_shape_and_no_text(library):
    with library.build(qdrant=FakeQdrant({"count": 7})) as client:
        response = client.get("/v1/research/library")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"enabled", "generated_at", "totals_at", "items", "chunks", "summaries",
                         "used", "qdrant", "search", "current_run", "last_run"}  # fmt: skip
    assert body["enabled"] is True and body["generated_at"] == NOW.isoformat()
    assert body["qdrant"] == {"state": "ok", "collection": "public_literature", "points": 7}
    # No research_home in the file: the model is not set up, so search would be sparse only.
    assert body["search"] == {"mode": "sparse_only", "model": "not_configured"}
    assert body["current_run"]["stage"] == "vectors" and body["last_run"] is None
    assert TITLE not in response.text


@pytest.mark.parametrize(
    ("qdrant", "state", "mode"),
    [(None, "not_configured", "full_text"),
     (FakeQdrant(index.QdrantError("not-found", 404)), "no_collection", "full_text"),
     (FakeQdrant(index.QdrantError("unreachable")), "unavailable", "full_text"),
     (FakeQdrant(index.QdrantError("forbidden", 403)), "unavailable", "full_text")],
)  # fmt: skip
def test_an_index_that_cannot_count_is_null_with_a_code(library, qdrant, state, mode):
    with library.build(qdrant=qdrant) as client:
        body = client.get("/v1/research/library").json()
    assert body["qdrant"]["state"] == state and body["qdrant"]["points"] is None
    assert body["search"]["mode"] == mode
    assert body["items"]["total"] == 5  # PostgreSQL still answers


def test_a_present_model_with_a_working_index_is_hybrid(library, monkeypatch):
    home = library.tmp_path / "research-home"
    home.mkdir()
    monkeypatch.setattr(embedding, "model_files_present", lambda directory: True)
    with library.build(ui_document(research_home=str(home)), qdrant=FakeQdrant({"count": 0})) as c:
        body = c.get("/v1/research/library").json()
    assert body["search"] == {"mode": "hybrid", "model": "present"}
    assert body["qdrant"]["points"] == 0  # zero is a count, not unknown
    monkeypatch.setattr(embedding, "model_files_present", lambda directory: False)
    library.clock.now += routes.LIBRARY_TOTALS_SECONDS
    with library.build(ui_document(research_home=str(home)), qdrant=FakeQdrant({"count": 0})) as c:
        assert c.get("/v1/research/library").json()["search"]["model"] == "missing"


def test_totals_are_reused_for_a_while_but_the_run_is_read_every_time(library):
    qdrant = FakeQdrant({"count": 7})
    with library.build(qdrant=qdrant) as client:
        for _ in range(3):
            library.clock.now += 4
            assert client.get("/v1/research/library").status_code == 200
        assert library.calls == {"totals": 1, "runs": 3} and len(qdrant.calls) == 1
        library.clock.now += routes.LIBRARY_TOTALS_SECONDS
        client.get("/v1/research/library")
        assert library.calls == {"totals": 2, "runs": 4} and len(qdrant.calls) == 2


def test_the_refresh_header_reads_the_totals_now_and_polls_do_not(library):
    qdrant = FakeQdrant({"count": 7})
    refresh = {routes.LIBRARY_REFRESH_HEADER: "1"}
    with library.build(qdrant=qdrant) as client:
        client.get("/v1/research/library")
        client.get("/v1/research/library", headers=refresh)
        assert library.calls == {"totals": 2, "runs": 2} and len(qdrant.calls) == 2
        client.get("/v1/research/library")  # a poll reuses the button's fresh copy
        client.get("/v1/research/library", headers={routes.LIBRARY_REFRESH_HEADER: "yes"})
        assert library.calls == {"totals": 2, "runs": 4} and len(qdrant.calls) == 2


def test_the_library_route_takes_no_query_and_is_off_when_research_is_off(library):
    with library.build() as client:
        assert client.get("/v1/research/library?item=1").status_code == 422
        assert client.get("/v1/research/library?q=iron").json() == {
            "detail": "Invalid research request", "research": "invalid_request",
            "code": "query-unknown-key"}  # fmt: skip
    with library.build(ui_document(enabled=False), ready=False) as client:
        assert client.get("/v1/research/library").json() == {"enabled": False}
    assert library.calls["runs"] == 0
