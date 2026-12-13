"""ASKME-09 wiring hooks: the consent version in the status, the page files, the single-process
guard's re-check, the one stop and resume path, the latch binding at start-up, the lifecycle
(index thread, process lock, recovery, ledger, periodic price refresh) and the price refresh.

Synthetic data only; fakes for every store, connection and transport, so nothing leaves the
process and no database is needed.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager

import pytest
import test_askme_routes as tr
import test_turn as tt

from api.askme import routes, settings, texts
from api.localdb.contracts import LocalStorageUnavailable
from api.research import share_switch

# --------------------------------------------------------------------------- status and pages


def test_status_carries_the_consent_version_of_this_build(tmp_path):
    body = tr.make_client(tmp_path).get("/v1/askme/status").json()
    assert body["consent_version"] == texts.GLOBAL_CONSENT_VERSION


@pytest.mark.parametrize("store", ["rig", None])
def test_the_page_files_are_served_in_every_storage_state(tmp_path, store):
    client = tr.make_client(tmp_path, store=store)
    for path, (name, media) in routes.PAGES.items():
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["content-type"].startswith(media)
        assert response.content == (routes.PAGE_DIRECTORY / name).read_bytes()
    assert set(routes.PAGES) == {"/askme", "/askme.js", "/askme.css"}
    if store is None:
        assert client.get("/v1/askme/status").json() == {"askme": "askme_requires_postgresql"}


# --------------------------------------------------------------------------- process guard (L3)


class LockConnection:
    """A held session: `pg_try_advisory_lock` answers `taken`; the `pg_locks` check answers
    `held`, or raises when the session dropped."""

    def __init__(self, taken=True):
        self.taken = taken
        self.held = True
        self.dropped = False
        self.closed = False
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if self.dropped:
            raise OSError("synthetic: the server closed the connection")
        value = self.taken if "pg_try_advisory_lock" in sql else self.held
        return type("Row", (), {"fetchone": staticmethod(lambda: (value,))})()

    def close(self):
        self.closed = True


class Sessions:
    def __init__(self, *connections):
        self.connections = list(connections)
        self.made: list[LockConnection] = []

    def __call__(self):
        connection = self.connections.pop(0)
        self.made.append(connection)
        return connection


def test_a_dropped_session_is_detected_and_the_lock_taken_again():
    clock = tt.Clock()
    first, second = LockConnection(), LockConnection()
    guard = settings.ProcessGuard(Sessions(first, second), environ={}, recheck_seconds=5,
                                  clock=clock)  # fmt: skip
    assert guard.acquire() and guard.held
    clock.now += 1
    assert guard.acquire() and len(first.sql) == 1  # within the re-check interval: no query
    first.dropped = True
    clock.now += 5
    assert guard.acquire() is True  # lost, dropped and taken again on a new session
    assert first.closed and guard.lost == 1 and guard.held
    assert "pg_locks" in first.sql[1] and "pg_try_advisory_lock" in second.sql[0]


def test_a_lost_lock_taken_by_another_process_refuses_until_it_is_free():
    clock = tt.Clock()
    first, refused, third = LockConnection(), LockConnection(taken=False), LockConnection()
    guard = settings.ProcessGuard(Sessions(first, refused, third), environ={}, recheck_seconds=0,
                                  clock=clock)  # fmt: skip
    assert guard.acquire()
    first.held = False  # the lock is no longer this session's
    assert guard.acquire() is False and guard.reason == "multi_process"
    assert refused.closed and not guard.held
    assert guard.acquire() is True and guard.reason is None


def test_the_routes_answer_multi_process_while_a_lost_lock_is_held_elsewhere(tmp_path):
    first, refused = LockConnection(), LockConnection(taken=False)
    guard = settings.ProcessGuard(Sessions(first, refused), environ={}, recheck_seconds=0)
    client = tr.make_client(tmp_path, process=guard)
    assert client.get("/v1/askme/switches").status_code == 200
    first.dropped = True
    response = client.get("/v1/askme/switches")
    assert response.status_code == 503 and response.json() == {"askme": "askme_multi_process"}


def test_after_release_the_guard_refuses():
    connection = LockConnection()
    guard = settings.ProcessGuard(Sessions(connection, LockConnection()), environ={})
    assert guard.acquire()
    guard.release()
    assert connection.closed and "pg_advisory_unlock" in connection.sql[-1]
    assert guard.acquire() is False and guard.reason == "storage"


def test_pool_session_borrows_one_connection_and_gives_it_back():
    events: list[str] = []
    inner = LockConnection()

    class Pool:
        @contextmanager
        def connection(self):
            events.append("borrow")
            yield inner
            events.append("return")

    session = settings.pool_session(Pool())()
    assert session.execute("SELECT pg_try_advisory_lock(%s)", (1,)).fetchone() == (True,)
    session.close()
    session.close()
    assert events == ["borrow", "return"]


# --------------------------------------------------------------------------- stop and resume


def test_stop_and_resume_share_one_path_and_keep_latch_and_store_together():
    store = tt.FakeStore()
    latch = share_switch.StopLatch()
    assert settings.stop_sharing(latch, store) is True
    assert latch.stopped and store.sharing["stopped"] is True and latch.persistent
    state = settings.resume_sharing(latch, store)
    assert state["stopped"] is False and not latch.stopped and store.sharing["stopped"] is False
    assert [kind for kind, _ in store.consents] == ["sharing_stopped", "sharing_resumed"]


def test_a_failed_resume_leaves_both_stopped():
    store = tt.FakeStore()
    latch = share_switch.StopLatch()
    settings.stop_sharing(latch, store)
    store.sharing_fails = True
    with pytest.raises(Exception):  # noqa: B017 - the store's own error
        settings.resume_sharing(latch, store)
    assert latch.stopped


def test_an_unsaved_stop_holds_in_memory():
    store = tt.FakeStore()
    store.sharing_fails = True
    latch = share_switch.StopLatch()
    assert settings.stop_sharing(latch, store) is False and latch.stopped


def test_a_stop_recorded_elsewhere_is_loaded_into_the_latch():
    store = tt.FakeStore()
    latch = share_switch.StopLatch()
    gate = settings.SharingGate(latch, store)
    assert gate.stopped() is False
    store.sharing["stopped"] = True  # the System page or another process
    assert gate.stopped() is True and latch.stopped
    store.sharing_fails = True  # an unreadable row refuses but is never loaded as a stop
    fresh = share_switch.StopLatch()
    assert settings.SharingGate(fresh, store).stopped() is True and not fresh.stopped


def test_resume_without_a_store_is_refused():
    with pytest.raises(share_switch.LatchNotPersisted):
        settings.resume_sharing(share_switch.StopLatch(), None)


# --------------------------------------------------------------------------- start-up binding


class StartingStore(tt.FakeStore):
    """`sharing_state` raises `LocalStorageUnavailable` until `ready` is set."""

    def __init__(self):
        super().__init__()
        self.ready = False
        self.reads = 0
        self.recovered = 0

    def sharing_state(self):
        self.reads += 1
        if not self.ready:
            raise LocalStorageUnavailable("starting")
        return super().sharing_state()

    def recover_pending(self):
        self.recovered += 1
        return 0


def test_a_database_that_is_starting_is_not_loaded_as_a_stop():
    store = StartingStore()
    latch = share_switch.StopLatch()
    assert settings.bind_latch(latch, store, wait_for_database=True) is None
    assert not latch.stopped and latch.persistent
    # Without the flag (ASKME-08 behaviour) any failure loads as stopped.
    assert settings.bind_latch(share_switch.StopLatch(), store) is True


def test_the_lifecycle_binds_when_the_database_answers_then_starts_everything():
    store = StartingStore()
    store.sharing["stopped"] = True  # a stop saved before the restart
    latch = share_switch.StopLatch()
    connection = LockConnection()
    process = settings.ProcessGuard(Sessions(connection), environ={})
    events: list[str] = []
    refreshed = threading.Event()

    class Thread:
        def start(self):
            events.append("index.start")

        def stop(self, timeout):
            events.append("index.stop")
            return True

    class Ledger:
        def ensure(self):
            events.append("ledger.ensure")

    def refresh():
        events.append("prices")
        refreshed.set()

    life = settings.AskMeLifecycle(latch=latch, store=store, process=process,
                                   index_thread=Thread(), ledger=Ledger(),
                                   refresh_prices=refresh, retry_seconds=(0.01,),
                                   price_seconds=60)  # fmt: skip
    life.start()
    assert latch.persistent and events == ["index.start"]
    tt_wait(lambda: store.reads >= 2)
    assert not life.ready.is_set() and life.loaded is None
    store.ready = True
    assert life.ready.wait(5) and refreshed.wait(5)
    assert life.loaded is True and latch.stopped  # the persisted stop holds
    assert process.held and store.recovered == 1 and "ledger.ensure" in events
    life.stop(timeout=5)
    assert events[-1] == "index.stop" and connection.closed and not process.held


def test_a_lifecycle_stopped_before_the_database_answers_ends_cleanly():
    store = StartingStore()
    process = settings.ProcessGuard(Sessions(LockConnection()), environ={})
    life = settings.AskMeLifecycle(latch=share_switch.StopLatch(), store=store, process=process,
                                   retry_seconds=(0.01,))  # fmt: skip
    life.start()
    tt_wait(lambda: store.reads >= 1)
    life.stop(timeout=5)
    assert not life.ready.is_set() and store.recovered == 0 and not process.held


def tt_wait(predicate, seconds=5.0):
    import time

    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


# --------------------------------------------------------------------------- prices


def test_price_refresh_never_raises_and_rebuilds_for_a_new_model():
    calls: list[str] = []

    def transport(request):
        calls.append(request.path)
        raise OSError("synthetic: no network in tests")

    prices = routes.AskMePrices(transport, clock=lambda: 0.0, sleep=lambda s: None)
    assert prices.refresh(lambda: tt.MODEL) is False
    assert prices.refresh(lambda: (_ for _ in ()).throw(RuntimeError("no config"))) is False
    assert calls  # the keyless lists were asked for through the injected transport


# --------------------------------------------------------------------------- ASKME-13-FIX


def test_the_dashboard_pool_has_room_for_the_turns_in_flight():
    # M4: each turn in flight holds one pooled connection for its turn lock, plus one spare;
    # the process lock is on a dedicated connection outside the pool.
    from api.askme import turn
    from api.localdb import pool

    assert pool.DASHBOARD_SIZE[1] >= pool.DASHBOARD_ROUTES + 1 + turn.MAX_IN_FLIGHT
    assert pool.ASKME_HEADROOM == 1 + turn.MAX_IN_FLIGHT


def test_a_concurrent_caps_write_cannot_put_back_an_old_askme_section(tmp_path, monkeypatch):
    # L5: the spend-caps writer reads research-ui.json, then the switch writer runs; with one
    # shared lock the switch write waits, re-reads, and both changes survive.
    from api.platform import system_routes

    profile = tr.make_profile(tmp_path, enabled=False, owner_data_enabled=False, revision=1)
    path = profile / "storage" / "research-ui.json"
    switches = settings.SwitchFile(profile, checkout=tmp_path / "checkout", environ={})
    read_done, go = threading.Event(), threading.Event()
    original = type(path).read_bytes

    def slow_read(self):
        data = original(self)
        if self == path and threading.current_thread().name == "caps":
            read_done.set()
            assert go.wait(10)
        return data

    monkeypatch.setattr(type(path), "read_bytes", slow_read)
    caps = {"daily_usd": "2.00", "monthly_usd": "20.00", "ask_daily_usd": "1.00"}
    errors: list[BaseException] = []

    def run(target):
        try:
            target()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    caps_thread = threading.Thread(
        target=run, args=(lambda: system_routes._rewrite_config(path, caps),), name="caps"
    )
    caps_thread.start()
    assert read_done.wait(10)
    switch_thread = threading.Thread(
        target=run, args=(lambda: switches.write({"enabled": True}, 1),), name="switch"
    )
    switch_thread.start()
    switch_thread.join(0.3)
    assert switch_thread.is_alive()  # waits for the caps writer's lock
    go.set()
    caps_thread.join(10)
    switch_thread.join(10)
    assert errors == []
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["askme"]["enabled"] is True and final["askme"]["revision"] == 2
    assert final["ai"]["daily_usd"] == "2.00"


def test_the_runtime_relevance_is_the_local_e5_cosine():
    import numpy as np

    from api.research import embedding

    def vector(*head):
        row = np.zeros(embedding.DIMENSION)
        row[: len(head)] = head
        return row

    class Model:
        def embed_queries(self, texts):
            return np.array([vector(1.0)])

        def embed_passages(self, texts):
            rows = [vector(1.0), vector(0.0, 1.0), vector(3.0, 4.0)]
            return np.array(rows[: len(texts)])

    class Runtime:
        def __init__(self, model):
            self.model = model

        def embedder(self):
            if self.model is None:
                raise RuntimeError("synthetic: no model")
            return self.model

    research = routes.RuntimeResearch(Runtime(Model()))
    scores = research.relevance("q", ["a", "b", "c"])
    assert scores == pytest.approx([1.0, 0.0, 0.6])
    assert routes.RuntimeResearch(Runtime(None)).relevance("q", ["a"]) is None


def test_a_failed_switch_read_is_retried_and_never_cached(tmp_path, monkeypatch):
    # D3: a transient read failure (a Windows sharing violation) is tried again, and a read
    # that still fails is not kept under the file's stamp.
    monkeypatch.setattr(settings, "TRANSIENT_RETRY_SECONDS", (0.0, 0.0))
    profile = tr.make_profile(tmp_path, enabled=True, owner_data_enabled=True, revision=4)
    switches = settings.SwitchFile(profile, checkout=tmp_path / "checkout", environ={})
    original = settings.SwitchFile._load
    failures = {"left": 1}

    def flaky(self):
        if failures["left"]:
            failures["left"] -= 1
            raise PermissionError("synthetic: the file is open elsewhere")
        return original(self)

    monkeypatch.setattr(settings.SwitchFile, "_load", flaky)
    assert switches.read().readable is True  # one failure, then the retry reads it
    switches._stamp = None
    failures["left"] = 10
    assert switches.read() == settings.OFF  # still failing after the retries: off ...
    failures["left"] = 0
    assert switches.read().revision == 4  # ... and the next read reads the file again


def test_the_switch_file_replace_is_retried_on_a_sharing_violation(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TRANSIENT_RETRY_SECONDS", (0.0, 0.0, 0.0))
    profile = tr.make_profile(tmp_path, enabled=False, owner_data_enabled=False, revision=1)
    switches = settings.SwitchFile(profile, checkout=tmp_path / "checkout", environ={})
    real = settings.os.replace
    calls = []

    def busy(source, target):
        calls.append(target)
        if len(calls) < 3:
            raise PermissionError("synthetic: the file is open elsewhere")
        return real(source, target)

    monkeypatch.setattr(settings.os, "replace", busy)
    written = switches.write({"enabled": True}, 1)
    assert written.enabled is True and written.revision == 2 and len(calls) == 3
    assert not list(profile.joinpath("storage").glob(".askme-*.tmp"))
