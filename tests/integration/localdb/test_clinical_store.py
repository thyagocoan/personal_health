"""The PostgreSQL ClinicalStore against the SQLite one (STORAGE-07).

Acceptance (docs/architecture/LOCAL_STORAGE.md 2.3, 2.4, 4.2 and 9.1 M1, M2, L1, L6): every
section 4.2 method, the cross-check with its AI drafts, the insert-only send log and the calendar
entries; document bytes round-trip exactly; the 404, 409 (stale AI draft included) and 422
answers match the SQLite store; the "Review this test request" item is stored with origin
'review-request'; payloads are byte-for-byte those of the SQLite store for the same input.

Differential tests drive both stores with the same input, the same frozen clock and the same
sequence of random identifiers, and give the PostgreSQL store the SQLite store's identity key so
that derived identifiers (checklist items, calendar entries) are equal too. Payloads are then
compared as serialised JSON, key order included. The route-level test serves the real clinical
router over each store and compares every status code and body.

Known differences, kept out of the parity inputs and tested on their own: a result longer than a
saved result may hold is refused (422) when the owner approves it and left pending by the
cross-check; a send's first outcome is kept; ``date_source`` sits at the end of a document
summary after the owner changed a date.

Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only; the cross-check uses
a fake transport and a temporary configuration file, never the checkout's ``.env``.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import http.client
import inspect
import io
import json
import secrets
import shutil
import sqlite3
from base64 import b64encode
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hmac import digest
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, HTTPException
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api import clinical_exams, openrouter_client, panel_crosscheck, personal_clinical
from api.clinical_exams import PageImage
from api.localdb import clinical_store as store_module
from api.localdb import migrate
from api.localdb.clinical_store import ClinicalRecordRejected, ClinicalStore
from api.localdb.config import PostgresSettings
from api.localdb.contracts import ClinicalStoreContract, LocalStorageError, StorageRejected
from api.localdb.identity import make_key_check
from api.localdb.pool import LocalPool
from api.openrouter_client import Response
from api.personal_clinical import ClinicalStore as SqliteClinicalStore

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE.parents[2] / "src" / "api" / "localdb" / "migrations"
STORE_KEY = bytes(range(21, 53))
CANARY = "synthetic_canary_c7k3"
T0 = datetime(2026, 3, 1, 8, 0, 0, tzinfo=UTC)
KEY = "sk-or-v1-" + "synthetic0" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic page image"
ORIGIN = "http://127.0.0.1:3110"
BASE = "/v1/clinical"
LAB = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    # A marker printed after the range, kept verbatim as `printed_flag` (HEALTH-03C).
    "Ferritina 222 ng/mL  [22 a 444] *\n"
    "TSH: 3,3 mUI/L\n"
    "Zinco: 111,0 µg/dL\n"
    "Glicose 88 mg/dL\n"
    "Antitransglutaminase IgA: Não reagente\n"
)
REQUEST = "Pedido de exames\nFerritina - a cada 6 meses\nHemograma completo\n"
CLINICAL_TABLES = (
    "clinical_document",
    "clinical_document_content",
    "document_review",
    "review_candidate",
    "review_request_exam",
    "lab_result",
    "followup_item",
    "reminder",
    "document_crosscheck",
    "crosscheck_item",
    "model_draft",
    "egress_log",
    "egress_completion",
    "calendar_event",
)
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def pdf(label: str) -> bytes:
    return b"%PDF-1.4\nSynthetic private document bytes " + label.encode() + b"\n%%EOF"


def doc_fields(**changes) -> dict:
    """Document metadata in the order the upload route builds it."""
    fields = {
        "category": "lab",
        "title": "Synthetic report",
        "date": "2011-02-13",
        "filename": "synthetic résumé.pdf",
        "media_type": "application/pdf",
        "note": "Synthetic review note",
    }
    fields.update(changes)
    return {key: value for key, value in fields.items() if value is not ...}


def review_of(text: str, **overrides) -> dict:
    return {**clinical_exams.classify_exam_text(text), "method": "text", **overrides}


def reading_row(name, value, unit="", page=1, printed_date="13/02/2011", **extra):
    return {
        "page": page,
        "test_name_as_printed": name,
        "value_as_printed": value,
        "unit_as_printed": unit,
        "reference_range_as_printed": None,
        # Required since OCR-AGREE-05: a missing key reads as an unusable flag.
        "flag_as_printed": None,
        "collection_date_as_printed": printed_date,
        **extra,
    }


READING = [
    reading_row("Ferritina", "222", "ng/ml"),
    reading_row("TSH", "3,9", "mUI/L"),
    reading_row("Zinco", "111.0", "mg/dL"),
    reading_row("Antitransglutaminase IgA", "NAO REAGENTE"),
    reading_row("Creatinina", "1,3", "mg/dL", reference_range_as_printed="0,5 a 1,5"),
    reading_row("Frutosamina", "333", "µmol/L", section_as_printed="Bioquímica"),
]


def completion(rows=READING, *, model="anthropic/claude-opus-5.5-20260921", status=200):
    body = {
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"rows": rows})}}],
    }
    return Response(status, json.dumps(body).encode())


class Provider:
    """A fake transport: answers in turn and repeats the last answer."""

    def __init__(self, *answers):
        self.answers = list(answers) or [completion()]

    def __call__(self, sent):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def render(raw, *, private_directory, timeout):
    return [PageImage(1, "image/png", PNG)], 1


# --------------------------------------------------------------------------- database


def assemble(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copyfile(path, directory / path.name)
    return directory


def give_to_migrator(server, name: str, roles) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(roles.migrator)
            )
        )


@pytest.fixture(scope="module")
def schema_dir(tmp_path_factory) -> Path:
    return assemble(tmp_path_factory.mktemp("clinical-schema") / "migrations")


@pytest.fixture(scope="module")
def clinical_template(postgres_server, postgres_roles, schema_dir) -> Iterator[str]:
    """Every migration applied by the runner, with a ``test`` identity for STORE_KEY."""

    def init(database) -> None:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        target = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                schema_dir,
                expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)
                ),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@dataclass
class Pg:
    pool: LocalPool
    database: object = field(repr=False)

    def admin(self) -> psycopg.Connection:
        return self.database.connect(autocommit=True)

    def query(self, statement: str, params=()) -> list[tuple]:
        with self.admin() as conn:
            return conn.execute(statement, params).fetchall()

    def counts(self) -> dict[str, int]:
        with self.admin() as conn:
            return {
                table: conn.execute(
                    sql.SQL("SELECT count(*) FROM health.{}").format(sql.Identifier(table))
                ).fetchone()[0]
                for table in CLINICAL_TABLES
            }


@pytest.fixture
def pg(postgres_server, postgres_roles, clinical_template, schema_dir) -> Iterator[Pg]:
    database = postgres_server.create_database(template=clinical_template)
    give_to_migrator(postgres_server, database.name, postgres_roles)
    settings = PostgresSettings(
        host=postgres_server.host,
        port=postgres_server.port,
        database=database.name,
        role=postgres_roles.app,
        password=postgres_roles.passwords[postgres_roles.app],
    )
    pool = LocalPool(
        settings,
        root_key=STORE_KEY,
        expected_class="test",
        application_name="phi-test-clinical",
        migrations_dir=schema_dir,
        max_size=3,
        timeout=10.0,
    ).open()
    try:
        yield Pg(pool, database)
    finally:
        pool.close()
        postgres_server.drop_database(database.name)


class Clock:
    """One frozen instant shared by both stores and the cross-check."""

    def __init__(self) -> None:
        self.current = T0
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.current.astimezone(tz) if tz is not None else clock.current

        self.datetime = Frozen

    def now(self) -> datetime:
        return self.current

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)


class Ids:
    """The same sequence of 'random' identifiers for each store."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self) -> UUID:
        self.count += 1
        return UUID(int=(0xC11D << 112) | self.count)


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=lambda found: bytes(found).hex())


