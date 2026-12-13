"""ASKME-13-FIX on PostgreSQL: the conversation's consent version (M2), the revision check of
`begin_turn` (M1) and the dashboard pool's room for Ask me (M4).

Disposable `phi_local` with every real migration; synthetic data only. Run with
``pytest --postgres``.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import ExitStack

import pytest
from localdb import test_sync_store as sync_tests

from api.askme import settings, texts, turn
from api.localdb import askme_store
from api.localdb.askme_store import AskMeStore
from api.localdb.config import PostgresSettings
from api.localdb.contracts import LocalStorageUnavailable, RevisionConflict
from api.localdb.pool import DASHBOARD_ROUTES, DASHBOARD_SIZE, LocalPool
from askme import test_turn_pg as turn_pg
from askme.test_turn_pg import dashboard  # noqa: F401 - the served dashboard fixture

STORE_KEY = sync_tests.STORE_KEY
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
pytestmark = pytest.mark.postgres

OLD_VERSION = "askme_global_consent_v1"


def consent_rows(pg, kind: str) -> int:
    return pg.one(
        "SELECT count(*) FROM health.ai_share_log WHERE field_classes = ARRAY[%s]::text[]", kind
    )[0]


# --------------------------------------------------------------------------- M2 and M1


def test_the_conversation_keeps_the_consent_version_while_own_data_is_on(pg):
    store = AskMeStore(pg.pool, root_key=STORE_KEY)
    created = store.create_conversation()
    # A conversation sealed without the key (every row before this fix) still opens.
    assert created["consent_version"] is None
    cid = created["id"]
    assert store.conversation(cid)["conversation"]["consent_version"] is None

    on = store.update_conversation(
        cid, {"own_data": True}, created["revision"], consent_version=OLD_VERSION
    )
    assert on["own_data"] is True and on["consent_version"] == OLD_VERSION
    assert store.conversation(cid)["conversation"]["consent_version"] == OLD_VERSION
    assert consent_rows(pg, "consent_conversation_on") == 1

    # The same version again changes nothing; a new one is recorded with its own row.
    same = store.update_conversation(
        cid, {"own_data": True}, on["revision"], consent_version=OLD_VERSION
    )
    assert same["revision"] == on["revision"]
    again = store.update_conversation(
        cid, {"own_data": True}, on["revision"], consent_version=texts.GLOBAL_CONSENT_VERSION
    )
    assert again["consent_version"] == texts.GLOBAL_CONSENT_VERSION
    assert again["revision"] == on["revision"] + 1
    assert consent_rows(pg, "consent_conversation_on") == 2

    # A change without a consent keeps the stored version; turning own data off drops it.
    renamed = store.update_conversation(cid, {"title": "Iron"}, again["revision"])
    assert renamed["consent_version"] == texts.GLOBAL_CONSENT_VERSION
    off = store.update_conversation(cid, {"own_data": False}, renamed["revision"])
    assert off["consent_version"] is None
    assert store.conversation(cid)["conversation"]["consent_version"] is None

    with pytest.raises(askme_store.InvalidAskMeInput):
        store.update_conversation(cid, {"own_data": True}, off["revision"], consent_version="v3")


def test_begin_turn_refuses_a_stale_conversation_revision(pg):
    store = AskMeStore(pg.pool, root_key=STORE_KEY)
    created = store.create_conversation()
    cid = created["id"]
    store.update_conversation(cid, {"title": "Changed"}, created["revision"])
    pending = {"question": "What does research say?", "state": "pending", "receipt": {}}
    with store.turn_lock(cid):
        with pytest.raises(RevisionConflict):
            store.begin_turn(cid, pending, revision=created["revision"])
        begun = store.begin_turn(cid, pending, revision=created["revision"] + 1)
    assert begun["ordinal"] == 1


# --------------------------------------------------------------------------- M4


@pytest.fixture
def dashboard_pool(postgres_server, postgres_roles, sync_template, schema_dir) -> Iterator:
    database = postgres_server.create_database(template=sync_template)
    sync_tests.give_to_migrator(postgres_server, database.name, postgres_roles)
    config = PostgresSettings(
        host=postgres_server.host,
        port=postgres_server.port,
        database=database.name,
        role=postgres_roles.app,
        password=postgres_roles.passwords[postgres_roles.app],
    )
    pool = LocalPool(
        config,
        root_key=STORE_KEY,
        expected_class="test",
        application_name="phi-test-dashboard",
        migrations_dir=schema_dir,
        min_size=DASHBOARD_SIZE[0],
        max_size=DASHBOARD_SIZE[1],
        timeout=3.0,
    ).open()
    try:
        yield pool
    finally:
        pool.close()
        postgres_server.drop_database(database.name)


def test_two_turns_in_flight_leave_the_routes_their_connections(dashboard_pool):
    pool = dashboard_pool
    store = AskMeStore(pool, root_key=STORE_KEY)
    process = settings.ProcessGuard(pool.dedicated)
    assert process.acquire() is True
    conversations = [store.create_conversation()["id"] for _ in range(turn.MAX_IN_FLIGHT)]
    release = threading.Event()
    barrier = threading.Barrier(DASHBOARD_ROUTES + 1, timeout=20)
    failures: list[BaseException] = []

    def route_request() -> None:
        # Concurrent route traffic: each request keeps one pooled connection for a while.
        try:
            with pool.connection() as connection:
                connection.execute("SELECT 1").fetchone()
                barrier.wait()
                assert release.wait(20)
        except BaseException as error:  # noqa: BLE001 - reported below
            failures.append(error)
            barrier.abort()

    try:
        with ExitStack() as stack:
            # The turns in flight: each holds its turn lock on one pooled connection.
            for cid in conversations:
                stack.enter_context(store.turn_lock(cid))
            threads = [threading.Thread(target=route_request) for _ in range(DASHBOARD_ROUTES)]
            for thread in threads:
                thread.start()
            barrier.wait()
            # With every route connection and both turn locks taken, a turn's own short
            # transaction still gets a connection at once (no checkout timeout).
            try:
                pending = {"question": "What does research say?", "state": "pending",
                           "receipt": {}}  # fmt: skip
                begun = store.begin_turn(conversations[0], pending)
                assert begun is not None
                assert store.conversation(conversations[1]) is not None
            except LocalStorageUnavailable as error:  # pragma: no cover - the regression
                pytest.fail(f"checkout timed out: {error.reason}")
            finally:
                release.set()
                for thread in threads:
                    thread.join(20)
        assert failures == []
        # The process lock's session is not one of the pool's connections.
        stats = pool._pool.get_stats()
        assert stats["pool_size"] <= DASHBOARD_SIZE[1]
        assert process.acquire() is True and process.lost == 0
    finally:
        process.release()


# --------------------------------------------------------------------------- global re-consent


def test_global_consent_given_again_while_on_ends_consent_outdated(dashboard, pg):  # noqa: F811
    # ASKME-13-FIX: the switch is on with an older stored global consent; a PUT with the
    # current version records it, so own-data sends stop answering `consent_outdated`.
    client, app, router, _latch, _ledger = dashboard
    turn_pg.wait_for(lambda: app.state.medicine_terms() is not None)
    store = AskMeStore(pg.pool, root_key=STORE_KEY)
    store.log_consent("consent_global_on", consent_version="askme_global_consent_v2")
    created = client.post("/v1/askme/conversations", json={}).json()
    path = f"/v1/askme/conversations/{created['id']}"
    consent = {"consent": True, "consent_version": texts.GLOBAL_CONSENT_VERSION}
    on = client.patch(path, json={"revision": created["revision"], "own_data": True,
                                  "categories": ["blood_results"], **consent})  # fmt: skip
    assert on.status_code == 200, on.text
    outdated = client.post(path + "/prepare", json={"q": turn_pg.QUESTION})
    assert outdated.status_code == 403
    assert outdated.json() == {"askme": "consent_outdated", "consent": "global"}

    switches = client.get("/v1/askme/switches").json()
    assert switches["owner_data_enabled"] is True
    stale = client.put("/v1/askme/switches", json={
        "revision": switches["revision"], "owner_data_enabled": True,
        "consent": True, "consent_version": "askme_global_consent_v2"})  # fmt: skip
    assert stale.status_code == 409 and stale.json() == {"askme": "consent_required"}
    renewed = client.put("/v1/askme/switches", json={
        "revision": switches["revision"], "owner_data_enabled": True, **consent})  # fmt: skip
    assert renewed.status_code == 200, renewed.text
    assert store.settings()["consent"]["version"] == texts.GLOBAL_CONSENT_VERSION
    assert consent_rows(pg, "consent_global_on") == 2

    prepared = client.post(path + "/prepare", json={"q": turn_pg.QUESTION})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["outcome"] == "send"
    assert router.chats() == []
