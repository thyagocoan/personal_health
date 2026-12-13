"""Health page statistics routes (HEALTH-04, HEALTH_PAGE_AND_CHAT.md sections 2 and 3).

Synthetic stores only: real SQLite stores in a temporary profile, or small fakes where a case
needs states the SQLite store cannot be put in cheaply (AI drafts, zone caps, failures).
"""

import json
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from test_personal_clinical import request

from api import health_stats
from api.health_stats import (
    BAD_COUNT,
    BAD_PERIOD,
    BAD_TIMEZONE,
    BAD_WEEKS,
    MAX_ZONE_WORKOUTS,
    HealthStats,
    create_health_stats_router,
)
from api.journal import JournalStore
from api.localdb.contracts import (
    SCHEMA_BEHIND,
    STARTING,
    LocalStorageUnavailable,
    StorageFailure,
)
from api.medicines import MedicineStore
from api.personal_clinical import ClinicalStore
from api.sync_store import SyncStore, UnreadableWorkoutDetail
from api.training_preferences import TrainingPreferenceStore

SYDNEY = ZoneInfo("Australia/Sydney")
# Wednesday 7 October 2026, 13:00 in Sydney (daylight saving began on Sunday 4 October).
NOW = datetime(2026, 10, 7, 2, 0, tzinfo=UTC)
UPPER = [120, 150]
CANARY = "synthetic_canary_q9z"


def clock():
    return NOW


# --------------------------------------------------------------------------- fakes


def blank_day(day: date) -> dict:
    return {
        "day": day.isoformat(),
        "steps": None,
        "active_energy_kcal": None,
        "exercise_minutes": None,
        "distance_km": None,
        "basal_energy_kcal": None,
        "sleep_hours": None,
        "workout_count": 0,
    }


def listed(index: int, start: str, **changes) -> dict:
    return {
        "ref": f"{index:032x}",
        "start": start,
        "duration_seconds": 1800,
        "distance": None,
        "detail": "ready",
        "has_heart_rate_series": False,
        **changes,
    }


HEART = {"heart_rate": {"points": [[0, 100], [60, 130], [120, 160]]}}


class FakeSync:
    """The public SyncStore methods the routes use, with call records."""

    def __init__(self, workouts=(), days=None, status=None):
        self.workouts = sorted(workouts, key=lambda item: item["start"], reverse=True)
        self.days = days or {}
        self.status_payload = status or {"last_upload": None, "counts": {}, "sections": {}}
        self.pages = 0
        self.details = []
        self.threads = set()
        self.fail = None

    def _call(self):
        self.threads.add(threading.get_ident())
        if self.fail is not None:
            raise self.fail

    def status(self, timezone=None, day=None, **options):
        self._call()
        return json.loads(json.dumps(self.status_payload))

    def list_workouts(self, cursor=None, limit=30, timezone=None):
        self._call()
        self.pages += 1
        offset = int(cursor) if cursor else 0
        page = self.workouts[offset : offset + limit]
        more = offset + limit < len(self.workouts)
        return {
            "total": len(self.workouts),
            "next_cursor": str(offset + limit) if more else None,
            "unmapped_names": 0,
            "workouts": page,
        }

    def daily_history(self, timezone, first, last):
        self._call()
        rows = []
        day = first
        while day <= last:
            rows.append({**blank_day(day), **self.days.get(day.isoformat(), {})})
            day += timedelta(days=1)
        return rows

    def workout_detail(self, ref, timezone=None):
        self._call()
        self.details.append(ref)
        if ref.endswith("bad"):
            raise UnreadableWorkoutDetail
        return {"ref": ref, "series": HEART, "elapsed_seconds": 180, "duration_seconds": 180}


class FakeClinical:
    def __init__(self, documents=(), results=(), followup=(), tests=0):
        self.payload = {
            "documents": list(documents),
            "results": list(results),
            "followup": list(followup),
            "reminder": None,
        }
        self.tests = tests
        self.fail = None

    def status(self):
        if self.fail is not None:
            raise self.fail
        return json.loads(json.dumps(self.payload))

    def panels(self):
        tests = [{"name": f"Synthetic test {index}"} for index in range(self.tests)]
        return {"groups": [{"key": "other", "tests": tests}] if tests else []}


class FakePreferences:
    def __init__(self, upper=UPPER):
        self.upper = upper
        self.fail = None

    def get(self):
        if self.fail is not None:
            raise self.fail
        return {
            "map_mode": "auto",
            "map_max_zoom": 15,
            "hr_zone_upper": self.upper,
            "hr_zone_note": None,
            "updated_at": "2026-10-01T00:00:00+00:00" if self.upper else None,
            "saved": self.upper is not None,
        }


def app_for(sync, clinical=None, preferences=None, **extensions):
    app = FastAPI()
    app.include_router(
        create_health_stats_router(
            sync,
            clinical or FakeClinical(),
            preferences or FakePreferences(),
            clock=clock,
            **extensions,
        )
    )
    return app


def get(app, path, **query):
    status, headers, body = request(app, "GET", path, query=query, origin=None)
    headers = {key.decode(): value.decode() for key, value in headers.items()}
    return status, headers, json.loads(body)


