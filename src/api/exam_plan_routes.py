"""Plan next exams on Blood panels: the owner's routes (PANEL_EXAM_PLANNING.md 8, EXAMS-06).

* ``GET /v1/clinical/exam-plan?timezone=Area/City``: every test with a saved result, a plan,
  a test request or values waiting for review, plus the panels they inherit a plan from, each
  with its last sample, next date (``exam_plan.resolve``), stored plan and pending lines; the
  change figures of every test (``exam_variation.variation``); the checklist, unchanged
  (``status()["followup"]``); and whether the calendar has any test entry.
* ``PUT /v1/clinical/exam-plan/{exam_key}?timezone=``: saves one plan. Body, one of
  ``{"mode": "interval", "every", "unit"[, "mention_id"]}``, ``{"mode": "date", "date"}`` or
  ``{"mode": "none"}``. Answers that exam's entry of the GET payload.
* ``DELETE /v1/clinical/exam-plan/{exam_key}``: 204, or 404 when no plan is saved.

"Today" is the owner's local date in the IANA zone the browser sends; a plan's `set_on` is that
date, and a typed date before it is refused here (the store checks the window from `set_on`).

The research library is reached only through two injected callables, built by the dashboard
from the research UI store (``local_sync``); this module never opens `phi_research`:

* :data:`MentionLookup` ``mention_lookup(mention_id) -> dict | None``: the mention's evidence
  snapshot, the 18 keys of ``personal_clinical.EVIDENCE_FIELDS`` plus ``"topic_key"``
  (``"exam:<key>"``), or None when there is no such mention or it is not listed (retracted,
  withdrawn or hidden item, trial record). Any exception means the library cannot be read.
* :data:`ItemStatus` ``item_status(canonical_key) -> str | None``: the research item status of
  a chosen publication, or None when unknown. Any exception reads as "not retracted".

Without `mention_lookup`, or when it fails or answers something unusable, a PUT with a
`mention_id` is ``503 {"research": "unavailable"}``. The snapshot stored is the research
library's, never text from the request. Errors: 404 for an exam outside the catalogue (and a
DELETE with no plan), 422 with a fixed string `detail` that never echoes the request, and the
storage 503 of the app's handlers. Writes pass ``owner_only`` and the app's Origin, Host and
Sec-Fetch-Site checks.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import clinical_exams, exam_plan, exam_variation
from .owner_request import owner_only, read_fields
from .personal_clinical import (
    _DATE_WINDOW,
    _INTERVAL_LIMITS_TEXT,
    DATE_PLAN_YEARS,
    EVIDENCE_FIELDS,
    ClinicalRecordRejected,
    _evidence_fields,
    _latest_results,
)

PLAN_ROUTE = "/v1/clinical/exam-plan"
#: mention_id -> the 18 evidence keys plus "topic_key", or None when not listed.
MentionLookup = Callable[[str], Mapping | None]
#: canonical_key -> the research item status, or None when unknown.
ItemStatus = Callable[[str], str | None]
#: Research item statuses that make a chosen publication "retracted" for the page (ER4).
RETRACTED_STATUSES = frozenset({"retracted", "withdrawn"})
#: The 503 body when the research library cannot give a mention (section 8).
RESEARCH_UNAVAILABLE = {"detail": "Research library unavailable", "research": "unavailable"}
#: Fields a PUT body may hold, by mode.
_MODE_FIELDS = {
    "interval": ({"mode", "every", "unit"}, {"mention_id"}),
    "date": ({"mode", "date"}, set()),
    "none": ({"mode"}, set()),
}
_LAST_FIELDS = (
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
)
_EXAM_KEY = re.compile(r"[a-z0-9_]{1,64}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Fixed messages: nothing from the request is echoed back.
UNKNOWN_EXAM = "Unknown exam"
NO_PLAN = "No plan is saved for this test"
BAD_TIMEZONE = "Send the time zone of this computer"
BAD_PLAN = "Choose an interval, a date or no next date"
BAD_DATE = "Use a valid calendar date"
BAD_MENTION = "Choose the publication again from the list"
STORAGE_UNREADABLE = "Local storage unavailable"


class _ResearchUnavailable(Exception):
    """The mention could not be looked up; answered as 503 research unavailable."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _exam_key(value: str) -> str:
    if not _EXAM_KEY.fullmatch(value) or clinical_exams.exam_label(value) is None:
        raise HTTPException(404, UNKNOWN_EXAM)
    return value


