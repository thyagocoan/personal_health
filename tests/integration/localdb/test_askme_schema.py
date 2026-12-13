"""Schema tests for health migration 0013_askme (ASKME-01).

Criteria: docs/architecture/ASK_ME.md 7.1 (DDL), 7.2, 7.5, 7.6, C4 and section 14, row ASKME-01;
CONTAINER_PLATFORM.md 7.5 (M-5, the ledger staging table):

* the 7.1 tables, columns and checks, each named constraint tripped by a failing insert,
  including N4: a ``consent`` share row must hold ``model = 'none'``, ``provider_policy =
  'none'``, ``question_chars = 0``, ``item_count = 0``, one consent class and no result IDs or
  turn, and a consent class on any other step is refused;
* C4 grants: ``phi_app`` has DML on the five ``askme_*`` tables, SELECT and INSERT only on the
  share tables, SELECT and UPDATE only on ``sharing_state`` (M2a), SELECT and DELETE only on
  the staging table, and MAINTAIN (VACUUM) on ``askme_turn`` and ``askme_conversation`` (M6);
* cascades: turns go with their conversation, chunks and index state with their source; a share
  completion keeps its log row;
* no earlier table is altered and no earlier row changes; owner text is only in sealed columns;
* reset: the ``askme`` scope clears conversations, settings and the index, needs the deletion
  ledger first (N2) and keeps the share tables, the latch and the staging rows; the
  ``clinical`` and ``journal`` scopes also clear the derived index.

All data here is synthetic. Everything except the file checks needs ``pytest --postgres``.
"""

from __future__ import annotations

import io
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api.askme import ledger as askme_ledger
from api.localdb import maintenance, migrate
from api.localdb.identity import make_key_check

postgres = pytest.mark.postgres
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "localdb" / "migrations"
FILE = MIGRATIONS / "0013_askme.sql"
STORE_KEY = bytes(range(70, 102))
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER",
                    "MAINTAIN")
NEW_TABLES = ("askme_conversation", "askme_turn", "askme_setting", "sharing_state",
              "askme_chunk", "askme_index_state", "ai_share_log", "ai_share_completion",
              "askme_ledger_staging")
CONSENT_CLASSES = ("consent_global_on", "consent_global_off", "consent_conversation_on",
                   "consent_conversation_off", "sharing_stopped", "sharing_resumed")


def code_lines(path: Path) -> str:
    return "\n".join(line.split("--", 1)[0] for line in path.read_text("utf-8").splitlines())


# --------------------------------------------------------------------------- file (Docker-free)


def test_0013_is_the_next_contiguous_transactional_file():
    loaded = migrate.load_migrations(MIGRATIONS)
    labels = [m.label for m in loaded]
    assert labels[11:13] == ["0012_exam_plan", "0013_askme"]
    migration = loaded[12]
    assert migration.version == 13 and migration.transactional
    assert migration.checksum == migrate.checksum(FILE.read_bytes())
    assert b"\r\n" not in FILE.read_bytes()


def test_0013_creates_only_its_tables_and_indexes_and_alters_nothing():
    text = code_lines(FILE)
    created = re.findall(r"\bCREATE\s+(TABLE|INDEX)\s+([\w.]+)", text)
    assert [name for kind, name in created if kind == "TABLE"] == [
        f"health.{table}" for table in NEW_TABLES]
    assert [name for kind, name in created if kind == "INDEX"] == [
        "askme_conversation_updated", "askme_turn_pending", "askme_chunk_journal",
        "askme_chunk_document"]
    without_grants = re.sub(r"\b(?:GRANT|REVOKE)\b[^;]*;", "", text)
    assert not re.search(r"\b(?:ALTER|DROP|UPDATE|DELETE\s+FROM|TRUNCATE|COMMENT)\b",
                         without_grants, re.IGNORECASE)
    assert re.findall(r"\bINSERT\s+INTO\s+([\w.]+)", text) == ["health.sharing_state"]
    assert re.findall(r"\b((?:GRANT|REVOKE)\s+[^;]+);", text) == [
        "REVOKE UPDATE, DELETE ON TABLE health.ai_share_log FROM phi_app",
        "REVOKE UPDATE, DELETE ON TABLE health.ai_share_completion FROM phi_app",
        "REVOKE INSERT, DELETE ON TABLE health.sharing_state FROM phi_app",
        "REVOKE INSERT, UPDATE ON TABLE health.askme_ledger_staging FROM phi_app",
        "GRANT MAINTAIN ON TABLE health.askme_turn, health.askme_conversation TO phi_app",
    ]
    for match in re.finditer(r"\b(?:CHECK|PRIMARY KEY|UNIQUE|REFERENCES)\b", text):
        assert re.search(r"CONSTRAINT\s+\w+\s*$", text[:match.start()]), (
            text[max(0, match.start() - 80):match.end()])


