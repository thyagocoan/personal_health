"""EXAMS-06: the exam-plan routes (PANEL_EXAM_PLANNING.md 8). Synthetic data only; no network.

A real SQLite clinical store in a temporary profile behind the router, a fake store for the
pending lines and damaged rows, and the owner app (``local_sync.create_app``) for the mount,
the page script, the Origin middleware, the storage 503 and the research lookups.
"""

from __future__ import annotations

import copy
import json
import secrets
from contextlib import contextmanager
from datetime import UTC, date, datetime
from uuid import UUID

import pytest
from fastapi import FastAPI
from test_exam_plan_store import evidence, save_request, save_sample
from test_personal_clinical import request

from api import exam_plan_routes, local_sync
from api.exam_plan_routes import (
    BAD_DATE,
    BAD_MENTION,
    BAD_PLAN,
    BAD_TIMEZONE,
    NO_PLAN,
    PLAN_ROUTE,
    RESEARCH_UNAVAILABLE,
    STORAGE_UNREADABLE,
    UNKNOWN_EXAM,
    assemble,
    create_exam_plan_router,
)
from api.personal_clinical import ClinicalStore

# 13:30 UTC on 1 March 2026 is 2 March in Melbourne and still 1 March in Pago Pago.
NOW = datetime(2026, 3, 1, 13, 30, tzinfo=UTC)
EAST = "Australia/Melbourne"
WEST = "Pacific/Pago_Pago"
LIMITS = "Use 1 to 730 days, 1 to 104 weeks, 1 to 60 months or 1 to 5 years"
WINDOW = "Type a date from today up to 5 years ahead"
OUTSIDE = "Choose a number within the interval the publication mentions, or type your own interval"
MENTION = evidence()["mention_id"]
TOP_KEYS = ["today", "tests", "changes", "variation", "checklist", "calendar"]
TEST_KEYS = ["name", "group", "is_panel", "last", "samples", "next", "plan", "pending"]
LAST_KEYS = [
    "result_id",
    "date",
    "value",
    "unit",
    "numeric",
    "reference",
    "flag",
    "printed_flag",
    "verification",
    "document_id",
    "source_page",
]
CANARY = "synthetic-canary-3c9d"


def library(**changes) -> dict:
    """What the research library answers for a mention of ferritin."""
    return {**evidence(), "topic_key": "exam:ferritin", **changes}


class Lookups:
    """Fake research lookups that record their calls."""

    def __init__(self, mention=None, status=None):
        self.mention = mention if mention is not None else library()
        self.status = status
        self.mention_calls: list[str] = []
        self.status_calls: list[str] = []

    def mention_lookup(self, mention_id):
        self.mention_calls.append(mention_id)
        if isinstance(self.mention, Exception):
            raise self.mention
        return None if self.mention == "missing" else copy.deepcopy(self.mention)

    def item_status(self, canonical_key):
        self.status_calls.append(canonical_key)
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


