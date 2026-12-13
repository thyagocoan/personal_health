"""EXAMS-05: the owner's exam plans in both clinical stores (PANEL_EXAM_PLANNING.md 6.1 to 6.3, 7).

Acceptance (section 14, row EXAMS-05):

* `exam_plans`, `save_exam_plan` and `delete_exam_plan` on the SQLite store and on the
  PostgreSQL store (``health.exam_plan``, migration 0012), with the same payloads (parity);
* every refusal is a 422 `ClinicalRecordRejected` and writes nothing;
* the SQLite twin seals each row with AES-GCM under the AAD ``exam_plan:<id>``, names it by a
  keyed fingerprint of the exam key, and is created idempotently: an existing file keeps every
  row byte for byte;
* read-through: the owner's interval on a request item is read when there is no plan, is never
  rewritten by saving or removing one, and applies again once the plan is removed;
* `calendar_events` follows the precedence of 3.2, and typed dates are listed under `dates`;
* `personal_clinical.add_interval` is `exam_plan.add_interval`.

Tests parametrised over the store run on SQLite always and on PostgreSQL with
``pytest --postgres``. Synthetic data only; no network.
"""

from __future__ import annotations

import copy
import inspect
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from localdb_support import STORE_KEY, local_store, local_store_template  # noqa: F401

from api import clinical_exams, exam_plan, personal_clinical
from api.localdb import clinical_store as pg_module
from api.localdb.contracts import ClinicalStoreContract
from api.personal_clinical import (
    EXAM_PLAN_FIELDS,
    ClinicalRecordRejected,
    ClinicalStore,
    _encoded,
    _evidence_size,
)

T0 = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
PDF = b"%PDF-1.4\nSynthetic private document bytes "
REQUEST = (
    "Pedido de exames\nFerritina - a cada 3 meses\nTSH a cada 1 ano\n"
    "Perfil lipídico - a cada 6 meses\nHemograma completo\n"
)
REJECTED = "Invalid clinical record fields"
UNKNOWN = "Unknown exam"
LIMITS = "Use 1 to 730 days, 1 to 104 weeks, 1 to 60 months or 1 to 5 years"
WINDOW = "Type a date from today up to 5 years ahead"
OUTSIDE = "Choose a number within the interval the publication mentions, or type your own interval"
SQLITE_TABLES = ("entries", "reminder", "followup", "egress", "calendar_events")
postgres = pytest.mark.postgres


def evidence(**changes) -> dict:
    """A synthetic snapshot of one mention (6.1); `...` leaves a key out."""
    snapshot = {
        "mention_id": "5e5e0000-0000-4000-8000-000000000001",
        "canonical_key": "pmid:31000001",
        "title": "Synthetic article title",
        "journal": "Synthetic Journal",
        "year": 2026,
        "study_type": ["practice_guideline"],
        "is_preprint": False,
        "quote": "Serum ferritin was measured every 3 to 6 months in adults on iron therapy.",
        "interval_as_printed": "every 3 to 6 months",
        "every_low": 3,
        "every_high": 6,
        "unit": "months",
        "population": "people_on_a_treatment",
        "population_span": "adults on iron therapy",
        "basis": "abstract",
        "model": "anthropic/claude-haiku-5.5",
        "extractor": "interval_v1",
        "extracted_at": "2026-12-12T09:00:00+00:00",
    }
    snapshot.update(changes)
    return {key: value for key, value in snapshot.items() if value is not ...}


OWNER = {
    "mode": "interval",
    "every": 1,
    "unit": "months",
    "interval_source": "owner",
    "set_on": "2026-03-01",
}
CHOSEN = {
    "mode": "interval",
    "every": 4,
    "unit": "months",
    "interval_source": "evidence",
    "set_on": "2026-03-01",
    "evidence": evidence(),
}
TYPED = {"mode": "date", "target_date": "2026-09-15", "set_on": "2026-03-01"}
NONE = {"mode": "none", "set_on": "2026-03-01"}


# --------------------------------------------------------------------------- stores


class Clock:
    """One frozen instant for both stores (the SQLite store reads `datetime.now`)."""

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


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(personal_clinical, "datetime", clock.datetime)
    return clock


def make_home(tmp_path: Path, name: str) -> Path:
    home = tmp_path / name
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    return home