def test_the_ledger_staging_check_accepts_exactly_the_ledger_entry_format():
    pattern = "".join(re.findall(r"'([^']*)'", re.search(
        r"askme_ledger_staging_entry_check CHECK \(entry ~ \((.*?)\)\)", code_lines(FILE),
        re.DOTALL).group(1)))
    entries = [askme_ledger.Entry(T0, None), askme_ledger.Entry(T0, uuid.uuid4())]
    for entry in entries:
        assert re.fullmatch(pattern, entry.text)
    assert not re.fullmatch(pattern, entries[1].text.upper())


# --------------------------------------------------------------------------- databases


@dataclass
class Db:
    name: str
    conninfo: str = field(repr=False)
    passwords: dict = field(repr=False)

    def connect(self, role: str | None = None, **kwargs) -> psycopg.Connection:
        kwargs.setdefault("autocommit", True)
        target = self.conninfo if role is None else make_conninfo(
            self.conninfo, user=role, password=self.passwords[role])
        return psycopg.connect(target, connect_timeout=10, **kwargs)


def give_to(server, name: str, owner: str) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
            sql.Identifier(name), sql.Identifier(owner)))


def initialise() -> migrate.InitializeIdentity:
    return migrate.InitializeIdentity("test", lambda instance: make_key_check(STORE_KEY, instance))


def apply(conn, **kwargs) -> str:
    out = io.StringIO()
    code = migrate.apply(conn, MIGRATIONS, expect_class="test", no_backup=True, out=out, **kwargs)
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


@pytest.fixture(scope="module")
def template(postgres_server, postgres_roles) -> Iterator[str]:
    def init(database) -> None:
        give_to(postgres_server, database.name, postgres_roles.migrator)
        with Db(database.name, database.conninfo, dict(postgres_roles.passwords)).connect(
            postgres_roles.migrator
        ) as conn:
            apply(conn, initialize=initialise())

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


def new_db(server, roles, template_name: str | None) -> Db:
    database = server.create_database(template=template_name)
    give_to(server, database.name, roles.migrator)
    return Db(database.name, database.conninfo, dict(roles.passwords))


@pytest.fixture
def db(postgres_server, postgres_roles, template) -> Iterator[Db]:
    database = new_db(postgres_server, postgres_roles, template)
    yield database
    postgres_server.drop_database(database.name)


@pytest.fixture
def empty_db(postgres_server, postgres_roles) -> Iterator[Db]:
    database = new_db(postgres_server, postgres_roles, None)
    yield database
    postgres_server.drop_database(database.name)


@dataclass
class Shared:
    app: psycopg.Connection
    migrator: psycopg.Connection
    document: uuid.UUID
    entry: uuid.UUID
    conversation: uuid.UUID
    share: uuid.UUID


@pytest.fixture(scope="module")
def shared(postgres_server, postgres_roles, template) -> Iterator[Shared]:
    database = new_db(postgres_server, postgres_roles, template)
    try:
        with database.connect(postgres_roles.app) as conn:
            parents = seed_parents(conn)
        app = database.connect(postgres_roles.app, autocommit=False)
        migrator = database.connect(postgres_roles.migrator, autocommit=False)
        try:
            yield Shared(app, migrator, *parents)
        finally:
            app.close()
            migrator.close()
    finally:
        postgres_server.drop_database(database.name)


@pytest.fixture
def tx(shared) -> Iterator[Shared]:
    try:
        yield shared
    finally:
        shared.app.rollback()
        shared.migrator.rollback()


def insert(conn, table: str, row: dict) -> None:
    columns = list(row)
    conn.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier("health", table),
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() * len(columns))),
        [row[c] for c in columns])


def sealed(size: int = 40) -> bytes:
    """Stand-in ciphertext: random bytes of a sealed column's length. Synthetic only."""
    return os.urandom(size)


def seed_parents(conn) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    document, entry, conversation, share = (uuid.uuid4() for _ in range(4))
    conn.execute(
        "INSERT INTO health.clinical_document (document_id, byte_size, category, title, filename,"
        " media_type, content_key) VALUES (%s, 10, 'lab', 'Synthetic panel', 'synthetic.pdf',"
        " 'application/pdf', %s)", (document, os.urandom(32)))
    conn.execute(
        "INSERT INTO health.journal_entry (entry_id, entry_date, revision, entry_enc)"
        " VALUES (%s, DATE '2026-12-01', 1, %s)", (entry, sealed()))
    insert(conn, "askme_conversation", conversation_row(conversation_id=conversation))
    insert(conn, "ai_share_log", share_row(share_id=share))
    return document, entry, conversation, share


def conversation_row(**changes) -> dict:
    return {"conversation_id": uuid.uuid4(), "revision": 1, "turn_count": 0,
            "conversation_enc": sealed(), **changes}


def turn_row(conversation: uuid.UUID, **changes) -> dict:
    return {"turn_id": uuid.uuid4(), "conversation_id": conversation, "ordinal": 1,
            "pending": True, "seal_revision": 1, "turn_enc": sealed(), **changes}


def setting_row(**changes) -> dict:
    return {"slot": True, "revision": 1, "setting_enc": sealed(), **changes}


