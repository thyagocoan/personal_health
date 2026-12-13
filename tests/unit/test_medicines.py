"""Medicines and supplements store, terms snapshot and routes (EXT-10) with synthetic entries."""

import json
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import date

import pytest
from fastapi import FastAPI
from test_personal_clinical import request

from api import medicines
from api.localdb.contracts import MedicineStoreContract, RevisionConflict
from api.medicines import (
    InvalidMedicine,
    MedicineStore,
    MedicineTerms,
    UnreadableMedicine,
    create_medicines_router,
    validate_entry,
)

TODAY = date(2026, 12, 11)
CANARY = "Zyxquorin canary 7731"
ENTRY = {
    "kind": "medicine",
    "name": "Example medicine A",
    "form": "tablet",
    "amount_text": "1 tablet",
    "schedule_text": "once a day",
    "start_date": "2026-01-01",
    "stop_date": None,
    "notes": "",
}
DOSE = {"taken_on": "2026-02-01", "time": "08:30", "amount_text": "", "note": ""}
# Keys that would mean the app worked something out about dosing (EX3).
WORKED_OUT = {"next_dose", "next_dose_on", "due", "due_on", "adherence", "interval", "gap"}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return tmp_path


@pytest.fixture
def store(home):
    return MedicineStore(home, today=lambda: TODAY)


@pytest.fixture
def terms(store):
    snapshot = MedicineTerms(store)
    snapshot.reload()
    return snapshot


@pytest.fixture
def app(store, terms):
    app = FastAPI()
    app.include_router(create_medicines_router(store, terms, today=lambda: TODAY))
    return app


def entry(**changes):
    return {**ENTRY, **changes}


def body(response):
    return json.loads(response[2])


def raw_rows(store, table):
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute(f"SELECT * FROM {table}").fetchall()


# --------------------------------------------------------------------------- store


def test_store_satisfies_the_contract(store):
    assert isinstance(store, MedicineStoreContract)


def test_create_list_get_and_payload_shape(store):
    created = store.create(entry())
    assert set(created) == {
        "id",
        "revision",
        "kind",
        "name",
        "form",
        "amount_text",
        "schedule_text",
        "start_date",
        "stop_date",
        "notes",
        "dated",
        "dose_count",
        "last_dose_on",
        "updated_at",
    }
    assert created["revision"] == 1 and len(created["id"]) == 32
    assert created["dated"] == "current"
    assert (created["dose_count"], created["last_dose_on"]) == (0, None)
    assert store.get(created["id"]) == created
    assert store.list(TODAY) == [created]
    assert store.get("f" * 32) is None
    assert store.get("not an id") is None


def test_text_is_kept_as_typed_and_never_parsed(store):
    created = store.create(entry(amount_text="  500 mg  ", schedule_text="every 4 weeks"))
    assert created["amount_text"] == "500 mg"
    assert created["schedule_text"] == "every 4 weeks"
    assert not WORKED_OUT & set(created)
    dose = store.add_dose(created["id"], DOSE)
    assert not WORKED_OUT & set(dose)
    assert not WORKED_OUT & set(store.doses(created["id"], None, 50))


def test_list_sorts_by_dated_group_then_name(store):
    names = {
        "b current": ("2026-01-01", None),
        "A current": (None, "2027-01-01"),
        "later": ("2026-12-12", None),
        "stopped": ("2025-01-01", "2026-12-10"),
        "no dates": (None, None),
        "stops today": ("2026-01-01", "2026-12-11"),
    }
    for name, (start, stop) in names.items():
        store.create(entry(name=name, start_date=start, stop_date=stop))
    listed = [(item["dated"], item["name"]) for item in store.list(TODAY)]
    assert listed == [
        ("current", "A current"),
        ("current", "b current"),
        ("current", "stops today"),
        ("starts_later", "later"),
        ("stopped", "stopped"),
        ("no_dates", "no dates"),
    ]