def sqlite_identity_key() -> bytes:
    return digest(STORE_KEY, b"personal clinical record identity v1", "sha256")


def postgres_store(request, home: Path, clock: Clock):
    local = request.getfixturevalue("local_store")
    pool = local.pool().open()
    request.addfinalizer(pool.close)
    store = pg_module.ClinicalStore(pool, home=home, root_key=STORE_KEY, clock=clock.now)
    store.local = local
    return store


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=postgres)])
def store(request, tmp_path, clock):
    home = make_home(tmp_path, "home")
    if request.param == "sqlite":
        found = ClinicalStore(home)
    else:
        found = postgres_store(request, home, clock)
    found.backend = request.param
    found.home = home
    return found


def save_request(store, text: str = REQUEST, day: str = "2026-01-31", label: str = "a") -> str:
    fields = {
        "title": "Synthetic request",
        "filename": "synthetic.pdf",
        "media_type": "application/pdf",
        "category": "request",
        "date": day,
        "_review": {**clinical_exams.classify_exam_text(text), "method": "text"},
    }
    summary, _ = store.capture_document(fields, PDF + label.encode())
    return summary["id"]


def save_sample(store, day: str, name: str = "Ferritina", value: str = "80", unit: str = "ng/mL"):
    return store.save_entry({"date": day, "name": name, "value": value, "unit": unit})


def active_tests(store) -> dict[str, dict]:
    data = store.calendar_events()
    return {test["exam_key"]: test for test in data["tests"] if not test["cancelled"]}


def item_for(store, exam_key: str) -> dict:
    return next(item for item in store.status()["followup"] if item["exam_key"] == exam_key)


def raw_rows(store) -> dict:
    """Every stored checklist, reminder and calendar row, exactly as kept."""
    if store.backend == "sqlite":
        with closing(sqlite3.connect(store.home / "clinical.sqlite3")) as connection:
            return {
                table: sorted(connection.execute(f"SELECT * FROM {table}").fetchall())
                for table in ("followup", "reminder", "calendar_events")
            }
    return {
        table: sorted(map(repr, store.local.rows(f"SELECT * FROM health.{table}")))
        for table in ("followup_item", "reminder")
    }


# --------------------------------------------------------------------------- contract


def test_both_stores_have_the_plan_methods_of_the_contract():
    for name in ("exam_plans", "save_exam_plan", "delete_exam_plan", "calendar_events"):
        wanted = inspect.signature(getattr(ClinicalStoreContract, name))
        for implementation in (ClinicalStore, pg_module.ClinicalStore):
            found = inspect.signature(getattr(implementation, name))
            assert list(found.parameters) == list(wanted.parameters), (implementation, name)
    assert isinstance(
        pg_module.ClinicalStore.__new__(pg_module.ClinicalStore), ClinicalStoreContract
    )
    assert isinstance(ClinicalStore.__new__(ClinicalStore), ClinicalStoreContract)


def test_one_add_interval_and_one_rejection_class():
    assert personal_clinical.add_interval is exam_plan.add_interval
    assert pg_module.ClinicalRecordRejected is ClinicalRecordRejected
    error = ClinicalRecordRejected()
    assert isinstance(error, ValueError) and (error.status_code, error.detail) == (422, REJECTED)


# --------------------------------------------------------------------------- store methods


def test_nothing_is_planned_at_first(store):
    assert store.exam_plans() == {}
    assert store.delete_exam_plan("ferritin") is False
    assert store.delete_exam_plan("Not a key") is False
    assert store.delete_exam_plan(None) is False
    assert store.calendar_events()["dates"] == []


def test_each_mode_is_saved_and_read_back_in_one_shape(store):
    plans = {"tsh": CHOSEN, "ferritin": OWNER, "lipid_panel": TYPED, "full_blood_count": NONE}
    saved = {key: store.save_exam_plan(key, copy.deepcopy(plan)) for key, plan in plans.items()}
    for key, payload in saved.items():
        assert list(payload) == list(EXAM_PLAN_FIELDS), key
        assert payload == {**dict.fromkeys(EXAM_PLAN_FIELDS), **plans[key]}, key
    assert list(saved["tsh"]["evidence"]) == sorted(evidence())
    read = store.exam_plans()
    assert list(read) == ["ferritin", "full_blood_count", "lipid_panel", "tsh"]
    assert json.dumps(read) == json.dumps({key: saved[key] for key in sorted(saved)})
    # The resolver reads every stored plan.
    for payload in read.values():
        exam_plan.plan_fields(payload)