def chunk_row(document: uuid.UUID | None, entry: uuid.UUID | None, **changes) -> dict:
    return {"chunk_id": uuid.uuid4(), "journal_entry_id": entry, "document_id": document,
            "source_stamp": "r1", "ordinal": 0, "page": 1, "model_tag": "me5l1024",
            "chunk_version": "k1", "vector_enc": sealed(4124), "text_enc": sealed(60), **changes}


def index_state_row(document: uuid.UUID, **changes) -> dict:
    return {"document_id": document, "source_stamp": "r1", "outcome": "indexed", **changes}


def share_row(**changes) -> dict:
    return {"share_id": uuid.uuid4(), "feature": "askme", "step": "answer",
            "model": "synthetic/model", "provider_policy": "zdr", "result_ids": None,
            "field_classes": ["lab_result", "journal_text"], "item_count": 4,
            "question_chars": 37, "turn": 1, **changes}


def consent_row(**changes) -> dict:
    """N4: the only shape a consent or sharing row may have."""
    return share_row(**{"step": "consent", "model": "none", "provider_policy": "none",
                        "field_classes": ["consent_global_on"], "item_count": 0,
                        "question_chars": 0, "turn": None, **changes})


def completion_row(share: uuid.UUID, **changes) -> dict:
    return {"share_id": share, "status": "sent", "attempts": 1,
            "providers": ["synthetic-provider"], "cost_usd": 0.001234, **changes}


def staging_row(**changes) -> dict:
    return {"ordinal": 1, "entry": askme_ledger.Entry(T0, uuid.uuid4()).text,
            "mac": os.urandom(32), "key_generation": "0123456789abcdef", **changes}


# --------------------------------------------------------------------------- constraint cases

CHECK, UNIQUE, FOREIGN = "23514", "23505", "23503"
APP, MIGRATOR = "app", "migrator"


@dataclass(frozen=True)
class Case:
    id: str
    table: str
    build: object  # (Shared) -> dict
    sqlstate: str
    constraint: str
    first: object = None  # (Shared) -> dict inserted before, for uniqueness cases
    role: str = APP


def C(constraint: str, table: str, build, sqlstate: str = CHECK, *, label: str = "",
      first=None, role: str = APP) -> Case:
    return Case(f"{constraint}[{label}]", table, build, sqlstate, constraint, first, role)


def conv_case(constraint, label, sqlstate=CHECK, **changes):
    return C(constraint, "askme_conversation", lambda s: conversation_row(**changes), sqlstate,
             label=label)


def turn_case(constraint, label, sqlstate=CHECK, **changes):
    return C(constraint, "askme_turn", lambda s: turn_row(s.conversation, **changes), sqlstate,
             label=label)


def chunk_case(constraint, label, sqlstate=CHECK, *, source="document", **changes):
    def build(s):
        document = s.document if source in ("document", "both") else None
        entry = s.entry if source in ("journal", "both") else None
        return chunk_row(document, entry, **changes)

    return C(constraint, "askme_chunk", build, sqlstate, label=label)


def share_case(constraint, label, sqlstate=CHECK, *, consent=False, **changes):
    builder = consent_row if consent else share_row
    return C(constraint, "ai_share_log", lambda s: builder(**changes), sqlstate, label=label)