@dataclass
class Pair:
    sqlite: SqliteClinicalStore
    postgres: ClinicalStore
    clock: Clock
    env_file: Path
    homes: tuple[Path, Path]

    def same(self, method: str, *args, **options):
        """Call both stores with copies of the same input; the serialised results must match."""
        left = getattr(self.sqlite, method)(*copy.deepcopy(args), **copy.deepcopy(options))
        right = getattr(self.postgres, method)(*copy.deepcopy(args), **copy.deepcopy(options))
        assert dumps(right) == dumps(left), method
        return right

    def same_error(self, method: str, *args, **options) -> tuple[int, str]:
        answers = []
        for store in (self.sqlite, self.postgres):
            with pytest.raises(HTTPException) as caught:
                getattr(store, method)(*copy.deepcopy(args), **copy.deepcopy(options))
            answers.append((caught.value.status_code, caught.value.detail))
        assert answers[1] == answers[0], method
        return answers[0]

    def upload(self, fields: dict, content: bytes, review: dict | None = None) -> str:
        """What the upload route does: look for the file, extract only when it is new."""
        found = self.same("find_document", fields, content)
        if found is not None:
            return found["id"]
        given = {**fields, "_review": review} if review is not None else fields
        summary, _ = self.same("capture_document", given, content)
        return summary["id"]

    def crosscheck(self, identifier: str, provider: Provider) -> dict:
        outcomes = []
        for store, home in zip((self.sqlite, self.postgres), self.homes, strict=True):
            outcomes.append(
                panel_crosscheck.run(
                    store,
                    home,
                    identifier,
                    env_file=self.env_file,
                    transport=copy.deepcopy(provider),
                    render=render,
                )
            )
        assert dumps(outcomes[1]) == dumps(outcomes[0])
        return outcomes[1]


@pytest.fixture(autouse=True)
def no_network_and_no_real_configuration(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)


@pytest.fixture
def env_file(tmp_path) -> Path:
    path = tmp_path / "checkout" / ".env"
    path.parent.mkdir()
    path.write_text(f"# synthetic\nOPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=\n", "utf-8")
    return path


def make_homes(tmp_path: Path) -> tuple[Path, Path]:
    homes = []
    for name in ("sqlite-home", "pg-home"):
        home = tmp_path / name
        home.mkdir()
        (home / "store-key").write_bytes(STORE_KEY)
        homes.append(home)
    return homes[0], homes[1]


def sqlite_identity_key() -> bytes:
    return digest(STORE_KEY, b"personal clinical record identity v1", "sha256")


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(personal_clinical, "datetime", clock.datetime)
    monkeypatch.setattr(panel_crosscheck, "datetime", clock.datetime)
    monkeypatch.setattr(personal_clinical, "uuid4", Ids())
    monkeypatch.setattr(store_module, "uuid4", Ids())
    return clock


@pytest.fixture
def pair(pg, tmp_path, clock, env_file) -> Pair:
    sqlite_home, pg_home = make_homes(tmp_path)
    postgres_store = ClinicalStore(pg.pool, home=pg_home, root_key=STORE_KEY, clock=clock.now)
    postgres_store._identity_key = sqlite_identity_key()
    return Pair(
        SqliteClinicalStore(sqlite_home), postgres_store, clock, env_file, (sqlite_home, pg_home)
    )


@pytest.fixture
def store(pg, tmp_path) -> ClinicalStore:
    home = tmp_path / "pg-only"
    home.mkdir()
    return ClinicalStore(pg.pool, home=home, root_key=STORE_KEY)


# --------------------------------------------------------------------------- without a database

SECTION_4_2 = (
    "save_entry",
    "find_document",
    "capture_document",
    "refresh_reviews",
    "status",
    "review",
    "update_document",
    "save_review",
    "results",
    "record_crosscheck",
    "crosscheck_queue",
    "log_egress",
    "finish_egress",
    "egress",
    "add_followup",
    "update_followup",
    "delete_followup",
    "document",
    "delete_entry",
    "save_reminder",
    "delete_reminder",
    "calendar",
    "calendar_events",
)


def test_postgres_store_satisfies_the_contract_and_keeps_the_sqlite_signatures():
    assert isinstance(ClinicalStore.__new__(ClinicalStore), ClinicalStoreContract)
    for name in (*SECTION_4_2, "panels"):
        assert hasattr(ClinicalStoreContract, name), name
        wanted = inspect.signature(getattr(SqliteClinicalStore, name)).parameters
        actual = inspect.signature(getattr(ClinicalStore, name)).parameters
        # SQLite's results() also takes its own connection; nothing else differs.
        wanted = {key: value for key, value in wanted.items() if key != "connection"}
        assert [(p.name, p.kind, p.default is p.empty) for p in actual.values()] == [
            (p.name, p.kind, p.default is p.empty) for p in wanted.values()
        ], name
    record = inspect.signature(ClinicalStoreContract.record_crosscheck).parameters
    assert list(record)[4] == "model_drafts" and record["model_drafts"].default is None


def test_rejection_is_a_422_and_a_value_error_without_values():
    error = ClinicalRecordRejected()
    assert isinstance(error, HTTPException) and isinstance(error, ValueError)
    assert (error.status_code, error.detail) == (422, "Invalid clinical record fields")


def test_the_store_sweeps_transient_extraction_copies(tmp_path):
    leftover = tmp_path / (clinical_exams.TRANSIENT_PREFIX + "old.pdf")
    leftover.write_bytes(b"%PDF-1.4 synthetic")
    old = datetime.now().timestamp() - clinical_exams.TRANSIENT_MAX_AGE_SECONDS - 10
    import os

    os.utime(leftover, (old, old))
    ClinicalStore(object(), home=tmp_path, root_key=STORE_KEY)
    assert not leftover.exists()


# --------------------------------------------------------------------------- documents and results


@postgres
def test_lab_report_review_and_results_match_the_sqlite_store(pair, pg):
    fields = doc_fields()
    review = review_of(LAB)
    document = pair.upload(fields, pdf("lab"), review)
    # A retry finds the saved file and extracts nothing.
    assert pair.upload(fields, pdf("lab"), review) == document
    pair.same("capture_document", {**fields, "_review": review}, pdf("lab"))
    pair.same("status")
    offered = pair.same("review", document)
    assert offered["pending_count"] == 5

    rows = offered["candidates"]
    assert pair.same("save_review", document, [rows[0], rows[2]], "2011-02-13") == 2
    assert pair.same("save_review", document, [rows[0], rows[1]], "2011-02-13") == 1
    pair.same("review", document)
    pair.same("results")
    pair.same("panels")

    typed = {"date": "2026-01-05", "name": "Synthetic marker", "value": "4,2", "unit": "mg/L"}
    first = pair.same("save_entry", typed)
    # The same result typed twice is one result.
    assert pair.same("save_entry", typed)["id"] == first["id"]
    with_range = {**typed, "value": "5", "reference_range": "3 a 7"}
    pair.same("save_entry", with_range)
    status = pair.same("status")
    assert [result["verification"] for result in status["results"]] == ["owner"] * 5

    assert pair.same_error("delete_entry", document, document=True) == (
        409,
        "This document is linked to a reviewed result",
    )
    assert pair.same("delete_entry", first["id"], document=False) is True
    assert pair.same("delete_entry", first["id"], document=False) is False
    pair.same("panels")
    for result in pair.same("results"):
        if result.get("document_id"):
            pair.same("delete_entry", result["id"], document=False)
    assert pair.same("delete_entry", document, document=True) is True
    assert pair.same("delete_entry", document, document=True) is False
    pair.same("status")
    assert pg.counts()["review_candidate"] == 0


@postgres
def test_missing_documents_and_categories_answer_like_sqlite(pair):
    missing = "0" * 32
    for method, args in (
        ("review", (missing,)),
        ("document", (missing,)),
        ("find_document", (doc_fields(), pdf("absent"))),
        ("update_document", (missing, "lab", None)),
        ("record_crosscheck", (missing, {"items": []}, None)),
        ("update_followup", (missing, "discuss")),
        ("delete_followup", (missing,)),
    ):
        assert pair.same(method, *args) is None, method
    assert pair.same("delete_entry", missing, document=True) is False
    assert pair.same_error("save_review", missing, [], "2011-02-13") == (
        404,
        "Clinical record not found",
    )
    document = pair.upload(doc_fields(category="other"), pdf("other"), review_of(LAB))
    assert pair.same_error("save_review", document, [], "2011-02-13") == (
        422,
        "Select valid results from a lab report",
    )
    # Drafts are only offered while the owner files the document as a lab report.
    assert pair.same("review", document)["candidates"] == []
    assert pair.same("record_crosscheck", document, {"items": []}, None) is None