def ok(app, path, **query):
    status, headers, body = get(app, path, **query)
    assert status == 200, body
    assert headers["cache-control"] == "no-store"
    return body


# --------------------------------------------------------------------------- real stores


@pytest.fixture
def home(tmp_path):
    (tmp_path / "store-key").write_bytes(bytes(range(32)))
    return tmp_path


@pytest.fixture
def sync(home):
    store = SyncStore(home)
    store.initialize()
    return store


def metric(name, start, end, value, unit="count"):
    return {
        "kind": "metric",
        "name": name,
        "start": start,
        "end": end,
        "value": value,
        "unit": unit,
        "source": "Synthetic watch",
    }


def workout(identifier, start, minutes=30):
    begin = datetime.fromisoformat(start)
    return {
        "kind": "workout",
        "id": identifier,
        "name": "Synthetic walk",
        "start": start,
        "end": (begin + timedelta(minutes=minutes)).isoformat(),
        "duration_seconds": minutes * 60,
    }


# --------------------------------------------------------------------------- inventory


INVENTORY_KEYS = {
    "schema_version",
    "generated_at",
    "documents",
    "results",
    "review",
    "requests",
    "apple_health",
    "workouts",
}


def test_empty_inventory_has_every_field_with_zero_or_null(home, sync):
    app = app_for(sync, ClinicalStore(home), TrainingPreferenceStore(home))
    body = ok(app, "/v1/health/inventory", timezone="Australia/Sydney")
    assert set(body) == INVENTORY_KEYS
    assert body["schema_version"] == 1 and body["generated_at"] == NOW.isoformat()
    assert body["documents"] == {
        "total": 0,
        "by_type": {"lab": 0, "request": 0, "prescription": 0, "imaging": 0, "other": 0},
        "by_year": [],
        "newest_date": None,
        "last_added_at": None,
    }
    assert body["results"] == {
        "total": 0,
        "tests": 0,
        "owner_verified": 0,
        "machine_checked": 0,
        "newest_date": None,
        "oldest_date": None,
    }
    assert body["review"] == {"documents_waiting": 0, "rows_waiting": 0, "ai_drafts_waiting": 0}
    assert body["requests"] == {
        "documents": 0,
        "tests_listed": 0,
        "by_status": {"requested": 0, "discuss": 0, "completed": 0},
    }
    assert body["apple_health"] == {
        "last_upload": None,
        "readings": 0,
        "metrics": 0,
        "archived": {},
    }
    assert body["workouts"] == {
        "total": 0,
        "last_30_days": 0,
        "newest_start": None,
        "details": {"ready": 0, "pending": 0, "summary_only": 0, "unavailable": 0},
    }


def test_documents_by_type_and_year_with_undated_documents_apart(sync):
    documents = [
        {"id": "a", "category": "lab", "date": "2026-02-11"},
        {"id": "b", "category": "lab", "date": "2024-06-01"},
        {"id": "c", "category": "request", "date": "2026-03-01"},
        {"id": "d", "category": "imaging", "date": None},
        {"id": "e", "category": "other", "date": "not a date"},
    ]
    body = ok(app_for(sync, FakeClinical(documents)), "/v1/health/inventory")
    assert body["documents"]["total"] == 5
    assert body["documents"]["by_type"] == {
        "lab": 2,
        "request": 1,
        "prescription": 0,
        "imaging": 1,
        "other": 1,
    }
    zero = {"lab": 0, "request": 0, "prescription": 0, "imaging": 0, "other": 0}
    assert body["documents"]["by_year"] == [
        {"year": 2026, **zero, "lab": 1, "request": 1},
        {"year": 2024, **zero, "lab": 1},
        # "Date not set": the upload time is never used as the date.
        {"year": None, **zero, "imaging": 1, "other": 1},
    ]
    assert body["documents"]["newest_date"] == "2026-03-01"
    # No store records when a document was added, so it is not recorded, never guessed.
    assert body["documents"]["last_added_at"] is None


def test_results_tests_and_verification(sync):
    results = [
        {"id": "1", "date": "2025-02-13", "verification": "owner"},
        {"id": "2", "date": "2026-01-05", "verification": "machine-checked"},
        {"id": "3", "date": "2024-11-30", "verification": "owner"},
    ]
    body = ok(app_for(sync, FakeClinical(results=results, tests=2)), "/v1/health/inventory")
    assert body["results"] == {
        "total": 3,
        "tests": 2,
        "owner_verified": 2,
        "machine_checked": 1,
        "newest_date": "2026-01-05",
        "oldest_date": "2024-11-30",
    }


def test_review_queue_counts_rows_documents_and_ai_drafts(sync):
    documents = [
        {"id": "a", "category": "lab", "pending_count": 5, "pending_model_count": 2},
        {"id": "b", "category": "lab", "pending_count": 0, "pending_model_count": 0},
        {"id": "c", "category": "lab", "pending_count": 3},
        {"id": "d", "category": "other"},
    ]
    body = ok(app_for(sync, FakeClinical(documents)), "/v1/health/inventory")
    assert body["review"] == {"documents_waiting": 2, "rows_waiting": 8, "ai_drafts_waiting": 2}


