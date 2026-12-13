"""The clinical store's move from SQLite to PostgreSQL (CONT-13b; CONTAINER_PLATFORM.md 9.1, 9.3).

Run with ``--postgres``. The legacy store is a temporary directory filled through the SQLite
store's own API with synthetic documents, reviews, a cross-check through a fake transport (no
network: every HTTPS opener raises), AI drafts, results, checklist items, sends, a reminder,
calendar entries and exam plans. ``export_all`` then ``import_all`` must keep every identifier,
the insertion order, the document bytes, the reviews, the cross-check and send records and the
exam plans, so every read the dashboard makes answers the same. Derived identifiers (checklist
items, calendar entries) are re-keyed under the PostgreSQL identity key; one test aligns that
key with the SQLite one, as the STORAGE-07 differential tests do, so payloads compare exactly,
and one keeps the real key and maps the identifiers. Synthetic data only.
"""

from __future__ import annotations

import copy
import http.client
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hmac import digest
from pathlib import Path
from uuid import UUID

import pytest

from api import clinical_exams, openrouter_client, panel_crosscheck, personal_clinical
from api.clinical_exams import PageImage
from api.localdb.clinical_store import ClinicalStore
from api.openrouter_client import Response
from api.personal_clinical import ClinicalStore as SqliteClinicalStore
from api.platform import legacy_import
from api.platform.legacy_import import Context, MigrationError

UNIT_TESTS = Path(__file__).resolve().parents[2] / "unit"
if str(UNIT_TESTS) not in sys.path:
    sys.path.insert(0, str(UNIT_TESTS))

import localdb_support

STORE_KEY = localdb_support.STORE_KEY
# The PostgreSQL fixtures, bound by name so pytest finds them here.
local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template

pytestmark = pytest.mark.postgres

T0 = datetime(2026, 3, 1, 8, 0, 0, tzinfo=UTC)
KEY = "sk-or-v1-" + "synthetic0" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic page image"
CANARY = "synthetic_canary_l13b"
BACKUP_KEY = bytes(range(101, 133))
LAB = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "Ferritina 222 ng/mL  [22 a 444] *\n"
    "TSH: 3,3 mUI/L\n"
    "Zinco: 111,0 µg/dL\n"
    "Glicose 88 mg/dL\n"
    "Antitransglutaminase IgA: Não reagente\n"
)
REQUEST = "Pedido de exames\nFerritina - a cada 6 meses\nHemograma completo\n"
CLINICAL_TABLES = (
    "clinical_document", "clinical_document_content", "document_review", "review_candidate",
    "review_request_exam", "lab_result", "followup_item", "reminder", "document_crosscheck",
    "crosscheck_item", "model_draft", "egress_log", "egress_completion", "calendar_event",
    "exam_plan",
)  # fmt: skip


def pdf(label: str) -> bytes:
    return b"%PDF-1.4\nSynthetic private document bytes " + label.encode() + b"\n%%EOF"


def doc_fields(**changes) -> dict:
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
    def __init__(self, *answers):
        self.answers = list(answers)

    def __call__(self, sent):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def render(raw, *, private_directory, timeout):
    return [PageImage(1, "image/png", PNG)], 1


class Clock:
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


@pytest.fixture(autouse=True)
def no_network(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "_https_transport", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)
    monkeypatch.setattr(openrouter_client, "_pause", lambda seconds: None)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(personal_clinical, "datetime", clock.datetime)
    monkeypatch.setattr(panel_crosscheck, "datetime", clock.datetime)
    return clock


@pytest.fixture
def env_file(tmp_path) -> Path:
    path = tmp_path / "checkout" / ".env"
    path.parent.mkdir()
    path.write_text(f"# synthetic\nOPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=\n", "utf-8")
    return path


@pytest.fixture
def legacy_home(tmp_path) -> Path:
    home = tmp_path / "legacy-profile"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    return home


@pytest.fixture
def pool(local_store):
    opened = local_store.pool().open()
    try:
        yield opened
    finally:
        opened.close()


def target(pool, tmp_path, clock, *, aligned: bool) -> ClinicalStore:
    home = tmp_path / "pg-home"
    home.mkdir(exist_ok=True)
    store = ClinicalStore(pool, home=home, root_key=STORE_KEY, clock=clock.now)
    if aligned:
        store._identity_key = digest(STORE_KEY, b"personal clinical record identity v1", "sha256")
    return store