def _today(request: Request, now: Callable[[], datetime]) -> date:
    values = request.query_params.getlist("timezone")
    if len(values) != 1:
        raise HTTPException(422, BAD_TIMEZONE)
    try:
        return exam_plan.local_today(now(), values[0])
    except ValueError:
        raise HTTPException(422, BAD_TIMEZONE) from None


def _last(results: list[dict]) -> dict | None:
    if not results:
        return None
    newest = results[0]
    return {"result_id": newest["id"], **{field: newest.get(field) for field in _LAST_FIELDS}}


def _retracted(evidence: object, item_status: ItemStatus | None, seen: dict) -> bool:
    """Whether the publication behind a chosen interval is now retracted or withdrawn."""
    if item_status is None or not isinstance(evidence, Mapping):
        return False
    key = evidence.get("canonical_key")
    if not isinstance(key, str):
        return False
    if key not in seen:
        try:
            seen[key] = item_status(key) in RETRACTED_STATUSES
        except Exception:  # noqa: BLE001 - research unreadable: never shown as retracted
            seen[key] = False
    return seen[key]


def assemble(store, today: date, item_status: ItemStatus | None = None) -> dict:
    """The GET payload from the clinical store's contract methods (section 8).

    `tests` is in exam key order, never by state, and carries no count or list of passed
    dates (ER5). `variation` is keyed by each test's first result id in ``panels()`` order and
    `changes` by result id, for every test on Blood panels.
    """
    status = store.status()
    view = store.panels()
    plans = store.exam_plans()
    checklist = status["followup"]
    documents = status["documents"]
    reviews = {
        document["id"]: store.review(document["id"])
        for document in documents
        if type(document.get("pending_count")) is int and document["pending_count"] > 0
    }
    pending = exam_plan.pending_by_exam(documents, reviews)
    latest = _latest_results(status["results"])
    by_key: dict[str, list[dict]] = {}
    changes: dict[str, dict] = {}
    variation: dict[str, dict] = {}
    for group in view["groups"]:
        for test in group["tests"]:
            results = test["results"]
            if test.get("exam_key"):
                by_key[test["exam_key"]] = results
            if not results:
                continue
            figures = exam_variation.variation(results)
            changes.update(figures["changes"])
            variation[results[0]["id"]] = {
                "from_previous": figures["from_previous"],
                "from_first": figures["from_first"],
            }
    keys = set(by_key) | set(plans) | set(pending)
    keys |= {item["exam_key"] for item in checklist if item.get("exam_key")}
    keys = {key for key in keys if clinical_exams.exam_label(key) is not None}
    resolved = {
        key: exam_plan.resolve(key, today=today, latest=latest, plans=plans, requests=checklist)
        for key in keys
    }
    # A panel a member inherits from is listed too, so the page can name it.
    for found in list(resolved.values()):
        panel = found["inherited_from"]
        if panel is not None and panel not in resolved:
            resolved[panel] = exam_plan.resolve(
                panel, today=today, latest=latest, plans=plans, requests=checklist
            )
    seen: dict[str, bool] = {}
    tests = {}
    for key in sorted(resolved):
        found = resolved[key]
        results = by_key.get(key, [])
        tests[key] = {
            "name": clinical_exams.exam_label(key),
            "group": clinical_exams.exam_group(key),
            "is_panel": key in clinical_exams.PANEL_MEMBERS,
            "last": _last(results),
            "samples": len(results),
            "next": {
                **found,
                "retracted_choice": _retracted(found["evidence"], item_status, seen),
            },
            "plan": plans.get(key),
            "pending": pending.get(key, []),
        }
    return {
        "today": today.isoformat(),
        "tests": tests,
        "changes": changes,
        "variation": variation,
        "checklist": checklist,
        # The same rule as the calendar's test entries: an own (not inherited) next date.
        "calendar": {
            "has_tests": any(
                found["inherited_from"] is None and found["date"] is not None
                for found in resolved.values()
            )
        },
    }