def test_test_requests_are_counts_by_status_without_any_due_date(sync):
    followup = [
        # Listed tests, derived from request documents, with due dates the store computes.
        {"exam_key": "ferritin", "status": "recommended", "next_due": "2027-01-01"},
        {"exam_key": "tsh", "status": "requested", "next_due": "2026-01-01"},
        {"exam_key": "cortisol", "status": "discuss", "next_due": None},
        {"exam_key": "glucose", "status": "completed", "next_due": None},
        # Not listed tests: the "review this request" reminder and the owner's own item.
        {"exam_key": None, "status": "recommended", "label": "Review this test request"},
        {"exam_key": None, "status": "discuss", "label": CANARY},
    ]
    documents = [{"id": "r", "category": "request", "date": "2026-01-01"}]
    body = ok(app_for(sync, FakeClinical(documents, followup=followup)), "/v1/health/inventory")
    assert body["requests"] == {
        "documents": 1,
        "tests_listed": 4,
        "by_status": {"requested": 2, "discuss": 1, "completed": 1},
    }
    text = json.dumps(body)
    assert "due" not in text and "2027-01-01" not in text and CANARY not in text


def test_apple_health_and_workouts_from_a_synthetic_store(home, sync):
    sync.save(
        "apple",
        [
            metric("step_count", "2026-10-06T09:00:00+11:00", "2026-10-06T09:05:00+11:00", 10),
            metric("step_count", "2026-10-06T10:00:00+11:00", "2026-10-06T10:05:00+11:00", 20),
            metric("heart_rate", "2026-10-06T10:00:00+11:00", "2026-10-06T10:00:00+11:00", 60),
            workout("synthetic-recent", "2026-10-01T07:00:00+10:00"),
            workout("synthetic-old", "2026-08-01T07:00:00+10:00"),
            {
                "kind": "apple_detail",
                "section": "ecg",
                "name": "Synthetic ECG",
                "detail": {"id": "synthetic-ecg"},
                "start": "2026-10-03T16:00:00+00:00",
            },
        ],
    )
    app = app_for(sync, ClinicalStore(home), TrainingPreferenceStore(home))
    body = ok(app, "/v1/health/inventory", timezone="Australia/Sydney")
    apple = body["apple_health"]
    assert apple["last_upload"] is not None
    assert (apple["readings"], apple["metrics"], apple["archived"]) == (3, 2, {"ecg": 1})
    assert body["workouts"] == {
        "total": 2,
        "last_30_days": 1,
        "newest_start": "2026-09-30T21:00:00+00:00",
        # A new store marks the backfill done, so a workout without a detail is summary-only.
        "details": {"ready": 0, "pending": 0, "summary_only": 2, "unavailable": 0},
    }


def test_workout_detail_states_are_counted_over_every_page(sync):
    states = ["ready", "pending", "summary_only", "unavailable", "ready"]
    workouts = [
        listed(index, f"2026-09-{index + 1:02d}T07:00:00+00:00", detail=states[index % 5])
        for index in range(30)
    ] + [listed(100 + index, f"2025-01-01T{index % 24:02d}:00:00+00:00") for index in range(200)]
    fake = FakeSync(workouts)
    body = ok(app_for(fake), "/v1/health/inventory")
    assert body["workouts"]["total"] == 230
    assert body["workouts"]["details"] == {
        "ready": 12 + 200,
        "pending": 6,
        "summary_only": 6,
        "unavailable": 6,
    }
    assert fake.pages == 3


# --------------------------------------------------------------------------- EXT-25 blocks

# Today in Sydney at NOW; in Los Angeles it is still 6 October.
TODAY = date(2026, 10, 7)
EMPTY_MEDICINES = {"listed": 0, "current": 0, "doses_logged": 0}
EMPTY_JOURNAL = {"entries": 0, "newest_date": None}
EMPTY_VITALS = {"blood_pressure_readings": 0, "nights_with_stages": 0, "units_not_recognised": 0}
NULL_BLOCKS = {
    "medicines": {"listed": None, "current": None, "doses_logged": None},
    "journal": {"entries": None, "newest_date": None},
    "vitals": {
        "blood_pressure_readings": None,
        "nights_with_stages": None,
        "units_not_recognised": None,
    },
}


def extension_stores(home, sync):
    return {
        "medicines": MedicineStore(home, today=lambda: TODAY),
        "journal": JournalStore(home, today=lambda: TODAY),
        "vitals": sync,
    }


def medicine(name, start=None, stop=None):
    return {
        "kind": "supplement",
        "name": name,
        "form": "tablet",
        "start_date": start,
        "stop_date": stop,
        "amount_text": "Synthetic amount",
        "notes": CANARY,
    }


def pressure(start, systolic, diastolic, unit="mmHg"):
    return [
        metric("blood_pressure_systolic", start, start, systolic, unit),
        metric("blood_pressure_diastolic", start, start, diastolic, unit),
    ]


class Failing:
    """A store whose every call raises `error`, as a store that cannot be read."""

    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def fail(*_args, **_kwargs):
            raise self.error

        return fail