def test_dates_may_be_given_as_dates_and_come_back_as_text(store):
    plan = {**TYPED, "set_on": date(2026, 3, 1), "target_date": date(2031, 3, 1)}
    saved = store.save_exam_plan("ferritin", plan)
    assert (saved["set_on"], saved["target_date"]) == ("2026-03-01", "2031-03-01")
    # A typed date may be the day it is typed.
    assert store.save_exam_plan("tsh", {**TYPED, "target_date": "2026-03-01"})["target_date"] == (
        "2026-03-01"
    )


def test_a_new_plan_replaces_the_one_for_that_exam(store, clock):
    store.save_exam_plan("ferritin", OWNER)
    clock.current += timedelta(days=1)
    store.save_exam_plan("ferritin", {**TYPED, "set_on": "2026-03-02"})
    assert store.exam_plans() == {
        "ferritin": {**dict.fromkeys(EXAM_PLAN_FIELDS), **TYPED, "set_on": "2026-03-02"}
    }
    if store.backend == "sqlite":
        with closing(sqlite3.connect(store.home / "clinical.sqlite3")) as connection:
            assert connection.execute("SELECT count(*) FROM exam_plan").fetchone() == (1,)
    else:
        ((created, updated),) = store.local.rows(
            "SELECT created_at, updated_at FROM health.exam_plan WHERE exam_key = %s", "ferritin"
        )
        assert updated >= created


def test_removing_a_plan_says_whether_there_was_one(store):
    store.save_exam_plan("ferritin", OWNER)
    store.save_exam_plan("tsh", NONE)
    assert store.delete_exam_plan("ferritin") is True
    assert store.delete_exam_plan("ferritin") is False
    assert list(store.exam_plans()) == ["tsh"]