def test_replace_compares_revision_and_keeps_created_at(store):
    created = store.create(entry())
    replaced = store.replace(created["id"], entry(form="capsule"), 1)
    assert (replaced["revision"], replaced["form"]) == (2, "capsule")
    with pytest.raises(RevisionConflict):
        store.replace(created["id"], entry(form="liquid"), 1)
    assert store.get(created["id"])["form"] == "capsule"
    assert store.replace("f" * 32, entry(), 1) is None


def test_delete_needs_the_revision_and_removes_doses(store):
    created = store.create(entry())
    store.add_dose(created["id"], DOSE)
    store.add_dose(created["id"], {**DOSE, "taken_on": "2026-03-01"})
    with pytest.raises(RevisionConflict):
        store.delete(created["id"], 2)
    assert len(raw_rows(store, "medicine_dose")) == 2
    assert store.delete(created["id"], 1) is True
    assert raw_rows(store, "medicine") == [] and raw_rows(store, "medicine_dose") == []
    assert store.delete(created["id"], 1) is False


def test_doses_are_newest_first_and_page_with_next_before(store):
    created = store.create(entry())
    medicine_id = created["id"]
    days = ["2026-02-01", "2026-03-01", "2026-03-01", "2026-01-15", "2026-04-01"]
    times = ["08:00", "07:00", None, None, "21:00"]
    for day, time in zip(days, times, strict=True):
        store.add_dose(medicine_id, {**DOSE, "taken_on": day, "time": time})
    first = store.doses(medicine_id, None, 2)
    assert [(dose["taken_on"], dose["time"]) for dose in first["doses"]] == [
        ("2026-04-01", "21:00"),
        ("2026-03-01", "07:00"),
    ]
    second = store.doses(medicine_id, first["next_before"], 2)
    third = store.doses(medicine_id, second["next_before"], 2)
    assert [(dose["taken_on"], dose["time"]) for dose in second["doses"] + third["doses"]] == [
        ("2026-03-01", None),
        ("2026-02-01", "08:00"),
        ("2026-01-15", None),
    ]
    assert third["next_before"] is None
    assert set(first["doses"][0]) == {"id", "taken_on", "time", "amount_text", "note"}
    listed = store.get(medicine_id)
    assert (listed["dose_count"], listed["last_dose_on"]) == (5, "2026-04-01")
    for bad in ("2026-01-01", "x|y|z", "2026-02-30||" + "a" * 32):
        with pytest.raises(InvalidMedicine):
            store.doses(medicine_id, bad, 2)
    for limit in (0, 201, True):
        with pytest.raises(InvalidMedicine):
            store.doses(medicine_id, None, limit)
    assert store.doses("f" * 32, None, 2) is None


def test_dose_replace_delete_and_ownership(store):
    one = store.create(entry())["id"]
    two = store.create(entry(name="Example supplement B", kind="supplement"))["id"]
    dose = store.add_dose(one, DOSE)
    assert dose["amount_text"] == ""
    changed = store.replace_dose(one, dose["id"], {**DOSE, "note": "Synthetic note"})
    assert changed == {**dose, "note": "Synthetic note"}
    # A dose is only reachable under its own entry.
    assert store.replace_dose(two, dose["id"], DOSE) is None
    assert store.delete_dose(two, dose["id"]) is False
    assert store.delete_dose(one, dose["id"]) is True
    assert store.delete_dose(one, dose["id"]) is False
    assert store.add_dose("f" * 32, DOSE) is None