CASES = [
    conv_case("askme_conversation_revision_check", "revision 0", revision=0),
    conv_case("askme_conversation_turn_count_check", "turn_count -1", turn_count=-1),
    conv_case("askme_conversation_turn_count_check", "turn_count 201", turn_count=201),
    conv_case("askme_conversation_conversation_enc_check", "28 bytes",
              conversation_enc=sealed(28)),
    conv_case("askme_conversation_conversation_enc_check", "4125 bytes",
              conversation_enc=sealed(4125)),
    C("askme_conversation_pkey", "askme_conversation",
      lambda s: conversation_row(conversation_id=s.conversation), UNIQUE, label="repeat"),
    turn_case("askme_turn_ordinal_check", "ordinal 0", ordinal=0),
    turn_case("askme_turn_ordinal_check", "ordinal 201", ordinal=201),
    turn_case("askme_turn_seal_revision_check", "seal 3", seal_revision=3),
    turn_case("askme_turn_seal_revision_check", "seal 0", seal_revision=0),
    turn_case("askme_turn_turn_enc_check", "28 bytes", turn_enc=sealed(28)),
    turn_case("askme_turn_turn_enc_check", "131101 bytes", turn_enc=sealed(131101)),
    turn_case("askme_turn_conversation_id_fkey", "no conversation", FOREIGN,
              conversation_id=uuid.UUID(int=1)),
    C("askme_turn_conversation_id_ordinal_key", "askme_turn",
      lambda s: turn_row(s.conversation, ordinal=7), UNIQUE, label="same ordinal",
      first=lambda s: turn_row(s.conversation, ordinal=7)),
    C("askme_turn_pkey", "askme_turn", lambda s: turn_row(s.conversation, ordinal=9,
                                                          turn_id=uuid.UUID(int=77)),
      UNIQUE, label="repeat", first=lambda s: turn_row(s.conversation, ordinal=8,
                                                       turn_id=uuid.UUID(int=77))),
    C("askme_setting_slot_check", "askme_setting", lambda s: setting_row(slot=False),
      label="slot false"),
    C("askme_setting_revision_check", "askme_setting", lambda s: setting_row(revision=0),
      label="revision 0"),
    C("askme_setting_setting_enc_check", "askme_setting",
      lambda s: setting_row(setting_enc=sealed(28)), label="28 bytes"),
    C("askme_setting_setting_enc_check", "askme_setting",
      lambda s: setting_row(setting_enc=sealed(16413)), label="16413 bytes"),
    C("askme_setting_pkey", "askme_setting", lambda s: setting_row(), UNIQUE,
      label="second row", first=lambda s: setting_row()),
    # sharing_state already holds its one row (seeded by 0013); phi_app cannot insert at all.
    C("sharing_state_pkey", "sharing_state", lambda s: {"revision": 1}, UNIQUE,
      label="second row", role=MIGRATOR),
    C("sharing_state_slot_check", "sharing_state", lambda s: {"slot": False, "revision": 1},
      label="slot false", role=MIGRATOR),
    C("sharing_state_revision_check", "sharing_state", lambda s: {"revision": 0},
      label="revision 0", role=MIGRATOR),
    chunk_case("askme_chunk_check", "no source", source="none"),
    chunk_case("askme_chunk_check", "two sources", source="both"),
    chunk_case("askme_chunk_source_stamp_check", "empty stamp", source_stamp=""),
    chunk_case("askme_chunk_source_stamp_check", "41 chars", source_stamp="s" * 41),
    chunk_case("askme_chunk_ordinal_check", "ordinal -1", ordinal=-1),
    chunk_case("askme_chunk_page_check", "page 0", page=0),
    chunk_case("askme_chunk_model_tag_check", "other model", model_tag="me5l768"),
    chunk_case("askme_chunk_chunk_version_check", "other version", chunk_version="k2"),
    chunk_case("askme_chunk_vector_enc_check", "4123 bytes", vector_enc=sealed(4123)),
    chunk_case("askme_chunk_vector_enc_check", "4125 bytes", vector_enc=sealed(4125)),
    chunk_case("askme_chunk_text_enc_check", "28 bytes", text_enc=sealed(28)),
    chunk_case("askme_chunk_text_enc_check", "8221 bytes", text_enc=sealed(8221)),
    chunk_case("askme_chunk_document_id_fkey", "no document", FOREIGN,
               document_id=uuid.UUID(int=2)),
    chunk_case("askme_chunk_journal_entry_id_fkey", "no entry", FOREIGN, source="journal",
               journal_entry_id=uuid.UUID(int=3)),
    C("askme_chunk_pkey", "askme_chunk", lambda s: chunk_row(s.document, None,
                                                             chunk_id=uuid.UUID(int=4)),
      UNIQUE, label="repeat", first=lambda s: chunk_row(s.document, None,
                                                        chunk_id=uuid.UUID(int=4))),
    C("askme_index_state_outcome_check", "askme_index_state",
      lambda s: index_state_row(s.document, outcome="pending"), label="pending"),
    C("askme_index_state_document_id_fkey", "askme_index_state",
      lambda s: index_state_row(uuid.UUID(int=5)), FOREIGN, label="no document"),
    C("askme_index_state_pkey", "askme_index_state", lambda s: index_state_row(s.document),
      UNIQUE, label="repeat", first=lambda s: index_state_row(s.document)),
    # N4: every other shape of a consent row is refused (consent_shape sorts first).
    share_case("ai_share_log_consent_shape_check", "model", consent=True, model="m/x"),
    share_case("ai_share_log_consent_shape_check", "policy", consent=True,
               provider_policy="zdr"),
    share_case("ai_share_log_consent_shape_check", "question chars", consent=True,
               question_chars=12),
    share_case("ai_share_log_consent_shape_check", "items", consent=True, item_count=3),
    share_case("ai_share_log_consent_shape_check", "result ids", consent=True,
               result_ids=[uuid.uuid4()]),
    share_case("ai_share_log_consent_shape_check", "turn", consent=True, turn=1),
    share_case("ai_share_log_consent_shape_check", "two classes", consent=True,
               field_classes=["consent_global_on", "sharing_stopped"]),
    share_case("ai_share_log_consent_shape_check", "no class", consent=True, field_classes=[]),
    share_case("ai_share_log_consent_shape_check", "data class", consent=True,
               field_classes=["lab_result"]),
    share_case("ai_share_log_consent_shape_check", "null class", consent=True,
               field_classes=[None]),
    *(share_case("ai_share_log_consent_step_check", f"{klass} on answer",
                 field_classes=["lab_result", klass]) for klass in CONSENT_CLASSES),
    share_case("ai_share_log_feature_check", "feature", feature="ask_ai"),
    share_case("ai_share_log_field_classes_check", "unknown class",
               field_classes=["lab_result", "free_text"]),
    share_case("ai_share_log_field_classes_check", "null element", field_classes=[None]),
    share_case("ai_share_log_item_count_check", "items 1001", item_count=1001),
    share_case("ai_share_log_item_count_check", "items -1", item_count=-1),
    share_case("ai_share_log_question_chars_check", "chars 2001", question_chars=2001),
    share_case("ai_share_log_step_check", "step", step="send"),
    share_case("ai_share_log_turn_check", "turn 0", turn=0),
    share_case("ai_share_log_turn_check", "turn 201", turn=201),
    C("ai_share_log_pkey", "ai_share_log", lambda s: share_row(share_id=s.share), UNIQUE,
      label="repeat"),
    C("ai_share_completion_status_check", "ai_share_completion",
      lambda s: completion_row(s.share, status="ok"), label="status"),
    C("ai_share_completion_attempts_check", "ai_share_completion",
      lambda s: completion_row(s.share, attempts=4), label="attempts 4"),
    C("ai_share_completion_attempts_check", "ai_share_completion",
      lambda s: completion_row(s.share, attempts=-1), label="attempts -1"),
    C("ai_share_completion_share_id_fkey", "ai_share_completion",
      lambda s: completion_row(uuid.UUID(int=6)), FOREIGN, label="no log row"),
    C("ai_share_completion_pkey", "ai_share_completion", lambda s: completion_row(s.share),
      UNIQUE, label="repeat", first=lambda s: completion_row(s.share)),
    C("askme_ledger_staging_ordinal_check", "askme_ledger_staging",
      lambda s: staging_row(ordinal=0), label="ordinal 0", role=MIGRATOR),
    C("askme_ledger_staging_entry_check", "askme_ledger_staging",
      lambda s: staging_row(entry="2026-12-12T09:00:00Z ALL"), label="no microseconds",
      role=MIGRATOR),
    C("askme_ledger_staging_entry_check", "askme_ledger_staging",
      lambda s: staging_row(entry=askme_ledger.Entry(T0, None).text + " x"), label="trailing",
      role=MIGRATOR),
    C("askme_ledger_staging_entry_check", "askme_ledger_staging",
      lambda s: staging_row(entry=askme_ledger.Entry(T0, uuid.uuid4()).text.upper()),
      label="upper case", role=MIGRATOR),
    C("askme_ledger_staging_mac_check", "askme_ledger_staging",
      lambda s: staging_row(mac=os.urandom(31)), label="31 bytes", role=MIGRATOR),
    C("askme_ledger_staging_key_generation_check", "askme_ledger_staging",
      lambda s: staging_row(key_generation="0123456789ABCDEF"), label="upper", role=MIGRATOR),
    C("askme_ledger_staging_pkey", "askme_ledger_staging", lambda s: staging_row(), UNIQUE,
      label="repeat", first=lambda s: staging_row(), role=MIGRATOR),
]