@postgres
def test_owner_date_changes_and_folder_import_dates(pair):
    imported = pair.upload(
        doc_fields(date="2011-02-10", note=..., date_source="extracted"),
        pdf("folder"),
        review_of(LAB),
    )
    undated = pair.upload(doc_fields(date=None, title="Undated report"), pdf("undated"))
    pair.same("status")
    # Unchanged date: its source stays; a cleared one is the owner's.
    pair.same("update_document", imported, "lab", "2011-02-10")
    pair.same("update_document", undated, "imaging", None)
    pair.same("status")
    entry, _ = pair.same("document", undated)
    assert "date_source" not in entry
    cleared = pair.upload(doc_fields(title="Cleared report"), pdf("cleared"), review_of(LAB))
    pair.same("update_document", cleared, "lab", None)
    entry, _ = pair.same("document", cleared)
    assert (entry["date"], entry["date_source"]) == (None, "owner")
    # A date the owner cleared is never filled in by a cross-check.
    pair.crosscheck(cleared, Provider(completion()))
    assert pair.same("document", cleared)[0]["date"] is None

    # An agreed cross-check replaces the folder import's date, never an owner's.
    pair.crosscheck(imported, Provider(completion()))
    summary = next(item for item in pair.same("status")["documents"] if item["id"] == imported)
    assert (summary["date"], summary["date_source"]) == ("2011-02-13", "crosscheck-agreed")


@postgres
def test_owner_date_change_matches_except_for_the_key_position(pair):
    """Known difference: the owner's date keeps no "date_source" key position in PostgreSQL."""
    document = pair.upload(doc_fields(), pdf("dated"), review_of(LAB))
    pair.same("update_document", document, "lab", "2011-02-12")
    left = pair.sqlite.status()["documents"][0]
    right = pair.postgres.status()["documents"][0]
    assert right == left and right["date_source"] == "owner"
    assert list(right)[-1] == "pending_count" and "date_source" in right


@postgres
def test_document_bytes_round_trip_exactly_and_stay_sealed(store, pg):
    content = b"%PDF-1.7\n" + secrets.token_bytes(3 * 1024 * 1024) + b"\x00\r\n%%EOF"
    image = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 64
    first, created = store.capture_document(doc_fields(), content)
    assert created
    second, _ = store.capture_document(
        doc_fields(filename="scan.png", media_type="image/png"), image
    )
    assert store.document(first["id"])[1] == content
    assert store.document(second["id"])[1] == image
    rows = pg.query(
        "SELECT d.byte_size, c.content_enc FROM health.clinical_document d "
        "JOIN health.clinical_document_content c USING (document_id) ORDER BY d.created_at"
    )
    assert [row[0] for row in rows] == [len(content), len(image)]
    assert content[9:4096] not in bytes(rows[0][1]) and image[8:] not in bytes(rows[1][1])
    # The sealed file is bound to its document.
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.clinical_document_content SET content_enc = %s WHERE document_id = %s",
            (rows[0][1], UUID(hex=second["id"])),
        )
    with pytest.raises(InvalidTag):
        store.document(second["id"])
    # The largest file the schema holds, and one byte more.
    largest = b"%PDF-1.4\n" + bytes(store_module.MAX_CONTENT_BYTES - 9)
    saved, _ = store.capture_document(doc_fields(title="Largest"), largest)
    assert store.document(saved["id"])[1] == largest
    with pytest.raises(ClinicalRecordRejected):
        store.capture_document(doc_fields(title="Too large"), largest + b"\n")


# --------------------------------------------------------------------------- cross-check


@postgres
def test_crosscheck_drafts_and_send_log_match_the_sqlite_store(pair, pg):
    document = pair.upload(doc_fields(), pdf("crosscheck"), review_of(LAB))
    assert pair.same("crosscheck_queue") == [document]
    result = pair.crosscheck(document, Provider(completion()))
    assert (result["imported"], result["pending"], result["model_pending"]) == (2, 3, 2)
    assert pair.same("crosscheck_queue") == []
    assert pair.same("crosscheck_queue", force=True) == [document]
    pair.same("document", document)
    offered = pair.same("review", document)
    drafts = [row for row in offered["candidates"] if row["source"] == "model"]
    assert [draft["outcome"] for draft in drafts] == ["model_only", "unrecognised"]
    assert drafts[1]["name_mapping"] == "none" and drafts[1]["printed_section"] == "Bioquímica"
    pair.same("status")
    pair.same("egress")

    # The owner approves one AI draft; the next run keeps it and replaces the other one.
    assert pair.same("save_review", document, [drafts[0]], "2011-02-13") == 1
    pair.clock.advance(minutes=5)
    changed = [*READING[:5], reading_row("Frutosamina", "366", "µmol/L")]
    pair.crosscheck(document, Provider(completion(changed)))
    offered = pair.same("review", document)
    assert [row["value"] for row in offered["candidates"] if row["source"] == "model"] == [
        "1,3",
        "366",
    ]
    pair.same("status")
    pair.same("panels")
    sends = pair.same("egress")
    assert [send["status"] for send in sends] == ["completed", "completed"]
    assert pg.counts()["egress_completion"] == 2


@postgres
def test_pending_model_count_matches_the_sqlite_store(pair):
    """HEALTH-03: AI drafts not yet approved, on both backends, before `pending_count`."""

    def summary():
        (found,) = pair.same("status")["documents"]
        return found

    document = pair.upload(doc_fields(), pdf("waiting"), review_of(LAB))
    assert (summary()["model_draft_count"], summary()["pending_model_count"]) == (0, 0)
    pair.crosscheck(document, Provider(completion()))
    waiting = summary()
    assert (waiting["model_draft_count"], waiting["pending_model_count"]) == (2, 2)
    assert list(waiting)[-2:] == ["pending_model_count", "pending_count"]
    offered = pair.same("review", document)
    drafts = [row for row in offered["candidates"] if row["source"] == "model"]
    assert pair.same("save_review", document, [drafts[0]], "2011-02-13") == 1
    approved = summary()
    assert (approved["pending_model_count"], approved["pending_count"]) == (1, 4)
    moved = pair.same("update_document", document, "other", "2011-02-13")
    assert (moved["pending_model_count"], moved["pending_count"]) == (0, 0)


@postgres
def test_panels_printed_flag_matches_the_sqlite_store(pair, pg):
    """HEALTH-03B (HP-1): additive `printed_flag`, last on every row, on both backends; never
    derived from `flag`. Changed deliberately in HEALTH-03C: the ferritin row the cross-check
    imports keeps the "*" its review row read, where HEALTH-03B pinned None for every row."""
    document = pair.upload(doc_fields(), pdf("flags"), review_of(LAB))
    pair.crosscheck(document, Provider(completion()))
    typed = {"date": "2026-01-05", "name": "Synthetic marker", "value": "9", "unit": "mg/L"}
    pair.same("save_entry", {**typed, "reference_range": "3 a 7"})
    view = pair.same("panels")
    rows = [row for group in view["groups"] for test in group["tests"] for row in test["results"]]
    assert "above" in {row["flag"] for row in rows} and len(rows) >= 3
    assert all(list(row)[-1] == "printed_flag" for row in rows)
    assert sorted(str(row["printed_flag"]) for row in rows) == ["*", "None", "None"]
    assert pg.query("SELECT exam_key, printed_flag FROM health.lab_result ORDER BY name") == [
        ("ferritin", "*"),
        (None, None),
        ("ttg_iga", None),
    ]


@postgres
def test_printed_flag_follows_review_approval_and_import_like_sqlite(pair, pg):
    """HEALTH-03C: the review row's flag is a column of review_candidate, is offered for review,
    and is saved with the owner's approval as with SQLite. A row approved before flags were
    kept, or one with none printed, stays NULL; nothing is backfilled."""
    document = pair.upload(doc_fields(), pdf("approve flags"), review_of(LAB))
    assert pg.query(
        "SELECT ordinal, printed_flag FROM health.review_candidate ORDER BY ordinal"
    ) == [(0, "*"), (1, None), (2, None), (3, None), (4, None)]
    pair.same("document", document)
    offered = pair.same("review", document)["candidates"]
    assert [row.get("printed_flag") for row in offered] == ["*", None, None, None, None]
    # An earlier approval of the same row without its flag (saved before HEALTH-03C).
    earlier = {key: value for key, value in offered[0].items() if key != "printed_flag"}
    assert pair.same("save_review", document, [earlier], "2011-02-13") == 1
    assert pair.same("save_review", document, offered[:2], "2011-02-13") == 1
    pair.same("results")
    pair.same("status")
    pair.same("panels")
    assert pg.query("SELECT exam_key, printed_flag FROM health.lab_result ORDER BY created_at") == [
        ("ferritin", None),
        ("tsh", None),
    ]
    other = pair.upload(doc_fields(title="Second report"), pdf("approve flags 2"), review_of(LAB))
    offered = pair.same("review", other)["candidates"]
    assert pair.same("save_review", other, [offered[0]], "2011-02-14") == 1
    saved = [row for row in pair.same("results") if row.get("document_id") == other]
    assert [row["printed_flag"] for row in saved] == ["*"]
    view = pair.same("panels")
    flags = {
        row["id"]: row["printed_flag"]
        for group in view["groups"]
        for test in group["tests"]
        for row in test["results"]
    }
    assert flags[saved[0]["id"]] == "*" and sorted(map(str, flags.values())) == [
        "*",
        "None",
        "None",
    ]