def crosscheck(store, home, identifier, env_file, *answers):
    return panel_crosscheck.run(
        store, home, identifier, env_file=env_file, transport=Provider(*answers), render=render
    )


def fill(home: Path, env_file: Path, clock: Clock) -> dict[str, str]:
    """A legacy store that went through every write path; returns some identifiers."""
    store = SqliteClinicalStore(home)
    lab, _ = store.capture_document({**doc_fields(), "_review": review_of(LAB)}, pdf("lab"))
    lab = lab["id"]
    crosscheck(store, home, lab, env_file, completion())
    with pytest.raises(panel_crosscheck.CrossCheckFailure):
        crosscheck(store, home, lab, env_file, Response(401, b"{}"))
    offered = store.review(lab)["candidates"]
    local = [row for row in offered if row["source"] == "local" and not row["approved"]]
    drafts = [row for row in offered if row["source"] == "model"]
    assert store.save_review(lab, [local[0], drafts[0]], "2011-02-13") == 2
    clock.advance(minutes=5)
    second, _ = store.capture_document(
        {**doc_fields(title="Second report", date=None), "_review": review_of(LAB)}, pdf("second")
    )
    store.save_entry(
        {"date": "2026-01-05", "name": "Synthetic marker", "value": "4,2", "unit": "mg/L"}
    )
    store.save_entry(
        {
            "date": "2026-01-06",
            "name": "Synthetic marker",
            "value": "5",
            "unit": "mg/L",
            "reference_range": "3 a 7",
        }
    )
    request, _ = store.capture_document(
        {
            **doc_fields(
                category="request", title="Synthetic request", date="2026-01-10", note=...
            ),
            "_review": review_of(REQUEST),
        },
        pdf("request"),
    )
    unread, _ = store.capture_document(
        {
            **doc_fields(category="request", title="Unread request", date="2026-01-12", note=...),
            "_review": clinical_exams._manual("no-text", "request"),
        },
        pdf("to read"),
    )
    gone, _ = store.capture_document(
        {
            **doc_fields(category="request", title="Gone request", date="2026-01-11", note=...),
            "_review": clinical_exams._manual("no-text", "request"),
        },
        pdf("gone"),
    )
    plan = {item["label"]: item for item in store.status()["followup"]}
    ferritin = plan["Ferritin"]["id"]
    store.update_followup(ferritin, "discuss", override={"every": 3, "unit": "months"})
    for item in store.status()["followup"]:
        if item["label"] == "Review this test request":  # the unread and the gone request
            store.update_followup(item["id"], "completed")
    own = store.add_followup({"label": "Ask about vitamin D", "status": "discuss"})
    store.add_followup(
        {"label": "Bring last year's report", "status": "requested", "note": "Synthetic note"}
    )
    store.update_followup(own["id"], "completed")
    # A request deleted after its checklist item was saved leaves a row no read shows.
    assert store.delete_entry(gone["id"], document=True)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 180})
    clock.advance(hours=1)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 90})
    store.save_exam_plan(
        "tsh",
        {
            "mode": "interval",
            "every": 1,
            "unit": "years",
            "interval_source": "owner",
            "set_on": "2026-03-01",
        },
    )
    store.save_exam_plan(
        "zinc", {"mode": "date", "target_date": "2026-09-01", "set_on": "2026-03-01"}
    )
    store.calendar()
    clock.advance(days=1)
    # An entry that no longer repeats is cancelled, not deleted.
    store.save_exam_plan("tsh", {"mode": "none", "set_on": "2026-03-02"})
    store.calendar()
    clock.advance(days=1)
    store.update_document(lab, "lab", "2011-02-14")
    return {
        "lab": lab,
        "second": second["id"],
        "request": request["id"],
        "unread": unread["id"],
        "ferritin": ferritin,
    }


def dumps(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=lambda found: bytes(found).hex()
    )


def without_date_source(found):
    fields, content = found
    return {k: v for k, v in fields.items() if k != "date_source"}, content


def views(store, ids: dict[str, str]) -> dict:
    status = store.status()
    return {
        "status": status,
        "reviews": {name: store.review(ids[name]) for name in ("lab", "second", "request")},
        # Known STORAGE-07 difference: the raw metadata of an owner-dated document names its
        # date_source in SQLite only; every summary shows it alike (status above).
        "documents": {
            doc["id"]: without_date_source(store.document(doc["id"])) for doc in status["documents"]
        },
        "results": store.results(),
        "panels": store.panels(),
        "egress": store.egress(),
        "exam_plans": store.exam_plans(),
        "calendar_events": store.calendar_events(),
        "calendar": store.calendar(),
        "queue": store.crosscheck_queue(force=True),
    }


