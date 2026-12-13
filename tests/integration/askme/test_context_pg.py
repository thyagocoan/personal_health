"""ASKME-06 on PostgreSQL: ``build_context`` over the real ``phi_local`` stores (ASK_ME.md 4).

As ``phi_app`` on a disposable database with every real migration applied, the synthetic owner
of ``tests/fixtures/askme/owners/owner_a.json`` is written through the stores' own write paths
(profile, Ask me settings and a finished turn, a typed-in result and two documents, Apple
Health samples, a medicine and its doses, a journal note), the owner index runs a pass, and the
context is built from what the stores read back:

* the identifiers come from the four sources (profile, clinical documents, Apple Health source
  labels, the Ask me lists) and the canary name, date of birth, record number, physicians,
  location, never-send words and source labels are absent from the block, the preview, the
  receipt and the request payload;
* each category's lines come out in the 4.2 shapes from real store payloads (no data versus a
  recorded 0, "entered by you", the dose count from the medicine lane);
* the earlier turn is read back from the sealed history;
* with own data off nothing but the Ask me history is touched.

Tests marked ``postgres`` need ``pytest --postgres``. Synthetic data only.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from localdb import test_sync_store as sync_tests

from api import clinical_exams, ocr_service
from api.askme import answer, context, identifiers
from api.askme import owner_index as oi
from api.localdb.askme_store import AskMeStore
from api.localdb.clinical_store import ClinicalStore
from api.localdb.journal_store import JournalStore
from api.localdb.medicine_store import MedicineStore
from api.localdb.planning_store import PlanningStore
from api.localdb.profile_store import ProfileStore
from api.localdb.sync_store import SyncStore
from api.research import embedding

STORE_KEY = sync_tests.STORE_KEY
TODAY = date(2026, 12, 12)
ZONE = ZoneInfo("America/Sao_Paulo")
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "askme"
OWNER = json.loads((FIXTURES / "owners" / "owner_a.json").read_text(encoding="utf-8"))
CANARY = OWNER["canary"]
schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
postgres = pytest.mark.postgres


def lexical_encode(prefixed: list[str]) -> np.ndarray:
    """A deterministic bag-of-words stand-in for e5 (no model, no network)."""
    out = np.zeros((len(prefixed), embedding.DIMENSION), dtype=np.float32)
    for row, text in enumerate(prefixed):
        for word in re.findall(r"\w+", clinical_exams.fold_text(text.split(": ", 1)[1])):
            slot = int.from_bytes(sha256(word.encode()).digest()[:4], "little")
            out[row, slot % embedding.DIMENSION] += 1.0
        out[row, -1] += 0.01
    return out


class Port:
    """An in-process ``ocr`` service with text layers by content (``owner_index.OcrPort``:
    each call returns ``(value or None, reason)``)."""

    def __init__(self):
        self.pages: dict[bytes, list[str]] = {}

    def text(self, data, *, timeout):
        pages = self.pages.get(data)
        return (pages, ocr_service.Reason.OK) if pages else (None, ocr_service.Reason.REFUSED)

    def ocr(self, data, *, language, timeout):
        return None, ocr_service.Reason.REFUSED

    def reachable(self):
        return True


class Search:
    """The owner index with the floor lowered for the lexical stand-in (scores are not e5's)."""

    def __init__(self, index: oi.OwnerIndex):
        self.index = index

    def index_recent_journal(self):
        return self.index.index_recent_journal()

    def search(self, questions, *, kinds, window, limit):
        return self.index.search(questions, kinds=kinds, window=window, limit=limit, floor=-1.0)


class Untouchable:
    """A store handle that fails the test when used."""

    def __getattr__(self, name):
        raise AssertionError(f"own data off must not read {name}")


def document_fixture(stem: str) -> dict:
    return json.loads((FIXTURES / "documents" / f"{stem}.json").read_text(encoding="utf-8"))


@pytest.fixture
def kit(pg, tmp_path):
    port = Port()
    journal = JournalStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY)
    index = oi.OwnerIndex(
        oi.PgIndexRepository(pg.pool, root_key=STORE_KEY),
        root_key=STORE_KEY,
        embedder=embedding.E5Embedder(lexical_encode),
        ocr=port,
    )
    stores = SimpleNamespace(
        askme=AskMeStore(pg.pool, root_key=STORE_KEY),
        clinical=ClinicalStore(pg.pool, home=tmp_path, root_key=STORE_KEY),
        sync=SyncStore(pg.pool, root_key=STORE_KEY),
        profile=ProfileStore(pg.pool),
        planning=PlanningStore(pg.pool, STORE_KEY),
        medicines=MedicineStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY),
    )
    seed(stores, journal, port)
    assert index.run_pass().outcome == oi.DONE
    stores.owner_index = Search(index)
    return stores


