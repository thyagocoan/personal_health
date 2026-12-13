"""CAL-01: the health calendar feed (NUTRITION_AND_CALENDAR.md 6.1 to 6.4).

Synthetic data only: the real SQLite clinical and planning stores in temporary profiles, and
fakes for the profile and sync stores. No network and no owner data.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import hmac
import inspect
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from localdb_support import STORE_KEY, local_store, local_store_template  # noqa: F401
from test_personal_clinical import request, review_of

from api import calendar_feed as feed
from api import personal_clinical
from api.localdb.contracts import (
    STARTING,
    UNAVAILABLE,
    ClinicalStoreContract,
    LocalStorageUnavailable,
)
from api.personal_clinical import ClinicalStore
from api.personal_profile import UnreadablePlanRevision
from api.planning_store import PlanningStore, UnreadablePlanning

ROOT = bytes(range(32))
UID_KEY = feed.calendar_uid_key(ROOT)
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)  # a Friday
TODAY = NOW.date()
WEEK = date(2026, 12, 7)  # this week's Monday
UTC_ZONE = ZoneInfo("UTC")
LONDON = ZoneInfo("Europe/London")
CHECKOUT = Path(__file__).resolve().parents[2]
CANARY_AMOUNT = "987.6543"
PDF = b"%PDF-1.4\nSynthetic private document bytes\n%%EOF"
REQUEST = "Pedido de exames\nFerritina - a cada 3 meses\nTSH a cada 1 ano\nHemograma completo\n"
ALLOWED_NAMES = {
    "BEGIN",
    "END",
    "VERSION",
    "PRODID",
    "CALSCALE",
    "UID",
    "DTSTAMP",
    "SEQUENCE",
    "DTSTART",
    "DTSTART;VALUE=DATE",
    "DTEND",
    "SUMMARY",
    "DESCRIPTION",
    "CLASS",
    "TRANSP",
    "RRULE",
    "STATUS",
    "TRIGGER",
    "ACTION",
}

# The calendar() file of personal_clinical before CAL-01, for the scenario of
# `golden_store` (checked against the pre-change module when CAL-01 was built).
GOLDEN = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Personal Health//Appointment Reminder//EN\r\n"
    "CALSCALE:GREGORIAN\r\nBEGIN:VEVENT\r\nUID:0ca10000000000000000000000000002@personal-health"
    "\r\nDTSTAMP:20260301T080000Z\r\nSEQUENCE:0\r\nDTSTART;VALUE=DATE:20260915\r\n"
    "SUMMARY:Appointment reminder\r\nCLASS:PRIVATE\r\nTRANSP:TRANSPARENT\r\n"
    "RRULE:FREQ=DAILY;INTERVAL=180\r\nBEGIN:VALARM\r\nTRIGGER:-P1D\r\nACTION:DISPLAY\r\n"
    "DESCRIPTION:Appointment reminder\r\nEND:VALARM\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\n"
    "UID:936a7b5aa53229e07e69090a7bcce2bc@personal-health\r\nDTSTAMP:20260301T080000Z\r\n"
    "SEQUENCE:0\r\nDTSTART;VALUE=DATE:20270131\r\nSUMMARY:Test checklist reminder\r\n"
    "CLASS:PRIVATE\r\nTRANSP:TRANSPARENT\r\nDESCRIPTION:Repeat interval taken from a saved "
    "test request. When to test i\r\n s your clinician's decision. Open Personal Health for "
    "the details.\r\nRRULE:FREQ=YEARLY;INTERVAL=1;BYMONTH=1;BYMONTHDAY=28,29,30,31;BYSETPOS=-1"
    "\r\nBEGIN:VALARM\r\nTRIGGER:-P1D\r\nACTION:DISPLAY\r\nDESCRIPTION:Test checklist reminder"
    "\r\nEND:VALARM\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\n"
    "UID:be0a93afa2e87902c2de0dadab728fb9@personal-health\r\nDTSTAMP:20260301T080000Z\r\n"
    "SEQUENCE:0\r\nDTSTART;VALUE=DATE:20260430\r\nSUMMARY:Test checklist reminder\r\n"
    "CLASS:PRIVATE\r\nTRANSP:TRANSPARENT\r\nDESCRIPTION:Repeat interval taken from a saved "
    "test request. When to test i\r\n s your clinician's decision. Open Personal Health for "
    "the details.\r\nRRULE:FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=28,29,30,31;BYSETPOS=-1\r\n"
    "BEGIN:VALARM\r\nTRIGGER:-P1D\r\nACTION:DISPLAY\r\nDESCRIPTION:Test checklist reminder\r\n"
    "END:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)


# --------------------------------------------------------------------------- fakes and helpers


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class FakeProfile:
    def __init__(self, plan=None, revisions=None):
        self.plan, self.revisions = plan, revisions

    def get(self):
        return None if self.plan is None else {"training_plan": self.plan}

    def plan_revisions(self):
        if isinstance(self.revisions, Exception):
            raise self.revisions
        return self.revisions or []


class FakeSync:
    def __init__(self, workouts=()):
        self.workouts = sorted(workouts, key=lambda item: item["start"], reverse=True)
        self.calls = 0

    def list_workouts(self, cursor=None, limit=30, timezone=None):
        self.calls += 1
        start = int(cursor or 0)
        page = self.workouts[start : start + limit]
        more = start + limit < len(self.workouts)
        return {"workouts": page, "next_cursor": str(start + limit) if more else None}


class FakeClinical:
    def __init__(self, data=None):
        self.data = data or {"reminder": None, "tests": []}

    def calendar_events(self):
        return json.loads(json.dumps(self.data))


def workout(start: datetime, minutes=40, name="Running"):
    return {
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        "name": name,
        "duration_seconds": minutes * 60,
    }


def week_plan(kind="run", minutes=45, start_time="07:30", **days):
    plan = {
        day: {"type": kind, "minutes": minutes, "intensity": "easy", "start_time": start_time}
        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    }
    plan.update(days)
    return plan


REST = {"type": "rest", "minutes": None, "intensity": None, "start_time": None}


def item(name="Example food A", grams=120, ref="afcd:r3:F000001"):
    from api.planning_store import ITEM_NUTRIENTS

    nutrients = {nutrient: {"amount": "1.5", "state": "known"} for nutrient in ITEM_NUTRIENTS}
    nutrients["energy_kcal"] = {"amount": CANARY_AMOUNT, "state": "known"}
    return {"food_ref": ref, "food_name": name, "grams": grams, "nutrients": nutrients}


def meal(day, slot="breakfast", time="07:30", label=None, items=None):
    return {
        "day": day.isoformat(),
        "slot": slot,
        "label": label,
        "start_local": time,
        "timing_basis": "schedule",
        "items": [item()] if items is None else items,
    }


def plan_fields(week=WEEK, meals=None):
    return {
        "week_start": week.isoformat(),
        "target_version": 1,
        "food_build": "foods-2026-12-01",
        "created_by": "owner",
        "solver": None,
        "meals": meals if meals is not None else [meal(week)],
    }


def nutrition_profile(privacy="minimal"):
    return {
        "allergens": [],
        "intolerances": [],
        "pattern": "omnivore",
        "meal_schedule": {"work": [], "free": []},
        "meal_schedule_labels": {"lunch": "Midday meal"},
        "calendar_privacy": privacy,
    }


def no_review(profile, plans):
    return []


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(ROOT)
    return tmp_path


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def planning(home, clock):
    return PlanningStore(home, now=clock)


class Stores:
    def __init__(self, planning, clock, clinical=None, profile=None, sync=None, zone=UTC_ZONE):
        self.planning, self.clock = planning, clock
        self.clinical = clinical or FakeClinical()
        self.profile = profile or FakeProfile()
        self.sync = sync or FakeSync()
        self.zone = zone

    def build(self) -> str:
        return feed.build_feed(
            clinical_store=self.clinical,
            planning_store=self.planning,
            profile_store=self.profile,
            sync_store=self.sync,
            uid_key=UID_KEY,
            now=self.clock(),
            zone=self.zone,
        )

    def privacy(self, level):
        stored = self.planning.profile()
        self.planning.save_profile(
            nutrition_profile(level), stored["revision"] if stored else 0, no_review, TODAY
        )


def events(text: str) -> list[dict]:
    """Each VEVENT as {name: value}; alarm lines are collected under "VALARM"."""
    found = []
    for block in text.replace("\r\n ", "").split("BEGIN:VEVENT\r\n")[1:]:
        body = block.split("END:VEVENT")[0]
        main, _, alarm = body.partition("BEGIN:VALARM\r\n")
        event = dict(line.split(":", 1) for line in main.split("\r\n") if ":" in line)
        if alarm:
            event["VALARM"] = dict(
                line.split(":", 1) for line in alarm.split("END:VALARM")[0].split("\r\n") if line
            )
        found.append(event)
    return found


def by_kind(text: str, kind: str) -> list[dict]:
    return [event for event in events(text) if event["UID"].startswith(f"ph-{kind}-")]


def by_uid(text: str) -> dict[str, dict]:
    return {event["UID"]: event for event in events(text)}


def meal_uid(plan_id: str, day: date, slot: str) -> str:
    return feed.event_uid(UID_KEY, "meal", plan_id + day.isoformat() + slot)


def training_uid(day: date) -> str:
    return feed.event_uid(UID_KEY, "training", day.isoformat() + "training")


def accepted_plan(planning, fields) -> dict:
    plan = planning.create_plan(fields)
    return planning.accept_plan(plan["plan_id"], 1, False)


def clinical_store(home: Path) -> ClinicalStore:
    store = ClinicalStore(home)
    saved, _ = store.capture_document(
        {
            "title": "Synthetic request",
            "filename": "synthetic.pdf",
            "media_type": "application/pdf",
            "category": "request",
            "date": "2026-01-31",
            "_review": review_of(REQUEST),
        },
        PDF,
    )
    store.synthetic_document = saved["id"]
    return store


# --------------------------------------------------------------------------- text and UIDs


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("plain text", "plain text"),
        ("a;b,c\\d", "a\\;b\\,c\\\\d"),
        ("line one\nline two", "line one\\nline two"),
        ("\r\nEND:VEVENT", "\\nEND:VEVENT"),
        ("x\r\nBEGIN:VEVENT\r\n", "x\\nBEGIN:VEVENT\\n"),
        ("tab\there\x00nul\x1fend\x7fdel", "tabherenulenddel"),
        ("c1\x85\x9fend", "c1end"),
        ("ls ps end", "lspsend"),
        ("lone\ud800surrogate", "lonesurrogate"),
        ("\\;", "\\\\\\;"),
        ("café · 45 min", "café · 45 min"),
    ],
)
def test_ics_text_removes_controls_then_escapes(raw, escaped):
    assert feed.ics_text(raw) == escaped
    assert "\r" not in feed.ics_text(raw) and "\n" not in feed.ics_text(raw)


def test_uids_use_the_shared_key_and_the_kind_and_reference():
    assert UID_KEY == hmac.digest(ROOT, b"calendar uid v1", "sha256")
    mac = hmac.digest(UID_KEY, b"meal\x00" + b"ab" * 16 + b"2026-12-07breakfast", "sha256")
    assert meal_uid("ab" * 16, WEEK, "breakfast") == f"ph-meal-{mac[:16].hex()}@personal-health"
    assert feed.event_uid(UID_KEY, "test", "ferritin") != feed.event_uid(
        UID_KEY, "appointment", "ferritin"
    )
    # A different store key gives different UIDs; the same key, the same ones (any backend).
    other = feed.calendar_uid_key(bytes(32))
    assert feed.event_uid(other, "test", "ferritin") != feed.event_uid(UID_KEY, "test", "ferritin")
    with pytest.raises(ValueError):
        feed.event_uid(UID_KEY, "medicine", "x")


# --------------------------------------------------------------------------- clinical contract


def golden_store(monkeypatch, home):
    counter = iter(range(1, 100))
    start = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.astimezone(tz) if tz else start

    monkeypatch.setattr(personal_clinical, "datetime", Frozen)
    monkeypatch.setattr(
        personal_clinical, "uuid4", lambda: UUID(int=(0xCA1 << 112) | next(counter))
    )
    store = clinical_store(home)
    store.save_reminder({"next_date": "2026-09-15", "interval_days": 180})
    return store


def test_the_existing_calendar_file_is_byte_identical(monkeypatch, home):
    store = golden_store(monkeypatch, home)
    assert store.calendar() == GOLDEN
    store.calendar_events()
    assert store.calendar() == GOLDEN


def test_calendar_events_returns_the_entries_calendar_writes(monkeypatch, home):
    store = golden_store(monkeypatch, home)
    data = store.calendar_events()
    assert isinstance(store, ClinicalStoreContract)
    assert data == {
        "reminder": {
            "uid": "0ca10000000000000000000000000002",
            "next_date": "2026-09-15",
            "interval_days": 180,
            "sequence": 0,
            "timestamp": "20260301T080000Z",
        },
        "tests": [
            {
                "uid": "936a7b5aa53229e07e69090a7bcce2bc",
                "exam_key": data["tests"][0]["exam_key"],
                "start": "2027-01-31",
                "every": 1,
                "unit": "years",
                "anchor_day": None,
                "source": "document",
                "cancelled": False,
                "sequence": 0,
                "timestamp": "20260301T080000Z",
            },
            {
                "uid": "be0a93afa2e87902c2de0dadab728fb9",
                "exam_key": "ferritin",
                "start": "2026-04-30",
                "every": 3,
                "unit": "months",
                "anchor_day": 31,
                "source": "document",
                "cancelled": False,
                "sequence": 0,
                "timestamp": "20260301T080000Z",
            },
        ],
        "dates": [],
    }
    assert data["tests"][0]["exam_key"] not in {None, "ferritin"}
    # Data and file agree, and reading the data first changed nothing.
    assert store.calendar() == GOLDEN
    # A cancelled entry no longer knows its exam.
    store.update_document(store.synthetic_document, "other", "2026-01-31")
    after = store.calendar_events()
    assert [test["cancelled"] for test in after["tests"]] == [True, True]
    assert [test["exam_key"] for test in after["tests"]] == [None, None]
    assert [test["sequence"] for test in after["tests"]] == [1, 1]


def test_calendar_events_is_in_the_contract_on_both_backends():
    from api.localdb.clinical_store import ClinicalStore as PostgresClinicalStore

    assert hasattr(ClinicalStoreContract, "calendar_events")
    for store in (ClinicalStore, PostgresClinicalStore):
        assert list(inspect.signature(store.calendar_events).parameters) == ["self"]


# --------------------------------------------------------------------------- C-1, C-3


@pytest.mark.parametrize("level", feed.PRIVACY_LEVELS)
def test_test_reminder_description_is_today_text_at_every_level(home, planning, clock, level):
    store = clinical_store(home)
    items = {item["exam_key"]: item for item in store.status()["followup"] if item["exam_key"]}
    store.update_followup(items["ferritin"]["id"], override={"every": 2, "unit": "months"})
    today_text = {event["DESCRIPTION"] for event in events(store.calendar())}
    assert len(today_text) == 2  # "you set" and "taken from a saved test request"
    stores = Stores(planning, clock, clinical=store)
    stores.privacy(level)
    tests = by_kind(stores.build(), "test")
    assert {event["DESCRIPTION"] for event in tests} == today_text
    assert set(feed.TEST_DESCRIPTIONS.values()) == today_text


@pytest.mark.parametrize(
    ("level", "test_title", "appointment_title"),
    [
        ("minimal", "Health reminder", "Health reminder"),
        ("standard", "Test checklist reminder", "Appointment reminder"),
        ("detailed", "Test checklist reminder", "Appointment reminder"),
    ],
)
def test_reminder_titles_and_alarms_follow_the_level(
    home, planning, clock, level, test_title, appointment_title
):
    store = clinical_store(home)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 28})
    stores = Stores(planning, clock, clinical=store)
    stores.privacy(level)
    text = stores.build()
    tests, (appointment,) = by_kind(text, "test"), by_kind(text, "appointment")
    assert len(tests) == 2
    for event in tests:
        assert event["SUMMARY"] == event["VALARM"]["DESCRIPTION"] == test_title
        assert event["VALARM"]["TRIGGER"] == "-P1D"
        assert event["RRULE"].startswith("FREQ=")
    assert appointment["SUMMARY"] == appointment["VALARM"]["DESCRIPTION"] == appointment_title
    assert appointment["DESCRIPTION"] == feed.OPEN_APP
    assert appointment["RRULE"] == "FREQ=DAILY;INTERVAL=28"
    assert appointment["DTSTART;VALUE=DATE"] == "20270115"
    if level == "minimal":
        assert "Test checklist" not in text and "Appointment" not in text


# --------------------------------------------------------------------------- kinds and levels


def full_stores(home, planning, clock, level):
    store = clinical_store(home)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": None})
    plan = accepted_plan(
        planning,
        plan_fields(
            WEEK,
            [
                meal(TODAY, "lunch", "12:30", items=[item("Example grain dish", 150)]),
                meal(TODAY, "dinner", "18:45", label="Late plate", items=[item(grams=80)]),
            ],
        ),
    )
    profile = FakeProfile(week_plan(sat=REST, sun={**week_plan()["sun"], "start_time": None}))
    sync = FakeSync([workout(NOW - timedelta(days=2), 52, "Outdoor Cycling")])
    stores = Stores(planning, clock, clinical=store, profile=profile, sync=sync)
    stores.privacy(level)
    return stores, plan


@pytest.mark.parametrize("level", feed.PRIVACY_LEVELS)
def test_every_kind_has_its_titles_times_and_fixed_properties(home, planning, clock, level):
    stores, plan = full_stores(home, planning, clock, level)
    text = stores.build()
    lunch = by_uid(text)[meal_uid(plan["plan_id"], TODAY, "lunch")]
    dinner = by_uid(text)[meal_uid(plan["plan_id"], TODAY, "dinner")]
    friday = by_uid(text)[training_uid(TODAY)]
    sunday = by_uid(text)[training_uid(date(2026, 12, 13))]
    (recorded,) = by_kind(text, "workout")
    assert (lunch["DTSTART"], lunch["DTEND"]) == ("20261211T123000Z", "20261211T130000Z")
    assert (friday["DTSTART"], friday["DTEND"]) == ("20261211T073000Z", "20261211T081500Z")
    assert sunday["DTSTART;VALUE=DATE"] == "20261213" and "DTEND" not in sunday
    assert training_uid(date(2026, 12, 12)) not in by_uid(text)  # a rest day
    assert (recorded["DTSTART"], recorded["DTEND"]) == ("20261209T090000Z", "20261209T095200Z")
    expected = {
        "minimal": ("Meal", "Meal", "Training session", "Workout"),
        "standard": (
            "Midday meal",
            "Late plate",
            "Run · 45 min (planned)",
            "Outdoor Cycling (recorded)",
        ),
        "detailed": (
            "Midday meal",
            "Late plate",
            "Run · 45 min (planned)",
            "Outdoor Cycling (recorded) · 52 min",
        ),
    }[level]
    assert (lunch["SUMMARY"], dinner["SUMMARY"], friday["SUMMARY"], recorded["SUMMARY"]) == expected
    if level == "detailed":
        assert lunch["DESCRIPTION"] == (
            "Example grain dish\\, 150 g\\nOpen Personal Health for the details."
        )
    else:
        assert lunch["DESCRIPTION"] == feed.OPEN_APP
    for event in events(text):
        assert event["CLASS"] == "PRIVATE" and event["TRANSP"] == "TRANSPARENT"
        kind = event["UID"].split("-")[1]
        assert ("VALARM" in event) == (kind in {"test", "appointment"})
        assert event["UID"].endswith("@personal-health")
    assert text.startswith(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Personal Health//Health Calendar//EN\r\n"
    )
    assert text.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))


@pytest.mark.parametrize("level", feed.PRIVACY_LEVELS)
def test_nothing_from_medicines_journal_values_or_documents_reaches_the_feed(
    home, planning, clock, level
):
    stores, _ = full_stores(home, planning, clock, level)
    text = stores.build()
    for banned in (
        CANARY_AMOUNT,
        "kcal",
        "ferritin",
        "Ferritin",
        "TSH",
        "Synthetic request",
        "LOCATION",
        "ATTENDEE",
        "URL",
        "ORGANIZER",
        "ATTACH",
        "dose",
        "Dose",
        "supplement",
        "medicine",
        "heart",
    ):
        assert banned not in text, banned
    for line in text.replace("\r\n ", "").split("\r\n")[:-1]:
        assert line.split(":", 1)[0] in ALLOWED_NAMES, line


def test_the_feed_module_never_reads_medicines_or_journal():
    """C-2: no medicine, supplement, dose or journal store or module is used by the feed."""
    tree = ast.parse(Path(feed.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {name for name in imported if "medicine" in name or "journal" in name}
    parameters = inspect.signature(feed.create_calendar_router).parameters
    assert set(parameters) == {
        "clinical_store",
        "planning_store",
        "profile_store",
        "sync_store",
        "root_key",
        "clock",
    }


# --------------------------------------------------------------------------- M7 injection


INJECT_LABEL = "Lunch; a,b\\c\r\nEND:VEVENT"
INJECT_FOOD = "Example food\r\nEND:VEVENT\r\nBEGIN:VEVENT;X=1,2\\"
INJECT_WORKOUT = "Example ride\r\nBEGIN:VEVENT;X=1,2"
INJECT_SNAPSHOTS = {
    "minimal": {
        "meal": ("SUMMARY:Meal", "DESCRIPTION:Open Personal Health for the details."),
        "workout": ("SUMMARY:Workout", "DESCRIPTION:Open Personal Health for the details."),
    },
    "standard": {
        "meal": (
            "SUMMARY:Lunch\\; a\\,b\\\\c END:VEVENT",
            "DESCRIPTION:Open Personal Health for the details.",
        ),
        "workout": (
            "SUMMARY:Example ride BEGIN:VEVENT\\;X=1\\,2 (recorded)",
            "DESCRIPTION:Open Personal Health for the details.",
        ),
    },
    "detailed": {
        "meal": (
            "SUMMARY:Lunch\\; a\\,b\\\\c END:VEVENT",
            (
                "DESCRIPTION:Example food END:VEVENT BEGIN:VEVENT\\;X=1\\,2\\\\\\, 120 g\\n"
                "Open Personal Health for the details."
            ),
        ),
        "workout": (
            "SUMMARY:Example ride BEGIN:VEVENT\\;X=1\\,2 (recorded) · 40 min",
            "DESCRIPTION:Open Personal Health for the details.",
        ),
    },
}


def injected(level: str) -> str:
    plan = {
        "plan_id": "c" * 32,
        "version": 1,
        "state": "accepted",
        "week_start": WEEK.isoformat(),
        "meals": [meal(TODAY, "lunch", "12:30", label=INJECT_LABEL, items=[item(INJECT_FOOD)])],
    }
    collected = feed.collect_feed(
        clinical={"reminder": None, "tests": []},
        nutrition_profile={"calendar_privacy": level, "meal_schedule_labels": {}},
        plans=[plan],
        training_profile=None,
        plan_revisions=None,
        workouts=[workout(NOW - timedelta(hours=5), 40, INJECT_WORKOUT)],
        stored=[],
        uid_key=UID_KEY,
        now=NOW,
        zone=UTC_ZONE,
    )
    stamped = [
        {**row, "sequence": 0, "stamped_at": NOW.isoformat()} for row in collected.stamp_rows
    ]
    return feed.render_feed(collected, stamped, NOW, UTC_ZONE)


@pytest.mark.parametrize("level", feed.PRIVACY_LEVELS)
def test_injection_fixtures_render_as_escaped_text(level):
    text = injected(level)
    unfolded = text.replace("\r\n ", "").split("\r\n")
    assert unfolded.count("BEGIN:VEVENT") == unfolded.count("END:VEVENT") == 2
    assert unfolded.count("BEGIN:VCALENDAR") == unfolded.count("END:VCALENDAR") == 1
    for line in unfolded[:-1]:
        assert line.split(":", 1)[0] in ALLOWED_NAMES, line
    blocks = text.replace("\r\n ", "").split("BEGIN:VEVENT\r\n")[1:]
    meal_block = next(block for block in blocks if "UID:ph-meal-" in block)
    workout_block = next(block for block in blocks if "UID:ph-workout-" in block)
    for block, (summary, description) in (
        (meal_block, INJECT_SNAPSHOTS[level]["meal"]),
        (workout_block, INJECT_SNAPSHOTS[level]["workout"]),
    ):
        lines = block.split("\r\n")
        assert [line for line in lines if line.startswith(("SUMMARY:", "DESCRIPTION:"))] == [
            summary,
            description,
        ]


# --------------------------------------------------------------------------- N-2 and SEQUENCE


def test_needs_review_cancels_future_meals_and_keeps_them_cancelled(planning, clock):
    meals = [
        meal(date(2026, 12, 9), "breakfast", "07:30"),
        meal(TODAY, "breakfast", "07:30"),
        meal(TODAY, "lunch", "12:30"),
        meal(date(2026, 12, 12), "breakfast", "07:30"),
    ]
    plan = accepted_plan(planning, plan_fields(WEEK, meals))
    stores = Stores(planning, clock)
    uids = [meal_uid(plan["plan_id"], date.fromisoformat(m["day"]), m["slot"]) for m in meals]
    first = by_uid(stores.build())
    assert all("STATUS" not in first[uid] for uid in uids)

    def review(profile, plans):
        return [{"plan_id": plan["plan_id"], "version": 1, "review_codes": ["allergen"]}]

    assert planning.recheck_plans(review, TODAY)[0]["review_codes"] == ["allergen"]
    second = by_uid(stores.build())
    # Past meals stay as they were; the future ones are cancelled with a new SEQUENCE.
    assert [second[uid].get("STATUS") for uid in uids] == [None, None, "CANCELLED", "CANCELLED"]
    assert [second[uid]["SEQUENCE"] for uid in uids] == ["0", "0", "1", "1"]
    assert "DESCRIPTION" not in second[uids[2]]
    # Once their time has passed, cancelled meals stay cancelled and unchanged.
    clock.advance(days=1, hours=5)
    third = by_uid(stores.build())
    assert [third[uid].get("STATUS") for uid in uids] == [None, None, "CANCELLED", "CANCELLED"]
    assert [third[uid]["SEQUENCE"] for uid in uids] == ["0", "0", "1", "1"]


def test_a_draft_that_fails_the_recheck_never_reaches_the_calendar(planning, clock):
    """NUT-11 S2: needs_review without accepted_at is a draft that was never accepted."""
    accepted = accepted_plan(planning, plan_fields(WEEK, [meal(TODAY, "lunch", "12:30")]))
    planning.revise_plan(
        accepted["plan_id"], plan_fields(WEEK, [meal(TODAY, "dinner", "18:30")]), 1
    )
    never = planning.create_plan(plan_fields(WEEK, [meal(date(2026, 12, 12), "breakfast")]))
    stores = Stores(planning, clock)

    def review(profile, plans):
        return [
            {"plan_id": accepted["plan_id"], "version": 2, "review_codes": ["allergen"]},
            {"plan_id": never["plan_id"], "version": 1, "review_codes": ["allergen"]},
        ]

    planning.recheck_plans(review, TODAY)
    assert planning.plan(never["plan_id"], 1)["state"] == "needs_review"
    assert planning.plan(never["plan_id"], 1)["accepted_at"] is None
    text = stores.build()
    meals = by_kind(text, "meal")
    # The accepted version 1 is still shown as it was; neither failed draft appears.
    assert [event["UID"] for event in meals] == [meal_uid(accepted["plan_id"], TODAY, "lunch")]
    assert "STATUS" not in meals[0]
    assert meal_uid(accepted["plan_id"], TODAY, "dinner") not in by_uid(text)


def test_an_accepted_plan_keeps_accepted_at_when_it_moves_to_needs_review(planning, clock):
    plan = accepted_plan(planning, plan_fields(WEEK, [meal(TODAY, "lunch", "12:30")]))
    stamp = plan["accepted_at"]
    assert stamp

    def review(profile, plans):
        return [{"plan_id": plan["plan_id"], "version": 1, "review_codes": ["allergen"]}]

    planning.recheck_plans(review, TODAY)
    moved = planning.plan(plan["plan_id"], 1)
    assert (moved["state"], moved["accepted_at"]) == ("needs_review", stamp)


@pytest.mark.parametrize(
    ("slot", "title"),
    [
        ("breakfast", "Breakfast"),
        ("snack_1", "Snack 1"),
        ("lunch", "Lunch"),
        ("snack_2", "Snack 2"),
        ("dinner", "Dinner"),
        ("snack_3", "Snack 3"),
    ],
)
def test_default_slot_titles_are_the_page_slot_names(planning, clock, slot, title):
    """NUT-11 N4: the same names as nutrition_ui.js `slotNames`."""
    plan = accepted_plan(planning, plan_fields(WEEK, [meal(TODAY, slot, "12:30")]))
    stores = Stores(planning, clock)
    stored = planning.profile()
    planning.save_profile(
        {**nutrition_profile("standard"), "meal_schedule_labels": {}},
        stored["revision"] if stored else 0,
        no_review,
        TODAY,
    )
    assert by_uid(stores.build())[meal_uid(plan["plan_id"], TODAY, slot)]["SUMMARY"] == title


def test_default_slot_titles_match_the_page_source():
    source = (CHECKOUT / "src" / "api" / "nutrition_ui.js").read_text(encoding="utf-8")
    for slot, title in feed.SLOT_TITLES.items():
        assert f'{slot}: "{title}"' in source, slot


def legacy_clinical(*tests):
    return {"reminder": None, "tests": list(tests)}


def legacy_test(uid, timestamp="20261201T000000Z"):
    return {
        "uid": uid,
        "exam_key": "synthetic_exam",
        "start": "2027-02-01",
        "every": 6,
        "unit": "months",
        "anchor_day": None,
        "source": "owner",
        "cancelled": False,
        "sequence": 0,
        "timestamp": timestamp,
    }


def legacy_feed(clinical) -> tuple[feed.CollectedFeed, str]:
    collected = feed.collect_feed(
        clinical=clinical,
        nutrition_profile={"calendar_privacy": "minimal", "meal_schedule_labels": {}},
        plans=[],
        training_profile=None,
        plan_revisions=None,
        workouts=[workout(NOW - timedelta(hours=5))],
        stored=[],
        uid_key=UID_KEY,
        now=NOW,
        zone=UTC_ZONE,
    )
    stamped = [
        {**row, "sequence": 0, "stamped_at": NOW.isoformat()} for row in collected.stamp_rows
    ]
    return collected, feed.render_feed(collected, stamped, NOW, UTC_ZONE)


@pytest.mark.parametrize(
    "bad",
    [
        legacy_test("3" * 32, "20261201T000000Z\r\nX-INJECTED:1"),
        legacy_test("3" * 32, "2026-12-01T00:00:00Z"),
        legacy_test("3" * 32, "20261201T000000"),
        legacy_test("3" * 32, 20261201),
        legacy_test("3" * 31 + "G"),
        legacy_test("3" * 32 + "\n"),
        legacy_test("3" * 32 + "@personal-health"),
        legacy_test("3" * 33),
    ],
)
def test_a_malformed_legacy_uid_or_timestamp_is_skipped_and_the_feed_stays_intact(bad):
    """NUT-11 L-6: legacy UID and DTSTAMP text from the clinical store are checked first."""
    good = legacy_test("2" * 32)
    # The same entry in a valid form: its own test reminder stays; only the legacy
    # cancellation of the malformed entry is left out.
    _, reference = legacy_feed(legacy_clinical(good, legacy_test("3" * 32)))
    collected, text = legacy_feed(legacy_clinical(good, bad))
    expected = by_uid(reference)
    del expected["3" * 32 + "@personal-health"]
    assert by_uid(text) == expected
    assert [event.uid for event in collected.events if event.legacy] == [
        "2" * 32 + "@personal-health"
    ]
    assert "X-INJECTED" not in text and "3" * 31 not in text
    assert {event["UID"] for event in by_kind(text, "workout")}  # the rest is still there
    assert by_uid(text)["2" * 32 + "@personal-health"]["DTSTAMP"] == "20261211T090000Z"


def test_render_never_writes_an_unchecked_legacy_event():
    collected, expected = legacy_feed(legacy_clinical(legacy_test("2" * 32)))
    (legacy,) = [event for event in collected.events if event.legacy]
    for changed in (
        dataclasses.replace(legacy, dtstamp="20261201T000000Z\r\nX-INJECTED:1"),
        dataclasses.replace(legacy, uid="ph-other\r\nX-INJECTED:1@personal-health"),
    ):
        events = tuple(changed if event is legacy else event for event in collected.events)
        text = feed.render_feed(
            dataclasses.replace(collected, events=events),
            [
                {**row, "sequence": 0, "stamped_at": NOW.isoformat()}
                for row in collected.stamp_rows
            ],
            NOW,
            UTC_ZONE,
        )
        assert "X-INJECTED" not in text
        assert changed.uid not in by_uid(text) and legacy.uid not in by_uid(text)
        assert by_uid(text).keys() == by_uid(expected).keys() - {legacy.uid}


def test_sequence_and_dtstamp_change_only_when_the_content_changes(planning, clock):
    plan = accepted_plan(planning, plan_fields(WEEK, [meal(TODAY, "lunch", "12:30")]))
    stores = Stores(planning, clock)
    uid = meal_uid(plan["plan_id"], TODAY, "lunch")
    first = stores.build()
    assert by_uid(first)[uid]["SEQUENCE"] == "0"
    assert by_uid(first)[uid]["DTSTAMP"] == "20261211T090000Z"
    clock.advance(minutes=10)
    assert stores.build() == first  # nothing changed: same bytes
    planning.revise_plan(plan["plan_id"], plan_fields(WEEK, [meal(TODAY, "lunch", "13:00")]), 1)
    planning.accept_plan(plan["plan_id"], 2, False)
    second = by_uid(stores.build())[uid]
    assert (second["SEQUENCE"], second["DTSTART"]) == ("1", "20261211T130000Z")
    assert second["DTSTAMP"] == "20261211T091000Z"
    clock.advance(minutes=10)
    stores.privacy("standard")  # a privacy change re-renders every title
    assert by_uid(stores.build())[uid]["SEQUENCE"] == "2"
    assert by_uid(stores.build())[uid]["SEQUENCE"] == "2"


def test_superseded_and_removed_meals_are_cancelled_then_pruned(planning, clock):
    old = accepted_plan(
        planning, plan_fields(WEEK, [meal(TODAY, "lunch", "12:30"), meal(TODAY, "dinner")])
    )
    stores = Stores(planning, clock)
    stores.build()
    # A revision without dinner: the dinner event is cancelled, lunch is kept.
    planning.revise_plan(old["plan_id"], plan_fields(WEEK, [meal(TODAY, "lunch", "12:30")]), 1)
    planning.accept_plan(old["plan_id"], 2, False)
    events_now = by_uid(stores.build())
    dinner = meal_uid(old["plan_id"], TODAY, "dinner")
    assert events_now[dinner]["STATUS"] == "CANCELLED"
    assert events_now[dinner]["DTSTART;VALUE=DATE"] == "20261211"
    assert events_now[dinner]["SEQUENCE"] == "1"
    # Another lineage accepted for the week supersedes the old one: its lunch is cancelled.
    new = accepted_plan(planning, plan_fields(WEEK, [meal(TODAY, "lunch", "12:45")]))
    events_now = by_uid(stores.build())
    assert events_now[meal_uid(old["plan_id"], TODAY, "lunch")]["STATUS"] == "CANCELLED"
    assert "STATUS" not in events_now[meal_uid(new["plan_id"], TODAY, "lunch")]
    entries = {entry["uid"]: entry for entry in planning.calendar_entries()}
    assert entries[dinner]["cancel_until"] == "2027-02-09"
    # Out of the window, the cancellation is no longer sent; after 60 days it is pruned.
    clock.advance(days=10)
    assert dinner not in by_uid(stores.build())
    assert dinner in {entry["uid"] for entry in planning.calendar_entries()}
    clock.advance(days=51)
    stores.build()
    assert dinner not in {entry["uid"] for entry in planning.calendar_entries()}


def test_a_removed_session_is_cancelled_and_one_leaving_the_window_is_not(planning, clock):
    before = week_plan()
    after = week_plan(sat=REST)
    revisions = [
        {"saved_at": "2026-11-01T00:00:00+00:00", "plan": before, "seeded": False},
    ]
    profile = FakeProfile(before, revisions)
    stores = Stores(planning, clock, profile=profile)
    first = by_uid(stores.build())
    saturday, last_saturday = date(2026, 12, 12), date(2026, 12, 5)
    oldest = TODAY - timedelta(days=7)
    assert training_uid(saturday) in first and training_uid(last_saturday) in first
    profile.plan = after
    profile.revisions = [*revisions, {"saved_at": NOW.isoformat(), "plan": after, "seeded": False}]
    clock.advance(minutes=5)
    second = by_uid(stores.build())
    assert second[training_uid(saturday)]["STATUS"] == "CANCELLED"
    assert second[training_uid(date(2026, 12, 19))]["STATUS"] == "CANCELLED"
    # A past Saturday follows the plan of its day, so it stays. Revisions keep no start time
    # and its weekday's session changed, so it becomes all-day (a recorded limit).
    assert "STATUS" not in second[training_uid(last_saturday)]
    assert second[training_uid(last_saturday)]["DTSTART;VALUE=DATE"] == "20261205"
    # A past Friday whose session is unchanged keeps its time and its SEQUENCE.
    assert second[training_uid(date(2026, 12, 4))]["DTSTART"] == "20261204T073000Z"
    assert second[training_uid(date(2026, 12, 4))]["SEQUENCE"] == "0"
    clock.advance(days=1)
    third = by_uid(stores.build())
    assert training_uid(oldest) not in third  # left the window: not cancelled, just not sent
    assert training_uid(oldest) in {entry["uid"] for entry in planning.calendar_entries()}


def test_past_sessions_follow_the_revision_of_their_day(planning, clock):
    old = week_plan(kind="walk", minutes=30)
    new = week_plan(kind="run", minutes=45, start_time="18:00")
    revisions = [
        {"saved_at": "2026-11-01T00:00:00+00:00", "plan": old, "seeded": False},
        {"saved_at": "2026-12-09T12:00:00+00:00", "plan": new, "seeded": False},
    ]
    stores = Stores(planning, clock, profile=FakeProfile(new, revisions))
    stores.privacy("standard")
    found = by_uid(stores.build())
    # Up to 8 December the walk plan applied (all-day: revisions keep no start time).
    december_8 = found[training_uid(date(2026, 12, 8))]
    assert december_8["SUMMARY"] == "Walk · 30 min (planned)"
    assert december_8["DTSTART;VALUE=DATE"] == "20261208"
    # The change on 9 December applies to that day and every later one.
    assert found[training_uid(date(2026, 12, 9))]["DTSTART"] == "20261209T180000Z"
    assert found[training_uid(TODAY)]["SUMMARY"] == "Run · 45 min (planned)"
    # Unreadable revisions: past days follow the current plan instead of failing.
    stores.profile.revisions = UnreadablePlanRevision()
    clock.advance(minutes=1)
    assert by_uid(stores.build())[training_uid(date(2026, 12, 8))]["SUMMARY"] == (
        "Run · 45 min (planned)"
    )

    def live_days(revisions):
        collected = feed.collect_feed(
            clinical={"reminder": None, "tests": []},
            nutrition_profile=None,
            plans=[],
            training_profile={"training_plan": new},
            plan_revisions=revisions,
            workouts=[],
            stored=[],
            uid_key=UID_KEY,
            now=NOW,
            zone=UTC_ZONE,
        )
        return {event.uid for event in collected.events if event.kind == "training"}

    # Before the first revision there was no plan, unless that revision was seeded.
    assert training_uid(date(2026, 12, 8)) not in live_days([{**revisions[1], "seeded": False}])
    assert training_uid(date(2026, 12, 8)) in live_days([{**revisions[1], "seeded": True}])
    assert training_uid(date(2026, 12, 9)) in live_days([{**revisions[1], "seeded": False}])


# --------------------------------------------------------------------------- legacy UIDs


def test_legacy_test_uids_are_cancelled_for_60_days_after_the_switch(home, planning, clock):
    store = clinical_store(home)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 28})
    legacy = store.calendar_events()
    stores = Stores(planning, clock, clinical=store)
    found = by_uid(stores.build())
    legacy_uids = [test["uid"] + "@personal-health" for test in legacy["tests"]]
    legacy_uids.append(legacy["reminder"]["uid"] + "@personal-health")
    for uid in legacy_uids:
        assert found[uid]["STATUS"] == "CANCELLED"
        assert found[uid]["SEQUENCE"] == "1"
        assert found[uid]["SUMMARY"] == "Health reminder"
        assert "VALARM" not in found[uid] and "RRULE" not in found[uid]
    new_tests = by_kind(stores.build(), "test")
    assert {event["UID"] for event in new_tests} == {
        feed.event_uid(UID_KEY, "test", test["exam_key"]) for test in legacy["tests"]
    }
    assert all("STATUS" not in event for event in new_tests)
    # The existing download is untouched by the feed.
    assert {event["UID"] for event in events(store.calendar())} == set(legacy_uids)
    clock.advance(days=59)
    assert set(legacy_uids) <= set(by_uid(stores.build()))
    clock.advance(days=1)
    assert not set(legacy_uids) & set(by_uid(stores.build()))
    assert feed.SWITCH_UID not in by_uid(stores.build())


def test_a_removed_reminder_is_cancelled_then_rests_and_keeps_its_sequence(planning, clock):
    clinical = FakeClinical(
        {
            "reminder": {
                "uid": "1" * 32,
                "next_date": "2027-01-15",
                "interval_days": None,
                "sequence": 0,
                "timestamp": "20261201T000000Z",
            },
            "tests": [],
        }
    )
    stores = Stores(planning, clock, clinical=clinical)
    uid = feed.event_uid(UID_KEY, "appointment", "appointment")
    assert by_uid(stores.build())[uid]["SEQUENCE"] == "0"
    clinical.data["reminder"] = None
    cancelled = by_uid(stores.build())[uid]
    assert (cancelled["STATUS"], cancelled["SEQUENCE"]) == ("CANCELLED", "1")
    assert cancelled["DTSTART;VALUE=DATE"] == "20261211"
    clock.advance(days=61)
    assert uid not in by_uid(stores.build())
    entries = {entry["uid"]: entry for entry in planning.calendar_entries()}
    assert entries[uid]["state_sha256"] == feed.DORMANT_STATE
    clock.advance(days=200)
    stores.build()
    assert uid in {entry["uid"] for entry in planning.calendar_entries()}  # never pruned
    clinical.data["reminder"] = {
        "uid": "2" * 32,
        "next_date": "2027-12-01",
        "interval_days": None,
        "sequence": 0,
        "timestamp": "20270801T000000Z",
    }
    back = by_uid(stores.build())[uid]
    assert "STATUS" not in back and int(back["SEQUENCE"]) > 2


# --------------------------------------------------------------------------- typed dates (EXAMS-10)

TYPED_TEXT = (
    "Date you set. When to test is your clinician's decision. Open Personal Health for the details."
)


def exam_uid(exam_key: str) -> str:
    return feed.event_uid(UID_KEY, "test", exam_key)


def typed(exam_key="synthetic_exam", day="2027-03-01"):
    return {"exam_key": exam_key, "date": day}


@pytest.mark.parametrize(
    ("level", "title"),
    [
        ("minimal", "Health reminder"),
        ("standard", "Test checklist reminder"),
        ("detailed", "Test checklist reminder"),
    ],
)
def test_a_typed_date_is_one_all_day_event_with_the_c1_text(planning, clock, level, title):
    """PANEL_EXAM_PLANNING.md 7: all-day, no RRULE, VALARM -1 day, the exam's test UID."""
    clinical = FakeClinical({"reminder": None, "tests": [], "dates": [typed()]})
    stores = Stores(planning, clock, clinical=clinical)
    stores.privacy(level)
    text = stores.build()
    (event,) = by_kind(text, "test")
    assert event["UID"] == exam_uid("synthetic_exam")
    assert event["DTSTART;VALUE=DATE"] == "20270301"
    assert "RRULE" not in event and "DTEND" not in event and "STATUS" not in event
    assert event["DESCRIPTION"] == feed.TYPED_DATE_DESCRIPTION == TYPED_TEXT
    assert event["SUMMARY"] == event["VALARM"]["DESCRIPTION"] == title
    assert event["VALARM"]["TRIGGER"] == "-P1D"
    assert (event["CLASS"], event["TRANSP"], event["SEQUENCE"]) == ("PRIVATE", "TRANSPARENT", "0")
    # Neutral wording: never "due", "recommended", the exam's name or a publication (C-2).
    lowered = text.lower()
    for word in ("due", "recommend", "overdue", "should", "publication", "synthetic_exam"):
        assert word not in lowered
    # The checklist's own C-1 texts are unchanged.
    assert TYPED_TEXT not in feed.TEST_DESCRIPTIONS.values()


