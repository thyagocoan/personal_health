"""EXAMS-04: next dates for exams (PANEL_EXAM_PLANNING.md 3.2 and 4). Synthetic values only."""

from __future__ import annotations

import ast
import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from api import exam_plan, personal_clinical

TODAY = date(2026, 12, 12)
SOURCE = Path(exam_plan.__file__)

# 3.5: no word that judges or schedules, in any key or code this module returns.
BANNED = (
    "overdue", "due", "late", "missed", "behind", "urgent", "soon", "on track", "up to date",
    "normal", "abnormal", "healthy", "good", "bad", "better", "worse", "improving", "worsening",
    "concerning", "risk", "warning", "alert", "safe", "should", "need to", "recommended",
)  # fmt: skip
BANNED_PATTERN = re.compile(r"\b(?:" + "|".join(map(re.escape, BANNED)) + r")\b", re.IGNORECASE)


def item(exam_key, document_id="doc-a", day="2026-06-01", recurrence=None, override=None):
    """A checklist item as ``status()["followup"]`` lists it."""
    return {
        "id": f"item-{document_id}-{exam_key}",
        "label": "Synthetic request item",
        "status": "recommended",
        "exam_key": exam_key,
        "document_id": document_id,
        "source_document": {"id": document_id, "title": "Request one", "date": day},
        "recurrence": (
            None
            if recurrence is None
            else {
                "every": recurrence[0],
                "unit": recurrence[1],
                "source_text": "repeat in three months",
                "source_page": 1,
                "scope": "exam",
                "document_id": document_id,
                "document_date": day,
            }
        ),
        "override": None if override is None else {"every": override[0], "unit": override[1]},
    }


def interval_plan(every, unit, set_on="2026-05-01", source="owner", evidence=None):
    return {
        "mode": "interval",
        "every": every,
        "unit": unit,
        "interval_source": source,
        "target_date": None,
        "set_on": set_on,
        "evidence": evidence,
    }


def date_plan(target, set_on="2026-12-01"):
    return {"mode": "date", "target_date": target, "set_on": set_on}


def resolve(exam_key, *, latest=None, plans=None, requests=(), today=TODAY):
    return exam_plan.resolve(
        exam_key, today=today, latest=latest or {}, plans=plans or {}, requests=requests
    )


