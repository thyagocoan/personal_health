"""Progress and log validators and the reporter (CONTAINER_PLATFORM.md 4.6; CONT-04).

Counts only, by construction: strings other than codes, floats, booleans, nested objects,
unknown keys, negative numbers and numbers from 2^53 are refused before anything is written.
The reporter writes progress at most every 2 s, caps a run's log at 2,000 lines with a final
``log.dropped`` line, and never raises a database failure into the job. A fake connection
records the statements; no database here. All data is synthetic.
"""

from __future__ import annotations

import pytest

from api.platform import ops_store, progress
from api.platform.progress import Reporter, ReportError

KEYS = ("requests", "fetched", "spend_microusd")


class FakeConn:
    def __init__(self, fail: bool = False):
        self.statements: list[tuple[str, tuple]] = []
        self.fail = fail
        self.closed = False

    def execute(self, statement, params):
        if self.fail:
            import psycopg

            raise psycopg.OperationalError("synthetic outage")
        self.statements.append((statement, params))

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def reporter(conn=None, clock=None, **kwargs) -> tuple[Reporter, FakeConn, Clock]:
    conn = conn or FakeConn()
    clock = clock or Clock()
    return Reporter(7, KEYS, lambda: conn, clock=clock, **kwargs), conn, clock


def progress_docs(conn: FakeConn) -> list[dict]:
    return [params[0].obj for statement, params in conn.statements if "job_run" in statement]


def log_rows(conn: FakeConn) -> list[tuple]:
    return [(p[1], p[2], p[3], p[4].obj) for s, p in conn.statements if "job_log" in s]


# --------------------------------------------------------------------------- validators


@pytest.mark.parametrize("counts", [
    {"requests": "12"},
    {"requests": 1.5},
    {"requests": 2.0},
    {"requests": True},
    {"requests": None},
    {"requests": {"nested": 1}},
    {"requests": [1]},
    {"requests": -1},
    {"requests": 2**53},
    {"title": 1},
    {"Requests": 1},
    {1: 1},
])
def test_counts_reject_anything_but_allowed_integer_keys(counts):
    with pytest.raises(ReportError):
        progress.check_counts(counts, KEYS)


def test_counts_accept_integers_in_range():
    assert progress.check_counts({"requests": 0, "fetched": 2**53 - 1}, KEYS) == {
        "requests": 0, "fetched": 2**53 - 1}
    assert progress.check_counts(None, KEYS) == {}


@pytest.mark.parametrize("document", [
    {"phase": "Fetching PubMed"},
    {"phase": "fetch done"},
    {"phase": 3},
    {"step": 4, "steps": 3},
    {"step": 1.0},
    {"title": "x"},
    {"counts": {"requests": "x"}},
    {"counts": []},
])
def test_progress_documents_reject_text_and_bad_shapes(document):
    with pytest.raises(ReportError):
        progress.check_progress(document, KEYS)


def test_report_error_never_echoes_the_value():
    with pytest.raises(ReportError) as caught:
        progress.check_counts({"requests": "Synthetic Person Name"}, KEYS)
    assert "Synthetic" not in str(caught.value)


def test_too_many_keys_and_too_large_documents_are_refused():
    many = [f"k{i}" for i in range(70)]
    with pytest.raises(ReportError):
        progress.check_counts({k: 1 for k in many}, many)
    long_keys = [f"k{i:02d}" + "x" * 61 for i in range(60)]
    with pytest.raises(ReportError) as caught:
        progress.check_progress({"counts": {k: 2**52 for k in long_keys}}, long_keys)
    assert caught.value.code == "document_too_large"


# --------------------------------------------------------------------------- reporter


def test_progress_merges_and_writes_at_most_every_two_seconds():
    rep, conn, clock = reporter()
    rep.progress(phase="fetch.pubmed", step=0, steps=3, counts={"requests": 1})
    clock.now = 1.0
    rep.progress(counts={"fetched": 5})  # pending
    assert len(progress_docs(conn)) == 1
    clock.now = 2.5
    rep.progress(step=1, counts={"requests": 2})
    docs = progress_docs(conn)
    assert docs == [
        {"phase": "fetch.pubmed", "step": 0, "steps": 3, "counts": {"requests": 1}},
        {"phase": "fetch.pubmed", "step": 1, "steps": 3, "counts": {"requests": 2, "fetched": 5}},
    ]
    clock.now = 3.0
    rep.progress(step=2)
    rep.close()  # flushes the pending update
    assert progress_docs(conn)[-1]["step"] == 2
    assert conn.closed