def test_the_uid_is_kept_across_modes_and_sequence_counts_every_change(planning, clock):
    interval = {**legacy_test("2" * 32), "source": "owner"}
    clinical = FakeClinical({"reminder": None, "tests": [interval], "dates": []})
    stores = Stores(planning, clock, clinical=clinical)
    uid = exam_uid("synthetic_exam")

    def current():
        return by_uid(stores.build())[uid]

    first = current()
    assert first["RRULE"].startswith("FREQ=MONTHLY") and first["SEQUENCE"] == "0"
    # Interval to typed date: the store cancels the legacy entry and lists the date instead.
    clinical.data["tests"] = [{**interval, "cancelled": True, "exam_key": None, "sequence": 1}]
    clinical.data["dates"] = [typed()]
    dated = current()
    assert (dated["SEQUENCE"], dated["DESCRIPTION"]) == ("1", TYPED_TEXT)
    assert "RRULE" not in dated and "STATUS" not in dated
    assert current()["SEQUENCE"] == "1"  # unchanged content, unchanged SEQUENCE
    # A new date updates the same event.
    clinical.data["dates"] = [typed(day="2027-04-01")]
    moved = current()
    assert (moved["SEQUENCE"], moved["DTSTART;VALUE=DATE"]) == ("2", "20270401")
    # Mode none, a removed plan or a used date: no entry, so the event is cancelled.
    clinical.data["dates"] = []
    cancelled = current()
    assert (cancelled["STATUS"], cancelled["SEQUENCE"]) == ("CANCELLED", "3")
    assert "VALARM" not in cancelled and "DESCRIPTION" not in cancelled
    # Back to an interval: the same UID again, never a new one.
    clinical.data["tests"] = [interval]
    back = current()
    assert "STATUS" not in back and back["SEQUENCE"] == "4" and "RRULE" in back
    assert [event["UID"] for event in by_kind(stores.build(), "test")] == [uid]