@pytest.fixture
def store(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return ClinicalStore(tmp_path)


@pytest.fixture
def seeded(store):
    save_request(store)
    save_sample(store, "2026-02-10", value="80")
    save_sample(store, "2025-08-01", value="60")
    save_sample(store, "2026-02-10", name="TSH", value="2.1", unit="mUI/L")
    return store


def app_for(store, lookups: Lookups | None = None, *, research: bool = True):
    app = FastAPI()
    options = {}
    if lookups is not None and research:
        options = {"mention_lookup": lookups.mention_lookup, "item_status": lookups.item_status}
    app.include_router(create_exam_plan_router(store, now=lambda: NOW, **options))
    return app


def answer(response):
    status, _headers, raw = response
    return status, (json.loads(raw) if raw else None)


def get(app, zone=EAST, **options):
    query = {"timezone": zone} if zone is not None else None
    return answer(request(app, "GET", PLAN_ROUTE, query=query, **options))


def put(app, key, body, zone=EAST, **options):
    query = {"timezone": zone} if zone is not None else None
    return answer(request(app, "PUT", f"{PLAN_ROUTE}/{key}", query=query, data=body, **options))


def delete(app, key, **options):
    return answer(request(app, "DELETE", f"{PLAN_ROUTE}/{key}", **options))


# --------------------------------------------------------------------------- boundary


def test_reads_and_writes_need_this_computer_and_the_same_origin(store):
    app = app_for(store)
    for bad in (
        {"peer": "192.0.2.10"},
        {"headers": {"host": "synthetic.example.invalid:3110"}},
        {"origin": "https://synthetic.example.invalid"},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        assert get(app, **bad)[0] == 403, bad
        assert put(app, "ferritin", {"mode": "none"}, **bad)[0] == 403, bad
        assert delete(app, "ferritin", **bad)[0] == 403, bad
    # A read may come without an Origin; a write may not.
    assert get(app, origin=None)[0] == 200
    assert put(app, "ferritin", {"mode": "none"}, origin=None)[0] == 403
    assert delete(app, "ferritin", origin=None)[0] == 403
    assert store.exam_plans() == {}


def test_the_time_zone_is_required_and_never_echoed(store):
    app = app_for(store)
    for query in (
        None,
        {"timezone": ""},
        {"timezone": "Mars/Base"},
        {"timezone": "America"},
        {"timezone": "../" + CANARY},
        [("timezone", EAST), ("timezone", WEST)],
    ):
        for status, body in (
            answer(request(app, "GET", PLAN_ROUTE, query=query)),
            answer(
                request(app, "PUT", f"{PLAN_ROUTE}/ferritin", query=query, data={"mode": "none"})
            ),
        ):
            assert (status, body) == (422, {"detail": BAD_TIMEZONE}), query
    assert store.exam_plans() == {}


def test_unknown_exams_are_404_and_nothing_is_written(store):
    app = app_for(store)
    for key in ("not_an_exam", "Ferritin", "ferritin%20", "a" * 65, CANARY):
        assert put(app, key, {"mode": "none"}) == (404, {"detail": UNKNOWN_EXAM}), key
        assert delete(app, key) == (404, {"detail": UNKNOWN_EXAM}), key
    assert delete(app, "ferritin") == (404, {"detail": NO_PLAN})
    assert store.exam_plans() == {}


# --------------------------------------------------------------------------- GET


def test_the_payload_has_the_page_contract(seeded):
    status, body = get(app_for(seeded))
    assert status == 200
    assert list(body) == TOP_KEYS
    assert body["today"] == "2026-03-02"
    # Tests with a result or a request, in key order (never by state, ER5).
    assert list(body["tests"]) == ["ferritin", "full_blood_count", "lipid_panel", "tsh"]
    ferritin = body["tests"]["ferritin"]
    assert list(ferritin) == TEST_KEYS
    assert (ferritin["name"], ferritin["group"], ferritin["is_panel"]) == (
        "Ferritin",
        "iron",
        False,
    )
    assert list(ferritin["last"]) == LAST_KEYS
    assert (ferritin["last"]["date"], ferritin["last"]["value"]) == ("2026-02-10", "80")
    assert ferritin["samples"] == 2 and ferritin["plan"] is None and ferritin["pending"] == []
    following = ferritin["next"]
    assert (following["date"], following["state"], following["source"]) == (
        "2026-05-10",
        "upcoming",
        "request",
    )
    assert following["retracted_choice"] is False and following["newer_request"] is None
    # ER6: the request behind a date always carries its title, date, page and phrase.
    request_view = following["request"]
    assert {key: request_view[key] for key in ("title", "date", "source_page", "source_text")} == {
        "title": "Synthetic request",
        "date": "2026-01-31",
        "source_page": 1,
        "source_text": "a cada 3 meses",
    }
    panel = body["tests"]["lipid_panel"]
    assert (panel["is_panel"], panel["last"], panel["samples"]) == (True, None, 0)
    # The checklist is the status checklist, unchanged.
    assert body["checklist"] == seeded.status()["followup"]
    assert body["calendar"] == {"has_tests": True}
    # Change figures: keyed by result id, and by each test's first result id in panels order.
    firsts = [
        test["results"][0]["id"] for group in seeded.panels()["groups"] for test in group["tests"]
    ]
    assert list(body["variation"]) == firsts
    assert body["variation"][ferritin["last"]["result_id"]]["from_previous"]["absolute"] == "+20"
    every_result = {
        result["id"]
        for group in seeded.panels()["groups"]
        for test in group["tests"]
        for result in test["results"]
    }
    assert set(body["changes"]) == every_result
    # No count or list of passed dates anywhere (ER5).
    assert "passed" not in json.dumps({key: body[key] for key in ("today", "calendar")})


def test_today_is_the_owner_local_date(seeded):
    assert get(app_for(seeded), zone=EAST)[1]["today"] == "2026-03-02"
    assert get(app_for(seeded), zone=WEST)[1]["today"] == "2026-03-01"


def test_an_empty_record_answers_an_empty_plan(store):
    assert get(app_for(store)) == (
        200,
        {
            "today": "2026-03-02",
            "tests": {},
            "changes": {},
            "variation": {},
            "checklist": [],
            "calendar": {"has_tests": False},
        },
    )


def test_a_member_lists_the_panel_it_inherits_from(store):
    save_sample(store, "2026-02-01", name="Colesterol LDL", value="3.1", unit="mmol/L")
    app = app_for(store)
    assert put(app, "lipid_panel", {"mode": "interval", "every": 6, "unit": "months"})[0] == 200
    tests = get(app)[1]["tests"]
    assert tests["ldl"]["next"]["inherited_from"] == "lipid_panel"
    assert tests["lipid_panel"]["name"] == "Lipid panel"
    assert tests["lipid_panel"]["plan"]["mode"] == "interval"


class FakeStore:
    """The contract reads the GET payload uses, with pending values and a damaged plan."""

    def __init__(self, plans=None):
        self.plans = plans or {}

    def status(self):
        return {
            "documents": [
                {
                    "id": "d" * 32,
                    "title": "Synthetic lab",
                    "date": "2026-02-01",
                    "pending_count": 2,
                },
                {"id": "e" * 32, "title": "Synthetic other", "date": None, "pending_count": 0},
            ],
            "results": [],
            "followup": [],
        }

    def review(self, identifier):
        assert identifier == "d" * 32, "only documents with pending values are read"
        return {
            "candidates": [
                {
                    "exam_key": "ferritin",
                    "name": "Ferritina",
                    "value": "91",
                    "date": "2026-02-20",
                    "source": "model",
                },
                {
                    "exam_key": "ferritin",
                    "name": "Ferritina",
                    "value": "92",
                    "date": "2026-02-20",
                    "source": "model",
                    "approved": True,
                },
            ]
        }

    def panels(self):
        return {"groups": []}

    def exam_plans(self):
        return self.plans


def test_values_waiting_for_review_show_as_a_line_without_the_number():
    status, body = get(app_for(FakeStore()))
    assert status == 200
    ferritin = body["tests"]["ferritin"]
    assert ferritin["pending"] == [
        {
            "document_id": "d" * 32,
            "title": "Synthetic lab",
            "count": 1,
            "ai_only": True,
            "date": "2026-02-20",
        }
    ]
    assert "91" not in json.dumps(ferritin) and ferritin["last"] is None


def test_a_damaged_stored_plan_is_a_storage_503_not_a_500():
    app = app_for(FakeStore({"ferritin": {"mode": "interval", "set_on": "2026-03-01"}}))
    assert get(app) == (503, {"detail": STORAGE_UNREADABLE})


# --------------------------------------------------------------------------- PUT and DELETE


def test_an_owner_interval_is_saved_with_the_owner_local_today(seeded):
    app = app_for(seeded)
    status, entry = put(app, "ferritin", {"mode": "interval", "every": 2, "unit": "months"})
    assert status == 200
    assert entry == get(app)[1]["tests"]["ferritin"]
    assert entry["plan"] == {
        "mode": "interval",
        "every": 2,
        "unit": "months",
        "interval_source": "owner",
        "target_date": None,
        "set_on": "2026-03-02",
        "evidence": None,
    }
    assert (entry["next"]["source"], entry["next"]["date"], entry["next"]["set_on"]) == (
        "owner",
        "2026-04-10",
        "2026-03-02",
    )
    assert seeded.exam_plans()["ferritin"]["set_on"] == "2026-03-02"
    # The same instant in Pago Pago is still 1 March.
    assert put(app, "ferritin", {"mode": "none"}, zone=WEST)[1]["plan"]["set_on"] == "2026-03-01"


def test_a_typed_date_runs_from_the_owner_today_for_five_years(store):
    app = app_for(store)
    body = {"mode": "date", "date": "2026-03-01"}
    # 1 March has passed in Melbourne but is today in Pago Pago.
    assert put(app, "tsh", body, zone=EAST) == (422, {"detail": WINDOW})
    status, entry = put(app, "tsh", body, zone=WEST)
    assert status == 200
    assert entry["plan"]["target_date"] == "2026-03-01"
    assert (entry["next"]["state"], entry["next"]["typed_date"]) == ("today", "2026-03-01")
    assert put(app, "tsh", {"mode": "date", "date": "2031-03-02"})[0] == 200
    assert put(app, "tsh", {"mode": "date", "date": "2031-03-03"}) == (422, {"detail": WINDOW})
    for typed in ("2026-02-30", "2026-3-9", "02/03/2027", 20270302, None, CANARY):
        assert put(app, "tsh", {"mode": "date", "date": typed}) == (422, {"detail": BAD_DATE})
    assert store.exam_plans()["tsh"]["target_date"] == "2031-03-02"


def test_no_next_date_and_removal(store):
    app = app_for(store)
    status, entry = put(app, "ferritin", {"mode": "none"})
    assert status == 200
    assert entry["plan"]["mode"] == "none" and entry["next"]["source"] == "none"
    assert delete(app, "ferritin") == (204, None)
    assert store.exam_plans() == {}
    assert delete(app, "ferritin") == (404, {"detail": NO_PLAN})


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({}, BAD_PLAN),
        ({"mode": "weekly"}, BAD_PLAN),
        ({"mode": None}, BAD_PLAN),
        ({"mode": "none", "every": 1}, BAD_PLAN),
        ({"mode": "date"}, BAD_PLAN),
        ({"mode": "date", "date": "2026-06-01", "unit": "days"}, BAD_PLAN),
        ({"mode": "interval", "every": 2}, BAD_PLAN),
        ({"mode": "interval", "every": 2, "unit": "months", "date": "2026-06-01"}, BAD_PLAN),
        ({"mode": "interval", "every": True, "unit": "months"}, LIMITS),
        ({"mode": "interval", "every": "2", "unit": "months"}, LIMITS),
        ({"mode": "interval", "every": 2.0, "unit": "months"}, LIMITS),
        ({"mode": "interval", "every": 61, "unit": "months"}, LIMITS),
        ({"mode": "interval", "every": 0, "unit": "days"}, LIMITS),
        ({"mode": "interval", "every": 2, "unit": "fortnights"}, LIMITS),
    ],
)
def test_bad_bodies_are_422_with_a_fixed_message(store, body, detail):
    assert put(app_for(store, Lookups()), "ferritin", body) == (422, {"detail": detail})
    assert store.exam_plans() == {}