def counts(local_store) -> dict[str, int]:
    return {
        table: local_store.rows(f"SELECT count(*) FROM health.{table}")[0][0]  # noqa: S608, RUF100
        for table in CLINICAL_TABLES
    }


# --------------------------------------------------------------------------- export and import


def test_import_answers_every_read_like_the_legacy_store(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    ids = fill(legacy_home, env_file, clock)
    legacy = SqliteClinicalStore(legacy_home)
    before = views(legacy, ids)  # the calendar reads write their stamps first, as on any read
    before = views(legacy, ids)
    export = legacy.export_all()
    store = target(pool, tmp_path, clock, aligned=True)
    checked = store.import_all(copy.deepcopy(export), dry_run=True)
    assert counts(local_store)["clinical_document"] == 0
    imported = store.import_all(export)
    assert imported == checked
    after = views(store, ids)
    for name in before:
        assert dumps(after[name]) == dumps(before[name]), name
    assert before["status"]["followup"] and before["egress"] and before["exam_plans"]
    assert len(before["calendar_events"]["tests"]) == 2  # ferritin, and tsh cancelled
    assert any(test["cancelled"] for test in before["calendar_events"]["tests"])
    assert imported["refused"] == 0 and imported["followup_orphans"] == 1
    assert imported["clinical_document"] == 4 and imported["lab_result"] == 6
    assert imported["egress_log"] == 2 and imported["egress_completion"] == 2
    assert imported["model_draft"] == 2 and imported["exam_plan"] == 2
    assert imported["calendar_event"] == 2 and imported["reminder"] == 1
    table = counts(local_store)
    for name in (
        "clinical_document",
        "lab_result",
        "followup_item",
        "egress_log",
        "egress_completion",
        "calendar_event",
        "exam_plan",
        "model_draft",
        "crosscheck_item",
        "document_review",
        "document_crosscheck",
    ):
        assert table[name] == imported[name], name
    assert all(type(value) is int for value in imported.values())


def test_identifiers_order_bytes_and_stamps_are_kept(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    ids = fill(legacy_home, env_file, clock)
    legacy = SqliteClinicalStore(legacy_home)
    export = legacy.export_all()
    store = target(pool, tmp_path, clock, aligned=False)
    store.import_all(copy.deepcopy(export))
    rows = local_store.rows("SELECT document_id FROM health.clinical_document ORDER BY created_at")
    assert [row[0].hex for row in rows] == [doc["id"] for doc in export["documents"]]
    rows = local_store.rows("SELECT result_id FROM health.lab_result ORDER BY created_at")
    assert [row[0].hex for row in rows] == [result["id"] for result in export["results"]]
    for document in export["documents"]:
        _, content = store.document(document["id"])
        assert content == document["content"]
    sealed = b"".join(
        row[0]
        for row in local_store.rows("SELECT content_enc FROM health.clinical_document_content")
    )
    assert b"Synthetic private document bytes" not in sealed
    assert [send["id"] for send in store.egress()] == [
        send["id"] for send in reversed(export["egress"])
    ]
    reminder = export["reminder"][0]["fields"]
    assert local_store.rows("SELECT uid, sequence FROM health.reminder") == [
        (UUID(hex=reminder["uid"]), reminder["sequence"])
    ]
    assert reminder["sequence"] == 1
    # Derived identifiers are re-keyed: same items, statuses and intervals, new ids.
    legacy_plan = legacy.status()["followup"]
    plan = store.status()["followup"]
    assert len(plan) == len(legacy_plan)
    for old, new in zip(legacy_plan, plan, strict=True):
        if "document_id" in old:
            assert new["id"] != old["id"]
        else:
            assert new["id"] == old["id"]
        assert {k: v for k, v in new.items() if k != "id"} == {
            k: v for k, v in old.items() if k != "id"
        }
    ferritin = next(item for item in plan if item["exam_key"] == "ferritin")
    assert ferritin["status"] == "discuss" and ferritin["override"] == {
        "every": 3,
        "unit": "months",
    }
    assert ids["ferritin"] != ferritin["id"]
    # Calendar entries keep their sequences and stamps under the new uids.
    old_events = {e["exam_key"]: e for e in legacy.calendar_events()["tests"]}
    new_events = {e["exam_key"]: e for e in store.calendar_events()["tests"]}
    assert old_events.keys() == new_events.keys() == {"ferritin", None}
    for key, event in old_events.items():
        moved = new_events[key]
        assert moved["uid"] != event["uid"]
        assert {k: v for k, v in moved.items() if k != "uid"} == {
            k: v for k, v in event.items() if k != "uid"
        }


def test_export_reads_and_never_changes_the_legacy_file(legacy_home, env_file, clock):
    fill(legacy_home, env_file, clock)
    path = legacy_home / "clinical.sqlite3"
    legacy = SqliteClinicalStore(legacy_home)
    before = path.read_bytes()
    export = legacy.export_all()
    assert path.read_bytes() == before
    assert set(export) == set(legacy_import.RECORD_SECTIONS["clinical"])
    origins = [row["origin"] for row in export["followup"]]
    assert origins.count(None) == 1 and origins.count("owner") == 2
    assert {"request", "review-request"} <= set(origins)
    assert {row["exam_key"] for row in export["calendar_events"]} == {"ferritin", "tsh"}
    assert {row["exam_key"] for row in export["exam_plan"]} == {"tsh", "zinc"}
    assert all(isinstance(doc["content"], bytes) for doc in export["documents"])


def test_a_non_empty_target_is_refused_and_left_alone(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    fill(legacy_home, env_file, clock)
    export = SqliteClinicalStore(legacy_home).export_all()
    store = target(pool, tmp_path, clock, aligned=False)
    store.import_all(copy.deepcopy(export))
    before = counts(local_store)
    with pytest.raises(ValueError, match="^target_not_empty$"):
        store.import_all(copy.deepcopy(export))
    assert counts(local_store) == before


def test_a_send_kept_by_a_reset_is_left_as_it_is(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    fill(legacy_home, env_file, clock)
    export = SqliteClinicalStore(legacy_home).export_all()
    store = target(pool, tmp_path, clock, aligned=False)
    store.import_all(copy.deepcopy(export))
    kept = store.egress()
    # As after "clear clinical records": the send log stays, everything else goes.
    with local_store.admin() as conn:
        conn.execute("SET ROLE NONE")
        tables = [t for t in CLINICAL_TABLES if not t.startswith("egress")]
        conn.execute("TRUNCATE " + ", ".join(f"health.{t}" for t in tables) + " CASCADE")
    imported = store.import_all(copy.deepcopy(export))
    assert imported["egress_kept"] == 2 and imported["egress_log"] == 0
    assert store.egress() == kept


def test_a_row_postgresql_refuses_fails_the_store_before_any_write(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    ids = fill(legacy_home, env_file, clock)
    export = SqliteClinicalStore(legacy_home).export_all()
    lab = next(doc for doc in export["documents"] if doc["id"] == ids["lab"])
    # A cross-check record written before a field existed, and a title too long for the table.
    del lab["fields"]["_crosscheck"]["model_requested"]
    export["documents"][1]["fields"]["title"] = CANARY * 20
    store = target(pool, tmp_path, clock, aligned=False)
    checked = store.import_all(copy.deepcopy(export), dry_run=True)
    assert checked["refused"] >= 2
    with pytest.raises(ValueError) as caught:
        store.import_all(export)
    assert str(caught.value) == "records_refused" and CANARY not in repr(caught.value)
    assert counts(local_store)["clinical_document"] == 0


def test_a_document_that_does_not_decrypt_stops_the_export(legacy_home, env_file, clock):
    fill(legacy_home, env_file, clock)
    with closing(sqlite3.connect(legacy_home / "clinical.sqlite3")) as connection, connection:
        connection.execute(
            "UPDATE entries SET content = zeroblob(40)"
            " WHERE rowid = (SELECT min(rowid) FROM entries"
            " WHERE content IS NOT NULL)"
        )
    from cryptography.exceptions import InvalidTag

    with pytest.raises(InvalidTag):
        SqliteClinicalStore(legacy_home).export_all()


# --------------------------------------------------------------------------- through the job


def test_dry_run_and_apply_through_the_migration_job(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    fill(legacy_home, env_file, clock)
    scratch, backups = tmp_path / "scratch", tmp_path / "backups-root"
    scratch.mkdir()
    backups.mkdir()
    legacy_import.legacy_backup(legacy_home, backups, BACKUP_KEY, now=lambda: T0)
    context = Context(
        legacy_profile=legacy_home,
        scratch=scratch,
        backup_root=backups,
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        pool=pool,
        now=lambda: T0,
        stores=("clinical",),
    )
    report = legacy_import.dry_run(context)
    assert report.exit_code == 0, report.error_codes
    found = report.stores["clinical"]
    assert found["documents"] == 4 and found["refused"] == 0 and found["target_rows"] == 0
    assert found["clinical_document"] == 4 and found["content_bytes"] > 0
    assert not (scratch / "store-key").exists()
    assert CANARY not in json.dumps(report.document("sqlite_import"))
    legacy_import.clean_scratch(scratch)
    report = legacy_import.apply(context)
    assert report.exit_code == 0, report.error_codes
    assert context.steps.state("clinical", "d") == "done"
    assert counts(local_store)["clinical_document"] == 4
    assert not (scratch / "store-key").exists()
    stored = context.steps.rows[("clinical", "d")]["counts"]
    assert stored["clinical_document"] == 4 and stored["followup_orphans"] == 1
    legacy_import.clean_scratch(scratch)
    context.steps = legacy_import.MemoryStepLog()
    again = legacy_import.apply(context)
    assert again.error_codes == ["clinical:target_not_empty"]


def test_a_wrong_store_key_reports_decrypt_failures(legacy_home, env_file, clock, tmp_path):
    fill(legacy_home, env_file, clock)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "clinical.sqlite3").write_bytes((legacy_home / "clinical.sqlite3").read_bytes())
    with pytest.raises(MigrationError) as caught:
        legacy_import.importers()["clinical"].scan(scratch, bytes(32), None)
    assert caught.value.code == "decrypt_failures"
    assert not (scratch / "store-key").exists()


# --------------------------------------------------------------------------- typed by hand


def test_results_typed_from_enter_by_hand_move_over_with_nothing_refused(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    """OCR-AGREE-12 D1 round 4 (item 5): linked typed results, including a refused attempt to
    give a second exam the same name, value and unit, then a check of the same report. The
    legacy store never holds two results of one report with one content key, so the import
    refuses nothing and every read answers alike."""
    from fastapi import HTTPException

    store = SqliteClinicalStore(legacy_home)
    review = review_of(LAB, method="ocr", ocr_engine="tesseract")
    lab, _ = store.capture_document({**doc_fields(), "_review": review}, pdf("typed"))
    lab = lab["id"]
    rows = {row["exam_key"]: row for row in store.review(lab)["candidates"] if row.get("by_hand")}

    def linked(exam, **fields):
        return {
            "date": "2011-02-13",
            "name": "Synthetic marker",
            "value": "5",
            "unit": "u",
            "document_id": lab,
            "source_page": rows[exam]["source_page"],
            "exam_key": exam,
            **fields,
        }

    store.save_entry(linked("tsh"))
    with pytest.raises(HTTPException) as caught:
        store.save_entry(linked("zinc"))
    assert caught.value.status_code == 409
    # A lone thousands point: no number without a style; the import keeps it so (review I1).
    assert clinical_exams.review_number_style(review) is not None
    store.save_entry(linked("ferritin", name="Ferritin", value="1.500", unit="ng/mL"))
    clock.advance(minutes=5)
    crosscheck(store, legacy_home, lab, env_file, completion())
    legacy = SqliteClinicalStore(legacy_home)

    def reads(found):
        return {
            "status": found.status(),
            "review": found.review(lab),
            "results": found.results(),
            "panels": found.panels(),
        }

    before = reads(legacy)
    assert before["review"]["candidates"][0]["entered"] is True
    target_store = target(pool, tmp_path, clock, aligned=True)
    imported = target_store.import_all(legacy.export_all())
    assert imported["refused"] == 0
    assert imported["lab_result"] == len(before["results"])
    after = reads(target_store)
    for name in before:
        assert dumps(after[name]) == dumps(before[name]), name
    assert local_store.rows(
        "SELECT value_num FROM health.lab_result WHERE exam_key = 'ferritin' "
        "AND verification = 'owner'"
    ) == [(None,)]


# --------------------------------------------------------------------------- refusal reasons


def _legacy_fingerprint(home: Path, identifier: str, fields: dict, content: bytes) -> None:
    """Give a saved document the fingerprint of the earlier scheme (file bytes and form fields),
    as a document saved before the store keyed documents by their bytes alone still has."""
    store = SqliteClinicalStore(home)
    _, legacy = store._document_fingerprints(fields, content)
    with closing(sqlite3.connect(home / "clinical.sqlite3")) as connection, connection:
        connection.execute("UPDATE entries SET fingerprint = ? WHERE id = ?", (legacy, identifier))


def test_a_file_saved_twice_is_counted_as_content_duplicate_with_its_results(
    legacy_home, clock, pool, tmp_path, local_store
):
    """CUTOVER-FIX-1: the legacy store can hold one file twice (an upload saved under the
    earlier fingerprint, then the same bytes uploaded with other form fields). PostgreSQL keeps
    one document per file, so the second is refused (``content_duplicate``) and so is every
    result reviewed from it (``document_refused``); the counts reach the step log."""
    store = SqliteClinicalStore(legacy_home)
    first_fields = doc_fields(title="First upload")
    first, created = store.capture_document({**first_fields, "_review": review_of(LAB)}, pdf("x"))
    assert created
    _legacy_fingerprint(legacy_home, first["id"], first_fields, pdf("x"))
    clock.advance(minutes=5)
    second, created = store.capture_document(
        {**doc_fields(title=CANARY), "_review": review_of(LAB)}, pdf("x")
    )
    assert created and second["id"] != first["id"]  # the same bytes, now twice
    offered = [row for row in store.review(second["id"])["candidates"] if not row["approved"]]
    assert store.save_review(second["id"], offered[:3], "2011-02-13") == 3
    export = SqliteClinicalStore(legacy_home).export_all()
    assert export["documents"][0]["content"] == export["documents"][1]["content"]
    target_store = target(pool, tmp_path, clock, aligned=False)
    found = target_store.import_all(copy.deepcopy(export), dry_run=True)
    assert found["refused"] == 4 and found["clinical_document"] == 1
    assert {k: v for k, v in found.items() if k.startswith("refused_")} == {
        "refused_document_content_duplicate": 1,
        "refused_result_document_refused": 3,
    }
    with pytest.raises(ValueError, match="^records_refused$"):
        target_store.import_all(export)
    assert counts(local_store)["clinical_document"] == 0
    # Through the migration job: the report and the phase C step row carry the reasons.
    scratch, backups = tmp_path / "scratch", tmp_path / "backups-root"
    scratch.mkdir()
    backups.mkdir()
    legacy_import.legacy_backup(legacy_home, backups, BACKUP_KEY, now=lambda: T0)
    context = Context(
        legacy_profile=legacy_home,
        scratch=scratch,
        backup_root=backups,
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        pool=pool,
        now=lambda: T0,
        stores=("clinical",),
    )
    report = legacy_import.dry_run(context)
    assert "clinical:records_refused" in report.error_codes
    reported = report.stores["clinical"]
    assert reported["documents"] == 2 and reported["results"] == 3 and reported["refused"] == 4
    assert reported["refused_document_content_duplicate"] == 1
    assert reported["refused_result_document_refused"] == 3
    step = context.steps.rows[("clinical", "c")]
    assert step["state"] == "failed"
    assert step["counts"]["refused_document_content_duplicate"] == 1
    assert step["counts"]["refused_result_document_refused"] == 3
    assert CANARY not in json.dumps(report.document("sqlite_import"))


def test_duplicate_results_are_counted_by_reason_before_any_write(
    legacy_home, env_file, clock, pool, tmp_path, local_store
):
    ids = fill(legacy_home, env_file, clock)
    export = SqliteClinicalStore(legacy_home).export_all()
    lab = [row for row in export["results"] if row["fields"].get("document_id") == ids["lab"]]
    export["results"].append({"id": "e" * 32, "fields": copy.deepcopy(lab[0]["fields"])})
    export["results"].append(
        {"id": "f" * 32, "fields": {**copy.deepcopy(lab[0]["fields"]), "date": "2011-03-01"}}
    )
    store = target(pool, tmp_path, clock, aligned=False)
    found = store.import_all(copy.deepcopy(export), dry_run=True)
    assert found["refused"] == 2
    assert found["refused_result_identity_duplicate"] == 1
    assert found["refused_result_match_duplicate"] == 1
    with pytest.raises(ValueError, match="^records_refused$"):
        store.import_all(export)
    assert counts(local_store)["lab_result"] == 0
