"""Apple vitals routes (EXT-08, HEALTH_RECORD_EXTENSIONS.md 4.6). Synthetic data only.

A real SQLite store in a temporary profile, or a small fake for failures and call arguments.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, date, datetime
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from test_personal_clinical import request

from api.health_metrics_routes import (
    BAD_DAYS,
    BAD_FAMILY,
    BAD_TIMEZONE,
    BAD_WINDOW,
    HISTORY_ROUTE,
    UNITS_ROUTE,
    create_health_metrics_router,
)
from api.localdb.contracts import (
    SCHEMA_BEHIND,
    STARTING,
    LocalStorageUnavailable,
    StorageFailure,
)
from api.sync_store import SyncStore, UnreadableWorkoutDetail

MELBOURNE = ZoneInfo("Australia/Melbourne")
# 13:30 UTC on 1 March 2026 is 00:30 on 2 March in Melbourne.
NOW = datetime(2026, 3, 1, 13, 30, tzinfo=UTC)
CANARY = "synthetic-canary-7f3a"
ROUTES = (f"{HISTORY_ROUTE}?family=vo2_max", UNITS_ROUTE)


def clock():
    return NOW


class FakeSync:
    def __init__(self):
        self.calls = []
        self.threads = []
        self.fail = None

    def _record(self, *args):
        self.threads.append(threading.get_ident())
        self.calls.append(args)
        if self.fail is not None:
            raise self.fail

    def metric_history(self, family, timezone, first, last):
        self._record("history", family, timezone, first, last)
        return {"family": family}

    def metric_units(self):
        self._record("units")
        return {"families": [], "names_outside_families": {}}


def app_for(sync):
    app = FastAPI()
    app.include_router(create_health_metrics_router(sync, clock=clock))
    return app


def call(app, method, target, **options):
    """`request` with the query string taken from the target, duplicates and blanks kept."""
    path, _, query = target.partition("?")
    pairs = parse_qsl(query, keep_blank_values=True)
    return request(app, method, path, query=pairs, **options)


def get(app, target, **options):
    status, headers, body = call(app, "GET", target, origin=None, **options)
    headers = {key.decode(): value.decode() for key, value in headers.items()}
    return status, headers, json.loads(body)


@pytest.fixture
def store(tmp_path):
    (tmp_path / "store-key").write_bytes(bytes(range(32)))
    store = SyncStore(tmp_path)
    store.initialize()
    return store


def test_history_answers_the_store_payload_for_the_window_ending_today_in_the_zone(store):
    store.save(
        "apple",
        [
            {
                "kind": "metric",
                "name": "blood_pressure_systolic",
                "start": "2026-03-02T00:10:00+11:00",
                "value": 118,
                "unit": "mmHg",
            },
            {
                "kind": "metric",
                "name": "blood_pressure_diastolic",
                "start": "2026-03-02T00:10:00+11:00",
                "value": 76,
                "unit": "mmHg",
            },
        ],
    )
    path = f"{HISTORY_ROUTE}?family=blood_pressure&timezone=Australia/Melbourne&days=7"
    status, headers, body = get(app_for(store), path)
    assert status == 200 and headers["cache-control"] == "no-store"
    assert body == store.metric_history(
        "blood_pressure", MELBOURNE, date(2026, 2, 24), date(2026, 3, 2)
    )
    assert (body["first"], body["last"]) == ("2026-02-24", "2026-03-02")
    assert [reading["systolic"]["value"] for reading in body["readings"]] == [118]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("family=vo2_max", ("vo2_max", "UTC", date(2026, 1, 31), date(2026, 3, 1))),
        (
            "family=sleep_stage&timezone=Australia/Melbourne&days=365",
            ("sleep_stage", "Australia/Melbourne", date(2025, 3, 3), date(2026, 3, 2)),
        ),
        (
            "family=body_fat&timezone=Australia/Melbourne&days=90",
            ("body_fat", "Australia/Melbourne", date(2025, 12, 3), date(2026, 3, 2)),
        ),
        (
            "family=hrv_sdnn&timezone=UTC&days=30",
            ("hrv_sdnn", "UTC", date(2026, 1, 31), date(2026, 3, 1)),
        ),
    ],
)
def test_history_window_and_defaults(query, expected):
    fake = FakeSync()
    status, _, body = get(app_for(fake), f"{HISTORY_ROUTE}?{query}")
    assert status == 200, body
    ((_, family, zone, first, last),) = fake.calls
    assert (family, str(zone), first, last) == expected


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("", BAD_FAMILY),
        ("family=", BAD_FAMILY),
        (f"family={CANARY}", BAD_FAMILY),
        ("family=heart_rate", BAD_FAMILY),
        ("family=BODY_MASS", BAD_FAMILY),
        ("family=vo2_max&family=body_fat", BAD_FAMILY),
        (f"family=vo2_max&timezone={CANARY}", BAD_TIMEZONE),
        ("family=vo2_max&timezone=America", BAD_TIMEZONE),
        ("family=vo2_max&timezone=UTC&timezone=UTC", BAD_TIMEZONE),
        ("family=vo2_max&days=14", BAD_DAYS),
        ("family=vo2_max&days=030", BAD_DAYS),
        ("family=vo2_max&days=7.0", BAD_DAYS),
        ("family=vo2_max&days=", BAD_DAYS),
        ("family=vo2_max&days=-7", BAD_DAYS),
        (f"family=vo2_max&days={CANARY}", BAD_DAYS),
        ("family=vo2_max&days=7&days=30", BAD_DAYS),
    ],
)
def test_a_bad_query_is_a_fixed_422_that_never_echoes_it(query, message):
    fake = FakeSync()
    status, headers, body = get(app_for(fake), f"{HISTORY_ROUTE}?{query}")
    assert (status, body) == (422, {"detail": message})
    assert headers["cache-control"] == "no-store"
    assert CANARY not in json.dumps(body)
    assert fake.calls == []  # the store is never asked


@pytest.mark.parametrize(
    ("moment", "days"),
    [
        (datetime(1, 1, 20, tzinfo=UTC), "7"),  # the window would start in year 1
        (datetime(1, 1, 5, tzinfo=UTC), "30"),  # before the first date there is
    ],
)
def test_a_bad_window_is_a_fixed_422_checked_before_the_store(moment, days):
    # CR-FIX-1 (L4): the window is validated in the route; the store is never asked.
    fake = FakeSync()
    app = FastAPI()
    app.include_router(create_health_metrics_router(fake, clock=lambda: moment))
    status, headers, body = get(app, f"{HISTORY_ROUTE}?family=vo2_max&timezone=UTC&days={days}")
    assert (status, body) == (422, {"detail": BAD_WINDOW})
    assert headers["cache-control"] == "no-store"
    assert fake.calls == []


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    "error",
    [
        json.JSONDecodeError(CANARY, "{", 0),
        ValueError(CANARY),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, CANARY),
    ],
)
def test_a_store_value_error_is_a_storage_503_not_a_window_422(path, error):
    # CR-FIX-1 (L4): before, any ValueError from the store (a damaged row that does not decode)
    # was answered as 422 "Invalid history window".
    fake = FakeSync()
    fake.fail = error
    status, headers, body = get(app_for(fake), path)
    assert (status, body) == (503, {"detail": "Local storage unavailable"})
    assert headers["cache-control"] == "no-store"
    assert CANARY not in json.dumps(body)


def test_units_answers_the_store_diagnostics(store):
    store.save(
        "apple",
        [
            {
                "kind": "metric",
                "name": "body_fat_percentage",
                "start": "2026-03-02T07:00:00+11:00",
                "value": 18.5,
                "unit": "%",
            }
        ],
    )
    status, headers, body = get(app_for(store), UNITS_ROUTE)
    assert status == 200 and headers["cache-control"] == "no-store"
    assert body == store.metric_units()
    families = {entry["family"]: entry for entry in body["families"]}
    assert families["body_fat"]["units"] == {"%": {"count": 1, "rule": "alias"}}
    assert "18.5" not in json.dumps(body)


@pytest.mark.parametrize("path", ROUTES)
def test_postgres_storage_errors_answer_their_public_bodies(path):
    fake = FakeSync()
    fake.fail = LocalStorageUnavailable(STARTING)
    status, headers, body = get(app_for(fake), path)
    assert (status, body) == (503, {"detail": "Local storage unavailable", "storage": "starting"})
    assert headers["retry-after"] == "5" and headers["cache-control"] == "no-store"
    fake.fail = LocalStorageUnavailable(SCHEMA_BEHIND)
    status, headers, body = get(app_for(fake), path)
    assert (status, body) == (
        503,
        {"detail": "Local storage unavailable", "storage": "schema_behind"},
    )
    assert "retry-after" not in headers
    fake.fail = StorageFailure("57014")
    status, _, body = get(app_for(fake), path)
    assert (status, body) == (500, {"detail": "Local storage error", "sqlstate": "57014"})


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    "error", [InvalidTag(), UnreadableWorkoutDetail(), sqlite3.OperationalError(CANARY)]
)
def test_unreadable_sqlite_rows_answer_503_without_a_reason(path, error):
    fake = FakeSync()
    fake.fail = error
    status, headers, body = get(app_for(fake), path)
    assert (status, body) == (503, {"detail": "Local storage unavailable"})
    assert headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ROUTES)
def test_owner_only(path):
    app = app_for(FakeSync())
    assert call(app, "GET", path, origin=None, peer="192.0.2.10")[0] == 403
    assert call(app, "GET", path, origin="https://synthetic.example.invalid")[0] == 403
    assert (
        call(app, "GET", path, origin=None, headers={"host": "synthetic.example.invalid"})[0] == 403
    )
    cross = {"sec-fetch-site": "cross-site"}
    assert call(app, "GET", path, origin=None, headers=cross)[0] == 403
    assert call(app, "GET", path, origin=None)[0] == 200


@pytest.mark.parametrize("path", ROUTES)
def test_writes_are_not_routes(path):
    assert call(app_for(FakeSync()), "POST", path)[0] == 405


def test_store_calls_run_in_the_thread_pool():
    fake = FakeSync()
    app = app_for(fake)
    for path in ROUTES:
        assert get(app, path)[0] == 200
    assert len(fake.threads) == 2 and threading.get_ident() not in fake.threads
