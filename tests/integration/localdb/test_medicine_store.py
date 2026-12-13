"""The PostgreSQL MedicineStore against the SQLite one (EXT-11, HEALTH_RECORD_EXTENSIONS.md 3).

Acceptance: every store method and every ``/v1/medicines`` route answers with the SQLite store's
bytes for the same input, the same identifiers and the same frozen clock (``Pair`` and
``Apps``); the rules of ``tests/unit/test_medicines.py`` hold on PostgreSQL (sort order,
``include``, cursor ``taken_on|HH:MM|id``, cap, lane limit, terms and ``listed_summary``); the
sealed values are bound to their row and revision; and a synthetic canary is absent from a
``pg_dump`` of the database (L7: only dates, kind and form are readable).

Tests marked ``postgres`` need ``pytest --postgres``; they use the database of the STORAGE-06
tests (every migration applied by the runner). Synthetic data only.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import os
import secrets
import subprocess
import types
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI

from api import medicines
from api.localdb import medicine_store as store_module
from api.localdb.config import KEY_PURPOSES, derive_key
from api.localdb.contracts import MedicineStoreContract, RevisionConflict
from api.localdb.medicine_store import MedicineStore
from api.medicines import InvalidMedicine, MedicineTerms, UnreadableMedicine
from api.medicines import MedicineStore as SqliteMedicineStore

from . import test_sync_store as sync_tests
from .test_sync_store import STORE_KEY

schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg

TODAY = date(2026, 12, 11)
T0 = datetime(2026, 12, 11, 1, 2, 3, 456789, tzinfo=UTC)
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
ORIGIN = "http://127.0.0.1:3110"
postgres = pytest.mark.postgres


def entry(**changes) -> dict:
    return {**ENTRY, **changes}


# --------------------------------------------------------------------------- pairing


class Clock:
    """One frozen clock for both stores; ``tick`` moves it on by one second."""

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

    def tick(self) -> None:
        self.current += timedelta(seconds=1, microseconds=1)


def identifiers() -> types.SimpleNamespace:
    """A ``secrets`` stand-in whose ``token_hex`` counts, so both stores mint the same ids."""
    counter = itertools.count(1)
    return types.SimpleNamespace(
        token_hex=lambda size: f"{next(counter):0{size * 2}x}"[::-1],
        token_bytes=secrets.token_bytes,
    )


def encode(value) -> bytes:
    if isinstance(value, frozenset):  # terms(): compared as a set, never ordered
        value = {"frozenset": sorted(value)}
    return json.dumps(value, ensure_ascii=False).encode()


class Pair:
    """Run one call on both stores; compare results (as bytes, key order included) or errors."""

    def __init__(self, sqlite: SqliteMedicineStore, postgres: MedicineStore, clock: Clock):
        self.sqlite, self.postgres, self.clock = sqlite, postgres, clock

    def __call__(self, method: str, *args):
        outcomes = []
        for store in (self.sqlite, self.postgres):
            try:
                outcomes.append(("ok", getattr(store, method)(*args)))
            except (InvalidMedicine, RevisionConflict, ValueError) as error:
                outcomes.append((type(error).__name__, str(error)))
        left, right = outcomes
        assert left[0] == right[0], (method, left, right)
        assert encode(right[1]) == encode(left[1]), method
        self.clock.tick()
        return right[1]


@pytest.fixture
def pair(pg, tmp_path, monkeypatch) -> Pair:
    (tmp_path / "store-key").write_bytes(STORE_KEY)
    clock = Clock()
    monkeypatch.setattr(medicines, "datetime", clock.datetime)
    monkeypatch.setattr(medicines, "secrets", identifiers())
    monkeypatch.setattr(store_module, "secrets", identifiers())
    sqlite = SqliteMedicineStore(tmp_path, today=lambda: TODAY)
    postgres = MedicineStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now)
    return Pair(sqlite, postgres, clock)


@pytest.fixture
def store(pg) -> MedicineStore:
    return MedicineStore(pg.pool, root_key=STORE_KEY, today=lambda: TODAY)


# --------------------------------------------------------------------------- routes


async def _call(app, method, path, *, query=None, data=b"", origin=ORIGIN):
    headers = {"host": "127.0.0.1:3110", "content-type": "application/json"}
    if origin is not None:
        headers["origin"] = origin
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    events, sent = [], False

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
            "path": path,
            "query_string": urlencode(query or {}).encode(),
            "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
            "client": ("127.0.0.1", 25137),
            "server": ("127.0.0.1", 3110),
        },
        receive,
        send,
    )
    return events[0]["status"], b"".join(m.get("body", b"") for m in events[1:])


class Apps:
    """The same request to the SQLite-backed and the PostgreSQL-backed router."""

    def __init__(self, pair: Pair):
        self.pair = pair
        self.terms = {}
        self.apps = []
        for name, store in (("sqlite", pair.sqlite), ("postgres", pair.postgres)):
            terms = MedicineTerms(store)
            terms.reload()
            self.terms[name] = terms
            app = FastAPI()
            app.include_router(medicines.create_medicines_router(store, terms, today=lambda: TODAY))
            self.apps.append(app)

    def __call__(self, method: str, path: str, **options) -> tuple[int, object]:
        left, right = (asyncio.run(_call(app, method, path, **options)) for app in self.apps)
        assert right == left, (method, path, left, right)
        self.pair.clock.tick()
        return right[0], json.loads(right[1]) if right[1] else None


# --------------------------------------------------------------------------- without a database


def test_postgres_store_satisfies_the_contract_with_the_sqlite_signatures():
    assert isinstance(MedicineStore.__new__(MedicineStore), MedicineStoreContract)
    for name, member in vars(MedicineStoreContract).items():
        if name.startswith("_") or not callable(member):
            continue
        wanted = inspect.signature(getattr(SqliteMedicineStore, name)).parameters
        actual = inspect.signature(getattr(MedicineStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ], name


def test_key_purpose_is_its_own():
    assert store_module.KEY_PURPOSE == "pg medicine v1" and store_module.KEY_PURPOSE in KEY_PURPOSES
    key = derive_key(STORE_KEY, store_module.KEY_PURPOSE)
    assert key not in {derive_key(STORE_KEY, other) for other in KEY_PURPOSES - {"pg medicine v1"}}


def test_day_batches_never_split_a_day():
    rows = [(index, day) for index, day in enumerate([5, 5, 5, 4, 3, 3, 3, 3, 1], start=1)]

    def newest(n):
        return rows[:n]

    def before(day, n):
        return [row for row in rows if row[1] < day][:n]

    def on(day):
        return [row for row in rows if row[1] == day]

    batches = list(store_module.day_batches(newest, before, on, 2, None))
    assert [row for batch in batches for row in batch] == rows
    for batch in batches:
        assert len({row[1] for row in batch}) >= 1
    days = [{row[1] for row in batch} for batch in batches]
    for earlier, later in itertools.pairwise(days):
        assert min(earlier) > max(later)
    assert list(store_module.day_batches(newest, before, on, 20, 4)) == [rows[4:]]


# --------------------------------------------------------------------------- parity: store


@postgres
def test_entries_list_get_replace_and_delete_match_sqlite(pair):
    names = {
        "b current": ("2026-01-01", None),
        "A current": (None, "2027-01-01"),
        "later": ("2026-12-12", None),
        "stopped": ("2025-01-01", "2026-12-10"),
        "no dates": (None, None),
        "stops today": ("2026-01-01", "2026-12-11"),
        "Café example": ("2027-12-12", "2027-12-12"),
    }
    created = [
        pair("create", entry(name=name, start_date=start, stop_date=stop, notes="Line\r\ntwo"))
        for name, (start, stop) in names.items()
    ]
    listed = pair("list", TODAY)
    assert [(item["dated"], item["name"]) for item in listed][:3] == [
        ("current", "A current"),
        ("current", "b current"),
        ("current", "stops today"),
    ]
    pair("list", date(2027, 12, 12))
    first = created[0]["id"]
    pair("get", first)
    pair("get", "f" * 32)
    pair("get", "not an id")
    replaced = pair("replace", first, entry(form="capsule", amount_text="  2 x  "), 1)
    assert replaced["revision"] == 2 and replaced["amount_text"] == "2 x"
    pair("replace", first, entry(form="liquid"), 1)  # RevisionConflict on both
    pair("replace", "f" * 32, entry(), 1)
    pair("replace", "bad", entry(), 1)
    pair("delete", first, 3)  # RevisionConflict on both
    pair("get", first)
    pair("delete", first, 2)
    pair("delete", first, 2)
    pair("delete", "bad", 1)
    pair("list", TODAY)


@postgres
@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "drug"},
        {"form": "Tablet"},
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "Example\u0007"},
        {"name": "Example" + chr(0x202E) + "medicine"},
        {"name": "Example\nmedicine"},
        {"amount_text": 5},
        {"schedule_text": "y" * 201},
        {"notes": "z" * 2001},
        {"start_date": "2026-02-30"},
        {"start_date": "1899-12-31"},
        {"start_date": "2027-12-13"},
        {"start_date": "2026-05-01", "stop_date": "2026-04-30"},
        {"surprise": 1},
    ],
)
def test_entry_rules_give_the_same_fixed_messages(pair, changes):
    pair("create", entry(**changes))


@postgres
def test_doses_page_with_the_same_cursor_and_order(pair):
    medicine_id = pair("create", entry())["id"]
    other = pair("create", entry(name="Example supplement B", kind="supplement"))["id"]
    plan = [
        ("2026-02-01", "08:00"),
        ("2026-03-01", "07:00"),
        ("2026-03-01", None),
        ("2026-01-15", None),
        ("2026-04-01", "21:00"),
        ("2026-03-01", "07:00"),
        ("2026-03-01", "23:59"),
        ("2026-03-01", None),
        ("2026-12-12", None),
    ]
    doses = [
        pair("add_dose", medicine_id, {**DOSE, "taken_on": day, "time": time})
        for day, time in plan
    ]
    pair("add_dose", other, DOSE)
    for limit in (1, 2, 3, 4, 9, 10, 200):
        before = None
        pages = 0
        while True:
            page = pair("doses", medicine_id, before, limit)
            pages += 1
            before = page["next_before"]
            if before is None:
                break
        assert pages == -(-len(plan) // limit)
    # A cursor written by hand for a dose that does not exist still pages from its position.
    pair("doses", medicine_id, f"2026-03-01|07:30|{'0' * 32}", 2)
    pair("doses", medicine_id, f"2026-03-01||{'f' * 32}", 2)
    pair("doses", medicine_id, f"9999-12-31||{'f' * 32}", 3)
    for bad in ("2026-01-01", "x|y|z", "2026-02-30||" + "a" * 32):
        pair("doses", medicine_id, bad, 2)
    for limit in (0, 201, True):
        pair("doses", medicine_id, None, limit)
    pair("doses", "f" * 32, None, 2)
    pair("get", medicine_id)
    changed = pair("replace_dose", medicine_id, doses[0]["id"], {**DOSE, "note": "Synthetic"})
    assert changed["note"] == "Synthetic"
    pair("replace_dose", other, doses[0]["id"], DOSE)
    pair("replace_dose", medicine_id, doses[1]["id"], {**DOSE, "time": "24:00"})
    pair("delete_dose", other, doses[0]["id"])
    pair("delete_dose", medicine_id, doses[0]["id"])
    pair("delete_dose", medicine_id, doses[0]["id"])
    pair("add_dose", "f" * 32, DOSE)
    pair("add_dose", medicine_id, {**DOSE, "taken_on": "2026-12-13"})
    pair("add_dose", medicine_id, {**DOSE, "revision": 1})
    pair("list", TODAY)


@postgres
def test_dose_cap_is_the_same(pair, monkeypatch):
    monkeypatch.setattr(medicines, "MAX_DOSES_PER_MEDICINE", 2)
    medicine_id = pair("create", entry())["id"]
    pair("add_dose", medicine_id, DOSE)
    pair("add_dose", medicine_id, DOSE)
    pair("add_dose", medicine_id, DOSE)  # InvalidMedicine on both


@postgres
def test_lane_overlap_order_and_limit_match_sqlite(pair, monkeypatch):
    inside = pair("create", entry(name="Inside", start_date="2026-06-01", stop_date="2026-08-01"))
    pair("create", entry(name="Before", start_date="2026-01-01", stop_date="2026-05-31"))
    pair("create", entry(name="After", start_date="2026-09-01"))
    undated = pair("create", entry(name="Undated", start_date=None))
    pair("create", entry(name="Undated stopped", start_date=None, stop_date="2026-05-01"))
    pair("create", entry(name="also inside", start_date="2026-06-01"))
    for day, time in (
        ("2026-05-30", None),
        ("2026-06-02", "09:00"),
        ("2026-07-01", None),
        ("2026-07-15", "06:00"),
        ("2026-07-15", None),
    ):
        pair("add_dose", inside["id"], {**DOSE, "taken_on": day, "time": time})
    for day, time in (("2026-07-15", "07:00"), ("2026-07-15", "05:00"), ("2026-07-01", None)):
        pair("add_dose", undated["id"], {**DOSE, "taken_on": day, "time": time})
    window = (date(2026, 6, 1), date(2026, 7, 31))
    lane = pair("lane", *window)
    assert [item["name"] for item in lane["medicines"]] == ["also inside", "Inside", "Undated"]
    assert lane["limited"] is False
    # The limit falls inside one day: the times decide which doses stay.
    for maximum in range(1, 8):
        monkeypatch.setattr(medicines, "MAX_LANE_DOSES", maximum)
        kept = pair("lane", *window)
        assert kept["limited"] is (maximum < 7)
        assert sum(len(item["doses"]) for item in kept["medicines"]) == maximum
    pair("lane", date(2017, 1, 1), date(2027, 1, 8))  # 3,660 days inclusive
    pair("lane", date(2017, 1, 1), date(2027, 1, 9))
    pair("lane", date(2026, 2, 1), date(2026, 1, 1))


@postgres
def test_terms_and_listed_summary_match_sqlite(pair):
    pair("terms")
    pair("listed_summary", TODAY)
    pair("create", entry(name="Stopped example", start_date="2025-01-01", stop_date="2025-02-01"))
    pair("create", entry(name="Later example", start_date="2027-01-01"))
    pair("listed_summary", TODAY)
    pair("create", entry(name="Undated example", start_date=None))
    pair("create", entry(name="Example medicine A"))
    assert pair("listed_summary", TODAY) == {"current": 2, "any_current": True}
    assert pair.postgres.terms() == pair.sqlite.terms() == frozenset(
        {"Stopped example", "Later example", "Undated example", "Example medicine A"}
    )


# --------------------------------------------------------------------------- parity: routes


@postgres
def test_routes_answer_with_the_same_bytes(pair):
    apps = Apps(pair)
    status, created = apps("POST", "/v1/medicines", data=entry())
    assert status == 201
    for name, start, stop in [
        ("Later", "2027-01-01", None),
        ("Undated", None, None),
        ("Stopped this year", "2025-01-01", "2025-12-11"),
        ("Stopped long ago", "2024-01-01", "2025-12-10"),
    ]:
        apps("POST", "/v1/medicines", data=entry(name=name, start_date=start, stop_date=stop))
    for include in ("all", "current", "current_and_stopped_12m", "everything"):
        apps("GET", "/v1/medicines", query={"include": include})
    path = f"/v1/medicines/{created['id']}"
    apps("PUT", path, data={**entry(form="capsule"), "revision": 1})
    assert apps("PUT", path, data={**entry(), "revision": 1}) == (
        409,
        {"detail": "Changed elsewhere", "code": "revision_conflict"},
    )
    apps("PUT", path, data=entry())
    apps("PUT", "/v1/medicines/NOT-AN-ID", data={**entry(), "revision": 1})
    doses = path + "/doses"
    added = [
        apps("POST", doses, data={**DOSE, "taken_on": f"2026-0{month}-01", "time": None})[1]
        for month in (3, 1, 2)
    ]
    apps("POST", doses, data={**DOSE, "extra": 1})
    status, page = apps("GET", doses, query={"limit": 2})
    assert status == 200 and page["next_before"] == f"2026-02-01||{added[2]['id']}"
    apps("GET", doses, query={"limit": 2, "before": page["next_before"]})
    apps("GET", doses, query={"limit": 0})
    apps("GET", doses, query={"before": "bad"})
    apps("PUT", f"{doses}/{added[0]['id']}", data={**DOSE, "note": "Synthetic"})
    apps("DELETE", f"{doses}/{added[0]['id']}")
    apps("DELETE", f"{doses}/{added[0]['id']}")
    apps("GET", "/v1/medicines/lane", query={"first": "2026-01-01", "last": "2026-12-31"})
    apps("GET", "/v1/medicines/lane", query={"first": "2000-01-01", "last": "2026-12-31"})
    apps("DELETE", path, query={"revision": 1})
    apps("DELETE", path, query={"revision": "x"})
    apps("DELETE", path, query={"revision": 2})
    apps("DELETE", path, query={"revision": 2})
    apps("GET", "/v1/medicines/" + "f" * 32 + "/doses")
    apps("GET", "/v1/medicines")
    assert apps.terms["postgres"]() == apps.terms["sqlite"]()
    assert "Example medicine A" not in apps.terms["postgres"]()


# --------------------------------------------------------------------------- PostgreSQL only


@postgres
def test_delete_cascades_to_doses(store, pg):
    created = store.create(entry())
    store.add_dose(created["id"], DOSE)
    store.add_dose(created["id"], {**DOSE, "taken_on": "2026-03-01", "time": None})
    store.add_dose(created["id"], {"taken_on": "2026-03-02"})
    assert pg.one("SELECT count(*) FROM health.medicine_dose")[0] == 3
    # A dose with no time, amount or note is stored without a sealed value (0009).
    assert pg.one("SELECT count(*) FROM health.medicine_dose WHERE dose_enc IS NULL")[0] == 2
    assert [dose["time"] for dose in store.doses(created["id"], None, 5)["doses"]] == [
        None,
        None,
        "08:30",
    ]
    assert store.delete(created["id"], 1) is True
    assert pg.one("SELECT count(*) FROM health.medicine_dose")[0] == 0
    assert pg.one("SELECT count(*) FROM health.medicine")[0] == 0


@postgres
def test_plaintext_columns_are_dates_kind_and_form_only(store, pg):
    created = store.create(entry(name=CANARY, notes=CANARY, start_date="2026-03-04"))
    store.add_dose(created["id"], {**DOSE, "note": CANARY})
    row = pg.one(
        "SELECT kind, form, start_date, stop_date, revision FROM health.medicine"
        " WHERE medicine_id = %s",
        created["id"],
    )
    assert row == ("medicine", "tablet", date(2026, 3, 4), None, 1)
    columns = {
        (table, column)
        for table, column in pg.all(
            "SELECT table_name, column_name FROM information_schema.columns"
            " WHERE table_schema = 'health' AND table_name IN ('medicine', 'medicine_dose')"
            " AND data_type = 'text'"
        )
    }
    assert columns == {("medicine", "kind"), ("medicine", "form")}


@postgres
def test_sealed_values_are_bound_to_their_row_and_revision(store, pg):
    one = store.create(entry())
    two = store.create(entry(name="Example medicine B"))
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.medicine SET entry_enc = (SELECT entry_enc FROM health.medicine"
            " WHERE medicine_id = %s) WHERE medicine_id = %s",
            (one["id"], two["id"]),
        )
    for call in (
        lambda: store.list(TODAY),
        store.terms,
        lambda: store.listed_summary(TODAY),
        lambda: store.lane(date(2026, 1, 1), date(2026, 12, 31)),
        lambda: store.get(two["id"]),
        lambda: store.replace(two["id"], entry(), 1),
        lambda: store.delete(two["id"], 1),
        lambda: store.add_dose(two["id"], DOSE),
        lambda: store.doses(two["id"], None, 5),
    ):
        with pytest.raises(UnreadableMedicine):
            call()
    # An old ciphertext replayed under a newer revision does not open either.
    three = store.create(entry(name="Example medicine C"))
    old = pg.one("SELECT entry_enc FROM health.medicine WHERE medicine_id = %s", three["id"])[0]
    store.replace(three["id"], entry(name="Example medicine D"), 1)
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.medicine SET entry_enc = %s WHERE medicine_id = %s", (old, three["id"])
        )
    with pytest.raises(UnreadableMedicine):
        store.get(three["id"])


@postgres
def test_a_damaged_dose_fails_the_reads_that_open_it(store, pg):
    medicine_id = store.create(entry())["id"]
    dose = store.add_dose(medicine_id, DOSE)
    other = store.add_dose(medicine_id, {**DOSE, "taken_on": "2026-02-02"})
    with pg.admin() as conn:
        conn.execute(
            "UPDATE health.medicine_dose SET dose_enc = (SELECT dose_enc FROM health.medicine_dose"
            " WHERE dose_id = %s) WHERE dose_id = %s",
            (other["id"], dose["id"]),
        )
    with pytest.raises(UnreadableMedicine):
        store.doses(medicine_id, None, 10)
    with pytest.raises(UnreadableMedicine):
        store.replace_dose(medicine_id, dose["id"], DOSE)
    # Counts and dates need no sealed value.
    assert store.get(medicine_id)["dose_count"] == 2
    assert store.lane(date(2026, 1, 1), date(2026, 12, 31))["medicines"][0]["doses"] == [
        {"taken_on": "2026-02-01"},
        {"taken_on": "2026-02-02"},
    ]


@postgres
def test_an_oversized_dose_is_refused_with_a_fixed_message(store):
    medicine_id = store.create(entry())["id"]
    wide = "\U0001f600"
    big = {**DOSE, "amount_text": wide * 200, "note": wide * 500}
    with pytest.raises(InvalidMedicine, match="dose amount and note") as caught:
        store.add_dose(medicine_id, big)
    assert wide not in str(caught.value)
    assert store.add_dose(medicine_id, {**DOSE, "amount_text": "a" * 200, "note": "b" * 500})


@postgres
def test_concurrent_doses_respect_the_cap(store, pg, monkeypatch):
    import threading

    monkeypatch.setattr(medicines, "MAX_DOSES_PER_MEDICINE", 3)
    medicine_id = store.create(entry())["id"]
    errors, start = [], threading.Barrier(6)

    def add():
        start.wait(10)
        try:
            store.add_dose(medicine_id, DOSE)
        except InvalidMedicine as error:
            errors.append(error)

    threads = [threading.Thread(target=add) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert pg.one("SELECT count(*) FROM health.medicine_dose")[0] == 3
    assert len(errors) == 3


@postgres
def test_canary_is_absent_from_a_pg_dump(store, pg, postgres_server):
    if postgres_server.container_id is None:
        pytest.skip("pg_dump runs inside the harness's own container")
    created = store.create(entry(name=CANARY, notes=CANARY, amount_text=CANARY))
    store.add_dose(created["id"], {**DOSE, "note": CANARY, "amount_text": CANARY})
    store.replace(created["id"], entry(name=CANARY + " B", notes=CANARY), 1)
    dump = subprocess.run(
        [
            os.environ.get("PHI_TEST_DOCKER", "docker"), "exec", postgres_server.container_id,
            "pg_dump", "--username", "postgres", "--data-only", "--schema", "health",
            "--dbname", pg.database.name,
        ],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    assert b"COPY health.medicine " in dump and b"COPY health.medicine_dose " in dump
    assert CANARY.encode() not in dump
    assert b"Example medicine" not in dump
    assert b"1 tablet" not in dump and b"once a day" not in dump