def test_blocks_are_sent_only_when_their_stores_are_given(home, sync):
    # HEALTH-04's inventory as before: the page shows no card for a block not sent.
    assert set(ok(app_for(sync), "/v1/health/inventory")) == INVENTORY_KEYS
    body = ok(app_for(sync, **extension_stores(home, sync)), "/v1/health/inventory")
    assert set(body) == INVENTORY_KEYS | {"medicines", "journal", "vitals"}
    # Empty stores: recorded zeros and no date, never null.
    assert body["medicines"] == EMPTY_MEDICINES
    assert body["journal"] == EMPTY_JOURNAL
    assert body["vitals"] == EMPTY_VITALS
    only_journal = ok(app_for(sync, journal=JournalStore(home)), "/v1/health/inventory")
    assert set(only_journal) == INVENTORY_KEYS | {"journal"}


def test_medicine_counts_follow_the_dates_entered_in_the_reporting_zone(home, sync):
    stores = extension_stores(home, sync)
    medicines = stores["medicines"]
    current = medicines.create(medicine(CANARY + " current", start="2026-01-05"))
    medicines.create(medicine("Example medicine B", start="2026-11-01"))  # starts later
    stopped = medicines.create(medicine("Example medicine C", "2025-01-01", "2025-06-01"))
    medicines.create(medicine("Example medicine D"))  # no dates entered: not "current"
    medicines.create(medicine("Example medicine E", start="2026-10-07"))  # starts today
    for day in ("2026-10-01", "2026-10-02"):
        medicines.add_dose(current["id"], {"taken_on": day, "amount_text": "Synthetic 1"})
    medicines.add_dose(stopped["id"], {"taken_on": "2025-03-01", "note": CANARY})
    app = app_for(sync, **stores)
    body = ok(app, "/v1/health/inventory", timezone="Australia/Sydney")
    assert body["medicines"] == {"listed": 5, "current": 2, "doses_logged": 3}
    # Still 6 October in Los Angeles: the entry starting on the 7th starts later there.
    west = ok(app, "/v1/health/inventory", timezone="America/Los_Angeles")
    assert west["medicines"] == {"listed": 5, "current": 1, "doses_logged": 3}
    text = json.dumps(body)
    assert CANARY not in text and "Example medicine" not in text and "Synthetic" not in text


def test_journal_counts_notes_and_the_newest_date_only(home, sync):
    stores = extension_stores(home, sync)
    journal = stores["journal"]
    for day in ("2026-10-01", "2025-12-31", "2026-10-05"):
        journal.create({"entry_date": day, "text": CANARY, "tags": ["Canarytag"]})
    body = ok(app_for(sync, **stores), "/v1/health/inventory")
    assert body["journal"] == {"entries": 3, "newest_date": "2026-10-05"}
    assert CANARY not in json.dumps(body) and "Canarytag" not in json.dumps(body)


def test_vitals_counts_from_a_synthetic_store(home, sync):
    sync.save(
        "apple",
        [
            # Two readings in the last 365 days; the 2025-09-01 one is older than the window.
            *pressure("2026-10-01T08:00:00+10:00", 121, 79),
            *pressure("2026-10-02T08:00:00+10:00", 16, 10, unit="kPa"),
            *pressure("2025-09-01T08:00:00+10:00", 118, 76),
            # Unit labels outside the table: never converted, counted over all stored data.
            *pressure("2025-09-02T08:00:00+10:00", 118, 76, unit="psi"),
            metric(
                "resting_heart_rate",
                "2026-10-03T08:00:00+10:00",
                "2026-10-03T08:00:00+10:00",
                1,
                "beats/s",
            ),
            metric(
                "resting_heart_rate",
                "2026-10-04T08:00:00+10:00",
                "2026-10-04T08:00:00+10:00",
                58,
                "count/min",
            ),
            # A night of watch segments, ending on 30 September.
            {
                "kind": "sleep",
                "stage": "core",
                "start": "2026-09-29T23:00:00+10:00",
                "end": "2026-09-30T06:30:00+10:00",
                "source": "Synthetic watch",
            },
            # A summary night with a stage recorded as 0 hr: a night with stages.
            metric(
                "sleep_total", "2026-10-04T00:00:00+10:00", "2026-10-04T00:00:00+10:00", 6, "hr"
            ),
            metric(
                "sleep_stage_deep",
                "2026-10-04T00:00:00+10:00",
                "2026-10-04T00:00:00+10:00",
                0,
                "hr",
            ),
            # A summary night with only the total: no stages for that night.
            metric(
                "sleep_total", "2026-10-02T00:00:00+10:00", "2026-10-02T00:00:00+10:00", 7, "hr"
            ),
        ],
    )
    body = ok(app_for(sync, vitals=sync), "/v1/health/inventory", timezone="Australia/Sydney")
    assert body["vitals"] == {
        "blood_pressure_readings": 2,
        "nights_with_stages": 2,
        # Both parts of the psi pair and the beats/s reading, as the Units diagnostics count.
        "units_not_recognised": 3,
    }