@pytest.mark.parametrize(
    "dates",
    [
        None,
        "2027-03-01",
        [None, "x", 3],
        [{"exam_key": None, "date": "2027-03-01"}],
        [{"exam_key": "", "date": "2027-03-01"}],
        [{"exam_key": 7, "date": "2027-03-01"}],
        [typed(day="2027-02-30")],
        [typed(day="20270301")],
        [typed(day="2027-03-01\r\nX-INJECTED:1")],
        [typed(day=None)],
        [{"date": "2027-03-01"}],
    ],
)
def test_a_malformed_typed_date_is_skipped_and_the_feed_stays_intact(dates):
    data = {"reminder": None, "tests": [legacy_test("2" * 32)]}
    _, reference = legacy_feed(data)
    data_with = {**data, "dates": dates} if dates is not None else data  # None: key absent
    _, text = legacy_feed(data_with)
    assert text == reference
    assert "X-INJECTED" not in text


def test_typed_dates_never_duplicate_a_uid():
    data = {
        "reminder": None,
        "tests": [legacy_test("2" * 32)],
        "dates": [typed(), typed("other_exam"), typed("other_exam", "2027-05-01")],
    }
    collected, text = legacy_feed(data)
    found = by_uid(text)
    # The checklist entry for the same exam wins; a repeated exam key shows once, the first.
    assert "RRULE" in found[exam_uid("synthetic_exam")]
    assert found[exam_uid("other_exam")]["DTSTART;VALUE=DATE"] == "20270301"
    uids = [event.uid for event in collected.events]
    assert len(uids) == len(set(uids))
    assert [row["uid"] for row in collected.stamp_rows].count(exam_uid("other_exam")) == 1