def connection(s: Shared, role: str) -> psycopg.Connection:
    return s.migrator if role == MIGRATOR else s.app


@postgres
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_constraint_rejects_invalid_insert(tx, case):
    conn = connection(tx, case.role)
    if case.first is not None:
        insert(conn, case.table, case.first(tx))
    with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
        insert(conn, case.table, case.build(tx))
    error = excinfo.value
    assert (error.sqlstate, error.diag.constraint_name) == (case.sqlstate, case.constraint)


VALID = {
    "askme_conversation": lambda s: conversation_row(conversation_enc=sealed(4124)),
    "askme_turn": lambda s: turn_row(s.conversation, ordinal=200, seal_revision=2,
                                     pending=False, turn_enc=sealed(131100)),
    "askme_setting": lambda s: setting_row(setting_enc=sealed(16412)),
    "askme_chunk": lambda s: chunk_row(None, s.entry, page=None, text_enc=sealed(8220)),
    "askme_index_state": lambda s: index_state_row(s.document, outcome="no_text"),
    "ai_share_log": lambda s: share_row(item_count=0, question_chars=0, field_classes=[],
                                        turn=None, result_ids=[uuid.uuid4()]),
    "ai_share_completion": lambda s: completion_row(s.share, attempts=0, providers=[],
                                                    cost_usd=None),
    "askme_ledger_staging": lambda s: staging_row(entry=askme_ledger.Entry(T0, None).text),
}


@postgres
@pytest.mark.parametrize("table", sorted(VALID))
def test_boundary_rows_insert(tx, table):
    insert(connection(tx, MIGRATOR if table == "askme_ledger_staging" else APP), table,
           VALID[table](tx))


@postgres
@pytest.mark.parametrize("klass", CONSENT_CLASSES)
def test_every_consent_class_is_a_valid_n4_row(tx, klass):
    for feature in ("askme", "research_chat"):
        insert(tx.app, "ai_share_log", consent_row(field_classes=[klass], feature=feature))


@postgres
def test_every_0013_constraint_has_a_failing_insert_case(shared):
    rows = shared.migrator.execute(
        "SELECT c.conname FROM pg_constraint c WHERE c.contype <> 'n'"
        " AND c.conrelid = ANY(%s::regclass[])",
        ([f"health.{table}" for table in NEW_TABLES],)).fetchall()
    shared.migrator.rollback()
    present = {row[0] for row in rows}
    covered = {case.constraint for case in CASES}
    assert present == covered