def test_dose_count_is_capped(store, monkeypatch):
    monkeypatch.setattr(medicines, "MAX_DOSES_PER_MEDICINE", 2)
    medicine_id = store.create(entry())["id"]
    store.add_dose(medicine_id, DOSE)
    store.add_dose(medicine_id, DOSE)
    with pytest.raises(InvalidMedicine, match="at most 2 logged doses"):
        store.add_dose(medicine_id, DOSE)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "drug"}, "Choose a kind"),
        ({"form": "Tablet"}, "Choose a form"),
        ({"name": "   "}, "Enter a name"),
        ({"name": "x" * 121}, "Enter a name"),
        ({"name": "Example\u0007"}, "Enter a name"),
        ({"name": "Example" + chr(0x202E) + "medicine"}, "Enter a name"),
        ({"name": "Example\nmedicine"}, "Enter a name"),
        ({"amount_text": 5}, "amount"),
        ({"schedule_text": "y" * 201}, "schedule"),
        ({"notes": "z" * 2001}, "notes"),
        ({"start_date": "2026-02-30"}, "Use dates"),
        ({"start_date": "1899-12-31"}, "Use dates"),
        ({"start_date": "2027-12-13"}, "Use dates"),
        ({"start_date": "2026-05-01", "stop_date": "2026-04-30"}, "Use dates"),
        ({"surprise": 1}, "Send only"),
    ],
)
def test_entry_rules_have_fixed_messages(store, changes, message):
    with pytest.raises(InvalidMedicine, match=message) as error:
        store.create(entry(**changes))
    for value in changes.values():
        if isinstance(value, str) and len(value) > 3:
            assert value not in str(error.value)


def test_entry_rules_accept_edges_and_normalise(store):
    created = store.create(
        entry(
            name="Cafe\u0301 example",
            amount_text=None,
            notes="Line one\r\nLine two",
            start_date="2027-12-12",
            stop_date="2027-12-12",
        )
    )
    assert created["name"] == "Caf\u00e9 example"
    assert created["amount_text"] == ""
    assert created["notes"] == "Line one\nLine two"
    assert created["dated"] == "starts_later"
    missing = validate_entry({"kind": "supplement", "name": "N", "form": "other"}, TODAY)
    assert missing["start_date"] is None and missing["notes"] == ""


@pytest.mark.parametrize(
    "changes",
    [
        {"taken_on": None},
        {"taken_on": "2026-12-13"},
        {"time": "24:00"},
        {"time": "8:30"},
        {"amount_text": "x" * 201},
        {"note": "x" * 501},
        {"revision": 1},
    ],
)
def test_dose_rules(store, changes):
    medicine_id = store.create(entry())["id"]
    with pytest.raises(InvalidMedicine):
        store.add_dose(medicine_id, {**DOSE, **changes})


def test_dose_may_be_dated_tomorrow(store):
    medicine_id = store.create(entry())["id"]
    assert store.add_dose(medicine_id, {**DOSE, "taken_on": "2026-12-12", "time": None})


def test_canary_text_is_absent_from_the_files(home, store):
    created = store.create(entry(name=CANARY, notes=CANARY, amount_text=CANARY))
    store.add_dose(created["id"], {**DOSE, "note": CANARY, "amount_text": CANARY})
    store.replace(created["id"], entry(name=CANARY + " B", notes=CANARY), 1)
    files = list(home.glob("medicines.sqlite3*"))
    assert files
    for path in files:
        raw = path.read_bytes()
        assert CANARY.encode() not in raw
        assert b"Example medicine" not in raw
        assert b"2026-01-01" not in raw


def test_rows_sealed_under_another_id_do_not_open(store):
    one = store.create(entry())
    two = store.create(entry(name="Example medicine B"))
    with closing(sqlite3.connect(store.path)) as connection, connection:
        data = connection.execute("SELECT data FROM medicine WHERE id = ?", (one["id"],))
        connection.execute(
            "UPDATE medicine SET data = ? WHERE id = ?", (data.fetchone()[0], two["id"])
        )
    with pytest.raises(UnreadableMedicine):
        store.list(TODAY)
    with pytest.raises(UnreadableMedicine):
        store.terms()


def test_a_dose_moved_to_another_entry_does_not_open(store):
    one = store.create(entry())["id"]
    two = store.create(entry(name="Example medicine B"))["id"]
    dose = store.add_dose(one, DOSE)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "UPDATE medicine_dose SET medicine_id = ? WHERE id = ?", (two, dose["id"])
        )
    with pytest.raises(UnreadableMedicine):
        store.doses(two, None, 10)


def test_a_damaged_row_fails_the_whole_list(store):
    store.create(entry())
    store.create(entry(name="Example medicine B"))
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE medicine SET data = X'00' WHERE rowid = 1")
    with pytest.raises(UnreadableMedicine):
        store.list(TODAY)


