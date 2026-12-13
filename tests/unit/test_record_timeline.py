"""Record timeline composition and route (EXT-16) over synthetic SQLite stores."""

import json
import secrets
import sqlite3
from contextlib import closing
from datetime import date
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from test_personal_clinical import request

from api import record_timeline
from api.journal import JournalStore
from api.medicines import MedicineStore
from api.record_timeline import (
    InvalidTimelineRequest,
    compose,
    create_timeline_router,
    parse_kinds,
)
from api.sync_store import SyncStore

TODAY = date(2026, 12, 11)
ZONE = ZoneInfo("Australia/Sydney")
FIRST, LAST = date(2026, 9, 1), date(2026, 12, 11)
DOC_LAB = "d1".rjust(32, "0")
DOC_LETTER = "d2".rjust(32, "0")
DOC_LAB_EMPTY = "d3".rjust(32, "0")
# The event fields the Timeline page reads (tests/integration/test_extensions_browser.py).
SHAPES = {
    "lab_report": {"kind", "date", "time", "document_id", "title", "test_count"},
    "document": {"kind", "date", "time", "document_id", "title", "category"},
    "workout": {"kind", "date", "time", "ref", "name", "duration_seconds"},
    "medicine_start": {
        "kind",
        "date",
        "time",
        "medicine_id",
        "name",
        "form",
        "medicine_kind",
        "amount_text",
    },
    "medicine_dose": {
        "kind",
        "date",
        "time",
        "dose_id",
        "medicine_id",
        "name",
        "form",
        "medicine_kind",
        "amount_text",
    },
    "journal": {"kind", "date", "time", "entry_id", "revision", "text", "tags"},
}
SHAPES["medicine_stop"] = SHAPES["medicine_start"]


class FakeClinical:
    """The two ClinicalStore contract methods the timeline reads, with synthetic content."""

    def __init__(self):
        self.calls = 0

    def status(self):
        self.calls += 1
        return {
            "documents": [
                {
                    "id": DOC_LAB,
                    "category": "lab",
                    "title": "Synthetic lipid report",
                    "date": "2026-12-01",
                },
                {
                    "id": DOC_LETTER,
                    "category": "request",
                    "title": "Synthetic request",
                    "date": "2026-11-20",
                },
                {
                    "id": DOC_LAB_EMPTY,
                    "category": "lab",
                    "title": "Synthetic unread lab",
                    "date": "2026-11-10",
                },
                {"id": "d4".rjust(32, "0"), "category": "other", "title": "Undated", "date": None},
            ],
            "results": [],
        }

    def results(self):
        return [
            {"id": "r1", "date": "2026-12-01", "name": "Synthetic A", "document_id": DOC_LAB},
            {"id": "r2", "date": "2026-12-01", "name": "Synthetic B", "document_id": DOC_LAB},
            {"id": "r3", "date": "2026-10-02", "name": "Synthetic C"},
            {"id": "r4", "date": "2025-01-01", "name": "Synthetic old", "document_id": DOC_LAB},
        ]


class Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"store read for a kind that was not asked for: {name}")


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return tmp_path


@pytest.fixture
def stores(home):
    sync = SyncStore(home, root_key=bytes(32))
    sync.initialize()
    sync.save(
        "apple",
        [
            {
                "kind": "workout",
                "id": "synthetic-run",
                "name": "Outdoor Run",
                # 23:30 UTC on 30 Nov is 10:30 on 1 Dec in Sydney.
                "start": "2026-11-30T23:30:00+00:00",
                "end": "2026-12-01T00:15:00+00:00",
                "duration_seconds": 2700,
            },
            {
                "kind": "workout",
                "id": "synthetic-old",
                "name": "Indoor Walk",
                "start": "2026-08-01T08:00:00+10:00",
                "end": "2026-08-01T08:30:00+10:00",
                "duration_seconds": 1800,
            },
        ],
    )
    medicines = MedicineStore(home, today=lambda: TODAY)
    entry = medicines.create(
        {
            "kind": "medicine",
            "name": "Example medicine A",
            "form": "injection",
            "amount_text": "1 unit as written",
            "schedule_text": "as written",
            "start_date": "2026-10-01",
            "stop_date": "2026-12-20",
        }
    )
    for day, time, amount in (
        ("2026-08-15", None, ""),
        ("2026-10-15", "08:30", "Synthetic dose text"),
        ("2026-11-15", None, ""),
    ):
        medicines.add_dose(entry["id"], {"taken_on": day, "time": time, "amount_text": amount})
    medicines.create({"kind": "supplement", "name": "Example supplement B", "form": "powder"})
    journal = JournalStore(home, today=lambda: TODAY)
    note = journal.create(
        {"entry_date": "2026-12-01", "time": "21:15", "text": "Synthetic note", "tags": ["Sleep"]}
    )
    journal.create({"entry_date": "2026-01-01", "text": "Synthetic outside the window"})
    return {
        "clinical": FakeClinical(),
        "sync": sync,
        "medicines": medicines,
        "journal": journal,
        "entry": entry,
        "note": note,
    }