class ClinicalClock:
    """One frozen instant for the clinical store (the SQLite store reads `datetime.now`)."""

    def __init__(self, monkeypatch, now=NOW):
        self.current = now
        owner = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return owner.current.astimezone(tz) if tz is not None else owner.current

        monkeypatch.setattr(personal_clinical, "datetime", Frozen)

    def now(self) -> datetime:
        return self.current


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def plan_clinical(request, tmp_path, monkeypatch):
    """A clinical store on either backend with the synthetic request saved (EXAMS-05 store)."""
    home = tmp_path / "clinical"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    clinical_clock = ClinicalClock(monkeypatch)
    if request.param == "sqlite":
        store = ClinicalStore(home)
    else:
        from api.localdb.clinical_store import ClinicalStore as PostgresClinicalStore

        local = request.getfixturevalue("local_store")
        pool = local.pool().open()
        request.addfinalizer(pool.close)
        store = PostgresClinicalStore(pool, home=home, root_key=STORE_KEY, clock=clinical_clock.now)
    store.capture_document(
        {
            "title": "Synthetic request",
            "filename": "synthetic.pdf",
            "media_type": "application/pdf",
            "category": "request",
            "date": "2026-01-31",
            "_review": review_of(REQUEST),
        },
        PDF,
    )
    return store