def test_lane_window_overlap_doses_and_limit(store, monkeypatch):
    inside = store.create(entry(name="Inside", start_date="2026-06-01", stop_date="2026-08-01"))
    store.create(entry(name="Before", start_date="2026-01-01", stop_date="2026-05-31"))
    store.create(entry(name="After", start_date="2026-09-01"))
    undated = store.create(entry(name="Undated", start_date=None))
    store.create(entry(name="Undated stopped", start_date=None, stop_date="2026-05-01"))
    for day in ("2026-05-30", "2026-06-02", "2026-07-01", "2026-07-15"):
        store.add_dose(inside["id"], {**DOSE, "taken_on": day})
    lane = store.lane(date(2026, 6, 1), date(2026, 7, 31))
    assert [item["name"] for item in lane["medicines"]] == ["Inside", "Undated"]
    first = lane["medicines"][0]
    assert set(first) == {"id", "name", "kind", "form", "start_date", "stop_date", "doses"}
    assert first["doses"] == [
        {"taken_on": "2026-06-02"},
        {"taken_on": "2026-07-01"},
        {"taken_on": "2026-07-15"},
    ]
    assert lane["medicines"][1]["id"] == undated["id"]
    assert lane["limited"] is False
    monkeypatch.setattr(medicines, "MAX_LANE_DOSES", 2)
    limited = store.lane(date(2026, 6, 1), date(2026, 7, 31))
    assert limited["limited"] is True
    assert limited["medicines"][0]["doses"] == [
        {"taken_on": "2026-07-01"},
        {"taken_on": "2026-07-15"},
    ]
    assert store.lane(date(2017, 1, 1), date(2027, 1, 8))  # 3,660 days inclusive
    with pytest.raises(ValueError, match="at most 3,660 days"):
        store.lane(date(2017, 1, 1), date(2027, 1, 9))
    with pytest.raises(ValueError):
        store.lane(date(2026, 2, 1), date(2026, 1, 1))


def test_terms_and_listed_summary(store):
    assert store.terms() == frozenset()
    assert store.listed_summary(TODAY) == {"current": 0, "any_current": False}
    store.create(entry(name="Stopped example", start_date="2025-01-01", stop_date="2025-02-01"))
    store.create(entry(name="Later example", start_date="2027-01-01"))
    assert store.listed_summary(TODAY) == {"current": 0, "any_current": False}
    store.create(entry(name="Undated example", start_date=None))
    store.create(entry(name="Example medicine A"))
    assert store.listed_summary(TODAY) == {"current": 2, "any_current": True}
    assert store.terms() == frozenset(
        {"Stopped example", "Later example", "Undated example", "Example medicine A"}
    )


# --------------------------------------------------------------------------- terms snapshot


def test_terms_snapshot_loads_and_fails_closed(store):
    snapshot = MedicineTerms(store)
    assert snapshot() is None and snapshot.loaded is False
    store.create(entry())
    assert snapshot.reload() is True
    assert snapshot() == frozenset({"Example medicine A"})

    def broken():
        raise sqlite3.OperationalError("synthetic")

    store.terms = broken
    assert snapshot.reload() is False
    assert snapshot() is None


class FlakyTerms:
    """A store whose terms() fails until `fail` is cleared; counts every read."""

    def __init__(self):
        self.fail = True
        self.calls = 0

    def terms(self):
        self.calls += 1
        if self.fail:
            raise sqlite3.OperationalError("synthetic")
        return frozenset({"Example medicine A"})


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_sec_fix_1_l2_an_unloaded_snapshot_retries_itself_at_most_every_30_seconds():
    flaky, clock = FlakyTerms(), Clock()
    snapshot = MedicineTerms(flaky, clock=clock)
    # Before the first reload (start-up has not loaded it yet) a call only reads.
    clock.now += 3600
    assert snapshot() is None and flaky.calls == 0
    assert snapshot.reload() is False and flaky.calls == 1
    # Within 30 seconds of the failed attempt: no retry, still fail closed.
    clock.now += 29.9
    assert snapshot() is None and flaky.calls == 1
    # Due: one retry, which fails again; the next is 30 seconds after this one.
    clock.now += 0.1
    assert snapshot() is None and flaky.calls == 2
    clock.now += 10
    assert snapshot() is None and flaky.calls == 2
    flaky.fail = False
    assert snapshot() is None and flaky.calls == 2
    assert snapshot.loaded is False and flaky.calls == 2  # `loaded` never reads the store
    clock.now += 20
    assert snapshot() == frozenset({"Example medicine A"}) and flaky.calls == 3
    # Loaded: calls read the snapshot and nothing else.
    clock.now += 3600
    assert snapshot() == frozenset({"Example medicine A"}) and flaky.calls == 3
    assert snapshot.loaded is True


