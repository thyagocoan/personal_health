"""0010 printed_flag on a database that already holds clinical rows (HEALTH-03C). Synthetic data.

Acceptance: applying 0010 after the earlier files keeps every existing review row, result and
AI draft with its values, and they read with no printed flag (NULL, no backfill); the new
columns are nullable text that hold 1 to 8 characters, refused otherwise by a named CHECK; the
file's statements can run again without error; the file only adds columns. The PostgreSQL tests
need ``pytest --postgres``.
"""

from __future__ import annotations

import io
import re
import shutil
from uuid import UUID

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from api.localdb import migrate
from api.localdb.clinical_store import MAX_PRINTED_FLAG, ClinicalStore
from api.localdb.identity import make_key_check

from .test_sync_store import STORE_KEY, give_to_migrator

postgres = pytest.mark.postgres
MIGRATIONS = migrate.MIGRATIONS_DIR
# The number the lead assigned (L8); found by name so the checks follow the file.
FLAG_FILE = next(MIGRATIONS.glob("*_printed_flag.sql"))
VERSION = int(FLAG_FILE.name[:4])
TABLES = ("review_candidate", "lab_result", "model_draft")
# Columns later migrations add to these tables: 0010 printed_flag, 0014 lab_result.agreement.
LATER_COLUMNS = ("printed_flag", "agreement")
DOCUMENT = UUID(int=0x0010_0001)
RESULT = UUID(int=0x0010_0002)
TYPED = UUID(int=0x0010_0003)