@postgres
def test_not_null_columns_reject_null(tx):
    for table, build in VALID.items():
        conn = connection(tx, MIGRATOR if table == "askme_ledger_staging" else APP)
        columns = [row[0] for row in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
            " AND NOT attisdropped AND attnotnull", (f"health.{table}",))]
        assert columns, table
        for column in columns:
            with pytest.raises(psycopg.Error) as excinfo, conn.transaction():
                insert(conn, table, {**build(tx), column: None})
            assert excinfo.value.sqlstate == "23502", (table, column)


# --------------------------------------------------------------------------- grants (C4, M2a, M6)

EXPECTED = {
    "askme_conversation": {"SELECT", "INSERT", "UPDATE", "DELETE", "MAINTAIN"},
    "askme_turn": {"SELECT", "INSERT", "UPDATE", "DELETE", "MAINTAIN"},
    "askme_setting": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "askme_chunk": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "askme_index_state": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "ai_share_log": {"SELECT", "INSERT"},
    "ai_share_completion": {"SELECT", "INSERT"},
    "sharing_state": {"SELECT", "UPDATE"},
    "askme_ledger_staging": {"SELECT", "DELETE"},
}


@postgres
def test_phi_app_privileges_follow_c4(db):
    assert set(EXPECTED) == set(NEW_TABLES)
    with db.connect() as conn:
        for table, expected in EXPECTED.items():
            held = {privilege for privilege in TABLE_PRIVILEGES if conn.execute(
                "SELECT has_table_privilege('phi_app', %s, %s)",
                (f"health.{table}", privilege)).fetchone()[0]}
            assert held == expected, table
            owner, public = conn.execute(
                "SELECT c.relowner::regrole::text, (SELECT count(*) FROM"
                " aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a"
                " WHERE a.grantee = 0) FROM pg_class c WHERE c.oid = %s::regclass",
                (f"health.{table}",)).fetchone()
            assert (owner, public) == ("phi_migrator", 0), table


WRITES_REFUSED = {
    "update share log": "UPDATE health.ai_share_log SET item_count = 0",
    "delete share log": "DELETE FROM health.ai_share_log",
    "update completion": "UPDATE health.ai_share_completion SET attempts = 0",
    "delete completion": "DELETE FROM health.ai_share_completion",
    "insert latch": "INSERT INTO health.sharing_state (slot, revision) VALUES (true, 2)",
    "delete latch": "DELETE FROM health.sharing_state",
    "insert staging": "INSERT INTO health.askme_ledger_staging (ordinal, entry, mac,"
                      " key_generation) VALUES (9, '2026-12-12T09:00:00.000000Z ALL',"
                      " '\\x" + "00" * 32 + "', '0123456789abcdef')",
    "update staging": "UPDATE health.askme_ledger_staging SET ordinal = ordinal",
    "truncate conversations": "TRUNCATE health.askme_conversation CASCADE",
    "vacuum full": "VACUUM FULL health.ai_share_log",
}


@postgres
@pytest.mark.parametrize("statement", WRITES_REFUSED.values(), ids=WRITES_REFUSED.keys())
def test_phi_app_cannot_change_the_share_log_latch_rows_or_staging(db, statement):
    with db.connect("phi_app") as conn:
        if statement.startswith("VACUUM"):
            # VACUUM without the right is skipped with a warning, not an error.
            assert not conn.execute(
                "SELECT has_table_privilege('health.ai_share_log', 'MAINTAIN')").fetchone()[0]
            return
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute(statement)
        assert excinfo.value.sqlstate == "42501"


@postgres
def test_phi_app_updates_the_latch_deletes_staging_and_vacuums_after_delete_all(db):
    with db.connect("phi_migrator") as conn:
        conn.execute("INSERT INTO health.askme_ledger_staging (ordinal, entry, mac,"
                     " key_generation) VALUES (1, %s, %s, '0123456789abcdef')",
                     (askme_ledger.Entry(T0, None).text, os.urandom(32)))
    with db.connect("phi_app") as conn:
        assert conn.execute("SELECT slot, stopped, revision FROM health.sharing_state"
                            ).fetchall() == [(True, False, 1)]
        conn.execute("UPDATE health.sharing_state SET stopped = true, changed_at = now(),"
                     " revision = revision + 1 WHERE revision = 1")
        assert conn.execute("SELECT stopped, revision FROM health.sharing_state").fetchone() == (
            True, 2)
        assert conn.execute("DELETE FROM health.askme_ledger_staging").rowcount == 1
        for _ in range(3):
            insert(conn, "askme_conversation", conversation_row())
        conn.execute("DELETE FROM health.askme_conversation")
        # VACUUM without the right only warns and skips the table, so watch the notices.
        notices: list[str] = []
        conn.add_notice_handler(lambda notice: notices.append(notice.message_primary or ""))
        conn.execute("VACUUM health.askme_turn, health.askme_conversation")
        assert not [text for text in notices if "skipping" in text]
        conn.execute("VACUUM health.askme_setting")  # control: no MAINTAIN here
        assert [text for text in notices if "skipping" in text]


# --------------------------------------------------------------------------- cascades