def test_sec_fix_1_l2_no_retry_while_a_reload_is_running():
    started, release = threading.Event(), threading.Event()
    clock = Clock()

    class Slow(FlakyTerms):
        def terms(self):
            self.calls += 1
            if self.calls == 2:
                started.set()
                release.wait(5)
            raise sqlite3.OperationalError("synthetic")

    slow = Slow()
    snapshot = MedicineTerms(slow, clock=clock)
    assert snapshot.reload() is False
    clock.now += 60
    worker = threading.Thread(target=snapshot.reload)
    worker.start()
    assert started.wait(5)
    assert snapshot() is None and slow.calls == 2  # the running reload is not doubled
    release.set()
    worker.join(5)
    assert snapshot() is None and slow.calls == 2  # it has just finished: not due yet


def test_sec_fix_1_l2_a_slow_reload_never_overwrites_a_newer_snapshot():
    started, release = threading.Event(), threading.Event()

    class Ordered:
        calls = 0

        def terms(self):
            self.calls += 1
            if self.calls == 1:
                started.set()
                release.wait(5)
                return frozenset({"Example medicine old"})
            return frozenset({"Example medicine new"})

    snapshot = MedicineTerms(Ordered())
    worker = threading.Thread(target=snapshot.reload)
    worker.start()
    assert started.wait(5)
    assert snapshot.reload() is True
    release.set()
    worker.join(5)
    assert snapshot() == frozenset({"Example medicine new"})


def test_l3_a_failed_replacement_after_a_committed_write_unloads_the_snapshot(app, store, terms):
    assert terms() == frozenset()
    real_terms = store.terms

    def broken():
        raise sqlite3.OperationalError("synthetic")

    store.terms = broken
    created = request(app, "POST", "/v1/medicines", data=entry())
    assert created[0] == 201
    # The write committed, but the snapshot is not left stale: it is unloaded.
    assert store.get(body(created)["id"]) is not None
    assert terms() is None
    # A later successful read retries it.
    store.terms = real_terms
    assert request(app, "GET", "/v1/medicines")[0] == 200
    assert terms() == frozenset({"Example medicine A"})


def test_every_write_replaces_the_snapshot(app, terms):
    created = body(request(app, "POST", "/v1/medicines", data=entry()))
    assert terms() == frozenset({"Example medicine A"})
    renamed = entry(name="Example medicine Z", revision=1)
    assert request(app, "PUT", f"/v1/medicines/{created['id']}", data=renamed)[0] == 200
    assert terms() == frozenset({"Example medicine Z"})
    assert request(app, "DELETE", f"/v1/medicines/{created['id']}", query={"revision": 2})[0] == 204
    assert terms() == frozenset()


# --------------------------------------------------------------------------- routes