def seed(stores, journal: JournalStore, port: Port) -> None:
    profile = OWNER["profile"]
    stores.profile.save(
        {
            "name": profile["name"],
            "dob": profile["dob"],
            "location": profile["location"],
            "weight_kg": profile["weight_kg"],
            "height_cm": profile["height_cm"],
        }
    )
    settings = OWNER["settings"]
    stores.askme.save_settings(
        {"never_send": settings["never_send"], "name_variants": settings["name_variants"]}, 0
    )
    stores.clinical.save_entry(
        {
            "date": "2026-09-11",
            "name": "Ferritina",
            "value": "11",
            "unit": "ng/mL",
            "reference_range": "22 a 444",
        }
    )
    for stem in ("prescription", "lab_typed_header18"):
        fixture = document_fixture(stem)
        content = b"%PDF-1.4\n% synthetic ASKME-06 " + stem.encode() + b"\n%%EOF\n"
        port.pages[content] = list(fixture["pages"])
        _summary, created = stores.clinical.capture_document(
            {
                "category": fixture["category"],
                "title": f"Exames Alvorada {stem}",
                "date": fixture["date"],
                "filename": f"alvorada-{stem}.pdf",
                "media_type": "application/pdf",
            },
            content,
        )
        assert created
    source = OWNER["source_labels"][0]
    records = []
    for day, value in (("2026-12-10", 10432), ("2026-12-11", 0)):
        start = datetime.fromisoformat(f"{day}T09:00:00-03:00")
        records.append(
            {
                "kind": "metric",
                "name": "step_count",
                "start": start.isoformat(),
                "end": (start + timedelta(hours=1)).isoformat(),
                "value": value,
                "unit": "count",
                "source": source,
            }
        )
    stores.sync.save("apple", records)
    medicine = stores.medicines.create(
        {
            "kind": "supplement",
            "name": "Ferro quelato sintetico",
            "form": "capsule",
            "amount_text": "1 capsula",
            "schedule_text": "dia sim, dia nao",
            "start_date": "2026-04-01",
            "stop_date": None,
            "notes": "Comprado com o Vizinho Zorvaldo; nota privada.",
        }
    )
    for day in ("2026-12-10", "2026-12-08", "2026-09-01"):
        stores.medicines.add_dose(
            medicine["id"],
            {"taken_on": day, "time": "08:00", "amount_text": "1 capsula", "note": "privada"},
        )
    journal.create(
        {
            "entry_date": "2026-12-09",
            "time": None,
            "text": OWNER["journal_hits"][0]["text"],
            "tags": ["tired", "run"],
        }
    )


def conversation(kit, *, own_data=True, history=True) -> dict:
    created = kit.askme.create_conversation()
    fields = {"own_data": own_data, "include_age_sex": True}
    if own_data:
        fields["categories"] = list(context.CATEGORIES)
    updated = kit.askme.update_conversation(created["id"], fields, created["revision"])
    if history:
        with kit.askme.turn_lock(updated["id"]):
            begun = kit.askme.begin_turn(
                updated["id"],
                {"question": "What is ferritin?", "state": "pending", "own_data": False},
            )
            kit.askme.finish_turn(
                updated["id"],
                begun["turn_id"],
                {
                    "question": "What is ferritin?",
                    "state": "answered",
                    "own_data": False,
                    "records": [],
                    "research": [{"text": "Ferritin is a protein that stores iron."}],
                },
            )
    # build_context takes the conversation object, not the page body with its turns.
    return kit.askme.conversation(updated["id"])["conversation"]


def sources(kit) -> context.Sources:
    return context.Sources(
        askme=kit.askme,
        clinical=kit.clinical,
        sync=kit.sync,
        profile=kit.profile,
        planning=kit.planning,
        medicines=kit.medicines,
        owner_index=kit.owner_index,
    )


def assert_no_identifier(text: str) -> None:
    folded = identifiers.fold(text)
    for token in CANARY["name_tokens"]:
        assert token not in folded, token
    for physician in CANARY["physicians"]:
        assert physician.casefold() not in folded, physician
    assert CANARY["record_digits"] not in text and "1983" not in text
    for word in ("cidade exemplo", "zorvaldo", "bairro modelo", "relogio", "alvorada"):
        assert word not in folded, word


def lines(ctx, category: str) -> list[str]:
    return [item.line.split(" | ", 2)[2] for item in ctx.items if item.category == category]


@postgres
def test_identifiers_load_from_the_four_real_sources(kit):
    ids = identifiers.load(
        profile=kit.profile, clinical=kit.clinical, sync=kit.sync, askme=kit.askme
    )
    assert ids.display_name == CANARY["name"] and ids.date_of_birth == date(1983, 4, 7)
    assert ids.location == CANARY["location"] and ids.name_and_birth_date
    assert set(ids.titles) == {"Exames Alvorada prescription", "Exames Alvorada lab_typed_header18"}
    assert set(ids.filenames) == {"alvorada-prescription.pdf", "alvorada-lab_typed_header18.pdf"}
    assert ids.source_labels == (OWNER["source_labels"][0],)
    assert ids.never_send == tuple(OWNER["settings"]["never_send"])
    assert ids.name_variants == tuple(OWNER["settings"]["name_variants"])