def test_vitals_use_the_365_day_window_of_the_metrics_route():
    calls = []

    class Vitals:
        def metric_history(self, family, timezone, first, last):
            calls.append((family, str(timezone), first, last))
            if family == "blood_pressure":
                return {"days": [], "readings": [{}, {}, {}]}
            points = [None, {"hours": {"rem": None}}, {"hours": {"rem": 1.5}}, {"hours": {}}]
            return {"days": [{"day": "x", "point": point} for point in points]}

        def metric_units(self):
            calls.append(("units",))
            return {
                "families": [
                    {"family": "body_mass", "states": {"ok": 4, "unit_not_recognised": 0}},
                    {"family": "body_fat", "states": {"unit_not_recognised": 2}},
                ]
            }

    body = ok(
        app_for(FakeSync(), vitals=Vitals()), "/v1/health/inventory", timezone="Australia/Sydney"
    )
    assert body["vitals"] == {
        "blood_pressure_readings": 3,
        "nights_with_stages": 1,
        "units_not_recognised": 2,
    }
    first = TODAY - timedelta(days=364)
    assert calls == [
        ("blood_pressure", "Australia/Sydney", first, TODAY),
        ("sleep_stage", "Australia/Sydney", first, TODAY),
        ("units",),
    ]


@pytest.mark.parametrize(
    "error",
    [
        InvalidTag(),
        sqlite3.OperationalError(CANARY),
        LocalStorageUnavailable(STARTING),
        LocalStorageUnavailable(SCHEMA_BEHIND, "42P01"),
        StorageFailure("57014"),
    ],
    ids=["unreadable", "sqlite", "starting", "schema_behind", "failure"],
)
@pytest.mark.parametrize("block", ["medicines", "journal", "vitals"])
def test_a_block_that_cannot_be_read_is_null_and_the_rest_still_answers(home, sync, block, error):
    stores = extension_stores(home, sync)
    stores[block] = Failing(error)
    status, headers, body = get(app_for(sync, **stores), "/v1/health/inventory")
    assert status == 200 and "retry-after" not in headers
    assert body[block] == NULL_BLOCKS[block]
    expected = {"medicines": EMPTY_MEDICINES, "journal": EMPTY_JOURNAL, "vitals": EMPTY_VITALS}
    for other in set(expected) - {block}:
        assert body[other] == expected[other], other
    assert body["documents"]["total"] == 0 and CANARY not in json.dumps(body)


def test_a_damaged_sealed_note_or_medicine_nulls_only_its_block(home, sync):
    stores = extension_stores(home, sync)
    stores["journal"].create({"entry_date": "2026-10-01", "text": CANARY})
    stores["medicines"].create(medicine("Example medicine A", start="2026-01-05"))
    for name, statement in (
        ("journal.sqlite3", "UPDATE journal_entry SET data = ?"),
        ("medicines.sqlite3", "UPDATE medicine SET data = ?"),
    ):
        with closing(sqlite3.connect(home / name)) as connection, connection:
            connection.execute(statement, (b"\x00" * 64,))
    body = ok(app_for(sync, **stores), "/v1/health/inventory")
    assert body["journal"] == NULL_BLOCKS["journal"]
    assert body["medicines"] == NULL_BLOCKS["medicines"]
    assert body["vitals"] == EMPTY_VITALS


def test_a_failing_apple_store_still_fails_the_whole_inventory(home):
    # The core counts have no partial answer (section 3): 503 as before, blocks or not.
    fake = FakeSync()
    fake.fail = LocalStorageUnavailable(STARTING)
    stores = {"medicines": MedicineStore(home), "journal": JournalStore(home), "vitals": fake}
    status, _, body = get(app_for(fake, **stores), "/v1/health/inventory")
    assert (status, body) == (503, {"detail": "Local storage unavailable", "storage": "starting"})


# --------------------------------------------------------------------------- activity


def test_activity_defaults_to_twelve_weeks_oldest_first_with_the_current_week_so_far(sync):
    body = ok(app_for(sync), "/v1/health/activity", timezone="Australia/Sydney")
    assert (body["schema_version"], body["period"], body["zone"]) == (1, "week", "Australia/Sydney")
    buckets = body["buckets"]
    assert len(buckets) == 12
    assert buckets[-1]["start"] == "2026-10-05" and buckets[-1]["end"] == "2026-10-11"
    assert buckets[0]["start"] == "2026-07-20"
    assert [bucket["complete"] for bucket in buckets] == [True] * 11 + [False]
    # Monday to Wednesday so far; future days are not counted.
    assert buckets[-1]["steps"]["days"] == 3 and buckets[-2]["steps"]["days"] == 7
    assert buckets[-1]["sleep"]["nights"] == 3


def test_no_data_bucket_is_null_and_a_recorded_zero_is_zero(sync):
    sync.save(
        "apple",
        [
            # The week of 21 September: one day with a recorded zero.
            metric("step_count", "2026-09-22T09:00:00+10:00", "2026-09-22T09:05:00+10:00", 0),
            # The week of 14 September: a workout and no daily totals.
            workout("synthetic-only-workout", "2026-09-15T07:00:00+10:00"),
        ],
    )
    body = ok(app_for(sync), "/v1/health/activity", timezone="Australia/Sydney", count="5")
    by_start = {bucket["start"]: bucket for bucket in body["buckets"]}
    empty = by_start["2026-09-07"]
    assert empty["days_with_data"] == 0 and empty["workouts"] is None
    assert empty["steps"] == {"daily_mean": None, "days_recorded": 0, "days": 7}
    assert empty["sleep"] == {"nightly_mean_hours": None, "nights_recorded": 0, "nights": 7}
    assert empty["exercise_minutes"] == {"daily_mean": None, "days_recorded": 0, "days": 7}
    zero = by_start["2026-09-21"]
    assert zero["days_with_data"] == 1
    assert zero["steps"] == {"daily_mean": 0, "days_recorded": 1, "days": 7}
    assert zero["workouts"] == {
        "count": 0,
        "duration_seconds": 0,
        "distance_m": {"value": None, "with_value": 0, "of": 0},
    }
    only_workout = by_start["2026-09-14"]
    assert only_workout["days_with_data"] == 0
    assert only_workout["workouts"]["count"] == 1
    assert only_workout["workouts"]["duration_seconds"] == 1800