def test_exam_plans_reach_the_feed_with_one_uid_per_exam(plan_clinical, planning, clock):
    """End to end over the EXAMS-05 store on both backends: request interval, typed date, owner
    interval, mode none, a date used up by a later sample, and the plan removed."""
    store = plan_clinical
    store.save_entry({"date": "2026-12-01", "name": "Ferritina", "value": "80", "unit": "ng/mL"})
    stores = Stores(planning, clock, clinical=store)
    uid = exam_uid("ferritin")
    set_on = "2026-12-05"
    typed_plan = {"mode": "date", "target_date": "2027-02-15", "set_on": set_on}

    def step(plan=None):
        if plan is not None:
            store.save_exam_plan("ferritin", plan)
        clock.advance(minutes=1)
        return by_uid(stores.build())[uid]

    request_event = step()
    assert request_event["DESCRIPTION"] == feed.TEST_DESCRIPTIONS["document"]
    assert "RRULE" in request_event and request_event["SEQUENCE"] == "0"
    dated = step(typed_plan)
    assert dated["DTSTART;VALUE=DATE"] == "20270215" and "RRULE" not in dated
    assert (dated["DESCRIPTION"], dated["SEQUENCE"]) == (TYPED_TEXT, "1")
    assert dated["VALARM"]["TRIGGER"] == "-P1D"
    owner = step({"mode": "interval", "every": 2, "unit": "months", "interval_source": "owner",
                  "set_on": set_on})  # fmt: skip
    assert owner["DESCRIPTION"] == feed.TEST_DESCRIPTIONS["owner"] and "RRULE" in owner
    assert owner["SEQUENCE"] == "2"
    none = step({"mode": "none", "set_on": set_on})
    assert (none["STATUS"], none["SEQUENCE"]) == ("CANCELLED", "3")
    again = step(typed_plan)
    assert "STATUS" not in again and again["SEQUENCE"] == "4"
    # reminder.ics cannot hold a one-off date: it is left out there (section 7).
    assert "20270215" not in (store.calendar() or "") and "Date you set" not in (
        store.calendar() or ""
    )
    # A sample after the day the date was typed uses it up: the event is cancelled.
    store.save_entry({"date": "2026-12-08", "name": "Ferritina", "value": "82", "unit": "ng/mL"})
    used = step()
    assert (used["STATUS"], used["SEQUENCE"]) == ("CANCELLED", "5")
    # Removing the plan brings back the request's interval under the same UID.
    assert store.delete_exam_plan("ferritin") is True
    restored = step()
    assert "STATUS" not in restored and "RRULE" in restored and restored["SEQUENCE"] == "6"
    assert restored["DESCRIPTION"] == feed.TEST_DESCRIPTIONS["document"]
    assert len([event for event in by_kind(stores.build(), "test") if event["UID"] == uid]) == 1