REFUSED = [
    ("vitamin_q", OWNER, UNKNOWN),
    ("Ferritin", OWNER, UNKNOWN),
    ("ferritin\x00", OWNER, UNKNOWN),
    (7, OWNER, UNKNOWN),
    ("ferritin", "interval", REJECTED),
    ("ferritin", {**OWNER, "note": "synthetic"}, REJECTED),
    ("ferritin", {**OWNER, "mode": "weekly"}, REJECTED),
    ("ferritin", {**OWNER, "mode": None}, REJECTED),
    ("ferritin", {**OWNER, "set_on": None}, REJECTED),
    ("ferritin", {**OWNER, "set_on": "2026-3-1"}, REJECTED),
    ("ferritin", {**OWNER, "set_on": "1899-12-31"}, REJECTED),
    ("ferritin", {**OWNER, "set_on": datetime(2026, 3, 1, tzinfo=UTC)}, REJECTED),
    ("ferritin", {**OWNER, "every": 61}, LIMITS),
    ("ferritin", {**OWNER, "every": 0}, LIMITS),
    ("ferritin", {**OWNER, "every": True}, LIMITS),
    ("ferritin", {**OWNER, "every": 6.0}, LIMITS),
    ("ferritin", {**OWNER, "unit": "fortnights"}, LIMITS),
    ("ferritin", {**OWNER, "unit": None}, LIMITS),
    ("ferritin", {**OWNER, "interval_source": None}, REJECTED),
    ("ferritin", {**OWNER, "interval_source": "request"}, REJECTED),
    ("ferritin", {**OWNER, "target_date": "2026-09-01"}, REJECTED),
    ("ferritin", {**OWNER, "evidence": evidence()}, REJECTED),
    ("ferritin", {**CHOSEN, "evidence": None}, REJECTED),
    ("ferritin", {**TYPED, "every": 6}, REJECTED),
    ("ferritin", {**TYPED, "interval_source": "owner"}, REJECTED),
    ("ferritin", {**TYPED, "target_date": None}, REJECTED),
    ("ferritin", {**TYPED, "target_date": "1899-01-01"}, REJECTED),
    ("ferritin", {**TYPED, "target_date": "2026-02-28"}, WINDOW),
    ("ferritin", {**TYPED, "target_date": "2031-03-02"}, WINDOW),
    ("ferritin", {**NONE, "target_date": "2026-09-01"}, REJECTED),
    ("ferritin", {**NONE, "unit": "months"}, REJECTED),
    ("ferritin", {**NONE, "evidence": evidence()}, REJECTED),
]
REFUSED_EVIDENCE = [
    (evidence(journal=...), REJECTED),
    (evidence(comment="synthetic"), REJECTED),
    (evidence(mention_id="5E5E0000-0000-4000-8000-000000000001"), REJECTED),
    (evidence(mention_id="not-a-mention"), REJECTED),
    (evidence(canonical_key="nct:NCT00000001"), REJECTED),
    (evidence(canonical_key="pmid:abc"), REJECTED),
    (evidence(title=""), REJECTED),
    (evidence(title="x" * 301), REJECTED),
    (evidence(title="Synthetic\x00title"), REJECTED),
    (evidence(title="Synthetic\ud800title"), REJECTED),
    (evidence(journal="j" * 201), REJECTED),
    (evidence(year="2026"), REJECTED),
    (evidence(study_type="practice_guideline"), REJECTED),
    (evidence(study_type=[""]), REJECTED),
    (evidence(is_preprint="no"), REJECTED),
    (evidence(quote="every 3 to 6 months"), REJECTED),
    (evidence(quote="q" * 601), REJECTED),
    (evidence(interval_as_printed="every 2 to 4 months"), REJECTED),
    (evidence(every_high=3), REJECTED),
    (evidence(every_low=0), REJECTED),
    (evidence(every_high=61), REJECTED),
    (evidence(unit="fortnights"), REJECTED),
    (evidence(population="adults"), REJECTED),
    (evidence(population_span=None), REJECTED),
    (evidence(population_span="s" * 201), REJECTED),
    (evidence(basis="full text"), REJECTED),
    (evidence(model="bad model"), REJECTED),
    (evidence(extractor="Interval V1"), REJECTED),
    (evidence(extracted_at="2026-12-12T09:00:00"), REJECTED),
    (evidence(extracted_at="yesterday"), REJECTED),
    (evidence(quote="€" * 560 + " every 3 to 6 months " + "€" * 19,
              journal="€" * 200, population_span="€" * 200, title="€" * 300), REJECTED),
]  # fmt: skip
REFUSED_CHOICES = [
    {**CHOSEN, "every": 7},
    {**CHOSEN, "every": 2},
    {**CHOSEN, "every": 4, "unit": "weeks"},
    {**CHOSEN, "every": 4, "evidence": evidence(every_high=None)},
]


@pytest.mark.parametrize(("exam_key", "plan", "detail"), REFUSED)
def test_a_plan_that_breaks_a_rule_is_a_422_and_nothing_is_written(store, exam_key, plan, detail):
    with pytest.raises(ClinicalRecordRejected) as caught:
        store.save_exam_plan(exam_key, copy.deepcopy(plan))
    assert (caught.value.status_code, caught.value.detail) == (422, detail)
    assert store.exam_plans() == {}


@pytest.mark.parametrize(("snapshot", "detail"), REFUSED_EVIDENCE)
def test_an_evidence_snapshot_outside_the_closed_set_is_refused(store, snapshot, detail):
    with pytest.raises(ClinicalRecordRejected) as caught:
        store.save_exam_plan("ferritin", {**CHOSEN, "evidence": snapshot})
    assert (caught.value.status_code, caught.value.detail) == (422, detail)
    assert store.exam_plans() == {}


@pytest.mark.parametrize("plan", REFUSED_CHOICES)
def test_the_chosen_number_lies_within_the_mention_in_its_unit(store, plan):
    with pytest.raises(ClinicalRecordRejected) as caught:
        store.save_exam_plan("ferritin", copy.deepcopy(plan))
    assert caught.value.detail == OUTSIDE
    assert store.exam_plans() == {}


@pytest.mark.parametrize(
    "snapshot",
    [
        evidence(population="not_stated", population_span=None),
        evidence(journal=None, year=None, study_type=[], is_preprint=True),
        evidence(canonical_key="doi:10.1000/synthetic.1"),
        evidence(canonical_key="ppr:medrxiv:10.1101/2026.01.01.000001"),
        evidence(basis="full_text", extracted_at="2026-12-12T09:00:00Z"),
    ],
)
def test_optional_evidence_values_are_accepted(store, snapshot):
    saved = store.save_exam_plan("ferritin", {**CHOSEN, "evidence": snapshot})
    assert saved["evidence"] == snapshot
    assert store.exam_plans()["ferritin"] == saved