def test_daily_means_over_recorded_days_only(sync):
    sync.save(
        "apple",
        [
            metric("step_count", "2026-09-29T09:00:00+10:00", "2026-09-29T09:05:00+10:00", 1000),
            metric("step_count", "2026-09-30T09:00:00+10:00", "2026-09-30T09:05:00+10:00", 2001),
            {
                "kind": "sleep",
                "stage": "core",
                "start": "2026-09-29T23:00:00+10:00",
                "end": "2026-09-30T06:30:00+10:00",
                "source": "Synthetic watch",
            },
        ],
    )
    body = ok(app_for(sync), "/v1/health/activity", timezone="Australia/Sydney", count="2")
    week = body["buckets"][0]
    assert week["start"] == "2026-09-28"
    assert week["steps"] == {"daily_mean": 1500.5, "days_recorded": 2, "days": 7}
    assert week["sleep"] == {"nightly_mean_hours": 7.5, "nights_recorded": 1, "nights": 7}
    assert week["days_with_data"] == 2


def test_daylight_saving_week_edges(sync):
    sync.save(
        "apple",
        [
            # 23:30 on Sunday 4 October (a 23-hour day) is the last hour of that week.
            metric("step_count", "2026-10-04T23:30:00+11:00", "2026-10-04T23:40:00+11:00", 70),
            # 00:10 on Monday 5 October starts the next week.
            metric("step_count", "2026-10-05T00:10:00+11:00", "2026-10-05T00:20:00+11:00", 30),
            workout("synthetic-sunday", "2026-10-04T12:45:00+00:00"),
        ],
    )
    body = ok(app_for(sync), "/v1/health/activity", timezone="Australia/Sydney", count="2")
    previous, current = body["buckets"]
    assert previous["steps"]["daily_mean"] == 70 and previous["steps"]["days_recorded"] == 1
    assert current["steps"]["daily_mean"] == 30
    # 12:45 UTC on 4 October is 23:45 local on Sunday, still the previous week.
    assert previous["workouts"]["count"] == 1 and current["workouts"]["count"] == 0
    # In UTC both readings and the workout fall on 4 October, a Sunday.
    utc = ok(app_for(sync), "/v1/health/activity", timezone="UTC", count="2")
    assert utc["buckets"][0]["steps"]["daily_mean"] == 100
    assert utc["buckets"][0]["workouts"]["count"] == 1


def test_months_are_calendar_months(sync):
    body = ok(app_for(sync), "/v1/health/activity", period="month", count="12")
    starts = [(bucket["start"], bucket["end"]) for bucket in body["buckets"]]
    assert starts[0] == ("2025-11-01", "2025-11-30")
    assert ("2026-02-01", "2026-02-28") in starts
    assert starts[-1] == ("2026-10-01", "2026-10-31")
    assert body["buckets"][-1]["complete"] is False
    assert body["buckets"][-1]["steps"]["days"] == 7


def test_workout_time_and_converted_distance_with_counts():
    workouts = [
        listed(1, "2026-10-05T07:00:00+00:00", distance={"value": 5000.5, "unit": "m"}),
        listed(2, "2026-10-06T07:00:00+00:00", distance={"value": 1000, "unit": "m"}),
        listed(
            3,
            "2026-10-06T08:00:00+00:00",
            distance={"value": 3, "unit": "furlong", "converted": False},
        ),
        listed(4, "2026-10-06T09:00:00+00:00", distance=None, duration_seconds=600),
    ]
    fake = FakeSync(workouts, days={"2026-10-05": {"steps": 10}})
    body = ok(app_for(fake), "/v1/health/activity", count="1")
    assert body["buckets"][0]["workouts"] == {
        "count": 4,
        "duration_seconds": 1800 * 3 + 600,
        "distance_m": {"value": 6000.5, "with_value": 2, "of": 4},
    }


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ({"timezone": CANARY}, BAD_TIMEZONE),
        ({"timezone": "America"}, BAD_TIMEZONE),
        ({"period": CANARY}, BAD_PERIOD),
        ({"period": "Week"}, BAD_PERIOD),
        ({"count": "0"}, BAD_COUNT),
        ({"count": "53"}, BAD_COUNT),
        ({"count": "1.5"}, BAD_COUNT),
        ({"count": "-1"}, BAD_COUNT),
        ({"count": "012"}, BAD_COUNT),
        ({"count": CANARY}, BAD_COUNT),
        ({"period": "month", "count": "13"}, BAD_COUNT),
    ],
)
def test_bad_activity_queries_get_a_fixed_422(query, message):
    fake = FakeSync()
    status, headers, body = get(app_for(fake), "/v1/health/activity", **query)
    assert (status, body) == (422, {"detail": message})
    assert headers["cache-control"] == "no-store"
    assert CANARY not in json.dumps(body)
    assert fake.threads == set()