def test_crud_routes_and_status_codes(app):
    created = request(app, "POST", "/v1/medicines", data=entry())
    assert created[0] == 201
    item = body(created)
    listed = body(request(app, "GET", "/v1/medicines"))
    assert listed == {"schema_version": 1, "today": "2026-12-11", "medicines": [item]}
    path = f"/v1/medicines/{item['id']}"
    replaced = request(app, "PUT", path, data={**entry(form="capsule"), "revision": 1})
    assert replaced[0] == 200 and body(replaced)["revision"] == 2
    stale = request(app, "PUT", path, data={**entry(), "revision": 1})
    assert stale[0] == 409
    assert body(stale) == {"detail": "Changed elsewhere", "code": "revision_conflict"}
    assert request(app, "DELETE", path, query={"revision": 1})[0] == 409
    assert request(app, "DELETE", path, query={"revision": "x"})[0] == 422
    assert request(app, "DELETE", path)[0] == 422
    deleted = request(app, "DELETE", path, query={"revision": 2})
    assert deleted[0] == 204 and deleted[2] == b""
    assert request(app, "DELETE", path, query={"revision": 2})[0] == 404
    assert request(app, "PUT", path, data={**entry(), "revision": 2})[0] == 404
    assert request(app, "PUT", "/v1/medicines/NOT-AN-ID", data={**entry(), "revision": 1})[0] == 404


def test_dose_routes(app):
    item = body(request(app, "POST", "/v1/medicines", data=entry()))
    doses = f"/v1/medicines/{item['id']}/doses"
    added = request(app, "POST", doses, data=DOSE)
    assert added[0] == 201
    dose = body(added)
    page = body(request(app, "GET", doses, query={"limit": 50}))
    assert page == {"doses": [dose], "next_before": None}
    changed = request(app, "PUT", f"{doses}/{dose['id']}", data={**DOSE, "note": "Synthetic"})
    assert changed[0] == 200 and body(changed)["note"] == "Synthetic"
    assert request(app, "GET", doses, query={"limit": 0})[0] == 422
    assert request(app, "GET", doses, query={"limit": "ten"})[0] == 422
    assert request(app, "GET", doses, query={"before": "bad"})[0] == 422
    assert request(app, "POST", doses, data={**DOSE, "extra": 1})[0] == 422
    assert request(app, "DELETE", f"{doses}/{dose['id']}")[0] == 204
    assert request(app, "DELETE", f"{doses}/{dose['id']}")[0] == 404
    assert request(app, "GET", "/v1/medicines/" + "f" * 32 + "/doses")[0] == 404
    assert request(app, "POST", "/v1/medicines/" + "f" * 32 + "/doses", data=DOSE)[0] == 404
    listed = body(request(app, "GET", "/v1/medicines"))["medicines"][0]
    assert (listed["dose_count"], listed["last_dose_on"]) == (0, None)


def test_include_filter(app):
    for name, start, stop in [
        ("Current", "2026-01-01", None),
        ("Later", "2027-01-01", None),
        ("Undated", None, None),
        ("Stopped this year", "2025-01-01", "2025-12-11"),
        ("Stopped long ago", "2024-01-01", "2025-12-10"),
    ]:
        assert (
            request(
                app,
                "POST",
                "/v1/medicines",
                data=entry(name=name, start_date=start, stop_date=stop),
            )[0]
            == 201
        )

    def names(include):
        answer = request(app, "GET", "/v1/medicines", query={"include": include})
        return [item["name"] for item in body(answer)["medicines"]]

    assert names("all") == ["Current", "Later", "Stopped long ago", "Stopped this year", "Undated"]
    assert names("current") == ["Current", "Later", "Undated"]
    assert names("current_and_stopped_12m") == ["Current", "Later", "Stopped this year", "Undated"]
    assert request(app, "GET", "/v1/medicines", query={"include": "everything"})[0] == 422


def test_year_before_on_29_february():
    assert medicines.year_before(date(2028, 2, 29)) == date(2027, 2, 28)


def test_lane_route(app):
    item = body(request(app, "POST", "/v1/medicines", data=entry()))
    lane = request(
        app, "GET", "/v1/medicines/lane", query={"first": "2026-01-01", "last": "2026-12-31"}
    )
    assert lane[0] == 200
    assert body(lane)["medicines"][0]["id"] == item["id"]
    assert "amount_text" not in body(lane)["medicines"][0]
    for query in (
        {"first": "2026-01-01"},
        {"first": "2026-01-01", "last": "2025-01-01"},
        {"first": "2000-01-01", "last": "2026-12-31"},
        {"first": "01/01/2026", "last": "2026-12-31"},
    ):
        assert request(app, "GET", "/v1/medicines/lane", query=query)[0] == 422