@postgres
def test_turns_go_with_their_conversation_and_chunks_with_their_source(db):
    with db.connect("phi_app") as conn:
        document, entry, conversation, share = seed_parents(conn)
        for ordinal in (1, 2, 3):
            insert(conn, "askme_turn", turn_row(conversation, ordinal=ordinal))
        insert(conn, "askme_chunk", chunk_row(document, None))
        insert(conn, "askme_chunk", chunk_row(None, entry))
        insert(conn, "askme_index_state", index_state_row(document))
        insert(conn, "ai_share_completion", completion_row(share))
        conn.execute("DELETE FROM health.askme_conversation WHERE conversation_id = %s",
                     (conversation,))
        assert conn.execute("SELECT count(*) FROM health.askme_turn").fetchone()[0] == 0
        conn.execute("DELETE FROM health.journal_entry WHERE entry_id = %s", (entry,))
        assert conn.execute("SELECT count(*) FROM health.askme_chunk WHERE journal_entry_id"
                            " IS NOT NULL").fetchone()[0] == 0
        conn.execute("DELETE FROM health.clinical_document WHERE document_id = %s", (document,))
        assert conn.execute("SELECT count(*) FROM health.askme_chunk").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM health.askme_index_state").fetchone()[0] == 0
        # The share log has no conversation ID and outlives the conversation (AM-D4).
        assert conn.execute("SELECT count(*) FROM health.ai_share_log").fetchone()[0] == 1
    with db.connect("phi_migrator") as conn, pytest.raises(psycopg.Error) as excinfo:
        conn.execute("DELETE FROM health.ai_share_log WHERE share_id = %s", (share,))
    assert excinfo.value.diag.constraint_name == "ai_share_completion_share_id_fkey"


@postgres
def test_owner_text_is_only_in_sealed_columns(db):
    with db.connect() as conn:
        columns = conn.execute(
            "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod)"
            " FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
            " WHERE c.oid = ANY(%s::regclass[]) AND a.attnum > 0 AND NOT a.attisdropped"
            " AND format_type(a.atttypid, a.atttypmod) IN ('text', 'text[]', 'jsonb', 'bytea')"
            " ORDER BY 1, 2", ([f"health.{t}" for t in NEW_TABLES],)).fetchall()
    assert columns == [
        ("ai_share_completion", "providers", "text[]"),
        ("ai_share_completion", "status", "text"),
        ("ai_share_log", "feature", "text"),
        ("ai_share_log", "field_classes", "text[]"),
        ("ai_share_log", "model", "text"),
        ("ai_share_log", "provider_policy", "text"),
        ("ai_share_log", "step", "text"),
        ("askme_chunk", "chunk_version", "text"),
        ("askme_chunk", "model_tag", "text"),
        ("askme_chunk", "source_stamp", "text"),
        ("askme_chunk", "text_enc", "bytea"),
        ("askme_chunk", "vector_enc", "bytea"),
        ("askme_conversation", "conversation_enc", "bytea"),
        ("askme_index_state", "outcome", "text"),
        ("askme_index_state", "source_stamp", "text"),
        ("askme_ledger_staging", "entry", "text"),
        ("askme_ledger_staging", "key_generation", "text"),
        ("askme_ledger_staging", "mac", "bytea"),
        ("askme_setting", "setting_enc", "bytea"),
        ("askme_turn", "turn_enc", "bytea"),
    ]


# --------------------------------------------------------------------------- 0013 alters nothing


def catalogue(conn) -> dict:
    new = list(NEW_TABLES)
    return {
        "columns": conn.execute(
            "SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod),"
            " a.attnotnull FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'health'"
            " AND c.relkind IN ('r', 'v') AND a.attnum > 0 AND NOT a.attisdropped"
            " AND c.relname <> ALL(%s) ORDER BY 1, 2", (new,)).fetchall(),
        "constraints": conn.execute(
            "SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid)"
            " FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace"
            " JOIN pg_class r ON r.oid = c.conrelid"
            " WHERE n.nspname = 'health' AND r.relname <> ALL(%s) ORDER BY 1, 2",
            (new,)).fetchall(),
        "grants": conn.execute(
            "SELECT c.relname, c.relacl::text FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health' AND c.relname <> ALL(%s)"
            " AND c.relkind IN ('r', 'v', 'S') ORDER BY 1", (new,)).fetchall(),
        "files": conn.execute(
            "SELECT c.relname, pg_relation_filenode(c.oid) FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'health' AND c.relkind = 'r'"
            " AND c.relname <> ALL(%s) ORDER BY 1", (new,)).fetchall(),
    }