def test_repeated_query_parameters_are_refused():
    app = app_for(FakeSync())
    for path, message in (
        ("/v1/health/activity", BAD_COUNT),
        ("/v1/health/activity/zones", BAD_WEEKS),
    ):
        name = "count" if path.endswith("activity") else "weeks"
        status, _, body = _get_raw(app, path, f"{name}=2&{name}=3")
        assert (status, json.loads(body)) == (422, {"detail": message})
    status, _, body = _get_raw(app, "/v1/health/inventory", "timezone=UTC&timezone=UTC")
    assert (status, json.loads(body)) == (422, {"detail": BAD_TIMEZONE})


def _get_raw(app, path, query_string):
    import asyncio

    events = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        events.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "query_string": query_string.encode(),
        "headers": [(b"host", b"127.0.0.1:3110")],
        "client": ("127.0.0.1", 25137),
        "server": ("127.0.0.1", 3110),
    }
    asyncio.run(app(scope, receive, send))
    return events[0]["status"], {}, b"".join(item.get("body", b"") for item in events[1:])


# --------------------------------------------------------------------------- zones


def zone_workouts():
    return [
        # The current week (from Monday 5 October): one with a series, one without, one whose
        # detail is not prepared yet, one whose sealed detail does not open.
        listed(1, "2026-10-05T07:00:00+00:00", has_heart_rate_series=True),
        listed(2, "2026-10-06T07:00:00+00:00", has_heart_rate_series=False),
        listed(3, "2026-10-06T08:00:00+00:00", has_heart_rate_series=None, detail="pending"),
        listed(4, "2026-10-06T09:00:00+00:00", has_heart_rate_series=True)
        | {"ref": "0" * 29 + "bad"},
        # The week before: two with a series.
        listed(5, "2026-09-29T07:00:00+00:00", has_heart_rate_series=True),
        listed(6, "2026-09-30T07:00:00+00:00", has_heart_rate_series=True),
        # Outside the window.
        listed(7, "2026-01-01T07:00:00+00:00", has_heart_rate_series=True),
    ]


def test_zone_time_uses_only_the_saved_zones():
    fake = FakeSync(zone_workouts())
    body = ok(app_for(fake), "/v1/health/activity/zones", weeks="3")
    assert body["zones"] == {
        "upper_bpm": UPPER,
        "updated_at": "2026-10-01T00:00:00+00:00",
        "source": "profile",
    }
    assert body["limited"] is False
    assert body["weeks"] == [
        {
            "start": "2026-09-21",
            "seconds": None,
            "workouts_counted": 0,
            "workouts_without_series": 0,
        },
        {
            "start": "2026-09-28",
            "seconds": [120, 120, 120],
            "workouts_counted": 2,
            "workouts_without_series": 0,
        },
        {
            "start": "2026-10-05",
            "seconds": [60, 60, 60],
            "workouts_counted": 1,
            "workouts_without_series": 3,
        },
    ]
    # Only workouts with a series in the window were opened.
    assert sorted(fake.details) == sorted([f"{1:032x}", "0" * 29 + "bad", f"{5:032x}", f"{6:032x}"])


def test_no_saved_zones_means_null_and_no_detail_is_opened():
    fake = FakeSync(zone_workouts())
    body = ok(app_for(fake, preferences=FakePreferences(None)), "/v1/health/activity/zones")
    assert body == {"zones": None, "weeks": [], "limited": False}
    assert fake.details == [] and fake.pages == 0


def test_zone_cap_limits_detail_decrypts_and_is_reported():
    workouts = [
        listed(
            index,
            (NOW - timedelta(minutes=30 * (index + 1))).isoformat(),
            has_heart_rate_series=True,
        )
        for index in range(MAX_ZONE_WORKOUTS + 10)
    ]
    fake = FakeSync(workouts)
    app = app_for(fake)
    body = ok(app, "/v1/health/activity/zones", weeks="12")
    assert body["limited"] is True
    assert len(fake.details) == MAX_ZONE_WORKOUTS
    counted = sum(week["workouts_counted"] for week in body["weeks"])
    assert counted == MAX_ZONE_WORKOUTS
    # The newest workouts are the ones counted.
    assert f"{0:032x}" in fake.details and f"{MAX_ZONE_WORKOUTS + 9:032x}" not in fake.details
    # Cached by (ref, derivation version, zones, detail state): no detail is opened again.
    assert ok(app, "/v1/health/activity/zones", weeks="12") == body
    assert len(fake.details) == MAX_ZONE_WORKOUTS


def test_changed_zones_recompute():
    fake = FakeSync(zone_workouts())
    preferences = FakePreferences()
    app = app_for(fake, preferences=preferences)
    ok(app, "/v1/health/activity/zones", weeks="2")
    opened = len(fake.details)
    preferences.upper = [110, 125, 155]
    body = ok(app, "/v1/health/activity/zones", weeks="2")
    assert len(fake.details) == 2 * opened
    assert body["weeks"][-1]["seconds"] == [60, 0, 60, 60]