def test_a_single_interval_mention_takes_its_own_number(store):
    snapshot = evidence(
        quote="Serum ferritin was measured every 6 months in adults on iron therapy.",
        interval_as_printed="every 6 months",
        every_low=6,
        every_high=None,
    )
    saved = store.save_exam_plan("ferritin", {**CHOSEN, "every": 6, "evidence": snapshot})
    assert (saved["every"], saved["evidence"]["every_high"]) == (6, None)


def sized_evidence(octets: int) -> dict:
    """A snapshot whose ``evidence::text`` is exactly `octets` bytes long."""
    big = evidence(
        quote="€" * 560 + " every 3 to 6 months " + "€" * 19,
        journal="€" * 200,
        population_span="€" * 200,
        title="x",
    )
    remaining = octets - (_evidence_size(big) - 1)
    euros, ones = divmod(remaining, 3)
    big["title"] = "€" * euros + "x" * ones
    assert 1 <= len(big["title"]) <= 300 and _evidence_size(big) == octets
    return big


def test_the_evidence_size_limit_is_4096_octets_as_postgresql_prints_it(store):
    saved = store.save_exam_plan("ferritin", {**CHOSEN, "evidence": sized_evidence(4096)})
    with pytest.raises(ClinicalRecordRejected):
        store.save_exam_plan("tsh", {**CHOSEN, "evidence": sized_evidence(4097)})
    assert list(store.exam_plans()) == ["ferritin"]
    if store.backend == "postgres":
        ((length,),) = store.local.rows(
            "SELECT octet_length(evidence::text) FROM health.exam_plan WHERE exam_key = %s",
            "ferritin",
        )
        assert length == _evidence_size(saved["evidence"]) == 4096


# --------------------------------------------------------------------------- calendar (3.2, 7)


def test_calendar_entries_follow_the_plan_precedence(store):
    save_request(store)
    save_sample(store, "2026-02-10")
    save_sample(store, "2026-02-20", name="TSH", value="2.1", unit="mUI/L")
    before = active_tests(store)
    assert {key: (test["start"], test["source"]) for key, test in before.items()} == {
        "ferritin": ("2026-05-10", "document"),
        "tsh": ("2027-02-20", "document"),
        "lipid_panel": ("2026-07-31", "document"),
    }
    store.save_exam_plan("ferritin", OWNER)
    store.save_exam_plan("tsh", CHOSEN)
    store.save_exam_plan("lipid_panel", TYPED)
    store.save_exam_plan("full_blood_count", NONE)
    data = store.calendar_events()
    after = {test["exam_key"]: test for test in data["tests"] if not test["cancelled"]}
    # An owner interval and one chosen from a publication count from the newest sample and
    # both use the owner's text; the entry keeps its identity and moves on a sequence.
    assert {key: (test["start"], test["every"], test["unit"], test["source"])
            for key, test in after.items()} == {
        "ferritin": ("2026-03-10", 1, "months", "owner"),
        "tsh": ("2026-06-20", 4, "months", "owner"),
    }  # fmt: skip
    assert after["ferritin"]["uid"] == before["ferritin"]["uid"]
    assert after["ferritin"]["sequence"] == before["ferritin"]["sequence"] + 1
    # A typed date is not a repeating entry: the legacy one is cancelled and the date listed.
    cancelled = [test for test in data["tests"] if test["cancelled"]]
    assert [test["uid"] for test in cancelled] == [before["lipid_panel"]["uid"]]
    assert data["dates"] == [{"exam_key": "lipid_panel", "date": "2026-09-15"}]
    # reminder.ics cannot hold a one-off date and leaves it out (section 7).
    text = store.calendar()
    assert "DTSTART;VALUE=DATE:20260915" not in text and "20260310" in text
    # A panel member with no source of its own gets no entry of its own.
    assert "ldl" not in after