# --------------------------------------------------------------------------- windows and times


def test_windows_for_meals_sessions_and_workouts(planning, clock):
    meals = [meal(WEEK + timedelta(days=offset)) for offset in range(7)]
    early = accepted_plan(planning, plan_fields(date(2026, 11, 30), [meal(date(2026, 12, 3))]))
    late = accepted_plan(planning, plan_fields(date(2027, 1, 4), [meal(date(2027, 1, 8))]))
    accepted_plan(planning, plan_fields(WEEK, meals))
    sync = FakeSync(
        [
            workout(NOW - timedelta(days=29, hours=23)),
            workout(NOW - timedelta(days=30, minutes=1), name="Walking"),
        ]
    )
    stores = Stores(planning, clock, profile=FakeProfile(week_plan()), sync=sync)
    text = stores.build()
    starts = sorted(
        event.get("DTSTART", event.get("DTSTART;VALUE=DATE"))[:8]
        for event in by_kind(text, "training")
    )
    assert starts[0] == "20261204" and starts[-1] == "20270108" and len(starts) == 36
    found = by_uid(text)
    assert meal_uid(early["plan_id"], date(2026, 12, 3), "breakfast") not in found  # 8 days ago
    assert meal_uid(late["plan_id"], date(2027, 1, 8), "breakfast") in found  # 28 days ahead
    assert len(by_kind(text, "workout")) == 1
    assert sync.calls == 1