def build(stores, **options):
    sources = {name: stores[name] for name in ("clinical", "sync", "medicines", "journal")}
    sources.update(options.pop("sources", {}))
    window = {"first": FIRST, "last": LAST, **options}
    return compose(**sources, zone=ZONE, today=TODAY, **window)


def test_events_newest_first_with_the_page_shapes(stores):
    payload = build(stores)
    assert {key: payload[key] for key in ("schema_version", "zone", "first", "last")} == {
        "schema_version": 1,
        "zone": "Australia/Sydney",
        "first": "2026-09-01",
        "last": "2026-12-11",
    }
    assert payload["next_before"] is None
    events = payload["events"]
    for event in events:
        assert set(event) == SHAPES[event["kind"]], event["kind"]
    assert [(event["date"], event["kind"]) for event in events] == [
        # Same day: by time, newest first (21:15, 10:30), then untimed events.
        ("2026-12-01", "journal"),
        ("2026-12-01", "workout"),
        ("2026-12-01", "lab_report"),
        ("2026-11-20", "document"),
        ("2026-11-15", "medicine_dose"),
        ("2026-11-10", "document"),
        ("2026-10-15", "medicine_dose"),
        ("2026-10-02", "lab_report"),
        ("2026-10-01", "medicine_start"),
    ]


def test_each_source_maps_to_the_documented_fields(stores):
    events = build(stores)["events"]
    by_kind = {}
    for event in events:
        by_kind.setdefault(event["kind"], []).append(event)
    workout = by_kind["workout"][0]
    # The local date and time of the start in the asked zone.
    assert (workout["date"], workout["time"], workout["name"]) == (
        "2026-12-01",
        "10:30",
        "Outdoor Run",
    )
    assert workout["duration_seconds"] == 2700 and len(workout["ref"]) == 32
    labs = sorted(by_kind["lab_report"], key=lambda event: event["date"])
    assert labs[0] == {
        "kind": "lab_report",
        "date": "2026-10-02",
        "time": None,
        "document_id": None,
        "title": "",
        "test_count": 1,
    }
    assert labs[1]["title"] == "Synthetic lipid report" and labs[1]["test_count"] == 2
    # The lab document with results shows once, as its lab report; one without results shows.
    assert {event["document_id"] for event in by_kind["document"]} == {DOC_LETTER, DOC_LAB_EMPTY}
    entry = stores["entry"]
    start = by_kind["medicine_start"][0]
    assert start == {
        "kind": "medicine_start",
        "date": "2026-10-01",
        "time": None,
        "medicine_id": entry["id"],
        "name": "Example medicine A",
        "form": "injection",
        "medicine_kind": "medicine",
        "amount_text": "1 unit as written",
    }
    doses = {event["date"]: event for event in by_kind["medicine_dose"]}
    assert doses["2026-10-15"]["time"] == "08:30"
    # Lead decision: a dose event carries the dose's own amount text, as entered.
    assert doses["2026-10-15"]["amount_text"] == "Synthetic dose text"
    assert doses["2026-11-15"]["amount_text"] == ""
    note = stores["note"]
    assert by_kind["journal"] == [
        {
            "kind": "journal",
            "date": "2026-12-01",
            "time": "21:15",
            "entry_id": note["id"],
            "revision": 1,
            "text": "Synthetic note",
            "tags": ["Sleep"],
        }
    ]
    # The stop date (20 Dec) is outside the window and the supplement has no dates.
    assert "medicine_stop" not in by_kind


def test_kinds_filter_reads_only_the_stores_asked_for(stores):
    untouched = {name: Untouchable() for name in ("clinical", "sync", "journal")}
    medicine_kinds = parse_kinds("medicine_start,medicine_stop,medicine_dose")
    events = build(stores, kinds=medicine_kinds, sources=untouched)["events"]
    assert {event["kind"] for event in events} == {"medicine_start", "medicine_dose"}
    others = {name: Untouchable() for name in ("clinical", "sync", "medicines")}
    journal = build(stores, kinds=parse_kinds("journal"), sources=others)
    assert [event["kind"] for event in journal["events"]] == ["journal"]
    assert parse_kinds(None) == frozenset(record_timeline.KINDS)
    with pytest.raises(InvalidTimelineRequest):
        parse_kinds("journal,notes")