def test_zones_with_a_real_preference_store(home, sync):
    preferences = TrainingPreferenceStore(home)
    app = app_for(sync, preferences=preferences)
    assert ok(app, "/v1/health/activity/zones")["zones"] is None
    preferences.save(
        {"map_mode": "off", "map_max_zoom": 15, "hr_zone_upper": UPPER, "hr_zone_note": None}
    )
    body = ok(app, "/v1/health/activity/zones", timezone="Australia/Sydney")
    assert body["zones"]["upper_bpm"] == UPPER and len(body["weeks"]) == 12
    assert all(week["seconds"] is None for week in body["weeks"])


@pytest.mark.parametrize("weeks", ["0", "13", "x", "1.0", CANARY])
def test_bad_zone_weeks_get_a_fixed_422(weeks):
    status, _, body = get(app_for(FakeSync()), "/v1/health/activity/zones", weeks=weeks)
    assert (status, body) == (422, {"detail": BAD_WEEKS})


# --------------------------------------------------------------------------- errors and boundary


ROUTES = ("/v1/health/inventory", "/v1/health/activity", "/v1/health/activity/zones")


@pytest.mark.parametrize("path", ROUTES)
def test_storage_starting_answers_503_with_retry_after(path):
    fake = FakeSync()
    fake.fail = LocalStorageUnavailable(STARTING)
    status, headers, body = get(app_for(fake), path)
    assert (status, body) == (503, {"detail": "Local storage unavailable", "storage": "starting"})
    assert headers["retry-after"] == "5"


def test_other_storage_reasons_have_no_retry_after():
    fake = FakeSync()
    fake.fail = LocalStorageUnavailable(SCHEMA_BEHIND, "42P01")
    status, headers, body = get(app_for(fake), "/v1/health/activity")
    assert (status, body) == (
        503,
        {"detail": "Local storage unavailable", "storage": "schema_behind"},
    )
    assert "retry-after" not in headers
    fake.fail = StorageFailure("57014")
    status, _, body = get(app_for(fake), "/v1/health/activity")
    assert (status, body) == (500, {"detail": "Local storage error", "sqlstate": "57014"})


@pytest.mark.parametrize("error", [InvalidTag(), sqlite3.OperationalError(CANARY)])
def test_unreadable_sqlite_rows_answer_503_without_a_reason(error):
    fake = FakeSync()
    fake.fail = error
    status, _, body = get(app_for(fake), "/v1/health/inventory")
    assert (status, body) == (503, {"detail": "Local storage unavailable"})


def test_each_section_fails_on_its_own(sync):
    clinical = FakeClinical()
    clinical.fail = InvalidTag()
    preferences = FakePreferences()
    preferences.fail = LocalStorageUnavailable(STARTING)
    app = app_for(sync, clinical, preferences)
    assert get(app, "/v1/health/inventory")[0] == 503
    assert get(app, "/v1/health/activity/zones")[2]["storage"] == "starting"
    assert get(app, "/v1/health/activity")[0] == 200


@pytest.mark.parametrize("path", ROUTES)
def test_owner_only(path):
    app = app_for(FakeSync())
    assert request(app, "GET", path, origin=None, peer="192.0.2.10")[0] == 403
    assert request(app, "GET", path, origin="https://synthetic.example.invalid")[0] == 403
    cross = {"sec-fetch-site": "cross-site"}
    assert request(app, "GET", path, origin=None, headers=cross)[0] == 403
    assert request(app, "GET", path, origin=None)[0] == 200


def test_store_calls_run_in_the_thread_pool():
    fake = FakeSync(zone_workouts())
    app = app_for(fake)
    for path in ROUTES:
        ok(app, path)
    assert fake.threads and threading.get_ident() not in fake.threads


# --------------------------------------------------------------------------- cache


def test_workout_list_is_cached_by_the_change_token_and_expires():
    fake = FakeSync(zone_workouts(), status={"last_upload": "2026-10-07T01:00:00+00:00"})
    ticks = [0.0]
    stats = HealthStats(
        fake, FakeClinical(), FakePreferences(), clock=clock, monotonic=lambda: ticks[0]
    )
    stats.inventory(SYDNEY)
    stats.activity(SYDNEY, "week", 4)
    stats.zones(SYDNEY, 4)
    assert fake.pages == 1
    # A new upload changes the token.
    fake.status_payload["last_upload"] = "2026-10-07T01:30:00+00:00"
    stats.activity(SYDNEY, "week", 4)
    assert fake.pages == 2
    # A detail backfill changes no status field: the list expires instead.
    ticks[0] = health_stats.CACHE_SECONDS + 1
    stats.inventory(SYDNEY)
    assert fake.pages == 3


def test_activity_follows_new_data_in_the_store(sync):
    app = app_for(sync)
    before = ok(app, "/v1/health/activity", count="1")
    assert before["buckets"][0]["steps"]["days_recorded"] == 0
    sync.save(
        "apple",
        [metric("step_count", "2026-10-06T09:00:00+00:00", "2026-10-06T09:05:00+00:00", 5)],
    )
    after = ok(app, "/v1/health/activity", count="1")
    assert after["buckets"][0]["steps"] == {"daily_mean": 5, "days_recorded": 1, "days": 3}