@pytest.mark.parametrize(
    ("now", "day", "clock_time", "expected"),
    [
        (datetime(2027, 3, 25, 9, tzinfo=UTC), date(2027, 3, 27), "07:30", "20270327T073000Z"),
        (datetime(2027, 3, 25, 9, tzinfo=UTC), date(2027, 3, 29), "07:30", "20270329T063000Z"),
        (datetime(2026, 10, 22, 9, tzinfo=UTC), date(2026, 10, 24), "07:30", "20261024T063000Z"),
        (datetime(2026, 10, 22, 9, tzinfo=UTC), date(2026, 10, 26), "07:30", "20261026T073000Z"),
        # A time the spring change skips reads with the offset before the change.
        (datetime(2027, 3, 25, 9, tzinfo=UTC), date(2027, 3, 28), "01:30", "20270328T013000Z"),
        # The autumn change repeats 01:30; the first one is used.
        (datetime(2026, 10, 22, 9, tzinfo=UTC), date(2026, 10, 25), "01:30", "20261025T003000Z"),
    ],
)
def test_timed_events_are_utc_on_each_side_of_a_daylight_saving_change(
    planning, now, day, clock_time, expected
):
    clock = Clock(now)
    planning._now = clock
    stores = Stores(
        planning, clock, profile=FakeProfile(week_plan(start_time=clock_time)), zone=LONDON
    )
    event = by_uid(stores.build())[training_uid(day)]
    assert event["DTSTART"] == expected
    end = datetime.strptime(expected, "%Y%m%dT%H%M%SZ") + timedelta(minutes=45)
    assert event["DTEND"] == end.strftime("%Y%m%dT%H%M%SZ")
    assert event["DTSTAMP"].endswith("Z")


def test_the_event_and_size_limits_keep_reminders_first(monkeypatch):
    workouts = [workout(NOW - timedelta(minutes=20 * index + 1), 10) for index in range(2100)]
    clinical = {
        "reminder": {
            "uid": "1" * 32,
            "next_date": "2027-01-15",
            "interval_days": 28,
            "sequence": 3,
            "timestamp": "20261201T000000Z",
        },
        "tests": [],
    }

    def collect():
        return feed.collect_feed(
            clinical=clinical,
            nutrition_profile=None,
            plans=[],
            training_profile=None,
            plan_revisions=None,
            workouts=workouts,
            stored=[],
            uid_key=UID_KEY,
            now=NOW,
            zone=UTC_ZONE,
        )

    def render(collected):
        stamped = [
            {**row, "sequence": 0, "stamped_at": NOW.isoformat()} for row in collected.stamp_rows
        ]
        return feed.render_feed(collected, stamped, NOW, UTC_ZONE)

    collected = collect()
    assert len(collected.events) == feed.MAX_EVENTS and collected.truncated
    kinds = [event.kind for event in collected.events]
    assert kinds.count("appointment") == 2  # the new UID and the legacy cancellation
    text = render(collected)
    assert text.count("BEGIN:VEVENT") == feed.MAX_EVENTS
    assert len(text.encode()) <= feed.MAX_BYTES
    # The newest workouts are kept, the oldest dropped.
    kept = {event.uid for event in collected.events}
    newest = feed.event_uid(
        UID_KEY,
        "workout",
        "apple" + feed._utc(NOW - timedelta(minutes=1)) + feed._utc(NOW + timedelta(minutes=9)),
    )
    assert newest in kept
    monkeypatch.setattr(feed, "MAX_BYTES", 20_000)
    small = collect()
    assert small.truncated and len(render(small).encode()) <= 20_000
    assert "appointment" in {event.kind for event in small.events}


def test_workouts_are_paged_until_the_window_ends(planning, clock):
    sync = FakeSync([workout(NOW - timedelta(hours=3 * index + 1)) for index in range(450)])
    stores = Stores(planning, clock, sync=sync)
    assert len(by_kind(stores.build(), "workout")) == 240  # 30 days of 3-hour spacing
    assert sync.calls == 3


# --------------------------------------------------------------------------- router


def app_for(planning, clock, **stores):
    app = FastAPI()
    app.include_router(
        feed.create_calendar_router(
            clinical_store=stores.get("clinical", FakeClinical()),
            planning_store=planning,
            profile_store=stores.get("profile", FakeProfile(week_plan())),
            sync_store=stores.get("sync", FakeSync()),
            root_key=ROOT,
            clock=clock,
        )
    )
    return app


def test_the_route_serves_a_no_store_calendar_attachment(planning, clock):
    app = app_for(planning, clock)
    status, headers, body = request(
        app, "GET", feed.FEED_ROUTE, origin=None, query={"timezone": "Europe/London"}
    )
    assert status == 200
    assert headers[b"content-type"].startswith(b"text/calendar")
    assert headers[b"content-disposition"] == b'attachment; filename="health-calendar.ics"'
    assert headers[b"cache-control"] == b"no-store"
    text = body.decode()
    assert text.startswith("BEGIN:VCALENDAR\r\n") and "BEGIN:VEVENT" in text
    # Same-origin browser reads work too.
    assert request(app, "GET", feed.FEED_ROUTE, query={"timezone": "UTC"})[0] == 200


@pytest.mark.parametrize("query", [None, {"timezone": ""}])
def test_the_route_refuses_a_feed_without_a_timezone(planning, clock, query):
    # CR-FIX-1 (L2): never silently UTC. The page always sends the browser's zone.
    status, headers, body = request(
        app_for(planning, clock), "GET", feed.FEED_ROUTE, origin=None, query=query
    )
    assert status == 422 and headers[b"cache-control"] == b"no-store"
    assert json.loads(body) == {
        "detail": "Add ?timezone= with your IANA time zone, for example ?timezone=Europe/London"
    }


@pytest.mark.parametrize(
    "query",
    [
        {"timezone": "Mars/Base"},
        {"timezone": "America"},
        [("timezone", "UTC"), ("timezone", "UTC")],
        {"privacy": "detailed"},
    ],
)
def test_the_route_refuses_a_bad_query(planning, clock, query):
    status, headers, body = request(
        app_for(planning, clock), "GET", feed.FEED_ROUTE, origin=None, query=query
    )
    assert status == 422 and headers[b"cache-control"] == b"no-store"
    assert json.loads(body)["detail"] in {feed._BAD_TIMEZONE, feed._BAD_QUERY}
    assert "Mars" not in body.decode()


@pytest.mark.parametrize(
    "overrides",
    [
        {"peer": "192.0.2.10"},
        {"origin": "https://foreign.example.invalid"},
        {"headers": {"host": "foreign.example.invalid"}},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ],
)
def test_the_route_is_owner_only(planning, clock, overrides):
    status, headers, _ = request(app_for(planning, clock), "GET", feed.FEED_ROUTE, **overrides)
    assert status == 403 and headers[b"cache-control"] == b"no-store"


class Failing:
    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise self.error

        return fail


@pytest.mark.parametrize(
    ("error", "body", "retry"),
    [
        (
            LocalStorageUnavailable(STARTING),
            {"detail": "Local storage unavailable", "storage": "starting"},
            b"5",
        ),
        (
            LocalStorageUnavailable(UNAVAILABLE),
            {"detail": "Local storage unavailable", "storage": "unavailable"},
            None,
        ),
        (sqlite3.OperationalError("synthetic"), {"detail": "Local storage unavailable"}, None),
        (UnreadablePlanning(), {"detail": "Local storage unavailable"}, None),
    ],
)
@pytest.mark.parametrize("failing", ["planning", "clinical", "sync"])
def test_storage_errors_answer_the_503_contract(planning, clock, error, body, retry, failing):
    stores = {"clinical": FakeClinical(), "sync": FakeSync()}
    target = planning
    if failing == "planning":
        target = Failing(error)
    else:
        stores[failing] = Failing(error)
    app = app_for(target, clock, **stores)
    status, headers, raw = request(
        app, "GET", feed.FEED_ROUTE, origin=None, query={"timezone": "Europe/London"}
    )
    assert status == 503 and json.loads(raw) == body
    assert headers[b"cache-control"] == b"no-store"
    assert headers.get(b"retry-after") == retry
    assert b"synthetic" not in raw