def strings(value):
    """Every key and string value in a payload, recursively."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from strings(inner)
    elif isinstance(value, list | tuple):
        for inner in value:
            yield from strings(inner)
    elif isinstance(value, str):
        yield value


def assert_no_banned_words(payload):
    for text in strings(payload):
        assert not BANNED_PATTERN.search(text.replace("_", " ")), text


# --------------------------------------------------------------------------- arithmetic


@pytest.mark.parametrize(
    ("start", "every", "unit", "expected"),
    [
        ("2026-01-31", 1, "months", "2026-02-28"),
        ("2024-01-31", 1, "months", "2024-02-29"),  # leap year
        ("2026-03-31", 1, "months", "2026-04-30"),
        ("2026-08-31", 6, "months", "2027-02-28"),
        ("2026-12-15", 1, "months", "2027-01-15"),  # year boundary
        ("2026-11-30", 3, "months", "2027-02-28"),
        ("2024-02-29", 1, "years", "2025-02-28"),
        ("2024-02-29", 4, "years", "2028-02-29"),
        ("2026-12-31", 2, "weeks", "2027-01-14"),
        ("2024-02-28", 1, "days", "2024-02-29"),
        ("2025-02-28", 1, "days", "2025-03-01"),
        ("2026-01-01", 60, "months", "2031-01-01"),
    ],
)
def test_add_interval_month_end_and_leap_years(start, every, unit, expected):
    result = exam_plan.add_interval(date.fromisoformat(start), every, unit)
    assert result == date.fromisoformat(expected)
    # The existing implementation gives the same dates, so no stored date moves (6.2 alias).
    assert personal_clinical.add_interval(date.fromisoformat(start), every, unit) == result


def test_add_interval_refuses_an_unknown_unit():
    with pytest.raises(ValueError):
        exam_plan.add_interval(TODAY, 1, "fortnights")


# --------------------------------------------------------------------------- today


def test_local_today_follows_the_browser_zone_on_the_same_instant():
    instant = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)
    east = exam_plan.local_today(instant, "Pacific/Kiritimati")  # UTC+14
    west = exam_plan.local_today(instant, "Pacific/Pago_Pago")  # UTC-11
    assert (east, west) == (date(2026, 12, 13), date(2026, 12, 12))
    plans = {"tsh": date_plan("2026-12-13")}
    assert resolve("tsh", plans=plans, today=east)["state"] == "today"
    assert resolve("tsh", plans=plans, today=west)["state"] == "upcoming"


@pytest.mark.parametrize(
    "zone", ["", "Mars/Base", "America", "../etc/passwd", "Europe/London\n", None, "x" * 65]
)
def test_local_today_refuses_unknown_zones(zone):
    with pytest.raises(ValueError):
        exam_plan.local_today(datetime(2026, 12, 12, tzinfo=UTC), zone)


def test_local_today_refuses_a_naive_instant():
    with pytest.raises(ValueError):
        exam_plan.local_today(datetime(2026, 12, 12, 9, 0), "Europe/London")


@pytest.mark.parametrize("today", [datetime(2026, 12, 12, tzinfo=UTC), "2026-12-12", None])
def test_resolve_takes_today_only_as_a_date(today):
    with pytest.raises(TypeError):
        resolve("tsh", today=today)


# --------------------------------------------------------------------------- precedence


PRECEDENCE = [
    pytest.param(
        "tsh",
        {"tsh": interval_plan(6, "months")},
        [item("tsh", recurrence=(3, "months"), override=(4, "months"))],
        {"source": "owner", "every": 6, "unit": "months", "legacy_override": False},
        id="1-plan-beats-override-and-request",
    ),
    pytest.param(
        "tsh",
        {},
        [item("tsh", recurrence=(3, "months"), override=(4, "months"))],
        {"source": "request", "every": 4, "unit": "months", "legacy_override": True},
        id="2-legacy-override-beats-request",
    ),
    pytest.param(
        "tsh",
        {},
        [item("tsh", recurrence=(3, "months"))],
        {"source": "request", "every": 3, "unit": "months", "legacy_override": False},
        id="3-request-interval",
    ),
    pytest.param(
        "ldl",
        {"lipid_panel": interval_plan(1, "years")},
        [],
        {"source": "owner", "every": 1, "unit": "years", "inherited_from": "lipid_panel"},
        id="4-panel-plan",
    ),
    pytest.param(
        "ldl",
        {},
        [item("lipid_panel", recurrence=(6, "months"), override=(9, "months"))],
        {"source": "request", "every": 9, "legacy_override": True, "inherited_from": "lipid_panel"},
        id="4-panel-legacy-override",
    ),
    pytest.param(
        "ldl",
        {"lipid_panel": interval_plan(1, "years")},
        [item("ldl", recurrence=(3, "months"))],
        {"source": "request", "every": 3, "inherited_from": None},
        id="own-request-beats-panel-plan",
    ),
    pytest.param(
        "ldl",
        {"lipid_panel": {"mode": "none", "set_on": "2026-05-01"}},
        [],
        {"source": "none", "state": "none", "inherited_from": "lipid_panel"},
        id="4-panel-chose-no-date",
    ),
    pytest.param(
        "tsh",
        {"glucose": interval_plan(6, "months")},
        [item("tsh")],
        {"source": None, "state": "none", "date": None, "inherited_from": None},
        id="5-nothing",
    ),
    pytest.param(
        "lipid_panel",
        {"ldl": interval_plan(6, "months")},
        [],
        {"source": None, "state": "none"},
        id="panel-does-not-inherit-from-a-member",
    ),
]


@pytest.mark.parametrize(("exam_key", "plans", "requests", "expected"), PRECEDENCE)
def test_precedence(exam_key, plans, requests, expected):
    latest = {"tsh": date(2026, 3, 3), "ldl": date(2026, 3, 3)}
    result = resolve(exam_key, latest=latest, plans=plans, requests=requests)
    assert {key: result[key] for key in expected} == expected
    assert_no_banned_words(result)


def test_an_invalid_legacy_override_falls_through_to_the_printed_interval():
    requests = [item("tsh", recurrence=(3, "months"), override=(0, "months"))]
    result = resolve("tsh", requests=requests)
    assert (result["every"], result["legacy_override"]) == (3, False)


def test_the_newest_request_item_wins_when_two_are_given():
    requests = [
        item("tsh", "doc-old", "2026-01-01", recurrence=(12, "months")),
        item("tsh", "doc-new", "2026-06-01", recurrence=(3, "months")),
    ]
    result = resolve("tsh", requests=requests)
    assert result["request"]["document_id"] == "doc-new"
    assert result["date"] == "2026-09-01"


def test_request_view_carries_the_quote_and_the_printed_interval():
    requests = [item("tsh", recurrence=(3, "months"), override=(4, "months"))]
    request = resolve("tsh", requests=requests)["request"]
    assert request == {
        "item_id": "item-doc-a-tsh",
        "document_id": "doc-a",
        "title": "Request one",
        "date": "2026-06-01",
        "every": 3,
        "unit": "months",
        "source_text": "repeat in three months",
        "source_page": 1,
        "scope": "exam",
    }


# --------------------------------------------------------------------------- anchors


ANCHORS = [
    pytest.param(
        {"tsh": interval_plan(6, "months")},
        [item("tsh", day="2026-06-01", recurrence=(3, "months"))],
        {"tsh": "2026-03-03"},
        ("2026-09-03", "2026-03-03", "sample", "passed"),
        id="plan-counts-from-the-sample-not-the-later-request",
    ),
    pytest.param(
        {},
        [item("tsh", day="2026-06-01", recurrence=(3, "months"))],
        {"tsh": "2026-03-03"},
        ("2026-09-01", "2026-06-01", "request", "passed"),
        id="request-counts-from-the-later-request-date",
    ),
    pytest.param(
        {},
        [item("tsh", day="2026-06-01", recurrence=(6, "months"))],
        {"tsh": "2026-08-31"},
        ("2027-02-28", "2026-08-31", "sample", "upcoming"),
        id="request-counts-from-a-later-sample-month-end",
    ),
    pytest.param(
        {},
        [item("tsh", day="2026-06-01", recurrence=(6, "months"))],
        {"tsh": "2026-06-01"},
        ("2026-12-01", "2026-06-01", "sample", "passed"),
        id="request-and-sample-on-the-same-day",
    ),
    pytest.param(
        {},
        [item("tsh", day=None, recurrence=(1, "years"))],
        {"tsh": "2026-12-12"},
        ("2027-12-12", "2026-12-12", "sample", "upcoming"),
        id="request-without-a-date",
    ),
    pytest.param(
        {},
        [item("tsh", day="2026-06-12", recurrence=(6, "months"))],
        {},
        ("2026-12-12", "2026-06-12", "request", "today"),
        id="request-without-a-sample-keeps-todays-anchor",
    ),
    pytest.param(
        {"lipid_panel": interval_plan(1, "years")},
        [],
        {"ldl": "2024-02-29", "hdl": "2023-01-10"},
        ("2025-02-28", "2024-02-29", "sample", "passed"),
        id="panel-plan-counts-from-the-newest-member-sample",
    ),
    pytest.param(
        {"lipid_panel": interval_plan(1, "years")},
        [],
        {"hdl": "2026-02-01", "ldl": date(2026, 1, 1)},
        ("2027-02-01", "2026-02-01", "sample", "upcoming"),
        id="member-anchor-uses-another-member",
    ),
]


@pytest.mark.parametrize(("plans", "requests", "latest", "expected"), ANCHORS)
def test_anchors(plans, requests, latest, expected):
    exam_key = "ldl" if "lipid_panel" in plans else "tsh"
    result = resolve(exam_key, latest=latest, plans=plans, requests=requests)
    assert (result["date"], result["anchor_date"], result["anchor_kind"], result["state"]) == (
        expected
    )


@pytest.mark.parametrize(
    ("plans", "requests"),
    [
        ({"tsh": interval_plan(6, "months")}, [item("tsh", recurrence=(3, "months"))]),
        ({"tsh": interval_plan(1, "years", source="evidence", evidence={"mention_id": "m"})}, []),
        ({}, [item("tsh", day=None, recurrence=(3, "months"))]),
    ],
)
def test_an_interval_without_a_sample_gives_no_date(plans, requests):
    result = resolve("tsh", latest={"glucose": "2026-01-01"}, plans=plans, requests=requests)
    assert result["state"] == "no_sample"
    assert result["date"] is None and result["anchor_date"] is None
    assert result["every"] is not None and result["unit"] is not None


# --------------------------------------------------------------------------- states


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("2026-06-13", ("2026-12-13", "upcoming")),
        ("2026-06-12", ("2026-12-12", "today")),
        ("2026-06-11", ("2026-12-11", "passed")),
    ],
)
def test_interval_states(sample, expected):
    result = resolve("tsh", latest={"tsh": sample}, plans={"tsh": interval_plan(6, "months")})
    assert (result["date"], result["state"]) == expected


@pytest.mark.parametrize(
    ("target", "state"),
    [("2027-03-01", "upcoming"), ("2026-12-12", "today"), ("2026-12-05", "passed")],
)
def test_typed_date_states(target, state):
    result = resolve("tsh", plans={"tsh": date_plan(target, set_on="2026-11-01")})
    assert result == {
        **result,
        "date": target,
        "typed_date": target,
        "state": state,
        "source": "date",
        "every": None,
        "anchor_date": None,
    }


DATE_USED = [
    pytest.param("2027-02-20", "2027-01-10", "date_used", id="sample-after-set-on"),
    pytest.param("2027-01-10", "2027-01-10", "upcoming", id="sample-on-set-on-day"),
    pytest.param("2027-01-09", "2027-01-10", "upcoming", id="sample-before-set-on"),
    pytest.param("2027-03-05", "2027-01-10", "date_used", id="sample-after-the-typed-date"),
]


@pytest.mark.parametrize(("sample", "set_on", "state"), DATE_USED)
def test_a_typed_date_is_used_only_by_a_sample_after_the_day_it_was_typed(sample, set_on, state):
    plans = {"tsh": date_plan("2027-03-01", set_on=set_on)}
    result = resolve("tsh", latest={"tsh": sample}, plans=plans, today=date(2027, 1, 12))
    assert result["state"] == state
    assert result["typed_date"] == "2027-03-01"
    assert result["set_on"] == set_on  # ER3: the day the date was typed
    if state == "date_used":
        # No date is left for the calendar; the sample that used it is the anchor.
        assert result["date"] is None
        assert (result["anchor_date"], result["anchor_kind"]) == (sample, "sample")
    else:
        assert result["date"] == "2027-03-01"


def test_a_member_sample_uses_up_the_panels_typed_date():
    plans = {"lipid_panel": date_plan("2027-03-01", set_on="2027-01-10")}
    result = resolve("hdl", latest={"ldl": "2027-02-20"}, plans=plans, today=date(2027, 2, 21))
    assert (result["state"], result["inherited_from"], result["date"], result["set_on"]) == (
        "date_used",
        "lipid_panel",
        None,
        "2027-01-10",
    )


def test_mode_none_wins_over_a_request_interval():
    plans = {"tsh": {"mode": "none", "set_on": "2026-05-01"}}
    requests = [item("tsh", day="2026-04-01", recurrence=(3, "months"))]
    result = resolve("tsh", latest={"tsh": "2026-03-03"}, plans=plans, requests=requests)
    assert (result["state"], result["source"], result["date"]) == ("none", "none", None)


def test_evidence_plan_carries_its_snapshot():
    evidence = {"mention_id": "mention-1", "quote": "a synthetic quote", "unit": "months"}
    plans = {"tsh": interval_plan(6, "months", source="evidence", evidence=evidence)}
    result = resolve("tsh", latest={"tsh": "2026-03-03"}, plans=plans)
    assert (result["source"], result["evidence"], result["date"]) == (
        "evidence",
        evidence,
        "2026-09-03",
    )


def test_states_and_sources_stay_in_their_closed_sets():
    cases = [*PRECEDENCE, *ANCHORS]
    for case in cases:
        values = case.values
        exam_key = values[0] if isinstance(values[0], str) else "tsh"
        plans, requests = (values[1], values[2]) if isinstance(values[0], str) else values[:2]
        result = resolve(exam_key, latest={"tsh": "2026-01-01"}, plans=plans, requests=requests)
        assert result["state"] in exam_plan.STATES
        assert result["source"] in (*exam_plan.SOURCES, None)
        assert result["anchor_kind"] in (*exam_plan.ANCHOR_KINDS, None)


# --------------------------------------------------------------------------- newer request


NEWER = [
    pytest.param(
        interval_plan(6, "months", set_on="2026-05-01"),
        item("tsh", day="2026-06-01", recurrence=(3, "months")),
        True,
        id="newer-and-different",
    ),
    pytest.param(
        interval_plan(3, "months", set_on="2026-05-01"),
        item("tsh", day="2026-06-01", recurrence=(3, "months")),
        False,
        id="newer-but-same-interval",
    ),
    pytest.param(
        interval_plan(6, "months", set_on="2026-06-01"),
        item("tsh", day="2026-06-01", recurrence=(3, "months")),
        False,
        id="dated-on-the-day-the-plan-was-saved",
    ),
    pytest.param(
        interval_plan(6, "months", set_on="2026-07-01"),
        item("tsh", day="2026-06-01", recurrence=(3, "months")),
        False,
        id="older-request",
    ),
    pytest.param(
        interval_plan(6, "months", set_on="2026-05-01"),
        item("tsh", day="2026-06-01"),
        False,
        id="newer-request-prints-no-interval",
    ),
    pytest.param(
        date_plan("2027-01-01", set_on="2026-05-01"),
        item("tsh", day="2026-06-01", recurrence=(3, "months")),
        True,
        id="typed-date-and-newer-request",
    ),
]


@pytest.mark.parametrize(("plan", "request_item", "shown"), NEWER)
def test_newer_request_notice(plan, request_item, shown):
    result = resolve(
        "tsh", latest={"tsh": "2026-03-03"}, plans={"tsh": plan}, requests=[request_item]
    )
    # The plan still applies; nothing changes by itself.
    assert result["source"] in {"owner", "date"}
    if shown:
        assert result["newer_request"] == {
            "item_id": "item-doc-a-tsh",
            "document_id": "doc-a",
            "title": "Request one",
            "date": "2026-06-01",
            "every": 3,
            "unit": "months",
        }
    else:
        assert result["newer_request"] is None


# --------------------------------------------------------------------------- plan validation


@pytest.mark.parametrize(
    "plan",
    [
        {"mode": "weekly", "set_on": "2026-01-01"},
        {"mode": "none"},
        {"mode": "none", "set_on": "01/02/2026"},
        {"mode": "interval", "every": 0, "unit": "months", "interval_source": "owner", "set_on": "2026-01-01"},
        {"mode": "interval", "every": 61, "unit": "months", "interval_source": "owner", "set_on": "2026-01-01"},
        {"mode": "interval", "every": 6, "unit": "months", "interval_source": "model", "set_on": "2026-01-01"},
        {"mode": "interval", "every": 6, "unit": "months", "interval_source": "evidence", "set_on": "2026-01-01"},
        {"mode": "interval", "every": 6, "unit": "months", "interval_source": "owner", "set_on": "2026-01-01", "evidence": {"quote": "x"}},
        {"mode": "interval", "every": True, "unit": "days", "interval_source": "owner", "set_on": "2026-01-01"},
        {"mode": "date", "set_on": "2026-01-01"},
        {"mode": "date", "target_date": "2026-02-30", "set_on": "2026-01-01"},
        "interval",
    ],
)  # fmt: skip
def test_an_invalid_stored_plan_is_refused_not_ignored(plan):
    with pytest.raises(ValueError):
        resolve("tsh", plans={"tsh": plan})


# --------------------------------------------------------------------------- section 4


@pytest.mark.parametrize(
    ("checklist_item", "latest", "expected"),
    [
        (item("tsh", day="2026-03-03"), {"tsh": "2026-03-03"}, "2026-03-03"),
        (item("tsh", day="2026-03-03"), {"tsh": "2026-04-01"}, "2026-04-01"),
        (item("tsh", day="2026-03-03"), {"tsh": "2026-03-02"}, None),
        (item("tsh", day=None), {"tsh": "2026-03-02"}, None),
        (item("lipid_panel", day="2026-03-03"), {"ldl": "2026-05-05"}, "2026-05-05"),
        ({**item("tsh"), "exam_key": None}, {"tsh": "2026-07-01"}, None),
    ],
)
def test_sample_since_request(checklist_item, latest, expected):
    assert exam_plan.sample_since_request(checklist_item, latest) == expected


def test_a_newer_sample_rolls_the_date_forward_and_removing_it_reverts():
    plans = {"tsh": interval_plan(6, "months")}
    before = resolve("tsh", latest={"tsh": "2026-03-03"}, plans=plans)
    after = resolve("tsh", latest={"tsh": "2026-12-01"}, plans=plans)
    assert (before["date"], after["date"]) == ("2026-09-03", "2027-06-01")
    assert resolve("tsh", latest={"tsh": "2026-03-03"}, plans=plans) == before


def _candidate(exam_key, source="local", approved=False, day=None, **extra):
    row = {"exam_key": exam_key, "name": "x", "value": "123.4", "unit": "mg/dL", "source": source}
    row.update(approved=approved, **extra)
    if day:
        row["date"] = day
    return row


def test_pending_by_exam_groups_waiting_values_without_their_numbers():
    documents = [
        {"id": "doc-1", "title": "Report one", "date": "2026-12-02", "pending_count": 3},
        {"id": "doc-2", "title": "Report two", "date": "2026-11-01", "pending_count": 1},
        {"id": "doc-3", "title": "Report three", "date": "2026-10-01", "pending_count": 0},
        {"id": "doc-4", "title": "Report four", "date": "2026-09-01", "pending_count": 2},
    ]
    reviews = {
        "doc-1": {
            "candidates": [
                _candidate("tsh"),
                _candidate("tsh", source="model"),
                _candidate("glucose", source="model", day="2026-11-30"),
                _candidate("glucose", approved=True),
                _candidate(None, name="Unplaced row", source="model", name_mapping="none"),
            ]
        },
        "doc-2": {"candidates": [_candidate(None, name="Glucose", source="model")]},
        "doc-3": {"candidates": [_candidate("tsh")]},  # pending_count 0: not read
        "doc-4": None,  # review unavailable
    }
    result = exam_plan.pending_by_exam(documents, reviews)
    assert result == {
        "glucose": [
            {"document_id": "doc-1", "title": "Report one", "count": 1, "ai_only": True,
             "date": "2026-11-30"},
            {"document_id": "doc-2", "title": "Report two", "count": 1, "ai_only": True,
             "date": "2026-11-01"},
        ],
        "tsh": [
            {"document_id": "doc-1", "title": "Report one", "count": 2, "ai_only": False,
             "date": "2026-12-02"},
        ],
    }  # fmt: skip
    assert "123.4" not in repr(result)
    assert_no_banned_words(result)


def test_pending_by_exam_leaves_out_rows_to_enter_by_hand():
    """OCR-AGREE-12 D1: a by-hand row of a scanned report has no value and cannot be approved,
    so it is never a value waiting for review, even in a document that has other pending rows."""
    documents = [
        {"id": "doc-1", "title": "Scan one", "date": "2026-12-02", "pending_count": 1},
        # A stale summary that still counted by-hand rows: the rows themselves decide.
        {"id": "doc-2", "title": "Scan two", "date": "2026-11-01", "pending_count": 2},
    ]
    by_hand = {"exam_key": "tsh", "name": "TSH", "source": "local", "approved": False,
               "by_hand": True}  # fmt: skip
    reviews = {
        "doc-1": {"candidates": [by_hand, _candidate("tsh", source="model", day="2026-12-01")]},
        "doc-2": {"candidates": [by_hand, {**by_hand, "exam_key": "glucose", "name": "Glucose"}]},
    }
    result = exam_plan.pending_by_exam(documents, reviews)
    assert result == {
        "tsh": [
            {"document_id": "doc-1", "title": "Scan one", "count": 1, "ai_only": True,
             "date": "2026-12-01"},
        ],
    }  # fmt: skip


@pytest.mark.parametrize(
    "row",
    [
        {"exam_key": "tsh", "name": "Glucose"},
        {"exam_key": "not_a_key", "name": "Glucose"},
        {"exam_key": None, "name": "Ferritin"},
        {"name": "Glucose", "name_mapping": "none"},
        {"name": "Glucose", "source": "model", "outcome": "unrecognised"},
        {"name": "Something odd"},
        {"name": None},
    ],
)
def test_candidate_exam_key_matches_the_store(row):
    assert exam_plan.candidate_exam_key(row) == personal_clinical._result_key_of(row)


# --------------------------------------------------------------------------- purity and words


def test_modules_are_pure_no_clock_no_io():
    for module in ("exam_plan.py", "exam_variation.py"):
        tree = ast.parse((SOURCE.parent / module).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add(str(node.module).split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"now", "today", "utcnow", "time", "open"}, module
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "print", "input"}, module
        allowed = {
            "__future__", "re", "calendar", "collections", "dataclasses", "datetime", "decimal",
            "zoneinfo",
        }  # fmt: skip
        assert imported <= allowed, (module, imported - allowed)


def test_no_banned_words_in_codes_or_keys():
    assert_no_banned_words([exam_plan.STATES, exam_plan.SOURCES, exam_plan.ANCHOR_KINDS])
    assert_no_banned_words(list(resolve("tsh")))


@pytest.mark.parametrize(
    ("plans", "requests"),
    [
        ({}, [item("tsh", recurrence=(3, "months"))]),
        ({}, [item("tsh", recurrence=(3, "months"), override=(4, "months"))]),
        ({}, []),
    ],
)
def test_set_on_is_only_given_for_owner_plans(plans, requests):
    assert (
        resolve("tsh", latest={"tsh": "2026-03-03"}, plans=plans, requests=requests)["set_on"]
        is None
    )
    plan = {"tsh": {"mode": "none", "set_on": date(2026, 5, 1)}}
    assert resolve("tsh", plans=plan, requests=requests)["set_on"] == "2026-05-01"


def test_no_summary_or_ordering_helper_exists():
    """ER5: no count, summary or ordering of exams by state is offered."""
    public = {name for name in dir(exam_plan) if not name.startswith("_")}
    assert not {name for name in public if re.search(r"count|summar|sort|order|passed", name)}
