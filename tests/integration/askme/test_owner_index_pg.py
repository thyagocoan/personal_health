"""ASKME-05 on PostgreSQL: ``PgIndexRepository`` over ``phi_local`` 0013 (ASK_ME.md 3, 7.1, 12).

Acceptance checked here, as ``phi_app`` (C4 grants) on a disposable database with every real
migration applied:

* sources are opened with their own stores' sealing (journal ``pg journal v1``; documents
  ``pg clinical content v1`` and ``content:<id>``), created through ``JournalStore`` and
  ``ClinicalStore`` so a drift in either format fails here;
* chunks are sealed under ``pg askme index v1`` with the 7.1 AAD and sizes; no plaintext of a
  note, document or the canary is readable in any ``askme_*`` column;
* stamps: journal ``revision``; document ``updated_at`` (UTC, microseconds); a changed source is
  stale and its old chunks are replaced in one transaction; a stamp that moved meanwhile writes
  nothing; ``askme_index_state`` outcomes, and unreachable documents left pending;
* deleting the source deletes its chunks (FK cascade) and the next search no longer finds it;
  the change token (count, newest ``indexed_at``, sum of the IDs' low 32 bits) moves on insert
  and delete;
* rebuild clears both tables; counts for the index status.

Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest
from localdb import test_sync_store as sync_tests

from api import clinical_exams
from api.askme import owner_index as oi
from api.localdb.clinical_store import ClinicalStore
from api.localdb.journal_store import JournalStore
from api.research import embedding

STORE_KEY = sync_tests.STORE_KEY
TODAY = date(2026, 12, 12)
CANARY = "Qwyxlent Vargastrom"
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
postgres = pytest.mark.postgres

HEADER = [f"Cabeçalho sintético {n}" for n in range(11)] + [f"Paciente: {CANARY}"]
FOOTER = [f"Rodapé sintético {n}" for n in range(5)] + [f"Assinado para {CANARY}"]


def lexical_encode(prefixed: list[str]) -> np.ndarray:
    out = np.zeros((len(prefixed), embedding.DIMENSION), dtype=np.float32)
    for row, text in enumerate(prefixed):
        for word in re.findall(r"\w+", clinical_exams.fold_text(text.split(": ", 1)[1])):
            slot = int.from_bytes(sha256(word.encode()).digest()[:4], "little")
            out[row, slot % embedding.DIMENSION] += 1.0
        out[row, -1] += 0.01
    return out


class Port:
    """An in-process ``ocr`` service: text layers by content, or unreachable.

    Answers ``(value, reason)`` as :class:`oi.OcrPort` does: an unknown document and every
    OCR request are refused; a service that is down is ``unreachable`` (not stalled).
    """

    def __init__(self):
        self.pages: dict[bytes, list[str]] = {}
        self.up = True

    def text(self, data, *, timeout):
        if not self.up:
            return None, "unreachable"
        pages = self.pages.get(data)
        return (pages, "ok") if pages is not None else (None, "refused")

    def ocr(self, data, *, language, timeout):
        return (None, "unreachable") if not self.up else (None, "refused")


def pdf(label: str) -> bytes:
    return b"%PDF-1.4\n% synthetic ASKME-05 " + label.encode() + b"\n%%EOF\n"


@pytest.fixture
def kit(pg, tmp_path):
    port = Port()
    repository = oi.PgIndexRepository(pg.pool, root_key=STORE_KEY)
    return SimpleNamespace(
        pg=pg,
        port=port,
        repository=repository,
        journal=JournalStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY),
        clinical=ClinicalStore(pg.pool, home=tmp_path, root_key=STORE_KEY),
        index=oi.OwnerIndex(
            repository,
            root_key=STORE_KEY,
            embedder=embedding.E5Embedder(lexical_encode),
            ocr=port,
        ),
    )


def note(kit, text: str, tags=(), day="2026-12-10") -> dict:
    return kit.journal.create({"entry_date": day, "time": None, "text": text, "tags": list(tags)})


def document(kit, label: str, body: list[str], *, category="imaging", day="2026-08-14") -> str:
    content = pdf(label)
    kit.port.pages[content] = ["\n".join(HEADER + body + FOOTER)]
    fields = {
        "category": category,
        "title": f"Synthetic {label}",
        "date": day,
        "filename": f"synthetic-{label}.pdf",
        "media_type": "application/pdf",
    }
    summary, created = kit.clinical.capture_document(fields, content)
    assert created
    return summary["id"]


def chunk_rows(kit) -> list[tuple]:
    return kit.pg.all(
        "SELECT chunk_id, journal_entry_id, document_id, source_stamp, ordinal, page, model_tag, "
        "chunk_version, octet_length(vector_enc), octet_length(text_enc), vector_enc, text_enc "
        "FROM health.askme_chunk ORDER BY ordinal, chunk_id"
    )


# --------------------------------------------------------------------------- without a database


def test_the_repository_has_every_contract_method():
    for name in oi.IndexRepository.__dict__:
        if not name.startswith("_"):
            assert callable(getattr(oi.PgIndexRepository, name)), name


# --------------------------------------------------------------------------- PostgreSQL


@postgres
def test_a_pass_seals_journal_and_document_chunks_with_the_71_shape(kit):
    entry = note(kit, f"Synthetic note about a long walk. {CANARY} is not in a header here.")
    doc = document(kit, "echo", ["Fígado de dimensões normais.", "Rins tópicos sem dilatação."])
    report = kit.index.run_pass()
    assert report.outcome == oi.DONE and report.journal_indexed == 1
    assert report.documents == {oi.INDEXED: 1}
    rows = chunk_rows(kit)
    assert len(rows) == 2
    by_source = {(r[1] or r[2]).hex: r for r in rows}
    journal_row, document_row = by_source[entry["id"]], by_source[doc]
    assert journal_row[3] == "1" and journal_row[5] is None
    stamp = kit.pg.one(
        "SELECT to_char(updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') "
        "FROM health.clinical_document WHERE document_id = %s",
        uuid.UUID(hex=doc),
    )[0]
    assert document_row[3] == stamp and document_row[5] == 1
    for row in rows:
        assert row[6:10] == ("me5l1024", "k1", 4124, row[9]) and 29 <= row[9] <= 8220
    state = kit.pg.one("SELECT source_stamp, outcome FROM health.askme_index_state")
    assert state == (stamp, "indexed")
    # Nothing readable: no note text, no document text, no canary in any askme column.
    dump = b"".join(bytes(r[10]) + bytes(r[11]) for r in rows)
    for plain in (b"walk", "Fígado".encode(), CANARY.encode(), b"Rins"):
        assert plain not in dump
    sealer = oi.Sealer(STORE_KEY)
    texts = {
        (row[1] or row[2]).hex: sealer.open_text(row[0], row[1] or row[2], row[3], bytes(row[11]))
        for row in rows
    }
    assert texts[doc]["method"] == "text" and CANARY not in texts[doc]["text"]
    assert "Cabeçalho" not in texts[doc]["text"] and "Rodapé" not in texts[doc]["text"]
    assert texts[entry["id"]]["text"].startswith("Synthetic note about a long walk.")
    # The AAD binds each sealed column to its row, label, source and stamp.
    swapped = sealer.open_text(row[0], row[1] or row[2], "2", bytes(rows[0][11]))
    assert swapped is None
    assert (
        sealer.open_vector(rows[0][0], rows[0][1] or rows[0][2], rows[0][3], bytes(rows[0][11]))
        is None
    )


@postgres
def test_search_finds_both_kinds_and_unseals_only_the_hits(kit):
    note(kit, "Felt tired after the long run.", day="2026-01-05")
    doc = document(kit, "ecg", ["Ritmo sinusal regular com frequência de 68 por minuto."])
    kit.index.run_pass()
    hits = kit.index.search(["ritmo sinusal"], floor=-1.0).hits
    assert hits[0].source_id == doc and hits[0].kind == oi.DOCUMENT
    assert hits[0].source_date == "2026-08-14" and hits[0].category == "imaging"
    assert hits[0].method == "text" and "Ritmo sinusal" in hits[0].text
    window = (date(2026, 1, 1), date(2026, 1, 31))
    hits = kit.index.search(["tired run"], window=window, floor=-1.0).hits
    assert [h.kind for h in hits] == [oi.JOURNAL] and hits[0].source_date == "2026-01-05"


@postgres
def test_stamps_make_changed_sources_stale_and_replace_their_chunks(kit):
    entry = note(kit, "First version of a synthetic note.")
    doc = document(kit, "ultra", ["Baço de dimensões normais."])
    kit.index.run_pass()
    assert kit.index.run_pass().sources == 0
    old = {r[0] for r in chunk_rows(kit)}
    kit.journal.replace(
        entry["id"],
        {"entry_date": "2026-12-10", "time": None, "text": "Second version.", "tags": ["x"]},
        entry["revision"],
    )
    kit.clinical.update_document(doc, "other", "2026-08-15")
    report = kit.index.run_pass()
    assert report.journal_indexed == 1 and report.documents == {oi.INDEXED: 1}
    rows = chunk_rows(kit)
    assert old.isdisjoint({r[0] for r in rows}) and len(rows) == 2
    assert {r[3] for r in rows if r[1]} == {"2"}
    hit = kit.index.search(["second version"], floor=-1.0).hits[0]
    assert hit.text == "Second version." and hit.tags == ("x",)
    assert kit.index.search(["baço"], kinds={oi.DOCUMENT}, floor=-1.0).hits[0].category == "other"


@postgres
def test_a_stamp_that_moved_meanwhile_writes_nothing(kit):
    entry = note(kit, "A note that changes during the pass.")
    (source,) = kit.repository.stale_journal(limit=5, skip=())
    kit.journal.replace(
        entry["id"],
        {"entry_date": "2026-12-10", "time": None, "text": "Changed.", "tags": []},
        entry["revision"],
    )
    assert kit.repository.replace_journal(source.entry_id, source.stamp, []) is False
    doc = document(kit, "moving", ["Texto sintético."])
    (pending,) = kit.repository.stale_documents(limit=5, skip=())
    kit.clinical.update_document(doc, "other", "2026-08-15")
    assert (
        kit.repository.replace_document(pending.document_id, pending.stamp, oi.NO_TEXT, []) is False
    )
    assert kit.pg.one("SELECT count(*) FROM health.askme_index_state")[0] == 0


@postgres
def test_outcomes_unreachable_and_counts(kit):
    note(kit, "A synthetic note.")
    doc = document(kit, "down", ["Texto sintético."])
    kit.port.up = False
    report = kit.index.run_pass()
    assert report.outcome == oi.UNREACHABLE and report.journal_indexed == 1
    assert kit.pg.one("SELECT count(*) FROM health.askme_index_state")[0] == 0
    counts = kit.index.status()
    assert counts["documents_pending"] == 1 and counts["journal_indexed"] == 1
    kit.port.up = True
    blank = pdf("blank")
    kit.port.pages[blank] = ["\n"]
    summary, _ = kit.clinical.capture_document(
        {"category": "other", "title": "Blank", "date": "2026-01-01",
         "filename": "blank.pdf", "media_type": "application/pdf"},
        blank,
    )  # fmt: skip
    report = kit.index.run_pass()
    assert report.documents == {
        oi.INDEXED: 1,
        oi.FAILED: 1,
    }  # empty text layer, OCR refused: failed
    outcomes = dict(kit.pg.all("SELECT document_id::text, outcome FROM health.askme_index_state"))
    assert outcomes == {
        str(uuid.UUID(hex=doc)): "indexed",
        str(uuid.UUID(hex=summary["id"])): "failed",
    }
    counts = kit.index.status()
    assert counts["documents_indexed"] == 1 and counts["documents_failed"] == 1
    assert counts["documents_pending"] == 0 and counts["journal_pending"] == 0
    assert counts["chunks"] == 2


@postgres
def test_deleting_the_source_cascades_and_the_cache_token_moves(kit):
    entry = note(kit, "A note about an umbrella.")
    doc = document(kit, "gone", ["Texto sintético sobre guarda-chuva."])
    kit.index.run_pass()
    first = kit.repository.change_token()
    assert first[0] == 2 and isinstance(first[1], datetime) and int(first[2]) > 0
    low = sum(row[0].int & 0xFFFFFFFF for row in chunk_rows(kit))
    assert int(first[2]) == low
    assert kit.index.search(["umbrella"], floor=-1.0).hits
    assert kit.journal.delete(entry["id"], entry["revision"])
    second = kit.repository.change_token()
    assert second[0] == 1 and second != first
    assert all(h.kind != oi.JOURNAL for h in kit.index.search(["umbrella"], floor=-1.0).hits)
    assert kit.clinical.delete_entry(doc, document=True)
    assert kit.pg.one("SELECT count(*) FROM health.askme_chunk")[0] == 0
    assert kit.pg.one("SELECT count(*) FROM health.askme_index_state")[0] == 0
    assert kit.index.search(["umbrella"], floor=-1.0).hits == []
    assert kit.repository.change_token()[0] == 0


@postgres
def test_rebuild_clears_both_tables_and_reindexes(kit):
    note(kit, "A note.")
    document(kit, "again", ["Texto sintético."])
    kit.index.run_pass()
    kit.index.rebuild()
    assert kit.pg.one("SELECT count(*) FROM health.askme_chunk")[0] == 0
    assert kit.pg.one("SELECT count(*) FROM health.askme_index_state")[0] == 0
    report = kit.index.run_pass()
    assert report.journal_indexed == 1 and report.documents == {oi.INDEXED: 1}


@postgres
def test_recent_journal_refresh_uses_updated_at(kit):
    note(kit, "Written a moment ago.")
    old = note(kit, "Written long ago.")
    kit.pg.one(
        "UPDATE health.journal_entry SET updated_at = %s WHERE entry_id = %s RETURNING 1",
        datetime(2025, 1, 1, tzinfo=UTC),
        uuid.UUID(hex=old["id"]),
    )
    assert kit.index.index_recent_journal() == 1
    assert {r[1].hex for r in chunk_rows(kit) if r[1]} != {old["id"]}