@postgres
def test_every_category_from_the_real_stores_without_an_identifier(kit):
    conv = conversation(kit)
    # Time words narrow every category, so the undated question and the dated one are separate.
    records = context.build_context(
        sources(kit),
        conv,
        "How has my ferritin changed and what do the reports and notes say about feeling tired?",
        planner_date=TODAY,
        timezone=ZONE,
    )
    apple = context.build_context(
        sources(kit),
        conv,
        "My steps in the last 7 days and the doses of ferro quelato sintetico I logged?",
        planner_date=TODAY,
        timezone=ZONE,
    )
    assert lines(records, "blood result") == [
        (
            "Ferritin | 11 | ng/mL | printed range: 22 a 444 | printed flag: not saved"
            " | position: Below the range printed on the report | 2026-09-11 | you verified"
            " | entered by you"
        )
    ]
    (note,) = lines(records, "journal note")
    assert note.startswith('2026-12-09 | tags: tired, run | "Felt tired after the long run.')
    assert lines(records, "document text")
    assert all("read by: text layer" in chunk for chunk in lines(records, "document text"))
    assert lines(records, "profile") == ["age: 43 | sex for reference: not stated"]
    steps = lines(apple, "activity")
    assert "steps per day | 2026-12-11 | 0 | steps | days with data 1 of 1" in steps
    assert "steps per day | 2026-12-10 | 10432 | steps | days with data 1 of 1" in steps
    assert "steps per day | 2026-12-12 | no data | steps | days with data 0 of 1" in steps
    (medicine,) = lines(apple, "medicine")
    assert "| doses logged in window: 2 | last dose logged 2026-12-10" in medicine
    assert "nota" not in apple.block and "privada" not in apple.block
    assert [line.split(" | ")[1] for line in lines(apple, "medicine dose")] == [
        "2026-12-10",
        "2026-12-08",
    ]
    for ctx in (records, apple):
        assert [t.question for t in ctx.earlier] == ["What is ferritin?"]
        assert ctx.earlier[0].sentences == ("Ferritin is a protein that stores iron.",)
        request = answer.build_request(
            answer.load_prompt(),
            ctx.question,
            earlier=ctx.earlier,
            records=ctx.records,
            code="ab12cd34",
        )
        ctx.final_scan(request.payload)
        for text in (
            ctx.block,
            json.dumps(ctx.preview(["p1"]), ensure_ascii=False),
            json.dumps(ctx.receipt(), ensure_ascii=False),
            json.dumps(request.payload, ensure_ascii=False),
        ):
            assert_no_identifier(text)
    assert set(records.field_classes) == {
        "lab_result",
        "journal_text",
        "document_text",
        "age_sex",
    }
    # The lowered test floor also returns the note here; the e5 floor (0.81) is ASKME-05's.
    assert {"apple_activity", "medicine", "medicine_dose"} <= set(apple.field_classes)


@postgres
def test_the_preview_hash_is_stable_across_two_builds_from_the_stores(kit):
    conv = conversation(kit)
    first = context.build_context(
        sources(kit), conv, "How has my ferritin changed?", planner_date=TODAY, timezone=ZONE
    )
    second = context.build_context(
        sources(kit), conv, "How has my ferritin changed?", planner_date=TODAY, timezone=ZONE
    )
    assert first.preview_sha256(["p1"]) == second.preview_sha256(["p1"])
    kit.clinical.save_entry(
        {"date": "2026-10-01", "name": "Ferritina", "value": "31", "unit": "ng/mL"}
    )
    third = context.build_context(
        sources(kit), conv, "How has my ferritin changed?", planner_date=TODAY, timezone=ZONE
    )
    assert third.preview_sha256(["p1"]) != first.preview_sha256(["p1"])


@postgres
def test_a_question_naming_the_owner_is_blocked_before_any_record_read(kit):
    conv = conversation(kit, history=False)
    with pytest.raises(context.QuestionBlocked):
        context.build_context(
            sources(kit),
            conv,
            "Is Quenildo's ferritin low?",
            planner_date=TODAY,
            timezone=ZONE,
        )


@postgres
def test_own_data_off_reads_only_the_history(kit):
    conv = conversation(kit, own_data=False)
    guarded = context.Sources(
        askme=SimpleNamespace(history=kit.askme.history),
        clinical=Untouchable(),
        sync=Untouchable(),
        profile=Untouchable(),
        planning=Untouchable(),
        medicines=Untouchable(),
        owner_index=Untouchable(),
    )
    ctx = context.build_context(
        guarded, conv, "What raises ferritin?", planner_date=TODAY, timezone=ZONE
    )
    assert ctx.items == () and not ctx.no_records
    assert [t.question for t in ctx.earlier] == ["What is ferritin?"]