def test_a_client_quote_or_snapshot_is_refused(store):
    lookups = Lookups()
    app = app_for(store, lookups)
    for extra in (
        {"quote": CANARY},
        {"evidence": evidence()},
        {"set_on": "2020-01-01"},
        {"interval_source": "evidence"},
    ):
        body = {"mode": "interval", "every": 4, "unit": "months", "mention_id": MENTION, **extra}
        status, answered = put(app, "ferritin", body)
        assert (status, answered) == (422, {"detail": "Invalid clinical record fields"}), extra
    assert lookups.mention_calls == [] and store.exam_plans() == {}


def test_bodies_must_be_small_json(store):
    app = app_for(store)
    raw = json.dumps({"mode": "none", "pad": "x" * 5000}).encode()
    assert (
        answer(request(app, "PUT", f"{PLAN_ROUTE}/ferritin", query={"timezone": EAST}, data=raw))[0]
        == 413
    )
    status, _body = answer(
        request(
            app,
            "PUT",
            f"{PLAN_ROUTE}/ferritin",
            query={"timezone": EAST},
            data=b"mode=none",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    )
    assert status == 415
    assert (
        answer(request(app, "PUT", f"{PLAN_ROUTE}/ferritin", query={"timezone": EAST}, data=b"[]"))[
            0
        ]
        == 422
    )
    assert store.exam_plans() == {}


# --------------------------------------------------------------------------- evidence


def chosen(every=4) -> dict:
    return {"mode": "interval", "every": every, "unit": "months", "mention_id": MENTION}


def test_a_chosen_mention_stores_the_library_snapshot(seeded):
    lookups = Lookups()
    app = app_for(seeded, lookups)
    status, entry = put(app, "ferritin", chosen())
    assert status == 200
    assert lookups.mention_calls == [MENTION]
    assert entry["plan"]["interval_source"] == "evidence"
    assert entry["plan"]["evidence"] == evidence()
    assert entry["next"]["source"] == "evidence" and entry["next"]["evidence"] == evidence()
    assert seeded.exam_plans()["ferritin"]["evidence"] == evidence()


def test_the_number_must_lie_within_the_mention(store):
    lookups = Lookups()
    app = app_for(store, lookups)
    assert put(app, "ferritin", chosen(every=7)) == (422, {"detail": OUTSIDE})
    days = {**chosen(), "unit": "weeks"}
    assert put(app, "ferritin", days) == (422, {"detail": OUTSIDE})
    assert store.exam_plans() == {}


def test_without_research_a_mention_is_503_research_unavailable(store):
    app = app_for(store, Lookups(), research=False)
    assert put(app, "ferritin", chosen()) == (503, RESEARCH_UNAVAILABLE)
    # A typed interval still works.
    assert put(app, "ferritin", {"mode": "interval", "every": 4, "unit": "months"})[0] == 200
    assert store.exam_plans()["ferritin"]["interval_source"] == "owner"


@pytest.mark.parametrize(
    "answered",
    [
        RuntimeError(CANARY),
        ConnectionError("synthetic"),
        {"topic_key": "exam:ferritin"},
        {key: value for key, value in library().items() if key != "topic_key"},
        library(extra=CANARY),
        library(mention_id="5e5e0000-0000-4000-8000-000000000002"),
        library(quote="too short"),
        library(every_low="3"),
        ["not", "a", "mapping"],
    ],
)
def test_a_failing_or_unusable_library_answer_is_503(store, answered):
    lookups = Lookups(mention=answered)
    status, body = put(app_for(store, lookups), "ferritin", chosen())
    assert (status, body) == (503, RESEARCH_UNAVAILABLE)
    assert CANARY not in json.dumps(body)
    assert store.exam_plans() == {}


def test_a_missing_or_foreign_mention_is_422(store):
    assert put(app_for(store, Lookups(mention="missing")), "ferritin", chosen()) == (
        422,
        {"detail": BAD_MENTION},
    )
    foreign = Lookups(mention=library(topic_key="exam:tsh"))
    assert put(app_for(store, foreign), "ferritin", chosen()) == (422, {"detail": BAD_MENTION})
    malformed = Lookups()
    app = app_for(store, malformed)
    for mention_id in (MENTION.upper(), "5e5e0000", 7, None, MENTION + " "):
        body = {**chosen(), "mention_id": mention_id}
        assert put(app, "ferritin", body) == (422, {"detail": BAD_MENTION}), mention_id
    assert malformed.mention_calls == []
    assert store.exam_plans() == {}


@pytest.mark.parametrize(
    ("status", "retracted"),
    [
        ("retracted", True),
        ("withdrawn", True),
        ("active", False),
        (None, False),
        (RuntimeError(CANARY), False),
    ],
)
def test_retracted_choice_follows_the_item_status(seeded, status, retracted):
    lookups = Lookups(status=status)
    app = app_for(seeded, lookups)
    assert put(app, "ferritin", chosen())[0] == 200
    lookups.status_calls.clear()
    tests = get(app)[1]["tests"]
    assert tests["ferritin"]["next"]["retracted_choice"] is retracted
    assert all(not tests[key]["next"]["retracted_choice"] for key in tests if key != "ferritin")
    # Only the chosen publication is looked up, once a request.
    assert lookups.status_calls == ["pmid:31000001"]


def test_without_research_no_choice_reads_retracted(seeded):
    seeded.save_exam_plan(
        "ferritin",
        {
            "mode": "interval",
            "every": 4,
            "unit": "months",
            "interval_source": "evidence",
            "set_on": "2026-03-01",
            "evidence": evidence(),
        },
    )
    assert (
        get(app_for(seeded, research=False))[1]["tests"]["ferritin"]["next"]["retracted_choice"]
        is False
    )


def test_assemble_reads_only_contract_methods(seeded):
    payload = assemble(seeded, date(2026, 3, 2))
    assert list(payload) == TOP_KEYS
    assert exam_plan_routes.RETRACTED_STATUSES == {"retracted", "withdrawn"}


# --------------------------------------------------------------------------- owner app


@contextmanager
def owner_app(tmp_path, monkeypatch, *, unavailable=False):
    home = tmp_path / "profile"
    config = local_sync.create_profile(home, "127.0.0.1/32", 8743)
    if unavailable:
        monkeypatch.setattr(
            local_sync, "ClinicalStore", lambda _home: local_sync.UnavailableStore()
        )
    yield local_sync.create_app(home, config, owner=True), home


def test_the_owner_app_mounts_the_routes_and_the_page_script(tmp_path, monkeypatch):
    with owner_app(tmp_path, monkeypatch) as (app, _home):
        status, headers, raw = request(app, "GET", "/exam-plan.js", origin=None)
        assert status == 200
        assert headers[b"content-type"].startswith(b"text/javascript")
        assert raw.startswith(b'"use strict"') and b"window.HealthExamPlan" in raw
        assert answer(request(app, "GET", PLAN_ROUTE, query={"timezone": "UTC"}))[0] == 200
        status, entry = answer(
            request(
                app,
                "PUT",
                f"{PLAN_ROUTE}/ferritin",
                query={"timezone": "UTC"},
                data={"mode": "interval", "every": 3, "unit": "months"},
            )
        )
        assert status == 200 and entry["plan"]["interval_source"] == "owner"
        # The app's middleware refuses another origin before the route runs.
        refused = request(app, "DELETE", f"{PLAN_ROUTE}/ferritin", origin="http://127.0.0.1:3111")
        assert refused[0] == 403
        assert answer(request(app, "DELETE", f"{PLAN_ROUTE}/ferritin")) == (204, None)


def test_the_owner_app_without_research_answers_503_for_a_mention(tmp_path, monkeypatch):
    with owner_app(tmp_path, monkeypatch) as (app, _home):
        status, body = answer(
            request(app, "PUT", f"{PLAN_ROUTE}/ferritin", query={"timezone": "UTC"}, data=chosen())
        )
        assert (status, body) == (503, RESEARCH_UNAVAILABLE)


def test_the_owner_app_lookups_read_the_research_ui_store(tmp_path, monkeypatch):
    """The contract EXAMS-09 fills in: ui_store functions over one research connection."""
    from api.research import routes, ui_store

    calls = []

    class Runtime:
        def __init__(self, profile):
            calls.append(("runtime", profile))

        def ready(self):
            calls.append(("ready",))

        @contextmanager
        def connect(self):
            yield "connection"

    def mention_snapshot(conn, mention_id):
        calls.append(("mention", conn, mention_id))
        return library()

    def item_status(conn, canonical_key):
        calls.append(("status", conn, canonical_key))
        return "retracted"

    monkeypatch.setattr(routes, "RUNTIME_FACTORY", Runtime)
    monkeypatch.setattr(ui_store, "mention_snapshot", mention_snapshot, raising=False)
    monkeypatch.setattr(ui_store, "item_status", item_status, raising=False)
    with owner_app(tmp_path, monkeypatch) as (app, home):
        # The research router builds its own runtime; the lookups build theirs on first use.
        calls.clear()
        status, entry = answer(
            request(app, "PUT", f"{PLAN_ROUTE}/ferritin", query={"timezone": "UTC"}, data=chosen())
        )
        assert status == 200 and entry["plan"]["evidence"] == evidence()
        assert entry["next"]["retracted_choice"] is True
        assert get(app, zone="UTC")[1]["tests"]["ferritin"]["next"]["retracted_choice"] is True
    assert calls[0] == ("runtime", home)
    assert ("mention", "connection", UUID(MENTION)) in calls
    assert ("status", "connection", "pmid:31000001") in calls
    # One runtime for every lookup of the process, checked before each use.
    assert [call for call in calls if call[0] == "runtime"] == [("runtime", home)]
    assert calls.count(("ready",)) == 3


def test_the_owner_app_answers_the_storage_503(tmp_path, monkeypatch):
    unavailable = {"detail": "Local storage unavailable", "storage": "unavailable"}
    with owner_app(tmp_path, monkeypatch, unavailable=True) as (app, _home):
        assert answer(request(app, "GET", PLAN_ROUTE, query={"timezone": "UTC"})) == (
            503,
            unavailable,
        )
        assert answer(
            request(
                app,
                "PUT",
                f"{PLAN_ROUTE}/ferritin",
                query={"timezone": "UTC"},
                data={"mode": "none"},
            )
        ) == (503, unavailable)
        assert answer(request(app, "DELETE", f"{PLAN_ROUTE}/ferritin")) == (503, unavailable)