def test_a_typed_date_is_used_up_by_a_later_sample(store):
    save_request(store)
    store.save_exam_plan("lipid_panel", TYPED)
    assert store.calendar_events()["dates"] == [{"exam_key": "lipid_panel", "date": "2026-09-15"}]
    # A sample on the day the date was typed does not use it up; one after it does.
    save_sample(store, "2026-03-01", name="Colesterol LDL", value="100", unit="mg/dL")
    assert store.calendar_events()["dates"] != []
    save_sample(store, "2026-03-05", name="Colesterol LDL", value="101", unit="mg/dL")
    data = store.calendar_events()
    assert data["dates"] == []
    assert "lipid_panel" not in {test["exam_key"] for test in data["tests"]}


def test_an_interval_plan_without_a_sample_gives_no_entry(store):
    store.save_exam_plan("ferritin", OWNER)
    assert store.calendar_events() == {"reminder": None, "tests": [], "dates": []}
    save_sample(store, "2026-01-31")
    (test,) = store.calendar_events()["tests"]
    # From the 31st a month later is the 28th; the series keeps its month-end anchor.
    assert (test["exam_key"], test["start"], test["anchor_day"]) == ("ferritin", "2026-02-28", 31)


def test_with_no_plan_the_calendar_is_what_it_was(store):
    """No plan, no change: the checklist rule and the payload, plus the additive `dates`."""
    save_request(store, day="2026-01-31")
    data = store.calendar_events()
    assert list(data) == ["reminder", "tests", "dates"]
    assert data["dates"] == []
    assert [test["uid"] for test in data["tests"]] == sorted(test["uid"] for test in data["tests"])
    found = {
        test["exam_key"]: (test["start"], test["every"], test["unit"], test["anchor_day"])
        for test in data["tests"]
    }
    assert found == {
        "ferritin": ("2026-04-30", 3, "months", 31),
        "tsh": ("2027-01-31", 1, "years", None),
        "lipid_panel": ("2026-07-31", 6, "months", None),
    }
    assert {test["source"] for test in data["tests"]} == {"document"}
    assert store.calendar_events() == data


# --------------------------------------------------------------------------- read-through (6.3)


def test_the_owners_request_interval_is_read_through_and_never_rewritten(store):
    save_request(store)
    save_sample(store, "2026-02-10")
    item = item_for(store, "ferritin")
    store.update_followup(item["id"], override={"every": 2, "unit": "months"})
    legacy = active_tests(store)["ferritin"]
    assert (legacy["start"], legacy["every"], legacy["source"]) == ("2026-04-10", 2, "owner")
    rows, checklist = raw_rows(store), store.status()["followup"]

    store.save_exam_plan("ferritin", OWNER)
    planned = active_tests(store)["ferritin"]
    assert (planned["start"], planned["every"], planned["source"]) == ("2026-03-10", 1, "owner")
    store.delete_exam_plan("ferritin")
    again = active_tests(store)["ferritin"]
    assert (again["start"], again["every"], again["source"]) == ("2026-04-10", 2, "owner")
    assert again["uid"] == legacy["uid"]

    # The request item, its status, the owner's interval and the reminder are as they were;
    # only the calendar row itself moved.
    after = raw_rows(store)
    for table in ("followup", "reminder", "followup_item"):
        assert after.get(table) == rows.get(table), table
    assert store.status()["followup"] == checklist


# --------------------------------------------------------------------------- SQLite twin


@pytest.fixture
def sqlite_store(tmp_path, clock) -> ClinicalStore:
    store = ClinicalStore(make_home(tmp_path, "sqlite"))
    store.home = tmp_path / "sqlite"
    return store


def dump(path: Path) -> dict:
    with closing(sqlite3.connect(path)) as connection:
        schema = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name"
        ).fetchall()
        rows = {
            table: sorted(connection.execute(f"SELECT * FROM {table}").fetchall())
            for table in SQLITE_TABLES
        }
    return {"schema": schema, "rows": rows}