@postgres
def test_an_ai_draft_flag_is_kept_like_sqlite_when_the_reading_has_one(pair, pg, monkeypatch):
    """HEALTH-03C: the cross-check reading asks for no flag today. Should an AI draft carry one,
    model_draft keeps it and an approval saves it, as the SQLite store does."""
    reading = panel_crosscheck.model_drafts

    def flagged(*arguments):
        return [{**draft, "printed_flag": "H"} for draft in reading(*arguments)]

    monkeypatch.setattr(panel_crosscheck, "model_drafts", flagged)
    document = pair.upload(doc_fields(), pdf("draft flags"), review_of(LAB))
    pair.crosscheck(document, Provider(completion()))
    assert pg.query("SELECT printed_flag FROM health.model_draft") == [("H",), ("H",)]
    offered = pair.same("review", document)["candidates"]
    drafts = [row for row in offered if row["source"] == "model"]
    assert [draft["printed_flag"] for draft in drafts] == ["H", "H"]
    assert pair.same("save_review", document, [drafts[0]], "2011-02-13") == 1
    pair.same("results")
    pair.same("panels")
    assert ("H",) in pg.query("SELECT printed_flag FROM health.lab_result")


@postgres
def test_a_scan_strict_crosscheck_matches_the_sqlite_store_and_fits_every_check(pair, pg):
    """OCR-AGREE-07: the cross-check of a Tesseract-read report writes a record the 0014 checks
    accept, whatever the model returned (no 422 after the paid send), with the same payloads as
    the SQLite store."""
    review = review_of(
        LAB, method="ocr", ocr_engine="tesseract", ocr_pages_read=1, ocr_pages_total=2
    )
    document = pair.upload(doc_fields(), pdf("scan strict"), review)
    longest = "1" * 240
    without_flag = reading_row("TSH", "3,3", "mUI/L")
    del without_flag["flag_as_printed"]  # an unusable flag: never the same as none printed
    rows = [
        reading_row("Ferritina", "222", "ng/mL", reference_range_as_printed="22 a 444",
                    flag_as_printed="*"),
        without_flag,
        reading_row("Zinco", "111.0", "µg/dL", reference_range_as_printed=longest),
        reading_row("Antitransglutaminase IgA", "NAO REAGENTE", flag_as_printed="HIGH-HIGH"),
        reading_row("Creatinina", "1,3", "mg/dL", flag_as_printed="H"),
    ]  # fmt: skip
    result = pair.crosscheck(document, Provider(completion(rows)))
    assert result["agreement_rule"] == "scan-strict"
    assert [(item["exam_key"], item["outcome"]) for item in result["items"]] == [
        ("ferritin", "agree"),
        ("tsh", "flag_mismatch"),
        ("zinc", "range_mismatch"),
        ("glucose", "local_only"),
        ("ttg_iga", "flag_mismatch"),
        ("creatinine", "model_only"),
    ]
    assert (result["counts"]["range_mismatch"], result["counts"]["flag_mismatch"]) == (1, 2)
    assert pg.query(
        "SELECT agreement_rule, range_mismatch_count, flag_mismatch_count "
        "FROM health.document_crosscheck"
    ) == [("scan-strict", 1, 2)]
    assert pg.query(
        "SELECT outcome, local_reference, local_flag, model_reference, model_flag "
        "FROM health.crosscheck_item ORDER BY ordinal"
    ) == [
        ("agree", "22 a 444", "*", "22 a 444", "*"),
        ("flag_mismatch", None, None, None, None),
        ("range_mismatch", None, None, longest, None),
        ("local_only", None, None, None, None),
        ("flag_mismatch", None, None, None, None),
        ("model_only", None, None, None, "H"),
    ]
    assert pg.query("SELECT exam_key, verification, agreement FROM health.lab_result") == [
        ("ferritin", "machine-checked", "scan-strict")
    ]
    assert pg.query("SELECT printed_flag FROM health.model_draft") == [("H",)]
    (hashes,) = pg.query("SELECT page_sha256 FROM health.egress_log")
    assert hashes == ([hashlib.sha256(PNG).hexdigest()],)
    offered = pair.same("review", document)
    assert (offered["ocr_pages_read"], offered["ocr_pages_total"]) == (1, 2)
    local = [row for row in offered["candidates"] if row["source"] == "local"]
    assert [row.get("by_hand", False) for row in local] == [False, True, True, True, True]
    assert all("value" not in row for row in local[1:])
    status = pair.same("status")
    # OCR-AGREE-07c: the check summary says rows are typed by hand, from the stored review.
    assert [entry["crosscheck"]["by_hand_required"] for entry in status["documents"]] == [True]
    pair.same("egress")
    view = pair.same("panels")
    (ferritin,) = [
        row for group in view["groups"] for test in group["tests"] for row in test["results"]
    ]
    assert ferritin["agreement"] == "scan-strict"
    # The scan-strict record reads back with every reading's range and flag.
    pair.same("document", document)
    assert all(
        set(item["local"] or {}) | set(item["model"] or {})
        == {"value", "unit", "reference", "flag"}
        for item in offered["crosscheck"]["items"]
    )


@postgres
def test_by_hand_rows_are_counted_apart_from_pending_like_sqlite(pair):
    """OCR-AGREE-12 D1: rows of a Tesseract-read report to type by hand are `by_hand_count`,
    never `pending_count`, in the summary and the review of both stores, before and after the
    check; Blood panels' pending lines leave them out."""
    from api import exam_plan

    def summary():
        (found,) = pair.same("status")["documents"]
        return found

    def waiting(document):
        status = pair.same("status")
        return exam_plan.pending_by_exam(
            status["documents"], {document: pair.same("review", document)}
        )

    review = review_of(
        LAB, method="ocr", ocr_engine="tesseract", ocr_pages_read=1, ocr_pages_total=2
    )
    document = pair.upload(doc_fields(), pdf("by hand counts"), review)
    before = summary()
    assert (before["candidate_count"], before["by_hand_count"]) == (5, 5)
    assert (before["pending_model_count"], before["pending_count"]) == (0, 0)
    assert list(before)[-2:] == ["pending_model_count", "pending_count"]
    assert pair.same("review", document)["pending_count"] == 0
    assert waiting(document) == {}
    rows = [
        reading_row("Ferritina", "222", "ng/mL", reference_range_as_printed="22 a 444",
                    flag_as_printed="*"),
        reading_row("TSH", "33", "mUI/L"),
        # Not read on this PC: an AI draft, the only row waiting for approval.
        reading_row("Creatinina", "1,3", "mg/dL"),
    ]  # fmt: skip
    result = pair.crosscheck(document, Provider(completion(rows)))
    assert result["imported"] == 1 and result["by_hand_required"] is True
    after = summary()
    assert (after["by_hand_count"], after["pending_model_count"], after["pending_count"]) == (
        4,
        1,
        1,
    )
    assert pair.same("review", document)["pending_count"] == 1
    assert {key: [line["count"] for line in lines] for key, lines in waiting(document).items()} == {
        "creatinine": [1]
    }