def test_progress_rejects_before_writing():
    rep, conn, _ = reporter()
    with pytest.raises(ReportError):
        rep.progress(counts={"title": 1})
    with pytest.raises(ReportError):
        rep.progress(phase="Synthetic Title")
    assert conn.statements == []


def test_log_lines_are_codes_and_counts():
    rep, conn, _ = reporter()
    rep.log("source.done", {"fetched": 42})
    rep.log("source.failed", level="warn")
    assert log_rows(conn) == [(1, "info", "source.done", {"fetched": 42}),
                              (2, "warn", "source.failed", {})]
    for code in ("Source done", "source done", "", "x" * 65):
        with pytest.raises(ReportError):
            rep.log(code)
    with pytest.raises(ReportError):
        rep.log("source.done", level="debug")
    with pytest.raises(ReportError):
        rep.log("source.done", {"fetched": 1.5})


def test_log_keeps_2000_lines_and_counts_the_rest():
    rep, conn, _ = reporter()
    for _ in range(2005):
        rep.log("item.done", {"fetched": 1})
    rep.close()
    rows = log_rows(conn)
    assert len(rows) == 2000
    assert [r[0] for r in rows] == list(range(1, 2001))
    assert rows[-1] == (2000, "warn", "log.dropped", {"dropped": 6})


def test_database_failures_are_counted_not_raised():
    rep, _conn, _ = reporter(conn=FakeConn(fail=True))
    rep.progress(phase="fetch", counts={"requests": 1})
    rep.log("source.done")
    rep.close()
    assert rep.failures == 2  # the progress write and the log line; nothing was pending


def test_from_env_outside_a_worker_is_none_and_inside_reads_the_run():
    assert Reporter.from_env({}) is None
    env = {progress.ENV_RUN_ID: "12", progress.ENV_COUNTER_KEYS: "items,dropped"}
    rep = Reporter.from_env(env, connect=lambda: FakeConn())
    assert rep.run_id == 12 and rep.allowed == {"items", "dropped"}
    with pytest.raises(ValueError):
        Reporter.from_env({progress.ENV_RUN_ID: "12; DROP"}, connect=lambda: FakeConn())


def test_from_env_builds_the_ops_connection_from_the_worker_variables(tmp_path):
    target = ops_store.OpsTarget("127.0.0.1", 5999, "phi_test_unit", "phi_ops_health",
                                 tmp_path / "pw")
    env = {progress.ENV_RUN_ID: "3", progress.ENV_COUNTER_KEYS: "ticks", **target.to_env()}
    rep = Reporter.from_env(env)
    assert rep is not None and rep.run_id == 3
    for bad in ({**env, ops_store.ENV_DATABASE: "phi_local"},
                {**env, ops_store.ENV_ROLE: "phi_app"},
                {**env, ops_store.ENV_PORT: "5432x"}):
        with pytest.raises(ValueError):
            Reporter.from_env(bad)


def test_l4_an_unreadable_password_file_is_a_lost_write_not_a_crash(tmp_path):
    # Review L4: ops_store.connect raises OpsStoreError("password_unreadable") before psycopg
    # is involved; the reporter counts it like any other failed write.
    env = {
        progress.ENV_RUN_ID: "12",
        progress.ENV_COUNTER_KEYS: "requests",
        **ops_store.OpsTarget(
            "127.0.0.1", 5432, "phi_test_unit", "phi_ops_research", tmp_path / "missing"
        ).to_env(),
    }
    reporter = Reporter.from_env(env)
    reporter.log("synthetic.step", {"requests": 1})
    reporter.progress(phase="fetch", counts={"requests": 2}, force=True)
    reporter.close()
    assert reporter.failures == 2 and reporter.closed  # one log line, one progress write