def test_bodies_media_type_size_and_unknown_fields(app):
    headers = {"content-type": "text/plain"}
    assert request(app, "POST", "/v1/medicines", data=entry(), headers=headers)[0] == 415
    big = json.dumps(entry(notes="x" * 9000)).encode()
    assert request(app, "POST", "/v1/medicines", data=big)[0] == 413
    assert request(app, "POST", "/v1/medicines", data=b"{not json")[0] == 422
    assert request(app, "POST", "/v1/medicines", data=b"[]")[0] == 422
    assert request(app, "POST", "/v1/medicines", data=entry(id="0" * 32))[0] == 422
    assert request(app, "POST", "/v1/medicines", data=entry(revision=1))[0] == 422
    invalid = request(app, "POST", "/v1/medicines", data=entry(name=CANARY + "\u0000"))
    assert invalid[0] == 422 and CANARY.encode() not in invalid[2]
    item = body(request(app, "POST", "/v1/medicines", data=entry()))
    path = f"/v1/medicines/{item['id']}"
    assert request(app, "PUT", path, data=entry())[0] == 422
    assert request(app, "PUT", path, data={**entry(), "revision": True})[0] == 422
    assert request(app, "PUT", path, data={**entry(), "revision": 1.0})[0] == 422
    dose_body = json.dumps({**DOSE, "note": "x" * 4100}).encode()
    assert request(app, "POST", path + "/doses", data=dose_body)[0] == 413


def test_routes_are_owner_only(app):
    item = body(request(app, "POST", "/v1/medicines", data=entry()))
    reads = [
        "/v1/medicines",
        "/v1/medicines/lane",
        "/medicines",
        "/medicines/print",
        "/medicines.js",
    ]
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        for path in reads:
            assert request(app, "GET", path, **bad)[0] == 403, (path, bad)
        assert request(app, "POST", "/v1/medicines", data=entry(), **bad)[0] == 403
    # Writes need the dashboard Origin.
    assert request(app, "POST", "/v1/medicines", data=entry(), origin=None)[0] == 403
    path = f"/v1/medicines/{item['id']}"
    assert request(app, "PUT", path, data={**entry(), "revision": 1}, origin=None)[0] == 403
    assert request(app, "DELETE", path, query={"revision": 1}, origin=None)[0] == 403
    assert request(app, "POST", path + "/doses", data=DOSE, origin=None)[0] == 403
    assert len(body(request(app, "GET", "/v1/medicines"))["medicines"]) == 1


def test_unreadable_rows_answer_503_without_partial_data(app, store):
    request(app, "POST", "/v1/medicines", data=entry())
    request(app, "POST", "/v1/medicines", data=entry(name="Example medicine B"))
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE medicine SET data = X'00' WHERE rowid = 2")
    for path in ("/v1/medicines", "/v1/medicines/lane?first=2026-01-01&last=2026-12-31"):
        route, _, query = path.partition("?")
        answer = request(
            app, "GET", route, query=dict(item.split("=") for item in query.split("&") if item)
        )
        assert answer[0] == 503
        assert body(answer) == {"detail": "Local storage unavailable"}


def test_pages_and_the_print_page_are_static_files(app):
    def fetch(path):
        status, headers, raw = request(app, "GET", path, origin=None)
        assert status == 200, path
        return headers[b"content-type"].decode(), raw

    empty_print = fetch("/medicines/print")
    request(app, "POST", "/v1/medicines", data=entry(name=CANARY))
    with_data = fetch("/medicines/print")
    # L6, EX18: the same bytes whatever the data, and no data rendered on the server.
    assert empty_print == with_data
    assert CANARY.encode() not in with_data[1]
    assert with_data[0].startswith("text/html")
    assert fetch("/medicines")[0].startswith("text/html")
    assert fetch("/medicines.js")[0].startswith("text/javascript")
    assert fetch("/medicines.css")[0].startswith("text/css")