@postgres
def test_by_hand_rows_typed_from_enter_by_hand_are_entered_like_sqlite(pair, pg):
    """OCR-AGREE-12 D1, code review M1 (a): results typed for the five by-hand rows, linked to
    the report, page and exam, bring the count to zero in both stores; a later check with
    agreeing rows saves no second result; an unlinked typed result is saved as before."""
    review = review_of(
        LAB, method="ocr", ocr_engine="tesseract", ocr_pages_read=1, ocr_pages_total=2
    )
    document = pair.upload(doc_fields(), pdf("typed by hand"), review)
    rows = [row for row in pair.same("review", document)["candidates"] if row.get("by_hand")]
    assert len(rows) == 5

    def by_hand_count():
        (found,) = pair.same("status")["documents"]
        return found["by_hand_count"]

    unlinked = {"date": "2011-02-13", "name": "Ferritin", "value": "223", "unit": "ng/mL"}
    pair.same("save_entry", unlinked)
    assert by_hand_count() == 5
    for number, row in enumerate(rows, 1):
        fields = {
            "date": "2011-02-13",
            "name": row["name"],
            # The owner's own value, never the one read on this PC.
            "value": "9" * number,
            "unit": "mg/dL",
            "document_id": document,
            "source_page": row["source_page"],
            "exam_key": row["exam_key"],
        }
        pair.same("save_entry", fields)
        # The same row again: every row for that exam and page is entered (409), alike.
        assert pair.same_error("save_entry", fields) == (
            409,
            personal_clinical.BY_HAND_ALREADY_ENTERED,
        )
        assert by_hand_count() == 5 - number
    offered = pair.same("review", document)
    assert all(row["entered"] for row in offered["candidates"] if row.get("by_hand"))
    assert offered["pending_count"] == 0
    assert pg.query(
        "SELECT count(*) FROM health.lab_result WHERE document_id IS NOT NULL "
        "AND verification = 'owner' AND source_page = 1 AND exam_key IS NOT NULL"
    ) == [(5,)]
    reading = [
        reading_row("Ferritina", "222", "ng/mL", reference_range_as_printed="22 a 444",
                    flag_as_printed="*"),
        reading_row("TSH", "3,3", "mUI/L"),
        reading_row("Zinco", "111,0", "µg/dL"),
    ]  # fmt: skip
    result = pair.crosscheck(document, Provider(completion(reading)))
    assert result["imported"] == 0 and result["pending"] == 0
    # The owner typed other values than both readings (HS M1).
    assert all(item["entered_differs"] for item in result["items"] if item.get("entered"))
    assert [item["exam_key"] for item in result["items"] if item.get("entered")] == [
        "ferritin",
        "tsh",
        "zinc",
        "glucose",
        "ttg_iga",
    ]
    assert pg.query("SELECT count(*) FROM health.lab_result") == [(6,)]
    assert by_hand_count() == 0
    pair.same("results")
    pair.same("panels")
    pair.same("document", document)


@postgres
def test_typed_results_for_two_exams_with_one_content_key_are_refused_alike(pair, pg):
    """Round 4, item 5 (CR2, CR4): the row is checked in the saving transaction, and a typed
    result whose name, value, unit and page another result of the report has is refused in
    both stores, so the cutover import never meets two such rows. Linked typed results stay
    style-neutral on Blood panels (CR5); a typed result equal to this PC's reading keeps its
    row by hand (CR1)."""
    review = review_of(
        LAB, method="ocr", ocr_engine="tesseract", ocr_pages_read=1, ocr_pages_total=2
    )
    document = pair.upload(doc_fields(), pdf("one content key"), review)
    rows = {
        row["exam_key"]: row
        for row in pair.same("review", document)["candidates"]
        if row.get("by_hand")
    }

    def linked(exam, **fields):
        return {
            "date": "2011-02-13",
            "name": "Synthetic marker",
            "value": "5",
            "unit": "u",
            "document_id": document,
            "source_page": rows[exam]["source_page"],
            "exam_key": exam,
            **fields,
        }

    pair.same("save_entry", linked("tsh"))
    assert pair.same_error("save_entry", linked("zinc")) == (
        409,
        personal_clinical.BY_HAND_KEY_TAKEN,
    )
    # No such row: the page is not this exam's, or the report is not by hand.
    assert pair.same_error("save_entry", linked("glucose", source_page=2)) == (
        422,
        personal_clinical.BY_HAND_LINK_MISSING,
    )
    text = pair.upload(doc_fields(title="Text report"), pdf("text report"), review_of(LAB))
    assert pair.same_error("save_entry", {**linked("tsh"), "document_id": text}) == (
        422,
        personal_clinical.BY_HAND_LINK_MISSING,
    )
    # Ferritin typed exactly as this PC read it: still by hand, now entered.
    ferritin = linked("ferritin", name=rows["ferritin"]["name"], value="222", unit="ng/mL")
    pair.same("save_entry", ferritin)
    (row,) = [
        entry
        for entry in pair.same("review", document)["candidates"]
        if entry.get("exam_key") == "ferritin"
    ]
    assert row["by_hand"] and row["entered"] and not row["approved"] and "value" not in row
    assert pg.query(
        "SELECT exam_key FROM health.lab_result WHERE document_id IS NOT NULL ORDER BY exam_key"
    ) == [("ferritin",), ("tsh",)]
    view = pair.same("panels")
    styles = {
        entry["exam_key"] if "exam_key" in entry else entry["id"]: entry["number_style"]
        for group in view["groups"]
        for test in group["tests"]
        for entry in test["results"]
    }
    assert set(styles.values()) == {None}
    pair.same("status")


@postgres
def test_a_refresh_keeps_a_tesseract_review_with_typed_results_like_sqlite(pair):
    """OCR-AGREE-12 D1 round 5, review L3: a stale Tesseract review is not replaced by a text
    review while the report has results typed from its "Enter by hand" rows, in both stores."""
    stale = review_of(
        LAB, method="ocr", ocr_engine="tesseract", version=clinical_exams.EXTRACTOR_VERSION - 1
    )
    typed_document = pair.upload(doc_fields(), pdf("typed stale"), stale)
    plain_document = pair.upload(doc_fields(title="Plain"), pdf("plain stale"), stale)
    (row,) = [
        entry
        for entry in pair.same("review", typed_document)["candidates"]
        if entry.get("exam_key") == "tsh"
    ]
    pair.same(
        "save_entry",
        {
            "date": "2011-02-13",
            "name": "TSH",
            "value": "3,3",
            "unit": "mUI/L",
            "document_id": typed_document,
            "source_page": row["source_page"],
            "exam_key": "tsh",
        },
    )
    assert pair.same("_replace_review", typed_document, review_of(LAB)) == ["kept"]
    assert pair.same("review", typed_document)["ocr_engine"] == "tesseract"
    assert pair.same("_replace_review", plain_document, review_of(LAB)) == ["refreshed"]
    assert pair.same("review", plain_document)["method"] == "text"
    pair.same("status")


@postgres
def test_a_review_changed_while_the_check_ran_is_judged_as_stored_in_both_stores(
    pair, pg, monkeypatch
):
    """OCR-AGREE-12-FIX (review L1): under scan-strict a candidate whose stored range changed
    after the comparison is not saved, and a stored review that changed rule saves nothing;
    both stores alike."""
    review = review_of(
        LAB, method="ocr", ocr_engine="tesseract", ocr_pages_read=1, ocr_pages_total=2
    )
    document = pair.upload(doc_fields(), pdf("changing review"), review)
    monkeypatch.setattr(personal_clinical, "_replaces", lambda previous, review: True)
    monkeypatch.setattr(store_module, "_replaces", lambda previous, review: True)
    change = {}
    for store in (pair.sqlite, pair.postgres):
        original = store.record_crosscheck

        def record(identifier, *arguments, store=store, original=original):
            stored = copy.deepcopy(store.document(identifier)[0]["_review"])
            change["now"](stored)
            store._replace_review(identifier, stored)
            return original(identifier, *arguments)

        monkeypatch.setattr(store, "record_crosscheck", record)

    def new_range(stored):
        stored["candidates"][0]["reference_range"] = "22 a 555"

    change["now"] = new_range
    rows = [
        reading_row("Ferritina", "222", "ng/mL", reference_range_as_printed="22 a 444",
                    flag_as_printed="*"),
        reading_row("Antitransglutaminase IgA", "NAO REAGENTE"),
    ]  # fmt: skip
    result = pair.crosscheck(document, Provider(completion(rows)))
    agreed = [item for item in result["items"] if item["outcome"] == "agree"]
    assert [(item["exam_key"], item["saved"]) for item in agreed] == [
        ("ferritin", False),
        ("ttg_iga", True),
    ]
    assert result["imported"] == 1
    assert pg.query("SELECT exam_key FROM health.lab_result") == [("ttg_iga",)]

    change["now"] = lambda stored: stored.update(method="text")
    before = pg.counts()
    for store, home in zip((pair.sqlite, pair.postgres), pair.homes, strict=True):
        with pytest.raises(panel_crosscheck.CrossCheckFailure, match="review-changed"):
            panel_crosscheck.run(
                store, home, document, env_file=pair.env_file,
                transport=Provider(completion(rows)), render=render,
            )  # fmt: skip
    after = pg.counts()
    # Only the send log grew: the send is recorded and closed as "review-changed" (HS-BATCH-3
    # m-E; both stores accept it), nothing else changed.
    grown = {table: after[table] - before[table] for table in after}
    assert {table: count for table, count in grown.items() if count} == {
        "egress_log": 1,
        "egress_completion": 1,
    }
    statuses = [send["status"] for send in pair.same("egress")]
    assert statuses.count("review-changed") == 1 and "save-failed" not in statuses


