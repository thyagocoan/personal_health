"""The PostgreSQL Ask me store (ASKME-04; docs/architecture/ASK_ME.md 7.1-7.5, 2.2, 8.1).

Acceptance (section 14, row ASKME-04):

* 7.2: conversations, turns and settings are sealed under ``pg askme v1`` and bound to their
  row, ordinal, seal revision and revision; an unreadable row fails closed (a conversation
  reads ``readable: False`` and can still be deleted; settings and the latch raise);
* 7.3: a pending turn and its share row are written in one transaction before the send, the
  final turn and the share completion after it; a refused turn is one final row with no share;
* 7.5: deletes check the revision and append to the deletion ledger before the commit; a
  ledger failure deletes nothing; delete-all writes one ``ALL`` line; the share log is kept;
* 2.2: a pending turn nobody holds the turn lock for reads as ``outcome_unknown`` and
  ``recover_pending`` closes it and its share row; the L3 turn lock holds across stores;
* settings: never-send words, name variants, ``key_seen_at``, ``consent_seen_at`` and the
  velocity bound (N5) sealed in ``askme_setting``, with revisions;
* share log: consent rows with the N4 values, the consent version as a parameter, the newest
  ``consent_global_on`` for the M2b notice; ``sharing_state`` read fresh every call (N3);
* ``SyncStore.source_labels`` tells "none recorded" from "could not read".

Tests marked ``postgres`` need ``pytest --postgres``; they use the database of the STORAGE-06
tests (every migration applied by the runner). Synthetic data only.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from api.askme.ledger import AskMeLedger, LedgerError
from api.localdb import askme_store as store_module
from api.localdb.askme_store import (
    CATEGORIES,
    AskMeStore,
    ConversationLimit,
    InvalidAskMeInput,
    OwnDataOff,
    SharingStateUnreadable,
    SharingStopped,
    TurnInProgress,
    TurnLimit,
    TurnNotPending,
    Unreadable,
    first_title,
)
from api.localdb.config import KEY_PURPOSES
from api.localdb.contracts import (
    AskMeStoreContract,
    LocalStorageError,
    RevisionConflict,
    SourceLabelsContract,
)
from api.localdb.sync_store import SyncStore

from . import test_sync_store as sync_tests
from .test_sync_store import STORE_KEY

schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg

T0 = datetime(2026, 12, 12, 9, 0, 0, 123456, tzinfo=UTC)
CANARY = "Vexmorrin canary 5521"
SHARE = {
    "model": "anthropic/claude-sonnet-5.5",
    "provider_policy": "zdr_only",
    "field_classes": ["lab_result", "age_sex"],
    "item_count": 3,
    "question_chars": 41,
}
COMPLETION = {
    "status": "sent",
    "attempts": 1,
    "providers": ["google-vertex"],
    "cost_usd": "0.012345",
}
VERSION = "askme_global_consent_v2"
ZONE = ZoneInfo("Europe/Lisbon")
postgres = pytest.mark.postgres


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def now(self) -> datetime:
        return self.current

    def tick(self, seconds: float = 1.0) -> datetime:
        self.current += timedelta(seconds=seconds)
        return self.current


class Ledger:
    """A deletion-ledger stand-in that records, at append time, whether the row still exists."""

    def __init__(self, pg, fail: bool = False) -> None:
        self.pg, self.fail, self.calls = pg, fail, []

    def _present(self, conversation_id) -> int:
        query = "SELECT count(*) FROM health.askme_conversation"
        if conversation_id is None:
            return self.pg.one(query)[0]
        return self.pg.one(query + " WHERE conversation_id = %s", conversation_id)[0]

    def record_delete(self, conversation_id: UUID) -> None:
        if self.fail:
            raise LedgerError("ledger_unreadable")
        self.calls.append(("delete", conversation_id, self._present(conversation_id)))

    def record_delete_all(self) -> None:
        if self.fail:
            raise LedgerError("ledger_unreadable")
        self.calls.append(("all", None, self._present(None)))


def question(text: str = "How did my ferritin change this year?", **extra) -> dict:
    return {"question": text, "state": "pending", "own_data": True, **extra}


def answer(text: str = "How did my ferritin change this year?", **extra) -> dict:
    return {
        "question": text,
        "state": "answered",
        "own_data": True,
        "verdict": "Synthetic verdict.",
        "records": [{"text": "Synthetic sentence.", "refs": ["R1"]}],
        "receipt": {"block": "R1 | blood result | Synthetic", "attempts": 1},
        **extra,
    }


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger_file(tmp_path, clock):
    return AskMeLedger(tmp_path / "askme-ledger" / "ledger", STORE_KEY, clock=clock.now)


@pytest.fixture
def store(pg, clock, ledger_file) -> AskMeStore:
    (ledger_file.path.parent).mkdir()
    return AskMeStore(pg.pool, root_key=STORE_KEY, ledger=ledger_file, clock=clock.now)


def own_data_conversation(store: AskMeStore) -> dict:
    created = store.create_conversation()
    return store.update_conversation(created["id"], {"own_data": True}, created["revision"])


def share_rows(pg) -> list[tuple]:
    return pg.all(
        "SELECT feature, step, model, provider_policy, result_ids, field_classes, item_count,"
        " question_chars, turn FROM health.ai_share_log ORDER BY at, share_id"
    )


# --------------------------------------------------------------------------- without a database


class NoPool:
    def __getattr__(self, name):
        raise AssertionError("the database must not be used")


def offline() -> AskMeStore:
    return AskMeStore(NoPool(), root_key=STORE_KEY)


def test_store_satisfies_the_contracts():
    assert isinstance(AskMeStore.__new__(AskMeStore), AskMeStoreContract)
    assert isinstance(SyncStore.__new__(SyncStore), SourceLabelsContract)
    assert store_module.KEY_PURPOSE == "pg askme v1" and store_module.KEY_PURPOSE in KEY_PURPOSES


def test_first_title_cuts_at_a_word_boundary():
    assert first_title("  Short\tquestion\n ") == "Short question"
    long = "Why " + "ferritin " * 10
    title = first_title(long)
    assert len(title) <= 60 and long.startswith(title) and not title.endswith(" ")
    assert first_title("x" * 90) == "x" * 60
    assert first_title("\u0000\u200b") == "New conversation"


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.save_velocity(
            {"min_seconds": 0, "per_hour": 60, "alert_usd_per_hour": "2.00"}, 0
        ),
        lambda s: s.save_velocity(
            {"min_seconds": 61, "per_hour": 60, "alert_usd_per_hour": "2.00"}, 0
        ),
        lambda s: s.save_velocity(
            {"min_seconds": 5, "per_hour": 601, "alert_usd_per_hour": "2.00"}, 0
        ),
        lambda s: s.save_velocity(
            {"min_seconds": True, "per_hour": 60, "alert_usd_per_hour": "2.00"}, 0
        ),
        lambda s: s.save_velocity(
            {"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "0.00"}, 0
        ),
        lambda s: s.save_velocity(
            {"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "1000.01"}, 0
        ),
        lambda s: s.save_velocity({"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "2"}, 0),
        lambda s: s.save_velocity({"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": 2.0}, 0),
        lambda s: s.save_velocity({"min_seconds": 5, "per_hour": 60}, 0),
        lambda s: s.save_velocity(
            {"min_seconds": 5, "per_hour": 60, "alert_usd_per_hour": "2.00"}, -1
        ),
        lambda s: s.save_settings({"never_send": ["ab"]}, 0),
        lambda s: s.save_settings({"never_send": ["x" * 61]}, 0),
        lambda s: s.save_settings({"never_send": [f"term{n:03d}" for n in range(201)]}, 0),
        lambda s: s.save_settings({"name_variants": [f"Name {n:02d}" for n in range(11)]}, 0),
        lambda s: s.save_settings({"name_variants": ["Bad\u0007name"]}, 0),
        lambda s: s.save_settings({"other": True}, 0),
        lambda s: s.save_settings({}, 0),
        lambda s: s.log_consent("consent_global_on"),
        lambda s: s.log_consent("consent_global_on", consent_version="v2"),
        lambda s: s.log_consent("consent_global_off", consent_version=VERSION),
        lambda s: s.log_consent("consent_conversation_on"),
        lambda s: s.log_consent("sharing_stopped"),
        lambda s: s.acknowledge("other", T0.isoformat()),
        lambda s: s.acknowledge("own_data_on", "2026-12-12T09:00:00"),
        lambda s: s.list_conversations(None, 0),
        lambda s: s.list_conversations(None, 101),
        lambda s: s.list_conversations("nope", 10),
        lambda s: s.update_conversation(str(uuid4()), {"title": ""}, 1),
        lambda s: s.update_conversation(str(uuid4()), {"title": "x" * 121}, 1),
        lambda s: s.update_conversation(str(uuid4()), {"categories": ["other"]}, 1),
        lambda s: s.update_conversation(str(uuid4()), {"own_data": 1}, 1),
        lambda s: s.update_conversation(str(uuid4()), {"turn_count": 3}, 1),
        lambda s: s.begin_turn(str(uuid4()), {"question": "q", "state": "answered"}),
        lambda s: s.begin_turn(str(uuid4()), {"question": "q", "state": "pending"}, pending=False),
        lambda s: s.begin_turn(
            str(uuid4()), {"question": "q", "state": "refused", "ordinal": 3}, pending=False
        ),
        lambda s: s.begin_turn(
            str(uuid4()), {"question": "q", "state": "refused"}, pending=False, share=SHARE
        ),
        lambda s: s.begin_turn(
            str(uuid4()), {"question": "q", "state": "refused", "x": float("nan")}, pending=False
        ),
        lambda s: s.shares(0, ZONE),
        lambda s: s.shares(91, ZONE),
        lambda s: s.history(str(uuid4()), {"pending"}, 4),
        lambda s: s.set_sharing("yes"),
    ],
)
def test_bad_input_is_refused_before_the_database(call):
    with pytest.raises(InvalidAskMeInput) as caught:
        call(offline())
    assert isinstance(caught.value, ValueError) and caught.value.code == "invalid"


@pytest.mark.parametrize(
    "share",
    [
        {**SHARE, "model": "none"},
        {**SHARE, "provider_policy": "none"},
        {**SHARE, "field_classes": ["consent_global_on"]},
        {**SHARE, "field_classes": ["lab_result", "lab_result"]},
        {**SHARE, "item_count": 1001},
        {**SHARE, "question_chars": -1},
        {k: v for k, v in SHARE.items() if k != "model"},
        {**SHARE, "result_ids": []},
    ],
)
def test_bad_share_rows_are_refused(share):
    with pytest.raises(InvalidAskMeInput):
        store_module._share_fields(share)


def test_turn_writes_need_the_turn_lock():
    with pytest.raises(RuntimeError):
        offline().begin_turn(str(uuid4()), question())
    with pytest.raises(RuntimeError):
        offline().finish_turn(str(uuid4()), str(uuid4()), answer())


def test_unknown_ids_read_as_missing_without_the_database():
    store = offline()
    assert store.conversation("not-a-uuid") is None
    assert store.update_conversation(str(uuid4()).upper(), {"title": "Synthetic"}, 1) is None
    assert store.delete_conversation("nope", 1) is False
    assert store.history("nope", {"answered"}, 4) == []


# --------------------------------------------------------------------------- conversations


@postgres
def test_create_list_and_read_with_the_defaults(store, clock, pg):
    created = store.create_conversation()
    assert list(created) == [
        "id",
        "revision",
        "title",
        "own_data",
        "categories",
        "include_age_sex",
        "preview_each_turn",
        "consent_version",
        "created_at",
        "updated_at",
        "turn_count",
        "readable",
    ]
    assert created["title"] == "New conversation" and created["revision"] == 1
    # ASKME-13 M2: no consent is recorded until own data is turned on with one.
    assert created["consent_version"] is None
    assert created["own_data"] is False and created["include_age_sex"] is False
    assert created["categories"] == list(CATEGORIES) and created["preview_each_turn"] is True
    assert created["created_at"] == T0.isoformat(timespec="microseconds")
    UUID(created["id"])
    read = store.conversation(created["id"])
    assert read == {"conversation": created, "turns": []}
    listed = store.list_conversations(None, 10)
    assert listed["next_before"] is None
    assert listed["conversations"] == [
        {
            "id": created["id"],
            "title": "New conversation",
            "own_data": False,
            "created_at": created["created_at"],
            "updated_at": created["updated_at"],
            "turn_count": 0,
            "revision": 1,
            "readable": True,
        }
    ]
    assert store.conversation(str(uuid4())) is None
    assert store.create_conversation(preview_each_turn=False)["preview_each_turn"] is False


@postgres
def test_preview_default_comes_from_the_settings(store):
    store.save_settings({"preview_default": False}, 0)
    assert store.create_conversation()["preview_each_turn"] is False


@postgres
def test_list_pages_newest_first_with_ties_by_id(store, clock):
    made = []
    for n in range(7):
        if n in (2, 5):
            clock.tick()
        made.append(store.create_conversation()["id"])
    # Created at three moments; ties are ordered by conversation_id ascending.
    groups = [sorted(made[5:]), sorted(made[2:5]), sorted(made[:2])]
    expected = [identifier for group in groups for identifier in group]
    for limit in (1, 2, 3, 7, 100):
        seen, before = [], None
        while True:
            page = store.list_conversations(before, limit)
            seen += [row["id"] for row in page["conversations"]]
            before = page["next_before"]
            if before is None:
                break
        assert seen == expected, limit


@postgres
def test_rename_and_settings_change_with_revisions(store, clock):
    created = store.create_conversation()
    clock.tick()
    renamed = store.update_conversation(created["id"], {"title": f"  {CANARY}  "}, 1)
    assert renamed["title"] == CANARY and renamed["revision"] == 2
    assert renamed["updated_at"] > created["updated_at"]
    with pytest.raises(RevisionConflict) as caught:
        store.update_conversation(created["id"], {"title": "Other"}, 1)
    assert CANARY not in str(caught.value)
    changed = store.update_conversation(
        created["id"],
        {
            "categories": ["profile_documents", "blood_results"],
            "include_age_sex": True,
            "preview_each_turn": False,
        },
        2,
    )
    assert changed["categories"] == ["blood_results", "profile_documents"]
    assert changed["revision"] == 3
    # No change writes nothing.
    assert store.update_conversation(created["id"], {"include_age_sex": True}, 3)["revision"] == 3
    assert store.conversation(created["id"])["conversation"] == changed


@postgres
def test_own_data_on_and_off_write_n4_consent_rows(store, pg, clock):
    created = store.create_conversation()
    on = store.update_conversation(created["id"], {"own_data": True}, 1)
    assert on["own_data"] is True
    clock.tick()
    store.update_conversation(created["id"], {"title": "Synthetic"}, on["revision"])
    off = store.update_conversation(created["id"], {"own_data": False}, on["revision"] + 1)
    assert off["own_data"] is False
    assert share_rows(pg) == [
        ("askme", "consent", "none", "none", None, ["consent_conversation_on"], 0, 0, None),
        ("askme", "consent", "none", "none", None, ["consent_conversation_off"], 0, 0, None),
    ]


@postgres
def test_own_data_on_is_refused_while_sharing_is_stopped_or_unreadable(store, pg):
    created = store.create_conversation()
    store.set_sharing(True)
    rows = len(share_rows(pg))
    with pytest.raises(SharingStopped):
        store.update_conversation(created["id"], {"own_data": True}, 1)
    assert len(share_rows(pg)) == rows
    assert store.conversation(created["id"])["conversation"]["own_data"] is False
    store.set_sharing(False)
    with pg.admin() as conn:
        conn.execute("DELETE FROM health.sharing_state")
    with pytest.raises(SharingStopped):
        store.update_conversation(created["id"], {"own_data": True}, 1)
    # Turning it off needs no latch.
    assert store.update_conversation(created["id"], {"title": "Synthetic"}, 1)["revision"] == 2


@postgres
def test_conversation_limit(store, pg):
    with pg.admin() as conn:
        conn.execute(
            "INSERT INTO health.askme_conversation (conversation_id, revision, conversation_enc)"
            " SELECT gen_random_uuid(), 1, decode(repeat('00', 29), 'hex')"
            " FROM generate_series(1, 2000)"
        )
    with pytest.raises(ConversationLimit) as caught:
        store.create_conversation()
    assert caught.value.code == "conversation_limit"


# --------------------------------------------------------------------------- sealing


@postgres
def test_nothing_readable_holds_owner_text(store, pg):
    created = store.create_conversation()
    store.update_conversation(created["id"], {"title": CANARY, "own_data": True}, 1)
    store.save_settings({"never_send": [CANARY], "name_variants": [CANARY + " Jr"]}, 0)
    with store.turn_lock(created["id"]):
        begun = store.begin_turn(created["id"], question(CANARY), share=SHARE)
        store.finish_turn(
            created["id"],
            begun["turn_id"],
            answer(CANARY),
            share_id=begun["share_id"],
            completion=COMPLETION,
        )
    dump = pg.all(
        "SELECT t::text FROM health.askme_conversation t UNION ALL"
        " SELECT t::text FROM health.askme_turn t UNION ALL"
        " SELECT t::text FROM health.askme_setting t UNION ALL"
        " SELECT t::text FROM health.ai_share_log t UNION ALL"
        " SELECT t::text FROM health.ai_share_completion t"
    )
    text = "\n".join(row[0] for row in dump)
    assert CANARY not in text and CANARY.encode().hex() not in text
    assert str(created["id"]) not in "\n".join(
        row[0] for row in pg.all("SELECT t::text FROM health.ai_share_log t")
    )


@postgres
def test_a_moved_conversation_is_unreadable_but_can_be_deleted(store, pg, ledger_file):
    first = store.create_conversation()
    second = store.create_conversation()
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.askme_conversation SET conversation_enc ="
            " (SELECT conversation_enc FROM health.askme_conversation WHERE conversation_id = %s)"
            " WHERE conversation_id = %s",
            (UUID(second["id"]), UUID(first["id"])),
        )
    read = store.conversation(first["id"])
    assert read["conversation"]["readable"] is False and read["turns"] == []
    assert "title" not in read["conversation"]
    rows = {row["id"]: row for row in store.list_conversations(None, 10)["conversations"]}
    assert rows[first["id"]]["readable"] is False and rows[first["id"]]["title"] is None
    assert rows[second["id"]]["readable"] is True
    with pytest.raises(Unreadable):
        store.update_conversation(first["id"], {"title": "Synthetic"}, 1)
    assert store.delete_conversation(first["id"], 1) is True
    assert [entry.target for entry in ledger_file.read().entries] == [UUID(first["id"])]


@postgres
def test_an_old_revision_does_not_open_under_a_new_one(store, pg):
    created = store.create_conversation()
    with pg.admin() as conn:
        conn.execute("UPDATE health.askme_conversation SET revision = 2")
    assert store.conversation(created["id"])["conversation"]["readable"] is False


@postgres
def test_a_turn_is_bound_to_its_ordinal(store, pg):
    created = store.create_conversation()
    with store.turn_lock(created["id"]):
        for n in range(2):
            store.begin_turn(
                created["id"], {"question": f"Q{n}", "state": "refused"}, pending=False
            )
    with pg.admin() as conn:
        conn.execute("UPDATE health.askme_turn SET ordinal = ordinal + 10")
        conn.execute("UPDATE health.askme_turn SET ordinal = 13 - ordinal")
    turns = store.conversation(created["id"])["turns"]
    assert [turn["readable"] for turn in turns] == [False, False]
    assert set(turns[0]) == {"turn_id", "ordinal", "created_at", "pending", "readable"}


# --------------------------------------------------------------------------- deletes and the ledger


@postgres
def test_delete_appends_to_the_ledger_before_the_commit(pg, clock):
    ledger = Ledger(pg)
    store = AskMeStore(pg.pool, root_key=STORE_KEY, ledger=ledger, clock=clock.now)
    created = store.create_conversation()
    with pytest.raises(RevisionConflict):
        store.delete_conversation(created["id"], 2)
    assert ledger.calls == []
    assert store.delete_conversation(created["id"], 1) is True
    # The row still existed when the ledger line was appended.
    assert ledger.calls == [("delete", UUID(created["id"]), 1)]
    assert store.conversation(created["id"]) is None
    assert store.delete_conversation(created["id"], 1) is False
    assert len(ledger.calls) == 1


@postgres
def test_a_ledger_failure_deletes_nothing(pg, clock):
    store = AskMeStore(pg.pool, root_key=STORE_KEY, ledger=Ledger(pg, fail=True), clock=clock.now)
    created = store.create_conversation()
    with pytest.raises(LedgerError):
        store.delete_conversation(created["id"], 1)
    with pytest.raises(LedgerError):
        store.delete_all()
    assert store.conversation(created["id"]) is not None
    without = AskMeStore(pg.pool, root_key=STORE_KEY)
    with pytest.raises(LedgerError) as caught:
        without.delete_conversation(created["id"], 1)
    assert caught.value.code == "ledger_unavailable"
    assert store.conversation(created["id"]) is not None


@postgres
def test_delete_all_writes_one_all_line_and_keeps_the_share_log(store, pg, ledger_file):
    for _ in range(3):
        conversation = own_data_conversation(store)
        with store.turn_lock(conversation["id"]):
            begun = store.begin_turn(conversation["id"], question(), share=SHARE)
            store.finish_turn(
                conversation["id"],
                begun["turn_id"],
                answer(),
                share_id=begun["share_id"],
                completion=COMPLETION,
            )
    shares = len(share_rows(pg))
    assert store.delete_all() == 3
    assert pg.one("SELECT count(*) FROM health.askme_turn")[0] == 0
    assert len(share_rows(pg)) == shares
    assert pg.one("SELECT count(*) FROM health.ai_share_completion")[0] == 3
    entries = ledger_file.read().entries
    assert [entry.target for entry in entries] == [None]
    assert store.delete_all(vacuum=False) == 0
    assert [entry.target for entry in ledger_file.read().entries] == [None, None]


@postgres
def test_conversations_after_delete_all_are_newer_than_its_line(store, ledger_file, clock):
    store.create_conversation()
    store.delete_all()
    clock.tick(0.000001)
    later = store.create_conversation()
    line = ledger_file.read().entries[-1]
    # A restore deletes conversations created at or before an ALL line (7.5).
    assert datetime.fromisoformat(later["created_at"]) > line.at


# --------------------------------------------------------------------------- turns


@postgres
def test_a_turn_with_own_data_saves_pending_then_final(store, pg, clock):
    conversation = own_data_conversation(store)
    with store.turn_lock(conversation["id"]):
        clock.tick()
        begun = store.begin_turn(
            conversation["id"], question(), share=SHARE, revision=conversation["revision"]
        )
        assert begun["ordinal"] == 1 and UUID(begun["share_id"])
        assert begun["conversation"]["title"] == "How did my ferritin change this year?"
        assert begun["conversation"]["revision"] == conversation["revision"] + 1
        assert begun["conversation"]["turn_count"] == 1
        row = pg.one("SELECT pending, seal_revision FROM health.askme_turn")
        assert row == (True, 1)
        assert share_rows(pg)[-1] == (
            "askme",
            "answer",
            SHARE["model"],
            SHARE["provider_policy"],
            None,
            ["age_sex", "lab_result"],
            3,
            41,
            1,
        )
        assert pg.one("SELECT count(*) FROM health.ai_share_completion")[0] == 0
        clock.tick()
        final = store.finish_turn(
            conversation["id"],
            begun["turn_id"],
            answer(),
            share_id=begun["share_id"],
            completion=COMPLETION,
        )
        assert final["state"] == "answered" and final["pending"] is False
        with pytest.raises(TurnNotPending):
            store.finish_turn(
                conversation["id"],
                begun["turn_id"],
                answer(),
                share_id=begun["share_id"],
                completion=COMPLETION,
            )
    assert pg.one("SELECT pending, seal_revision FROM health.askme_turn") == (False, 2)
    assert pg.one(
        "SELECT status, attempts, providers, cost_usd FROM health.ai_share_completion"
    ) == ("sent", 1, ["google-vertex"], Decimal("0.012345"))
    turns = store.conversation(conversation["id"])["turns"]
    assert len(turns) == 1 and turns[0]["receipt"] == answer()["receipt"]
    assert turns[0]["turn_id"] == begun["turn_id"] and turns[0]["readable"] is True


@postgres
def test_a_refused_turn_is_one_final_row_without_a_share(store, pg):
    conversation = store.create_conversation()
    with store.turn_lock(conversation["id"]):
        saved = store.begin_turn(
            conversation["id"],
            {"question": "Synthetic", "state": "refused", "text": "Fixed."},
            pending=False,
        )
    assert saved["share_id"] is None
    assert pg.one("SELECT pending, seal_revision FROM health.askme_turn") == (False, 2)
    assert share_rows(pg) == []
    assert store.conversation(conversation["id"])["turns"][0]["text"] == "Fixed."


@postgres
def test_a_share_needs_own_data_and_sharing(store, pg):
    plain = store.create_conversation()
    with store.turn_lock(plain["id"]), pytest.raises(OwnDataOff):
        store.begin_turn(plain["id"], question(), share=SHARE)
    conversation = own_data_conversation(store)
    store.set_sharing(True)
    rows = len(share_rows(pg))
    with store.turn_lock(conversation["id"]):
        with pytest.raises(SharingStopped):
            store.begin_turn(conversation["id"], question(), share=SHARE)
        # Own data off for this turn only: no share row, so the latch is not needed.
        assert store.begin_turn(conversation["id"], question(own_data=False))["ordinal"] == 1
    assert pg.one("SELECT count(*) FROM health.askme_turn")[0] == 1
    assert len(share_rows(pg)) == rows


@postgres
def test_begin_turn_checks_the_revision_and_the_limit(store, pg):
    conversation = store.create_conversation()
    with store.turn_lock(conversation["id"]):
        with pytest.raises(RevisionConflict):
            store.begin_turn(conversation["id"], question(), revision=2)
        with pg.admin() as conn:
            conn.execute("UPDATE health.askme_conversation SET turn_count = 200")
        with pytest.raises(TurnLimit):
            store.begin_turn(conversation["id"], question())
    missing = str(uuid4())
    with store.turn_lock(missing):
        assert store.begin_turn(missing, question()) is None
    assert pg.one("SELECT count(*) FROM health.askme_turn")[0] == 0


@postgres
def test_a_renamed_conversation_keeps_its_title(store):
    conversation = store.create_conversation()
    store.update_conversation(conversation["id"], {"title": "Synthetic title"}, 1)
    with store.turn_lock(conversation["id"]):
        begun = store.begin_turn(conversation["id"], question())
    assert begun["conversation"]["title"] == "Synthetic title"
    assert begun["conversation"]["revision"] == 2


@postgres
def test_a_completion_is_written_when_the_conversation_was_deleted(store, pg):
    conversation = own_data_conversation(store)
    with store.turn_lock(conversation["id"]):
        begun = store.begin_turn(conversation["id"], question(), share=SHARE)
        assert store.delete_conversation(conversation["id"], begun["conversation"]["revision"])
        assert (
            store.finish_turn(
                conversation["id"],
                begun["turn_id"],
                answer(),
                share_id=begun["share_id"],
                completion=COMPLETION,
            )
            is None
        )
    assert pg.one("SELECT status FROM health.ai_share_completion") == ("sent",)


@postgres
def test_finish_turn_checks_the_share_id(store):
    conversation = own_data_conversation(store)
    with store.turn_lock(conversation["id"]):
        begun = store.begin_turn(conversation["id"], question(), share=SHARE)
        with pytest.raises(InvalidAskMeInput):
            store.finish_turn(conversation["id"], begun["turn_id"], answer())
        with pytest.raises(InvalidAskMeInput):
            store.finish_turn(
                conversation["id"],
                begun["turn_id"],
                answer(),
                share_id=str(uuid4()),
                completion=COMPLETION,
            )
        other = store.begin_turn(conversation["id"], question(own_data=False))
        with pytest.raises(InvalidAskMeInput):
            store.finish_turn(
                conversation["id"],
                other["turn_id"],
                answer(),
                share_id=begun["share_id"],
                completion=COMPLETION,
            )
        for bad in (
            {**COMPLETION, "status": "done"},
            {**COMPLETION, "attempts": 4},
            {**COMPLETION, "providers": ["A b"]},
            {**COMPLETION, "cost_usd": "0.0000001"},
            {**COMPLETION, "cost_usd": True},
        ):
            with pytest.raises(InvalidAskMeInput):
                store.finish_turn(
                    conversation["id"],
                    begun["turn_id"],
                    answer(),
                    share_id=begun["share_id"],
                    completion=bad,
                )


@postgres
def test_history_returns_the_newest_final_turns_in_order(store):
    conversation = store.create_conversation()
    with store.turn_lock(conversation["id"]):
        for n in range(6):
            state = "refused" if n == 3 else "answered"
            store.begin_turn(
                conversation["id"], {"question": f"Q{n}", "state": state}, pending=False
            )
        store.begin_turn(conversation["id"], question("Q6"))
    history = store.history(conversation["id"], {"answered", "partial", "insufficient"}, 4)
    assert [turn["question"] for turn in history] == ["Q1", "Q2", "Q4", "Q5"]
    assert store.history(str(uuid4()), {"answered"}, 4) == []


# --------------------------------------------------------------------------- the turn lock (L3)


@postgres
def test_one_turn_in_flight_per_conversation_across_stores(store, pg, clock):
    conversation = store.create_conversation()
    other = AskMeStore(pg.pool, root_key=STORE_KEY, clock=clock.now)  # another process
    with store.turn_lock(conversation["id"]) as key:
        assert key == UUID(conversation["id"])
        with pytest.raises(TurnInProgress), store.turn_lock(conversation["id"]):
            pass
        with pytest.raises(TurnInProgress) as caught, other.turn_lock(conversation["id"]):
            pass
        assert caught.value.code == "turn_in_progress"
        second = store.create_conversation()
        with other.turn_lock(second["id"]):
            pass
    with other.turn_lock(conversation["id"]):
        pass
    with pytest.raises(InvalidAskMeInput), store.turn_lock("nope"):
        pass


@postgres
def test_the_turn_lock_is_released_when_the_block_fails(store):
    conversation = store.create_conversation()
    with pytest.raises(ZeroDivisionError), store.turn_lock(conversation["id"]):
        1 / 0  # noqa: B018
    with store.turn_lock(conversation["id"]):
        pass


# --------------------------------------------------------------------------- pending recovery


def crash_mid_turn(store: AskMeStore, conversation: dict) -> dict:
    """Save a pending turn and leave without finishing it, as a stopped process would."""
    with store.turn_lock(conversation["id"]):
        return store.begin_turn(conversation["id"], question(), share=SHARE)


@postgres
def test_a_pending_turn_reads_as_outcome_unknown_once_nobody_holds_it(store, pg, clock):
    conversation = own_data_conversation(store)
    other = AskMeStore(pg.pool, root_key=STORE_KEY, clock=clock.now)
    with other.turn_lock(conversation["id"]):
        begun = other.begin_turn(conversation["id"], question(), share=SHARE)
        # In flight in another process: still pending, and recovery leaves it alone.
        assert store.conversation(conversation["id"])["turns"][0]["state"] == "pending"
        assert store.recover_pending() == 0
    turn = store.conversation(conversation["id"])["turns"][0]
    assert turn["state"] == "outcome_unknown" and turn["pending"] is True
    assert store.recover_pending() == 1
    assert pg.one("SELECT pending, seal_revision FROM health.askme_turn") == (False, 2)
    assert pg.one(
        "SELECT share_id, status, attempts, providers, cost_usd FROM health.ai_share_completion"
    ) == (UUID(begun["share_id"]), "outcome_unknown", 0, [], None)
    turn = store.conversation(conversation["id"])["turns"][0]
    assert turn["state"] == "outcome_unknown" and turn["pending"] is False
    assert turn["question"] == question()["question"]
    assert store.recover_pending() == 0


@postgres
def test_recovery_skips_a_turn_in_flight_in_this_process(store):
    conversation = own_data_conversation(store)
    with store.turn_lock(conversation["id"]):
        store.begin_turn(conversation["id"], question(), share=SHARE)
        assert store.recover_pending() == 0
        assert store.conversation(conversation["id"])["turns"][0]["state"] == "pending"


@postgres
def test_recovery_closes_an_unreadable_pending_turn_without_reading_it(store, pg):
    conversation = own_data_conversation(store)
    crash_mid_turn(store, conversation)
    with pg.admin() as conn:
        conn.execute("UPDATE health.askme_turn SET turn_enc = decode(repeat('00', 64), 'hex')")
    assert store.recover_pending() == 1
    assert pg.one("SELECT pending, seal_revision FROM health.askme_turn") == (False, 1)
    assert store.conversation(conversation["id"])["turns"][0]["readable"] is False


# --------------------------------------------------------------------------- settings


@postgres
def test_settings_defaults_save_and_revisions(store, clock):
    assert store.settings() == {
        "revision": 0,
        "never_send": [],
        "name_variants": [],
        "preview_default": True,
        "key_seen_at": None,
        "consent_seen_at": None,
        "consent": None,
    }
    saved = store.save_settings(
        {
            "never_send": ["  Synthetic   Street ", "synthetic street", "Employer Q"],
            "name_variants": ["A. Synthetic", "Ana Synthetic Example"],
        },
        0,
    )
    assert saved["revision"] == 1
    assert saved["never_send"] == ["Synthetic Street", "Employer Q"]
    assert saved["name_variants"] == ["A. Synthetic", "Ana Synthetic Example"]
    with pytest.raises(RevisionConflict):
        store.save_settings({"preview_default": False}, 0)
    assert store.save_settings({"preview_default": False}, 1)["preview_default"] is False
    assert store.settings()["never_send"] == ["Synthetic Street", "Employer Q"]


@postgres
def test_velocity_defaults_save_and_stale_revision(store):
    assert store.velocity() == {
        "min_seconds": 5,
        "per_hour": 60,
        "alert_usd_per_hour": "2.00",
        "revision": 0,
    }
    saved = store.save_velocity(
        {"min_seconds": 1, "per_hour": 600, "alert_usd_per_hour": "1000.00"}, 0
    )
    assert saved == {
        "min_seconds": 1,
        "per_hour": 600,
        "alert_usd_per_hour": "1000.00",
        "revision": 1,
    }
    with pytest.raises(RevisionConflict):
        store.save_velocity({"min_seconds": 60, "per_hour": 1, "alert_usd_per_hour": "0.01"}, 0)
    # Other settings writes do not make the velocity form stale, nor the reverse.
    store.save_settings({"never_send": ["Synthetic"]}, 0)
    store.acknowledge("key_changed", T0.isoformat())
    assert (
        store.save_velocity({"min_seconds": 60, "per_hour": 1, "alert_usd_per_hour": "0.01"}, 1)[
            "revision"
        ]
        == 2
    )
    assert store.velocity() == {
        "min_seconds": 60,
        "per_hour": 1,
        "alert_usd_per_hour": "0.01",
        "revision": 2,
    }
    assert store.settings()["revision"] == 1


@postgres
def test_an_unreadable_settings_row_fails_closed(store, pg):
    store.save_settings({"never_send": ["Synthetic"]}, 0)
    with pg.admin() as conn:
        conn.execute("UPDATE health.askme_setting SET revision = revision + 1")
    for call in (
        store.settings,
        store.velocity,
        lambda: store.save_velocity(dict(store_module.VELOCITY_DEFAULTS), 0),
        lambda: store.log_consent("consent_global_on", consent_version=VERSION),
    ):
        with pytest.raises(Unreadable):
            call()
    # Creating a conversation still works and keeps the preview on; turning off still logs.
    assert store.create_conversation()["preview_each_turn"] is True
    assert store.log_consent("consent_global_off")["at"]


@postgres
def test_settings_lists_too_large_to_seal_are_refused(store):
    with pytest.raises(InvalidAskMeInput):
        store.save_settings({"never_send": [f"{n:03d}" + "ç" * 57 for n in range(200)]}, 0)
    assert store.settings()["revision"] == 0


# --------------------------------------------------------------------------- consent and notices


@postgres
def test_global_consent_rows_and_the_own_data_on_notice(store, pg, clock):
    assert store.own_data_on_notice() is None and store.newest_global_consent() is None
    assert store.acknowledge("own_data_on", T0.isoformat()) is None
    logged = store.log_consent("consent_global_on", consent_version=VERSION)
    assert logged["at"] == T0.isoformat(timespec="microseconds")
    assert share_rows(pg) == [
        ("askme", "consent", "none", "none", None, ["consent_global_on"], 0, 0, None)
    ]
    assert store.settings()["consent"] == {"version": VERSION, "at": logged["at"]}
    assert store.newest_global_consent() == logged["at"]
    assert store.own_data_on_notice() == {"at": logged["at"]}
    # An older time leaves the notice showing; the shown time clears it.
    assert store.acknowledge("own_data_on", (T0 - timedelta(seconds=1)).isoformat())
    assert store.own_data_on_notice() == {"at": logged["at"]}
    assert store.acknowledge("own_data_on", logged["at"]) == logged["at"]
    assert store.own_data_on_notice() is None
    clock.tick()
    store.log_consent("consent_global_off")
    clock.tick()
    again = store.log_consent("consent_global_on", consent_version="askme_global_consent_v3")
    assert store.own_data_on_notice() == {"at": again["at"]}
    assert store.settings()["consent"]["version"] == "askme_global_consent_v3"


@postgres
def test_an_acknowledgement_never_covers_a_later_event(store, clock):
    logged = store.log_consent("consent_global_on", consent_version=VERSION)
    future = (T0 + timedelta(days=365)).isoformat()
    assert store.acknowledge("own_data_on", future) == logged["at"]
    clock.tick()
    later = store.log_consent("consent_global_on", consent_version=VERSION)
    assert store.own_data_on_notice() == {"at": later["at"]}
    assert store.acknowledge("key_changed", future) == clock.now().isoformat(
        timespec="microseconds"
    )
    assert store.settings()["key_seen_at"] == clock.now().isoformat(timespec="microseconds")


@postgres
def test_an_unreadable_settings_row_shows_the_notice(store, pg):
    logged = store.log_consent("consent_global_on", consent_version=VERSION)
    store.acknowledge("own_data_on", logged["at"])
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.askme_setting SET setting_enc = decode(repeat('00', 40), 'hex')"
        )
    assert store.own_data_on_notice() == {"at": logged["at"]}


# --------------------------------------------------------------------------- the latch


@postgres
def test_sharing_state_is_read_fresh_and_written_with_its_share_row(store, pg, clock):
    state = store.sharing_state()
    assert state["stopped"] is False and state["revision"] == 1
    clock.tick()
    stopped = store.set_sharing(True)
    assert stopped == {
        "stopped": True,
        "changed_at": clock.now().isoformat(timespec="microseconds"),
        "revision": 2,
    }
    assert store.sharing_state() == stopped and store.sharing_stopped() is True
    assert store.set_sharing(True) == stopped  # no change, no row
    with pytest.raises(RevisionConflict):
        store.set_sharing(False, revision=1)
    clock.tick()
    resumed = store.set_sharing(False, revision=2)
    assert resumed["stopped"] is False and resumed["revision"] == 3
    assert [row[5] for row in share_rows(pg)] == [["sharing_stopped"], ["sharing_resumed"]]
    assert all(row[1:5] == ("consent", "none", "none", None) for row in share_rows(pg))
    # Another process stops sharing: the next call sees it.
    with pg.admin() as conn:
        conn.execute("UPDATE health.sharing_state SET stopped = true, revision = 4")
    assert store.sharing_stopped() is True


@postgres
def test_an_unreadable_latch_means_stopped(store, pg):
    with pg.admin() as conn:
        conn.execute("DELETE FROM health.sharing_state")
    with pytest.raises(SharingStateUnreadable):
        store.sharing_state()
    with pytest.raises(SharingStateUnreadable):
        store.set_sharing(True)
    assert store.sharing_stopped() is True


@postgres
def test_a_latch_the_role_cannot_read_means_stopped(store, pg):
    with pg.admin() as conn:
        conn.execute("REVOKE SELECT ON health.sharing_state FROM phi_app")
    try:
        with pytest.raises(LocalStorageError):
            store.sharing_state()
        assert store.sharing_stopped() is True
    finally:
        with pg.admin() as conn:
            conn.execute("GRANT SELECT ON health.sharing_state TO phi_app")


# --------------------------------------------------------------------------- the share log (read)


@postgres
def test_shares_count_questions_per_local_day_and_list_the_newest(store, pg, clock):
    conversation = own_data_conversation(store)
    store.log_consent("consent_global_on", consent_version=VERSION)
    clock.current = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)  # 10 Dec in Lisbon (UTC+0)
    with store.turn_lock(conversation["id"]):
        first = store.begin_turn(conversation["id"], question(), share=SHARE)
        store.finish_turn(
            conversation["id"],
            first["turn_id"],
            answer(),
            share_id=first["share_id"],
            completion=COMPLETION,
        )
        clock.current = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
        store.begin_turn(
            conversation["id"],
            question(),
            share={**SHARE, "field_classes": ["journal_text"], "item_count": 1},
        )
    clock.current = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    shares = store.shares(3, ZONE)
    assert shares["days"] == [
        {"date": "2026-12-10", "questions": 1, "categories": {"age_sex": 1, "lab_result": 1}},
        {"date": "2026-12-11", "questions": 0, "categories": {}},
        {"date": "2026-12-12", "questions": 1, "categories": {"journal_text": 1}},
    ]
    assert shares["recent"] == [
        {
            "at": "2026-12-12T08:00:00.000000+00:00",
            "categories": ["journal_text"],
            "item_count": 1,
            "status": None,
            "attempts": None,
            "providers": None,
            "cost_usd": None,
        },
        {
            "at": "2026-12-10T23:30:00.000000+00:00",
            "categories": ["age_sex", "lab_result"],
            "item_count": 3,
            "status": "sent",
            "attempts": 1,
            "providers": ["google-vertex"],
            "cost_usd": "0.012345",
        },
    ]
    assert shares["own_data_on_notice"] is not None
    assert shares["next_before"] is None  # two rows: no older page
    assert [day["date"] for day in store.shares(1, ZONE)["days"]] == ["2026-12-12"]


def insert_answer_rows(pg, rows) -> None:
    """Answer rows straight into the share log (`at`, `share_id`, `item_count` as a tag)."""
    with pg.admin() as conn:
        for at, share_id, tag in rows:
            conn.execute(
                "INSERT INTO health.ai_share_log (share_id, at, feature, step, model,"
                " provider_policy, field_classes, item_count, question_chars, turn)"
                " VALUES (%s, %s, 'askme', 'answer', 'synthetic/model', 'zdr_strict',"
                " ARRAY['lab_result']::text[], %s, 10, 1)",
                (share_id, at, tag),
            )


def all_pages(store) -> tuple[list[list[int]], list[str | None]]:
    pages, tokens, before = [], [], None
    while True:
        shares = store.shares(1, ZONE, before=before)
        pages.append([row["item_count"] for row in shares["recent"]])
        tokens.append(shares["next_before"])
        before = shares["next_before"]
        if before is None:
            return pages, tokens


@postgres
def test_recent_shares_page_by_keyset_with_ties_on_at(store, pg, clock):
    """HS-BATCH-4: every own-data send is reachable. Pages of 50 on (at DESC, share_id), rows
    with the same `at` across a page boundary neither skipped nor repeated; other features
    and consent rows never listed."""
    clock.current = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    tied = datetime(2026, 12, 12, 9, 0, 0, 500000, tzinfo=UTC)
    rows = [(tied, uuid4(), tag) for tag in range(60)]  # 60 sends at one instant
    rows += [(tied - timedelta(seconds=tag), uuid4(), tag) for tag in range(60, 123)]
    # Exactly 50 rows: one page, no cursor.
    insert_answer_rows(pg, rows[:50])
    first = store.shares(1, ZONE)
    assert len(first["recent"]) == 50 and first["next_before"] is None
    insert_answer_rows(pg, rows[50:])
    with pg.admin() as conn:
        conn.execute(
            "INSERT INTO health.ai_share_log (share_id, at, feature, step, model,"
            " provider_policy, field_classes, item_count, question_chars)"
            " VALUES (%s, %s, 'research_chat', 'answer', 'synthetic/model', 'zdr_strict',"
            " ARRAY[]::text[], 999, 10)",
            (uuid4(), tied),
        )
    store.log_consent("consent_global_on", consent_version=VERSION)
    expected = [tag for _at, _id, tag in sorted(rows, key=lambda r: (-r[0].timestamp(), r[1]))]
    pages, tokens = all_pages(store)
    assert [len(page) for page in pages] == [50, 50, 23]
    assert [tag for page in pages for tag in page] == expected
    assert tokens[-1] is None and all(isinstance(t, str) for t in tokens[:-1])
    # The first page boundary falls inside the 60 tied rows.
    first_ids = sorted(share for at, share, _tag in rows if at == tied)
    at, share = store_module.parse_share_cursor(tokens[0])
    assert at == tied and share == first_ids[49]
    # No parameter is still the newest 50, unchanged.
    assert [row["item_count"] for row in store.shares(1, ZONE)["recent"]] == expected[:50]
    # A token past the oldest row: an empty page, no cursor.
    past = store_module.share_cursor(datetime(2000, 1, 1, tzinfo=UTC), UUID(int=0))
    assert store.shares(1, ZONE, before=past)["recent"] == []
    assert store.shares(1, ZONE, before=past)["next_before"] is None
    # No question text or values: the same keys as before plus the cursor.
    assert set(store.shares(1, ZONE)) == {"days", "recent", "next_before", "own_data_on_notice"}
    assert set(store.shares(1, ZONE)["recent"][0]) == {
        "at", "categories", "item_count", "status", "attempts", "providers", "cost_usd",
    }  # fmt: skip


@postgres
@pytest.mark.parametrize(
    "token",
    ["bogus", "", "1.0123456789ABCDEF0123456789ABCDEF", 5, "01.0123456789abcdef0123456789abcdef"],
)
def test_recent_shares_refuse_a_bad_cursor(store, token):
    with pytest.raises(InvalidAskMeInput):
        store.shares(1, ZONE, before=token)


# --------------------------------------------------------------------------- no values out


@postgres
def test_errors_and_logs_hold_no_values(store, caplog):
    caplog.set_level(logging.DEBUG)
    conversation = store.create_conversation()
    store.update_conversation(conversation["id"], {"title": CANARY}, 1)
    failures = []
    for call in (
        lambda: store.update_conversation(conversation["id"], {"title": CANARY}, 7),
        lambda: store.delete_conversation(conversation["id"], 7),
        lambda: store.update_conversation(conversation["id"], {"title": CANARY * 9}, 2),
        lambda: store.save_settings({"never_send": [CANARY * 3]}, 0),
    ):
        with pytest.raises(Exception) as caught:
            call()
        failures.append(caught.value)
    for error in failures:
        assert CANARY not in str(error) and conversation["id"] not in str(error)
        assert "7" not in str(error)
    assert CANARY not in caplog.text


@postgres
def test_concurrent_creates_respect_the_limit(store, pg):
    with pg.admin() as conn:
        conn.execute(
            "INSERT INTO health.askme_conversation (conversation_id, revision, conversation_enc)"
            " SELECT gen_random_uuid(), 1, decode(repeat('00', 29), 'hex')"
            " FROM generate_series(1, 1998)"
        )
    outcomes: list[str] = []

    def create() -> None:
        try:
            store.create_conversation()
            outcomes.append("ok")
        except ConversationLimit:
            outcomes.append("limit")

    threads = [threading.Thread(target=create) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["limit", "ok", "ok"]
    assert pg.one("SELECT count(*) FROM health.askme_conversation")[0] == 2000