def test_state_hash_covers_the_rendered_content():
    event = feed._event("u@x", "meal", NOW, NOW, ("SUMMARY:Meal",))
    assert event.state_sha256 == hashlib.sha256(b"SUMMARY:Meal").hexdigest()


# --------------------------------------------------------------------------- PostgreSQL parity

MIGRATIONS = Path(__file__).resolve().parents[2] / "src" / "api" / "localdb" / "migrations"


@pytest.fixture(scope="module")
def planning_template(postgres_server, postgres_roles):
    import io

    import psycopg
    from psycopg.conninfo import make_conninfo

    from api.localdb import migrate
    from api.localdb.identity import make_key_check

    def init(database) -> None:
        with postgres_server.connect(autocommit=True) as conn:
            conn.execute(
                psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    psycopg.sql.Identifier(database.name),
                    psycopg.sql.Identifier(postgres_roles.migrator),
                )
            )
        target = make_conninfo(
            database.conninfo,
            user=postgres_roles.migrator,
            password=postgres_roles.passwords[postgres_roles.migrator],
        )
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                MIGRATIONS,
                expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(ROOT, instance)
                ),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def pg_planning(postgres_server, postgres_roles, planning_template):
    from api.localdb.config import PostgresSettings
    from api.localdb.pool import LocalPool

    database = postgres_server.create_database(template=planning_template)
    settings = PostgresSettings(
        host=postgres_server.host,
        port=postgres_server.port,
        database=database.name,
        role=postgres_roles.app,
        password=postgres_roles.passwords[postgres_roles.app],
    )
    pool = LocalPool(
        settings,
        root_key=ROOT,
        expected_class="test",
        application_name="phi-test-calendar",
        migrations_dir=MIGRATIONS,
        max_size=3,
        timeout=10.0,
    ).open()
    try:
        yield pool
    finally:
        pool.close()
        postgres_server.drop_database(database.name)


@pytest.mark.postgres
def test_the_feed_is_identical_over_the_postgresql_planning_store(pg_planning, home, monkeypatch):
    """6.3 and L4: the same inputs give the same file, UIDs, SEQUENCE and DTSTAMP on both
    planning backends, through changes, a needs_review move and a legacy cancellation."""
    import secrets

    from api.localdb.planning_store import PlanningStore as PostgresPlanningStore

    counter = {"count": 0}

    def token_hex(nbytes=32):
        counter["count"] += 1
        return (f"{counter['count']:04x}" * 16)[: 2 * nbytes]

    monkeypatch.setattr(secrets, "token_hex", token_hex)
    clock = Clock(NOW.replace(microsecond=250000))
    stores = []
    for planning in (
        PlanningStore(home, now=clock),
        PostgresPlanningStore(pg_planning, ROOT, now=clock),
    ):
        clinical = FakeClinical(
            {
                "reminder": {
                    "uid": "1" * 32,
                    "next_date": "2027-01-15",
                    "interval_days": 28,
                    "sequence": 2,
                    "timestamp": "20261201T000000Z",
                },
                "tests": [
                    {
                        "uid": "2" * 32,
                        "exam_key": "synthetic_exam",
                        "start": "2027-02-01",
                        "every": 6,
                        "unit": "months",
                        "anchor_day": None,
                        "source": "owner",
                        "cancelled": False,
                        "sequence": 0,
                        "timestamp": "20261201T000000Z",
                    }
                ],
                "dates": [{"exam_key": "synthetic_typed", "date": "2027-03-01"}],
            }
        )
        sync = FakeSync([workout(NOW - timedelta(days=3), 35, "Example swim")])
        stores.append(
            Stores(planning, clock, clinical=clinical, profile=FakeProfile(week_plan()), sync=sync)
        )

    def same() -> str:
        start = counter["count"]
        texts = []
        for each in stores:
            counter["count"] = start
            texts.append(each.build())
        assert texts[0] == texts[1]
        return texts[0]

    def both(method, *args):
        start = counter["count"]
        results = []
        for each in stores:
            counter["count"] = start
            results.append(getattr(each.planning, method)(*args))
        return results[0]

    both("save_profile", nutrition_profile("detailed"), 0, no_review, TODAY)
    plan = both(
        "create_plan", plan_fields(WEEK, [meal(TODAY, "lunch", "12:30"), meal(date(2026, 12, 12))])
    )
    both("accept_plan", plan["plan_id"], 1, False)
    first = same()
    assert len(by_kind(first, "meal")) == 2 and len(by_kind(first, "training")) == 36
    typed_event = by_uid(first)[feed.event_uid(UID_KEY, "test", "synthetic_typed")]
    assert typed_event["DESCRIPTION"] == feed.TYPED_DATE_DESCRIPTION
    clock.advance(minutes=3)

    def review(profile, plans):
        return [{"plan_id": plan["plan_id"], "version": 1, "review_codes": ["allergen"]}]

    both("recheck_plans", review, TODAY)
    second = same()
    assert {event.get("STATUS") for event in by_kind(second, "meal")} == {"CANCELLED"}
    assert {event["SEQUENCE"] for event in by_kind(second, "meal")} == {"1"}
    assert by_uid(second)["1" * 32 + "@personal-health"]["SEQUENCE"] == "3"
    clock.advance(days=61)
    third = same()
    assert "1" * 32 + "@personal-health" not in by_uid(third)
    entries = [as_rows(each.planning.calendar_entries()) for each in stores]
    assert entries[0] == entries[1]


@pytest.mark.postgres
def test_needs_review_keeps_accepted_at_and_hides_failed_drafts_on_both_backends(
    pg_planning, home, monkeypatch
):
    """NUT-11 S2 parity: an accepted plan keeps accepted_at when it moves to needs_review, and a
    draft that fails the re-check (never accepted) gives no meal events, on both stores."""
    import secrets

    from api.localdb.planning_store import PlanningStore as PostgresPlanningStore

    counter = {"count": 0}

    def token_hex(nbytes=32):
        counter["count"] += 1
        return (f"{counter['count']:04x}" * 16)[: 2 * nbytes]

    monkeypatch.setattr(secrets, "token_hex", token_hex)
    clock = Clock(NOW.replace(microsecond=250000))
    stores = [
        Stores(planning, clock, profile=FakeProfile(week_plan()))
        for planning in (
            PlanningStore(home, now=clock),
            PostgresPlanningStore(pg_planning, ROOT, now=clock),
        )
    ]

    def both(method, *args):
        start = counter["count"]
        results = []
        for each in stores:
            counter["count"] = start
            results.append(getattr(each.planning, method)(*args))
        return results

    def same() -> str:
        texts = [each.build() for each in stores]
        assert texts[0] == texts[1]
        return texts[0]

    both("save_profile", nutrition_profile("standard"), 0, no_review, TODAY)
    accepted = both("create_plan", plan_fields(WEEK, [meal(TODAY, "lunch", "12:30")]))[0]
    stamps = [plan["accepted_at"] for plan in both("accept_plan", accepted["plan_id"], 1, False)]
    never = both("create_plan", plan_fields(WEEK, [meal(date(2026, 12, 12), "snack_2")]))[0]
    clock.advance(minutes=3)

    def review(profile, plans):
        return [
            {"plan_id": accepted["plan_id"], "version": 1, "review_codes": ["allergen"]},
            {"plan_id": never["plan_id"], "version": 1, "review_codes": ["allergen"]},
        ]

    both("recheck_plans", review, TODAY)
    moved = both("plan", accepted["plan_id"], 1)
    assert [plan["state"] for plan in moved] == ["needs_review", "needs_review"]
    assert [plan["accepted_at"] for plan in moved] == stamps and all(stamps)
    drafts = both("plan", never["plan_id"], 1)
    assert [(plan["state"], plan["accepted_at"]) for plan in drafts] == [
        ("needs_review", None),
        ("needs_review", None),
    ]
    text = same()
    meals = by_kind(text, "meal")
    assert [event["UID"] for event in meals] == [meal_uid(accepted["plan_id"], TODAY, "lunch")]
    assert meals[0]["STATUS"] == "CANCELLED"
    assert meal_uid(never["plan_id"], date(2026, 12, 12), "snack_2") not in by_uid(text)


def as_rows(entries):
    return sorted(
        (
            entry["uid"],
            entry["kind"],
            entry["state_sha256"],
            entry["sequence"],
            entry["cancel_until"],
        )
        for entry in entries
    )