@postgres
def test_stop_all_sharing_in_the_database_stops_the_crosscheck(store, pg, env_file, monkeypatch):
    """Security M-1: the persisted stop is read fresh before any page is drawn or sent, and a
    missing row is a stop (N3); after a resume the check runs."""
    from api.research import share_switch

    def fresh_latch():
        latch = share_switch.StopLatch()
        monkeypatch.setattr(share_switch, "LATCH", latch)
        return latch

    def admin(statement: str) -> None:
        with pg.admin() as conn:
            conn.execute(statement)

    latch = fresh_latch()
    assert store.sharing_state()["stopped"] is False
    summary, _ = store.capture_document({**doc_fields(), "_review": review_of(LAB)}, pdf("stop"))
    sent, drawn = [], []

    def transport(request):
        sent.append(request)
        return completion()

    def drawing(raw, **options):
        drawn.append(raw)
        return render(raw, **options)

    def check():
        return panel_crosscheck.run(
            store, store._home, summary["id"], env_file=env_file, transport=transport,
            render=drawing,
        )  # fmt: skip

    admin("UPDATE health.sharing_state SET stopped = true, revision = revision + 1")
    with pytest.raises(panel_crosscheck.CrossCheckFailure, match="sharing-stopped"):
        check()
    assert latch.stopped  # the persisted stop is loaded into the process latch
    latch = fresh_latch()
    admin("DELETE FROM health.sharing_state")
    with pytest.raises(panel_crosscheck.CrossCheckFailure, match="sharing-stopped"):
        check()
    assert sent == [] and drawn == [] and store.egress() == []
    latch = fresh_latch()
    admin("INSERT INTO health.sharing_state (slot, stopped, revision) VALUES (true, false, 3)")
    assert check()["status"] == "completed"
    assert len(sent) == 1 and len(drawn) == 1 and not latch.stopped


@postgres
def test_failed_sends_are_closed_with_a_reason_code(pair):
    document = pair.upload(doc_fields(), pdf("failing"), review_of(LAB))
    for answer in (Response(401, b"{}"), Response(200, b"not json")):
        for store, home in zip((pair.sqlite, pair.postgres), pair.homes, strict=True):
            with pytest.raises(panel_crosscheck.CrossCheckFailure):
                panel_crosscheck.run(
                    store,
                    home,
                    document,
                    env_file=pair.env_file,
                    transport=Provider(answer),
                    render=render,
                )
    sends = pair.same("egress")
    assert all(send["status"].startswith("provider-") for send in sends)
    assert pair.same("crosscheck_queue") == [document]


@postgres
def test_send_log_is_insert_only(store, pg):
    document, _ = store.capture_document(doc_fields(), pdf("send"))
    fields = {
        "document_id": document["id"],
        "title": "Synthetic report",
        "at": "2026-03-01T08:00:00Z",
        "model": "anthropic/claude-opus-5.5",
        "pages": [1, 2],
        "page_count": 2,
        "provider": dict(openrouter_client.PROVIDER_POLICY),
        "status": "started",
        "requests": 0,
    }
    send = store.log_egress(fields)
    assert store.egress() == [
        {"id": send, **{key: fields[key] for key in sorted(fields)}},
    ]
    store.finish_egress(send, {"status": "completed", "requests": 1, "model": "m", "counts": {}})
    # A send has one outcome; a later one is ignored rather than rewriting the record.
    store.finish_egress(send, {"status": "failed"})
    store.finish_egress("f" * 32, {"status": "failed"})
    store.finish_egress("not an id", {"status": "failed"})
    (saved,) = store.egress()
    assert (saved["status"], saved["requests"], saved["model"], saved["counts"]) == (
        "completed",
        1,
        "m",
        {},
    )
    # Free text is never stored as a status, and counts belong to completed sends only.
    other = store.log_egress(fields)
    store.finish_egress(other, {"status": "Provider said: " + CANARY, "counts": {"agree": 1}})
    newest = store.egress()[0]
    assert newest["id"] == other and newest["status"] == "failed" and "counts" not in newest
    assert CANARY not in json.dumps(pg.query("SELECT * FROM health.egress_completion"), default=str)
    for statement in (
        "UPDATE health.egress_log SET model = 'x'",
        "DELETE FROM health.egress_log",
        "UPDATE health.egress_completion SET status = 'failed'",
        "DELETE FROM health.egress_completion",
    ):
        with (
            pytest.raises(LocalStorageError) as caught,
            pg.pool.transaction(write=True) as connection,
        ):
            connection.execute(statement)
        assert caught.value.sqlstate == "42501"
    # The record outlives the document, and a blanked title reads as empty text.
    store.delete_entry(document["id"], document=True)
    with pg.admin() as conn:
        conn.execute("SET ROLE NONE")
        conn.execute("UPDATE health.egress_log SET document_title = NULL")
    assert [send["title"] for send in store.egress()] == ["", ""]


# --------------------------------------------------------------------------- checklist and calendar


@postgres
def test_checklist_intervals_reminder_and_calendar_match_the_sqlite_store(pair, pg):
    request = pair.upload(
        doc_fields(category="request", title="Synthetic request", date="2026-01-10", note=...),
        pdf("request"),
        review_of(REQUEST),
    )
    placeholder_review = clinical_exams._manual("no-text", "request")
    to_read = pair.upload(
        doc_fields(category="request", title="Unread request", date="2026-01-12", note=...),
        pdf("to read"),
        placeholder_review,
    )
    pair.same("save_entry", {"date": "2026-02-01", "name": "Ferritin", "value": "180", "unit": ""})
    plan = pair.same("status")["followup"]
    labels = {item["label"]: item for item in plan}
    ferritin = labels["Ferritin"]["id"]
    placeholder = labels["Review this test request"]["id"]
    assert labels["Ferritin"]["recurrence_source"] == "document"
    assert labels["Review this test request"]["document_id"] == to_read

    pair.same("calendar")
    pair.same("calendar_events")
    pair.same("update_followup", ferritin, "discuss", override={"every": 3, "unit": "months"})
    pair.clock.advance(days=1)
    # CAL-01: the data is read and stamped as `calendar` does, so either may come first.
    pair.same("calendar_events")
    pair.same("calendar")
    pair.same("update_followup", ferritin, None, override=None)
    pair.clock.advance(days=1)
    pair.same("calendar")
    pair.same("update_followup", placeholder, "completed")
    assert pg.query(
        "SELECT origin, exam_key, status FROM health.followup_item WHERE document_id = %s",
        (UUID(hex=to_read),),
    ) == [("review-request", None, "completed")]
    assert pair.same_error(
        "update_followup", placeholder, None, override={"every": 1, "unit": "years"}
    ) == (422, "Only a requested exam can repeat")
    assert pair.same("delete_followup", ferritin) is False
    assert pair.same("delete_followup", placeholder) is False

    own = pair.same("add_followup", {"label": "Ask about vitamin D", "status": "discuss"})
    other = pair.same(
        "add_followup", {"label": "Bring last year's report", "status": "discuss", "note": "Hi"}
    )
    pair.same("update_followup", own["id"], "requested")
    pair.same("status")
    assert pair.same("delete_followup", own["id"]) is True
    assert pair.same("delete_followup", own["id"]) is None
    assert pair.same("update_followup", other["id"], "completed")["status"] == "completed"

    reminder = {"next_date": "2027-01-15", "interval_days": 180}
    pair.same("save_reminder", reminder)
    pair.clock.advance(hours=1)
    pair.same("save_reminder", reminder)
    pair.same("save_reminder", {**reminder, "interval_days": None})
    pair.same("calendar")
    pair.same("status")
    # The request is filed as something else: its calendar entry is cancelled, not deleted.
    pair.same("update_document", request, "other", "2026-01-10")
    pair.clock.advance(days=1)
    text = pair.same("calendar")
    assert "STATUS:CANCELLED" in text
    cancelled = pair.same("calendar_events")
    assert [(test["cancelled"], test["exam_key"]) for test in cancelled["tests"]] == [(True, None)]
    pair.same("delete_reminder")
    pair.same("calendar")
    assert pair.same("calendar_events")["reminder"] is None
    assert pg.counts()["calendar_event"] == 1