@postgres
def test_0013_alters_no_earlier_table_and_keeps_every_row(empty_db, postgres_roles):
    with empty_db.connect(postgres_roles.migrator) as conn:
        apply(conn, initialize=initialise(), target=12)
    with empty_db.connect(postgres_roles.app) as conn:
        seed_parents_before_0013(conn)
    with empty_db.connect(postgres_roles.migrator) as conn:
        assert conn.execute("SELECT to_regclass('health.askme_turn')").fetchone()[0] is None
        before = catalogue(conn)
        rows = conn.execute("SELECT * FROM health.journal_entry ORDER BY 1").fetchall()
        assert "applied 0013_askme" in apply(conn, target=13)
        assert catalogue(conn) == before
        assert conn.execute("SELECT * FROM health.journal_entry ORDER BY 1").fetchall() == rows
        assert conn.execute("SELECT count(*) FROM health.sharing_state").fetchone()[0] == 1
        apply(conn)  # later migrations (0014_ocr_agreement onward)
        assert migrate.status(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
    with empty_db.connect(postgres_roles.app) as conn:
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK


def seed_parents_before_0013(conn) -> None:
    conn.execute(
        "INSERT INTO health.journal_entry (entry_id, entry_date, revision, entry_enc)"
        " VALUES (%s, %s, 1, %s)", (uuid.uuid4(), date(2026, 11, 30), sealed()))


# --------------------------------------------------------------------------- reset (7.6, N2)


def seed_askme(conn) -> dict[str, int]:
    document, entry, conversation, share = seed_parents(conn)
    insert(conn, "askme_turn", turn_row(conversation))
    insert(conn, "askme_setting", setting_row())
    insert(conn, "askme_chunk", chunk_row(document, None))
    insert(conn, "askme_chunk", chunk_row(None, entry))
    insert(conn, "askme_index_state", index_state_row(document))
    insert(conn, "ai_share_completion", completion_row(share))
    insert(conn, "ai_share_log", consent_row())
    return counts(conn)


def counts(conn) -> dict[str, int]:
    return {table: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
        sql.Identifier("health", table))).fetchone()[0] for table in NEW_TABLES}


def test_reset_scopes_name_the_askme_tables():
    assert maintenance.RESET_SCOPES["askme"] == (
        "askme_turn", "askme_conversation", "askme_setting", "askme_chunk", "askme_index_state")
    assert maintenance.RESET_LABELS["askme"] == "Ask me conversations and settings"
    for scope in ("clinical", "journal"):
        assert maintenance.RESET_DERIVED[scope] == ("askme_chunk", "askme_index_state")
        assert {"askme_chunk", "askme_index_state"} <= set(maintenance.reset_tables({scope}))
        assert "askme_conversation" not in maintenance.reset_tables({scope})
    both = maintenance.reset_tables({"clinical", "journal", "askme"})
    assert len(both) == len(set(both))
    assert {"ai_share_log", "ai_share_completion", "sharing_state",
            "askme_ledger_staging"} <= set(maintenance.RESET_KEPT)
    assert maintenance.CONVERSATION_SCOPES == {"askme"}


@postgres
def test_the_askme_reset_needs_the_ledger_first_and_keeps_the_share_record(db, tmp_path):
    with db.connect("phi_app") as conn:
        before = seed_askme(conn)
    book = askme_ledger.AskMeLedger(tmp_path / askme_ledger.FILE_NAME, STORE_KEY)
    with db.connect("phi_migrator") as conn:
        listed = [t for scope in maintenance.RESET_SCOPES.values() for t in scope]
        assert sorted(listed + list(maintenance.RESET_KEPT)) == sorted(
            maintenance.store_tables(conn, "health"))
        with pytest.raises(maintenance.LedgerRefusal) as refused:
            maintenance.clear_scopes(conn, {"askme"})
        assert refused.value.code == "ledger_unavailable"

        def broken(_scopes):
            raise askme_ledger.LedgerError("ledger_unreadable")

        with pytest.raises(maintenance.LedgerRefusal):
            maintenance.clear_scopes(conn, {"apple", "askme"}, record_reset=broken)
        assert counts(conn) == before  # refused before anything was truncated
        assert not book.path.exists()
        maintenance.clear_scopes(conn, {"askme"}, record_reset=book.record_reset)
        after = counts(conn)
        for table in maintenance.RESET_SCOPES["askme"]:
            assert after[table] == 0, table
        for table in ("ai_share_log", "ai_share_completion", "sharing_state",
                      "askme_ledger_staging"):
            assert after[table] == before[table], table
        assert [entry.target for entry in book.read().entries] == [None]
        assert maintenance.remaining_rows(conn, {"askme"}) == 0


@postgres
def test_clinical_and_journal_resets_clear_the_derived_index_without_the_ledger(db):
    with db.connect("phi_app") as conn:
        seed_askme(conn)
    with db.connect("phi_migrator") as conn:
        assert maintenance.clear_scopes(conn, {"journal"}) == 0
        after = counts(conn)
        assert after["askme_chunk"] == after["askme_index_state"] == 0
        assert after["askme_conversation"] == after["askme_turn"] == 1
        assert after["askme_setting"] == 1
    with db.connect("phi_app") as conn:
        document, _, _, _ = seed_parents(conn)
        insert(conn, "askme_chunk", chunk_row(document, None))
        insert(conn, "askme_index_state", index_state_row(document))
    with db.connect("phi_migrator") as conn:
        maintenance.clear_scopes(conn, {"clinical"})
        after = counts(conn)
        assert after["askme_chunk"] == after["askme_index_state"] == 0
        assert after["askme_conversation"] == 2
        assert maintenance.remaining_rows(conn, {"clinical"}) == 0