def test_pages_follow_next_before_without_gaps_or_repeats(stores, monkeypatch):
    everything = build(stores)["events"]
    monkeypatch.setattr(record_timeline, "PAGE_SIZE", 2)
    seen, before = [], None
    while True:
        page = build(stores, before=before)
        seen += page["events"]
        before = page["next_before"]
        if before is None:
            break
    assert seen == everything
    for bad in (
        "x",
        "2026-12-01||journal",
        "2026-02-30||journal|" + "a" * 32,
        "2026-12-01||notes|ab",
    ):
        with pytest.raises(InvalidTimelineRequest):
            build(stores, before=bad)


def test_window_cap(stores):
    def window(first, last):
        return build(stores, first=first, last=last)

    assert window(date(2025, 12, 11), date(2026, 12, 11))["events"]  # 366 days inclusive
    for first, last in ((date(2025, 12, 10), date(2026, 12, 11)), (LAST, FIRST)):
        with pytest.raises(InvalidTimelineRequest):
            window(first, last)


# --------------------------------------------------------------------------- route


@pytest.fixture
def app(stores):
    app = FastAPI()
    app.include_router(
        create_timeline_router(
            clinical=stores["clinical"],
            sync=stores["sync"],
            medicines=stores["medicines"],
            journal=stores["journal"],
            today=lambda: TODAY,
        )
    )
    return app


QUERY = {"timezone": "Australia/Sydney", "first": "2026-09-01", "last": "2026-12-11"}


def test_route_answers_the_composed_page(app, stores):
    answer = request(app, "GET", "/v1/timeline", query=QUERY)
    assert answer[0] == 200
    assert json.loads(answer[2]) == build(stores)
    only = request(app, "GET", "/v1/timeline", query={**QUERY, "kinds": "journal"})
    assert [event["kind"] for event in json.loads(only[2])["events"]] == ["journal"]


@pytest.mark.parametrize(
    "changes",
    [
        {"timezone": "Not/AZone"},
        {"timezone": "../etc/passwd"},
        {"first": "2026-9-1"},
        {"last": None},
        {"first": "2025-12-10"},
        {"first": "2026-12-12"},
        {"kinds": "workout,steps"},
        {"before": "nope"},
    ],
)
def test_route_rejects_bad_queries(app, changes):
    query = {key: value for key, value in {**QUERY, **changes}.items() if value is not None}
    answer = request(app, "GET", "/v1/timeline", query=query)
    assert answer[0] == 422
    for value in changes.values():
        if isinstance(value, str) and len(value) > 4:
            assert value.encode() not in answer[2]


def test_route_is_owner_only(app):
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        for path in ("/v1/timeline", "/timeline", "/timeline.js", "/timeline.css"):
            assert request(app, "GET", path, query=QUERY, **bad)[0] == 403, (path, bad)
    for path in ("/timeline", "/timeline.js", "/timeline.css"):
        assert request(app, "GET", path, origin=None)[0] == 200


def test_an_unreadable_store_row_answers_503_and_nothing_partial(app, stores):
    with closing(sqlite3.connect(stores["journal"].path)) as connection, connection:
        connection.execute("UPDATE journal_entry SET data = X'00'")
    answer = request(app, "GET", "/v1/timeline", query=QUERY)
    assert answer[0] == 503
    assert json.loads(answer[2]) == {"detail": "Local storage unavailable"}
    # Kinds that do not read the journal still answer.
    assert request(app, "GET", "/v1/timeline", query={**QUERY, "kinds": "workout"})[0] == 200


def test_dose_pages_stop_once_older_than_the_window(stores, monkeypatch):
    monkeypatch.setattr(record_timeline, "_DOSE_PAGE", 1)
    calls = []
    medicines = stores["medicines"]
    real = medicines.doses

    def counted(medicine_id, before, limit):
        calls.append(before)
        return real(medicine_id, before, limit)

    monkeypatch.setattr(medicines, "doses", counted)
    october = build(
        stores,
        first=date(2026, 10, 1),
        last=date(2026, 10, 31),
        kinds=parse_kinds("medicine_dose"),
    )
    assert [event["date"] for event in october["events"]] == ["2026-10-15"]
    # Pages of one: 15 Nov, 15 Oct, then 15 Aug ends the walk; nothing older is read.
    assert len(calls) == 3