@postgres
def test_feed_uids_match_across_backends_while_legacy_uids_differ(store, tmp_path):
    """CAL-01 (NUTRITION_AND_CALENDAR 6.3, L4): each backend keeps its own legacy test UID, but
    the feed derives its UIDs from `store-key` under `calendar uid v1`, so they are equal."""
    from api import calendar_feed

    home = tmp_path / "sqlite-only"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    sqlite_store = SqliteClinicalStore(home)
    fields = doc_fields(category="request", title="Synthetic request", date="2026-01-10", note=...)
    for each in (sqlite_store, store):
        each.capture_document({**fields, "_review": review_of(REQUEST)}, pdf("request"))
        each.save_reminder({"next_date": "2027-01-15", "interval_days": 90})
    left, right = sqlite_store.calendar_events(), store.calendar_events()
    assert [test["exam_key"] for test in left["tests"]] == ["ferritin"]
    assert [test["exam_key"] for test in right["tests"]] == ["ferritin"]
    assert left["tests"][0]["uid"] != right["tests"][0]["uid"]  # the legacy derivations differ
    for side in (left, right):
        assert list(side) == ["reminder", "tests", "dates"]
        reminder_keys = ["uid", "next_date", "interval_days", "sequence", "timestamp"]
        assert list(side["reminder"]) == reminder_keys
    key = calendar_feed.calendar_uid_key(STORE_KEY)
    now = T0 + timedelta(days=1)

    def feed_uids(clinical: dict) -> set[str]:
        collected = calendar_feed.collect_feed(
            clinical=clinical,
            nutrition_profile=None,
            plans=[],
            training_profile=None,
            plan_revisions=None,
            workouts=[],
            stored=[],
            uid_key=key,
            now=now,
            zone=UTC,
        )
        return {event.uid for event in collected.events if not event.legacy}

    expected = {
        calendar_feed.event_uid(key, "test", "ferritin"),
        calendar_feed.event_uid(key, "appointment", "appointment"),
    }
    assert feed_uids(left) == feed_uids(right) == expected


@postgres
def test_refreshed_reviews_follow_the_sqlite_store(pair):
    old_review = {**review_of(REQUEST + "TSH a cada 1 ano\n"), "version": 1}
    request = pair.upload(
        doc_fields(category="request", title="Old request", date="2026-01-10", note=...),
        pdf("old request"),
        old_review,
    )
    pair.upload(doc_fields(), pdf("current lab"), review_of(LAB))
    pair.upload(
        doc_fields(filename="scan.png", media_type="image/png", title="Scan"), PNG + b"scan"
    )
    plan = pair.same("status")["followup"]
    tsh = next(item for item in plan if item["exam_key"] == "tsh")["id"]
    pair.same("update_followup", tsh, "discuss", override={"every": 2, "unit": "years"})
    fresh = review_of(REQUEST)
    reviews = {pdf("old request"): fresh}

    def inspect_stub(raw, *, private_directory):
        assert private_directory in pair.homes
        return reviews[raw]

    counts = pair.same("refresh_reviews", inspect_stub)
    assert counts == {"pdfs": 2, "current": 1, "refreshed": 1, "override_dropped": 1}
    pair.same("status")
    pair.same("review", request)
    # Nothing is stale any more.
    assert pair.same("refresh_reviews", inspect_stub) == {"pdfs": 2, "current": 2}


# --------------------------------------------------------------------------- boundary (M1, M2)


@postgres
@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("capture_document", (doc_fields(title="x" * 161), pdf("a"))),
        ("capture_document", (doc_fields(title="\x00"), pdf("b"))),
        ("capture_document", (doc_fields(filename=""), pdf("c"))),
        ("capture_document", (doc_fields(note="n" * 601), pdf("d"))),
        ("capture_document", (doc_fields(category="letter"), pdf("e"))),
        ("capture_document", (doc_fields(media_type="text/html"), pdf("f"))),
        ("capture_document", (doc_fields(date="1899-12-31"), pdf("g"))),
        ("capture_document", (doc_fields(date="20110213"), pdf("h"))),
        ("capture_document", ({**doc_fields(), "unknown": 1}, pdf("i"))),
        (
            "capture_document",
            ({**doc_fields(), "_review": {**review_of(LAB), "kind": "Lab"}}, pdf("j")),
        ),
        (
            "capture_document",
            ({**doc_fields(), "_review": {**review_of(LAB), "version": "6"}}, pdf("k")),
        ),
        (
            "capture_document",
            (
                {
                    **doc_fields(),
                    "_review": {
                        **review_of(LAB),
                        "candidates": [{"name": "Ferritin", "value": "222", "colour": "red"}],
                    },
                },
                pdf("l"),
            ),
        ),
        # HEALTH-03C: review_candidate_printed_flag_check (1 to 8 characters).
        *(
            (
                "capture_document",
                (
                    {
                        **doc_fields(),
                        "_review": {
                            **review_of(LAB),
                            "candidates": [
                                {"name": "Ferritin", "value": "222", "printed_flag": flag}
                            ],
                        },
                    },
                    pdf("flag " + str(flag)),
                ),
            )
            for flag in ("", "H" * 9, 1)
        ),
        (
            "capture_document",
            (
                {
                    **doc_fields(category="request"),
                    "_review": {
                        **review_of(REQUEST),
                        "request_exams": [
                            {"key": "tsh", "name": "TSH", "source_page": 1, "interval": None}
                        ]
                        * 2,
                    },
                },
                pdf("m"),
            ),
        ),
        ("save_entry", ({"date": "2026-01-05", "name": "Marker", "value": "9" * 81, "unit": ""},)),
        ("save_entry", ({"date": "2026-01-05", "name": "Marker", "value": "9", "unit": "u" * 61},)),
        (
            "save_entry",
            (
                {
                    "date": "2026-01-05",
                    "name": "Marker",
                    "value": "9",
                    "unit": "",
                    "reference_range": "r" * 121,
                },
            ),
        ),
        ("save_entry", ({"date": "2026-01-05", "name": "Marker", "value": "9", "unit": ""}, b"x")),
        ("add_followup", ({"label": "l" * 161, "status": "discuss"},)),
        ("add_followup", ({"label": "Fine", "status": "later"},)),
        ("save_reminder", ({"next_date": "2027-01-01", "interval_days": 3661},)),
        ("save_reminder", ({"next_date": "2027-01-01"},)),
    ],
)
def test_every_check_is_mirrored_before_anything_is_written(store, pg, method, args):
    before = pg.counts()
    with pytest.raises(ClinicalRecordRejected) as caught:
        getattr(store, method)(*copy.deepcopy(args))
    assert caught.value.status_code == 422
    assert pg.counts() == before


@postgres
def test_send_fields_are_checked_before_pages_leave(store, pg):
    document, _ = store.capture_document(doc_fields(), pdf("send fields"))
    good = {
        "document_id": document["id"],
        "title": "Synthetic report",
        "at": "2026-03-01T08:00:00Z",
        "model": "anthropic/claude-opus-5.5",
        "pages": [1],
        "page_count": 1,
        "provider": {"zdr": True},
        "status": "started",
        "requests": 0,
    }
    for change in (
        {"status": "done"},
        {"at": "2026-03-01T08:00:00.5Z"},
        {"at": "2026-03-01 08:00:00"},
        {"pages": [], "page_count": 0},
        {"pages": [0], "page_count": 1},
        {"page_count": 2},
        {"document_id": "nope"},
        {"model": ""},
        {"extra": True},
    ):
        with pytest.raises(ClinicalRecordRejected):
            store.log_egress({**good, **change})
    assert pg.counts()["egress_log"] == 0


@postgres
def test_nul_is_removed_and_a_bypassed_check_reports_no_value(store, pg, monkeypatch):
    saved, _ = store.capture_document(doc_fields(title="Synthetic\x00 report"), pdf("nul"))
    assert store.document(saved["id"])[0]["title"] == "Synthetic report"

    original = store_module._document_row

    def unchecked(fields, content):
        row = original(doc_fields(), content)
        return {**row, "title": CANARY * 20}

    monkeypatch.setattr(store_module, "_document_row", unchecked)
    with pytest.raises(StorageRejected) as caught:
        store.capture_document(doc_fields(), pdf("canary"))
    error = caught.value
    assert (error.sqlstate, error.constraint) == ("23514", "clinical_document_title_check")
    assert CANARY not in str(error) and CANARY not in repr(error.args)
    assert error.__cause__ is None and error.__suppress_context__