def test_sqlite_rows_are_sealed_under_their_own_id_and_name_no_exam(sqlite_store):
    sqlite_store.save_exam_plan("ferritin", CHOSEN)
    sqlite_store.save_exam_plan("tsh", OWNER)
    path = sqlite_store.home / "clinical.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        rows = dict(connection.execute("SELECT id, data FROM exam_plan").fetchall())
    reference = _encoded({"exam_plan": "ferritin"})
    ferritin = digest(sqlite_identity_key(), reference, "sha256").hex()[:32]
    assert ferritin in rows and len(rows) == 2
    for data in rows.values():
        for plain in (b"ferritin", b"tsh", b"interval", b"owner", b"Serum", b"2026"):
            assert plain not in data
    stored = json.loads(sqlite_store._open(rows[ferritin], f"exam_plan:{ferritin}"))
    assert stored == {"exam_key": "ferritin", **sqlite_store.exam_plans()["ferritin"]}
    # The AAD binds a row to its id: a row moved under another id does not open.
    other = next(identifier for identifier in rows if identifier != ferritin)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE exam_plan SET data = ? WHERE id = ?", (rows[ferritin], other))
    with pytest.raises(InvalidTag):
        sqlite_store.exam_plans()


def test_an_existing_sqlite_file_gains_the_table_and_keeps_every_row_byte_identical(sqlite_store):
    """A clinical file from before EXAMS-05: every earlier table and row stays byte for byte."""
    save_request(sqlite_store)
    save_sample(sqlite_store, "2026-02-10")
    sqlite_store.update_followup(
        item_for(sqlite_store, "ferritin")["id"], override={"every": 2, "unit": "months"}
    )
    sqlite_store.save_reminder({"next_date": "2026-09-15", "interval_days": 180})
    sqlite_store.log_egress({"title": "Synthetic send"})
    sqlite_store.calendar()
    path = sqlite_store.home / "clinical.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE exam_plan")
    before = dump(path)
    assert "exam_plan" not in {row[1] for row in before["schema"]}
    file_before = path.read_bytes()

    reopened = ClinicalStore(sqlite_store.home)
    after = dump(path)
    assert after["rows"] == before["rows"]
    assert [row for row in after["schema"] if row[2] != "exam_plan"] == before["schema"]
    assert [row[1] for row in after["schema"] if row[2] == "exam_plan"] == [
        "exam_plan",
        "sqlite_autoindex_exam_plan_1",
    ]
    assert reopened.exam_plans() == {}
    # Opening it again changes nothing.
    created = path.read_bytes()
    assert created != file_before
    ClinicalStore(sqlite_store.home)
    assert path.read_bytes() == created and dump(path) == after


# --------------------------------------------------------------------------- parity


@postgres
def test_both_backends_give_the_same_payloads(request, tmp_path, clock):
    sqlite_side = ClinicalStore(make_home(tmp_path, "sqlite"))
    postgres_side = postgres_store(request, make_home(tmp_path, "pg"), clock)
    # The SQLite store's identity key, so that the legacy calendar uids are equal too.
    postgres_side._identity_key = sqlite_identity_key()
    stores = (sqlite_side, postgres_side)

    def same(method: str, *args):
        answers = [getattr(side, method)(*copy.deepcopy(args)) for side in stores]
        assert json.dumps(answers[1], ensure_ascii=False) == json.dumps(
            answers[0], ensure_ascii=False
        ), method
        return answers[0]

    def same_error(exam_key, plan):
        answers = []
        for side in stores:
            with pytest.raises(ClinicalRecordRejected) as caught:
                side.save_exam_plan(exam_key, copy.deepcopy(plan))
            answers.append((caught.value.status_code, caught.value.detail))
        assert answers[1] == answers[0]

    for side in stores:
        save_request(side)
        save_sample(side, "2026-01-31")
        save_sample(side, "2026-02-20", name="TSH", value="2.1", unit="mUI/L")
    same("calendar_events")
    same("save_exam_plan", "ferritin", OWNER)
    same("save_exam_plan", "tsh", {**CHOSEN, "evidence": sized_evidence(4096)})
    same("save_exam_plan", "lipid_panel", TYPED)
    same("save_exam_plan", "full_blood_count", NONE)
    same(
        "save_exam_plan",
        "hdl",
        {**CHOSEN, "evidence": evidence(population="not_stated", population_span=None)},
    )
    same("exam_plans")
    same("calendar_events")
    for exam_key, plan, _ in REFUSED[:6] + REFUSED[-6:]:
        same_error(exam_key, plan)
    same_error("ferritin", {**CHOSEN, "every": 7})
    same("delete_exam_plan", "ferritin")
    same("delete_exam_plan", "ferritin")
    same("exam_plans")
    same("calendar_events")
    same("calendar")