def code_lines(text: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def test_0010_only_adds_nullable_columns():
    """Additive and idempotent: three ADD COLUMN IF NOT EXISTS, nothing that changes a row."""
    code = code_lines(FLAG_FILE.read_text(encoding="utf-8"))
    statements = [part.strip() for part in code.split(";") if part.strip()]
    assert len(statements) == len(TABLES)
    for table, statement in zip(TABLES, statements, strict=True):
        assert re.fullmatch(
            rf"ALTER TABLE health\.{table}\s+ADD COLUMN IF NOT EXISTS printed_flag text\s+"
            rf"CONSTRAINT {table}_printed_flag_check\s+"
            rf"CHECK \(char_length\(printed_flag\) BETWEEN 1 AND {MAX_PRINTED_FLAG}\)",
            statement,
        ), statement
    assert not re.search(
        r"\b(UPDATE|DELETE|DROP|TRUNCATE|INSERT|NOT NULL|DEFAULT)\b", code, re.IGNORECASE
    )


def apply(conninfo: str, directory, *, first: bool = False) -> None:
    out = io.StringIO()
    initialize = (
        migrate.InitializeIdentity("test", lambda instance: make_key_check(STORE_KEY, instance))
        if first
        else None
    )
    with psycopg.connect(conninfo, autocommit=True, connect_timeout=10) as conn:
        code = migrate.apply(
            conn, directory, expect_class="test", initialize=initialize, no_backup=True, out=out
        )
    assert code == migrate.EXIT_OK, out.getvalue()


def seed(conn: psycopg.Connection) -> None:
    """One lab report with a review row, an approved result, an AI draft and a typed result."""
    conn.execute(
        "INSERT INTO health.clinical_document (document_id, byte_size, category, title, "
        "filename, media_type, content_key) VALUES (%s, 64, 'lab', 'Synthetic report', "
        "'synthetic.pdf', 'application/pdf', %s)",
        (DOCUMENT, bytes(range(32))),
    )
    conn.execute(
        "INSERT INTO health.document_review (document_id, extractor_version, extraction, "
        "detected_kind) VALUES (%s, 6, 'review', 'lab')",
        (DOCUMENT,),
    )
    conn.execute(
        "INSERT INTO health.review_candidate (document_id, ordinal, exam_key, name, value_text, "
        "unit, reference_range, source_page, match_key) VALUES "
        "(%s, 0, 'ferritin', 'Ferritin', '222', 'ng/mL', '22 a 444', 1, 'k-ferritin')",
        (DOCUMENT,),
    )
    conn.execute(
        "INSERT INTO health.lab_result (result_id, result_date, name, exam_key, value_text, "
        "unit, reference_range, document_id, source_page, match_key) VALUES "
        "(%s, DATE '2011-02-13', 'Ferritin', 'ferritin', '222', 'ng/mL', '22 a 444', %s, 1, "
        "'k-ferritin')",
        (RESULT, DOCUMENT),
    )
    conn.execute(
        "INSERT INTO health.lab_result (result_id, result_date, name, value_text, unit) VALUES "
        "(%s, DATE '2026-01-05', 'Synthetic marker', '4,2', 'mg/L')",
        (TYPED,),
    )
    conn.execute(
        "INSERT INTO health.model_draft (document_id, ordinal, source_page, outcome, exam_key, "
        "name, value_text, unit, printed_name, match_key) VALUES "
        "(%s, 0, 1, 'model_only', 'creatinine', 'Creatinine', '1,3', 'mg/dL', 'Creatinina', "
        "'k-creatinine')",
        (DOCUMENT,),
    )


def snapshot(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    """Every row of the three tables, without the columns 0010 and later files add."""
    found = {}
    for table in TABLES:
        columns = [
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                "'health' AND table_name = %s AND column_name <> ALL(%s) "
                "ORDER BY ordinal_position",
                (table, list(LATER_COLUMNS)),
            )
        ]
        listed = ", ".join(columns)
        found[table] = conn.execute(
            f"SELECT {listed} FROM health.{table} ORDER BY {listed}"
        ).fetchall()
    return found


@pytest.fixture
def migrator(postgres_server, postgres_roles, tmp_path):
    """A database at the file before 0010 holding clinical rows, then migrated to the end."""
    database = postgres_server.create_database()
    try:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        conninfo = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        before = tmp_path / "before"
        before.mkdir()
        for path in MIGRATIONS.glob("*.sql"):
            if int(path.name[:4]) < VERSION:
                shutil.copyfile(path, before / path.name)
        apply(conninfo, before, first=True)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            seed(conn)
            rows_before = snapshot(conn)
        apply(conninfo, MIGRATIONS)
        yield conninfo, rows_before
    finally:
        postgres_server.drop_database(database.name)


@postgres
def test_0010_keeps_existing_clinical_rows_and_reads_them_without_a_flag(migrator):
    conninfo, rows_before = migrator
    with psycopg.connect(conninfo, autocommit=True) as conn:
        assert snapshot(conn) == rows_before
        for table in TABLES:
            assert conn.execute(
                f"SELECT count(*), count(printed_flag) FROM health.{table}"
            ).fetchone() == (len(rows_before[table]), 0), table
        # Additive and idempotent: the statements run again without error or change.
        conn.execute(FLAG_FILE.read_text(encoding="utf-8"))
        assert snapshot(conn) == rows_before
        # The reads the store runs, on this connection (they use no pool state).
        store = ClinicalStore.__new__(ClinicalStore)
        entry = store._documents(conn)[DOCUMENT.hex]
        results = ClinicalStore._results(conn)
    (candidate,) = entry["_review"]["candidates"]
    (draft,) = entry["_model_drafts"]
    assert "printed_flag" not in candidate and "printed_flag" not in draft
    assert candidate["reference_range"] == "22 a 444"
    assert [result["id"] for result in results] == [RESULT.hex, TYPED.hex]
    assert not any("printed_flag" in result for result in results)


@postgres
def test_0010_columns_are_nullable_text_of_one_to_eight_characters(migrator):
    conninfo, _ = migrator
    with psycopg.connect(conninfo, autocommit=True) as conn:
        for table in TABLES:
            assert conn.execute(
                "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema = 'health' AND table_name = %s AND column_name = 'printed_flag'",
                (table,),
            ).fetchone() == ("text", "YES", None), table
        candidate = (
            "INSERT INTO health.review_candidate (document_id, ordinal, name, value_text, "
            "match_key, printed_flag) VALUES (%s, 1, 'TSH', '3,3', 'k-tsh', %s)"
        )
        result = (
            "INSERT INTO health.lab_result (result_id, result_date, name, value_text, "
            "document_id, match_key, printed_flag) VALUES "
            "(%s, DATE '2011-02-13', 'TSH', '3,3', %s, 'k-tsh', %s)"
        )
        draft = (
            "INSERT INTO health.model_draft (document_id, ordinal, source_page, outcome, "
            "exam_key, name, value_text, match_key, printed_flag) VALUES "
            "(%s, 1, 1, 'model_only', 'tsh', 'TSH', '2,8', 'k-tsh', %s)"
        )
        writes = {
            "review_candidate": (candidate, lambda flag: (DOCUMENT, flag)),
            "lab_result": (result, lambda flag: (UUID(int=0x0010_0100), DOCUMENT, flag)),
            "model_draft": (draft, lambda flag: (DOCUMENT, flag)),
        }
        for table, (statement, params) in writes.items():
            for flag in ("", "H" * (MAX_PRINTED_FLAG + 1)):
                with pytest.raises(psycopg.errors.CheckViolation) as caught:
                    conn.execute(statement, params(flag))
                assert caught.value.diag.constraint_name == f"{table}_printed_flag_check"
            # Verbatim, whatever was printed, up to eight characters.
            conn.execute(statement, params("Ĥ*" * (MAX_PRINTED_FLAG // 2)))
            assert conn.execute(
                f"SELECT count(*) FROM health.{table} WHERE printed_flag = %s",
                ("Ĥ*" * (MAX_PRINTED_FLAG // 2),),
            ).fetchone() == (1,)