def _interval_plan(
    exam_key: str, fields: dict, today: date, mention_lookup: MentionLookup | None
) -> dict:
    every, unit = fields.get("every"), fields.get("unit")
    if not clinical_exams.valid_interval(every, unit):
        raise HTTPException(422, _INTERVAL_LIMITS_TEXT)
    plan = {
        "mode": "interval",
        "every": every,
        "unit": unit,
        "interval_source": "owner",
        "set_on": today.isoformat(),
    }
    if "mention_id" not in fields:
        return plan
    mention_id = fields["mention_id"]
    try:
        valid = isinstance(mention_id, str) and str(UUID(mention_id)) == mention_id
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(422, BAD_MENTION)
    if mention_lookup is None:
        raise _ResearchUnavailable()
    try:
        found = mention_lookup(mention_id)
    except Exception:  # noqa: BLE001 - any research failure is the same 503
        raise _ResearchUnavailable() from None
    if found is None:
        raise HTTPException(422, BAD_MENTION)
    if not isinstance(found, Mapping) or found.keys() != EVIDENCE_FIELDS | {"topic_key"}:
        raise _ResearchUnavailable()
    snapshot = {key: value for key, value in found.items() if key != "topic_key"}
    if snapshot["mention_id"] != mention_id:
        raise _ResearchUnavailable()
    try:
        # The library's own snapshot must pass the store's checks; a bad one is its failure,
        # not the owner's. The owner's number is checked against it by the store (422).
        _evidence_fields(snapshot, snapshot["every_low"], snapshot["unit"])
    except ClinicalRecordRejected:
        raise _ResearchUnavailable() from None
    # A mention found for another test is never used for this one.
    if found["topic_key"] != f"exam:{exam_key}":
        raise HTTPException(422, BAD_MENTION)
    return {**plan, "interval_source": "evidence", "evidence": snapshot}


def plan_from_body(
    exam_key: str, fields: dict, today: date, mention_lookup: MentionLookup | None = None
) -> dict:
    """The stored plan shape (6.1) for a PUT body, with `set_on` = `today`.

    Raises HTTPException 422 for a bad body or a date before `today`, and
    :class:`_ResearchUnavailable` when a mention cannot be looked up.
    """
    mode = fields.get("mode")
    if not isinstance(mode, str) or mode not in _MODE_FIELDS:
        raise HTTPException(422, BAD_PLAN)
    required, optional = _MODE_FIELDS[mode]
    if not required <= fields.keys() <= required | optional:
        raise HTTPException(422, BAD_PLAN)
    if mode == "interval":
        return _interval_plan(exam_key, fields, today, mention_lookup)
    if mode == "none":
        return {"mode": "none", "set_on": today.isoformat()}
    typed = fields["date"]
    if not isinstance(typed, str) or not _ISO_DATE.fullmatch(typed):
        raise HTTPException(422, BAD_DATE)
    try:
        target = date.fromisoformat(typed)
    except ValueError:
        raise HTTPException(422, BAD_DATE) from None
    if not today <= target <= exam_plan.add_interval(today, DATE_PLAN_YEARS, "years"):
        raise HTTPException(422, _DATE_WINDOW)
    return {"mode": "date", "target_date": target.isoformat(), "set_on": today.isoformat()}


def create_exam_plan_router(
    store,
    *,
    mention_lookup: MentionLookup | None = None,
    item_status: ItemStatus | None = None,
    now: Callable[[], datetime] = _utc_now,
) -> APIRouter:
    """The exam-plan routes over a clinical store (either backend, through its contract).

    `now` returns a timezone-aware instant (the tests freeze it). Storage errors are left to
    the app's handlers, as the other clinical routes do.
    """
    router = APIRouter(prefix=PLAN_ROUTE, dependencies=[Depends(owner_only)])

    def payload(today: date) -> dict:
        try:
            return assemble(store, today, item_status)
        except ClinicalRecordRejected:
            raise
        except ValueError:
            # A stored record the resolver or the change figures refuse: a damaged row.
            raise HTTPException(503, STORAGE_UNREADABLE) from None

    @router.get("")
    async def read_plans(request: Request):
        today = _today(request, now)
        return await run_in_threadpool(payload, today)

    @router.put("/{exam_key}")
    async def save_plan(exam_key: str, request: Request):
        exam_key = _exam_key(exam_key)
        today = _today(request, now)
        fields = await read_fields(request, {"mode", "every", "unit", "mention_id", "date"})
        try:
            plan = await run_in_threadpool(plan_from_body, exam_key, fields, today, mention_lookup)
        except _ResearchUnavailable:
            return JSONResponse(RESEARCH_UNAVAILABLE, status_code=503)
        await run_in_threadpool(store.save_exam_plan, exam_key, plan)
        return (await run_in_threadpool(payload, today))["tests"][exam_key]

    @router.delete("/{exam_key}", status_code=204)
    async def delete_plan(exam_key: str):
        exam_key = _exam_key(exam_key)
        if not await run_in_threadpool(store.delete_exam_plan, exam_key):
            raise HTTPException(404, NO_PLAN)
        return Response(status_code=204)

    return router