@postgres
def test_a_result_longer_than_a_saved_result_waits_for_the_owner(store, pg, env_file):
    """Known difference: SQLite saves any length; PostgreSQL refuses the owner's approval with a
    422 and leaves the row pending when the cross-check would import it."""
    review = review_of(LAB)
    review["candidates"][0]["reference_range"] = "3" * 121
    document, _ = store.capture_document({**doc_fields(), "_review": review}, pdf("long"))
    rows = store.review(document["id"])["candidates"]
    with pytest.raises(ClinicalRecordRejected) as caught:
        store.save_review(document["id"], [rows[0], rows[1]], "2011-02-13")
    assert caught.value.detail == "A selected result is longer than a saved result can hold"
    assert pg.counts()["lab_result"] == 0
    result = panel_crosscheck.run(
        store,
        store._home,
        document["id"],
        env_file=env_file,
        transport=Provider(completion()),
        render=render,
    )
    # Ferritin agreed but is too long to save; the tTG IgA row agreed and is saved.
    assert result["imported"] == 1
    assert [item["saved"] for item in result["items"] if item["outcome"] == "agree"] == [
        False,
        True,
    ]


@postgres
def test_a_printed_flag_longer_than_a_saved_result_holds_is_refused(store, pg):
    """HEALTH-03C, as above: lab_result_printed_flag_check holds 1 to 8 characters. The local
    reader keeps one character, so only a hand-made row can be longer; SQLite would save it."""
    document, _ = store.capture_document(doc_fields(), pdf("long flag"))
    for flag in ("H" * 9, ""):
        with pytest.raises(ClinicalRecordRejected) as caught:
            store.save_review(
                document["id"],
                [{"name": "Ferritin", "value": "222", "printed_flag": flag}],
                "2011-02-13",
            )
        assert caught.value.detail == "A selected result is longer than a saved result can hold"
    assert pg.counts()["lab_result"] == 0
    saved = {"name": "Ferritin", "value": "222", "printed_flag": "H" * 8}
    assert store.save_review(document["id"], [saved], "2011-02-13") == 1
    assert store.results()[0]["printed_flag"] == "H" * 8


# --------------------------------------------------------------------------- the routes


async def call(app, method, path, *, data=b"", headers=None):
    request_headers = {"host": "127.0.0.1:3110", "content-type": "application/json"}
    request_headers["origin"] = ORIGIN
    request_headers.update(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    events = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        events.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": BASE + path,
            "query_string": b"",
            "headers": [(key.encode(), value.encode()) for key, value in request_headers.items()],
            "client": ("127.0.0.1", 25137),
            "server": ("127.0.0.1", 3110),
        },
        receive,
        send,
    )
    return events[0]["status"], b"".join(message.get("body", b"") for message in events[1:])


def upload_headers(fields: dict) -> dict:
    encoded = b64encode(json.dumps(fields, ensure_ascii=False).encode()).decode("ascii")
    return {"content-type": "application/pdf", "x-clinical-metadata": encoded}


def route_scenario(app, make_stale) -> list[tuple[int, bytes]]:
    """Every answer of one owner session; ids are deterministic, so both backends must agree."""
    answers = []

    def send(method, path, **options):
        status, body = asyncio.run(call(app, method, path, **options))
        answers.append((status, body))
        try:
            return status, json.loads(body) if body else None
        except (ValueError, UnicodeDecodeError):
            return status, body  # the calendar file or the document itself

    fields = {key: value for key, value in doc_fields().items() if key != "media_type"}
    status, created = send(
        "POST", "/documents", data=pdf("route lab"), headers=upload_headers(fields)
    )
    assert status == 201
    document = created["id"]
    send("POST", "/documents", data=pdf("route lab"), headers=upload_headers(fields))
    send("GET", f"/documents/{document}/review")
    assert send("POST", f"/documents/{document}/crosscheck", data={"consent": True})[0] == 200
    make_stale(document)
    offered = send("GET", f"/documents/{document}/review")[1]
    stale = next(index for index, row in enumerate(offered["candidates"]) if row.get("stale"))
    review = f"/documents/{document}/review"
    assert send("POST", review, data={"date": "2011-02-13", "indices": [stale]})[0] == 409
    assert send("POST", review, data={"date": "2011-02-13", "indices": [99]})[0] == 422
    assert send("POST", review, data={"date": "2011-02-13", "indices": [1]}) == (200, {"saved": 1})
    assert send("DELETE", f"/documents/{document}")[0] == 409
    assert send("GET", f"/documents/{'0' * 32}/review")[0] == 404
    assert send("PATCH", f"/documents/{'f' * 32}", data={"category": "lab"})[0] == 404
    assert send("DELETE", f"/results/{'b' * 32}")[0] == 404
    assert send("GET", "/reminder.ics")[0] == 404

    request = {**fields, "category": "request", "title": "Route request", "date": "2026-01-10"}
    status, created = send(
        "POST", "/documents", data=pdf("route request"), headers=upload_headers(request)
    )
    assert status == 201
    plan = send("GET", "/status")[1]["followup"]
    derived = next(item for item in plan if item["exam_key"] == "ferritin")["id"]
    send("PATCH", f"/followup/{derived}", data={"status": "discuss", "every": 2, "unit": "months"})
    assert send("DELETE", f"/followup/{derived}")[0] == 409
    assert send("PATCH", f"/followup/{'a' * 32}", data={"status": "discuss"})[0] == 404
    assert send("POST", f"/documents/{created['id']}/crosscheck", data={"consent": True})[0] == 422
    assert send("GET", "/reminder.ics")[0] == 200
    send("GET", "/egress")
    send("GET", "/panels")
    send("GET", "/status")
    send("GET", f"/documents/{document}", headers={"content-type": "application/json"})
    return answers


@postgres
def test_routes_answer_byte_for_byte_like_sqlite(pg, tmp_path, clock, env_file, monkeypatch):
    sqlite_home, pg_home = make_homes(tmp_path)
    reviews = {pdf("route lab"): review_of(LAB), pdf("route request"): review_of(REQUEST)}
    monkeypatch.setattr(
        "api.clinical_exams.inspect_pdf", lambda raw, *, private_directory: reviews[raw]
    )
    options = {
        "env_file": env_file,
        "crosscheck_transport": Provider(completion()),
        "render_pages": render,
    }

    def app_for(router) -> FastAPI:
        app = FastAPI()
        app.include_router(router)
        return app

    def stale_in_sqlite(document: str) -> None:
        sealed = SqliteClinicalStore(sqlite_home)
        with closing(sqlite3.connect(sqlite_home / "clinical.sqlite3")) as connection, connection:
            (data,) = connection.execute(
                "SELECT metadata FROM entries WHERE id = ?", (document,)
            ).fetchone()
            entry = json.loads(sealed._open(data, f"metadata:{document}"))
            for draft in entry["_model_drafts"]:
                draft.pop("printed_name", None)
                draft.pop("printed_section", None)
            connection.execute(
                "UPDATE entries SET metadata = ? WHERE id = ?",
                (sealed._seal(personal_clinical._encoded(entry), f"metadata:{document}"), document),
            )

    def stale_in_postgres(document: str) -> None:
        with pg.admin() as conn:
            conn.execute(
                "UPDATE health.model_draft SET printed_name = NULL, printed_section = NULL "
                "WHERE document_id = %s",
                (UUID(hex=document),),
            )

    sqlite_app = app_for(personal_clinical.create_clinical_router(sqlite_home, **options))
    expected = route_scenario(sqlite_app, stale_in_sqlite)

    clock.current = T0
    monkeypatch.setattr(personal_clinical, "uuid4", Ids())
    monkeypatch.setattr(store_module, "uuid4", Ids())
    postgres_store = ClinicalStore(pg.pool, home=pg_home, root_key=STORE_KEY, clock=clock.now)
    postgres_store._identity_key = sqlite_identity_key()
    with monkeypatch.context() as patched:
        patched.setattr(personal_clinical, "ClinicalStore", lambda home: postgres_store)
        router = personal_clinical.create_clinical_router(pg_home, **options)
    actual = route_scenario(app_for(router), stale_in_postgres)

    assert [status for status, _ in actual] == [status for status, _ in expected]
    for (status, body), (_, wanted) in zip(actual, expected, strict=True):
        assert body == wanted, status
