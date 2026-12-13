"""The record Timeline: lab reports, documents, workouts, medicine dates and journal notes
(HEALTH_RECORD_EXTENSIONS.md 6, task EXT-16).

Composition only. Every event comes from the stores' contract methods (``ClinicalStore``
``results`` and ``status``, ``SyncStore.list_workouts``, ``MedicineStore`` ``list``, ``lane``
and ``doses``, ``JournalStore.list``), so the payload is the same on SQLite and PostgreSQL.
Events are day-grouped by the page; here they are one list, newest first, in pages of 200.

Nothing is worked out about medicines: start, stop and dose dates are the ones the owner
entered, and ``amount_text`` is the owner's own text from the entry or the dose (lead
decision, EXT-16).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from .owner_request import calendar_date, owner_only

ROUTE = "/v1/timeline"
UNAVAILABLE = "Local storage unavailable"
KINDS = (
    "lab_report",
    "document",
    "workout",
    "medicine_start",
    "medicine_stop",
    "medicine_dose",
    "journal",
)
MEDICINE_KINDS = frozenset({"medicine_start", "medicine_stop", "medicine_dose"})
MAX_WINDOW_DAYS = 366
PAGE_SIZE = 200
_WORKOUT_PAGE = 100
_DOSE_PAGE = 200
_JOURNAL_PAGE = 100
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2}")
_CURSOR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})\|((?:[01][0-9]|2[0-3]):[0-5][0-9])?"
    r"\|([a-z_]+)\|([0-9a-z_]{1,64})"
)
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_NO_DOCUMENT = "none"


class InvalidTimelineRequest(ValueError):
    """A bad window, zone, kind list or cursor (422). Fixed text, never an echo of input."""


# --------------------------------------------------------------------------- parsing


def parse_zone(value: object) -> ZoneInfo:
    if not isinstance(value, str) or len(value) > 64 or not _ZONE.fullmatch(value):
        raise InvalidTimelineRequest("Use an IANA time zone name")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise InvalidTimelineRequest("Use an IANA time zone name") from None


def parse_kinds(value: str | None) -> frozenset[str]:
    """A comma-separated subset of KINDS. Empty or absent means every kind."""
    if not value:
        return frozenset(KINDS)
    kinds = frozenset(value.split(","))
    if not kinds <= frozenset(KINDS):
        raise InvalidTimelineRequest("Use kinds from the timeline's list")
    return kinds


def check_window(first: date, last: date) -> None:
    if last < first:
        raise InvalidTimelineRequest("Use a first date on or before the last date")
    if (last - first).days + 1 > MAX_WINDOW_DAYS:
        raise InvalidTimelineRequest(f"Use a window of at most {MAX_WINDOW_DAYS} days")


def _key(event: dict) -> tuple[str, str, str, str]:
    return (event["date"], event["time"] or "", event["kind"], _identity(event))


def _identity(event: dict) -> str:
    kind = event["kind"]
    if kind == "lab_report":
        return event["document_id"] or _NO_DOCUMENT
    if kind == "document":
        return event["document_id"]
    if kind == "workout":
        return event["ref"]
    if kind == "medicine_dose":
        return event["dose_id"]
    if kind == "journal":
        return event["entry_id"]
    return event["medicine_id"]


def _cursor(event: dict) -> str:
    day, time, kind, identity = _key(event)
    return f"{day}|{time}|{kind}|{identity}"


def parse_cursor(value: str) -> tuple[str, str, str, str]:
    found = _CURSOR.fullmatch(value) if isinstance(value, str) else None
    if found is None or found.group(3) not in KINDS:
        raise InvalidTimelineRequest("Use the next_before value of the previous page")
    day, time, kind, identity = found.groups()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise InvalidTimelineRequest("Use the next_before value of the previous page") from None
    return (day, time or "", kind, identity)


def _day(value: object) -> str | None:
    """An ISO date from a store, or None when it is missing or malformed (never placed)."""
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _time(value: object) -> str | None:
    return value if isinstance(value, str) and _TIME.fullmatch(value) else None


# --------------------------------------------------------------------------- sources


def _clinical_events(clinical, kinds: frozenset[str], low: str, high: str) -> list[dict]:
    status = clinical.status()
    documents = {
        document["id"]: document
        for document in status.get("documents", [])
        if isinstance(document, dict) and isinstance(document.get("id"), str)
    }
    events: list[dict] = []
    groups: dict[tuple[str | None, str], int] = {}
    if "lab_report" in kinds or "document" in kinds:
        for result in clinical.results():
            day = _day(result.get("date"))
            if day is None:
                continue
            document_id = result.get("document_id")
            document_id = document_id if isinstance(document_id, str) and document_id else None
            groups[(document_id, day)] = groups.get((document_id, day), 0) + 1
    if "lab_report" in kinds:
        for (document_id, day), count in groups.items():
            if not low <= day <= high:
                continue
            title = documents.get(document_id, {}).get("title") if document_id else None
            events.append(
                {
                    "kind": "lab_report",
                    "date": day,
                    "time": None,
                    "document_id": document_id,
                    "title": title if isinstance(title, str) else "",
                    "test_count": count,
                }
            )
    if "document" in kinds:
        # A lab report with saved results is shown once, as its lab_report events.
        with_results = {document_id for document_id, _ in groups if document_id}
        for document_id, document in documents.items():
            day = _day(document.get("date"))
            if day is None or not low <= day <= high:
                continue
            category = document.get("category")
            if category == "lab" and document_id in with_results:
                continue
            title = document.get("title")
            events.append(
                {
                    "kind": "document",
                    "date": day,
                    "time": None,
                    "document_id": document_id,
                    "title": title if isinstance(title, str) else "",
                    "category": category if isinstance(category, str) else None,
                }
            )
    return events


def _workout_events(sync, zone: ZoneInfo, low: str, high: str) -> list[dict]:
    events: list[dict] = []
    cursor = None
    while True:
        page = sync.list_workouts(cursor=cursor, limit=_WORKOUT_PAGE, timezone=zone)
        for workout in page.get("workouts", []):
            try:
                start = datetime.fromisoformat(workout["start"]).astimezone(zone)
            except (KeyError, TypeError, ValueError):
                continue
            day = start.date().isoformat()
            if day < low:
                # Newest first: everything after this is older than the window.
                return events
            if day > high:
                continue
            duration = workout.get("duration_seconds")
            events.append(
                {
                    "kind": "workout",
                    "date": day,
                    "time": start.strftime("%H:%M"),
                    "ref": workout["ref"],
                    "name": workout.get("name"),
                    "duration_seconds": duration if type(duration) in {int, float} else None,
                }
            )
        cursor = page.get("next_cursor")
        if not cursor:
            return events


def _medicine_events(
    medicines, kinds: frozenset[str], first: date, last: date, today: date
) -> list[dict]:
    low, high = first.isoformat(), last.isoformat()
    entries = medicines.list(today)
    events: list[dict] = []
    for entry in entries:
        common = {
            "medicine_id": entry["id"],
            "name": entry["name"],
            "form": entry["form"],
            "medicine_kind": entry["kind"],
            "amount_text": entry["amount_text"],
        }
        for kind, field in (("medicine_start", "start_date"), ("medicine_stop", "stop_date")):
            day = _day(entry.get(field))
            if kind in kinds and day is not None and low <= day <= high:
                events.append({"kind": kind, "date": day, "time": None, **common})
    if "medicine_dose" not in kinds:
        return events
    # The lane names the entries with a dose inside the window; only those are paged.
    lane = medicines.lane(first, last)
    dosed = {item["id"] for item in lane["medicines"] if item["doses"]}
    for entry in entries:
        if entry["id"] not in dosed:
            continue
        before = None
        while before is not False:
            page = medicines.doses(entry["id"], before, _DOSE_PAGE)
            if page is None:
                break
            before = page["next_before"] or False
            for dose in page["doses"]:
                day = _day(dose.get("taken_on"))
                if day is None or day > high:
                    continue
                if day < low:
                    # Newest first: the rest of this entry's doses are older than the window.
                    before = False
                    break
                events.append(
                    {
                        "kind": "medicine_dose",
                        "date": day,
                        "time": _time(dose.get("time")),
                        "dose_id": dose["id"],
                        "medicine_id": entry["id"],
                        "name": entry["name"],
                        "form": entry["form"],
                        "medicine_kind": entry["kind"],
                        "amount_text": dose.get("amount_text") or "",
                    }
                )
    return events


def _journal_events(journal, first: date, last: date) -> list[dict]:
    events: list[dict] = []
    before = None
    while True:
        page = journal.list(first, last, None, before, _JOURNAL_PAGE)
        for entry in page["entries"]:
            events.append(
                {
                    "kind": "journal",
                    "date": entry["entry_date"],
                    "time": _time(entry.get("time")),
                    "entry_id": entry["id"],
                    "revision": entry["revision"],
                    "text": entry["text"],
                    "tags": list(entry["tags"]),
                }
            )
        before = page["next_before"]
        if not before:
            return events


def compose(
    *,
    clinical,
    sync,
    medicines,
    journal,
    zone: ZoneInfo,
    first: date,
    last: date,
    kinds: frozenset[str] | None = None,
    before: str | None = None,
    today: date,
) -> dict:
    """One page of the timeline. Raises InvalidTimelineRequest for a bad window or cursor.

    Only the stores behind the requested kinds are read. A store error propagates, so the
    route answers 503 and never returns a partial list.
    """
    check_window(first, last)
    kinds = frozenset(KINDS) if kinds is None else kinds
    after = parse_cursor(before) if before is not None else None
    low, high = first.isoformat(), last.isoformat()
    events: list[dict] = []
    if kinds & {"lab_report", "document"}:
        events += _clinical_events(clinical, kinds, low, high)
    if "workout" in kinds:
        events += _workout_events(sync, zone, low, high)
    if kinds & MEDICINE_KINDS:
        events += _medicine_events(medicines, kinds, first, last, today)
    if "journal" in kinds:
        events += _journal_events(journal, first, last)
    events.sort(key=_key, reverse=True)
    if after is not None:
        events = [event for event in events if _key(event) < after]
    page = events[:PAGE_SIZE]
    return {
        "schema_version": 1,
        "zone": zone.key,
        "first": low,
        "last": high,
        "events": page,
        "next_before": _cursor(page[-1]) if len(events) > PAGE_SIZE else None,
    }


# --------------------------------------------------------------------------- routes


def create_timeline_router(
    *,
    clinical,
    sync,
    medicines,
    journal,
    today: Callable[[], date] = date.today,
    directory: Path | None = None,
) -> APIRouter:
    """Owner-only ``GET /v1/timeline`` and the static Timeline page and assets (section 6)."""
    pages = directory or Path(__file__).resolve().parent
    router = APIRouter(dependencies=[Depends(owner_only)])

    @router.get("/timeline")
    async def timeline_page():
        return FileResponse(pages / "timeline_ui.html", media_type="text/html")

    @router.get("/timeline.js")
    async def timeline_script():
        return FileResponse(pages / "timeline_ui.js", media_type="text/javascript")

    @router.get("/timeline.css")
    async def timeline_style():
        return FileResponse(pages / "timeline_ui.css", media_type="text/css")

    @router.get(ROUTE)
    async def timeline(request: Request):
        query = request.query_params
        try:
            zone = parse_zone(query.get("timezone", "UTC"))
            first = date.fromisoformat(calendar_date(query.get("first"), allow_future=True))
            last = date.fromisoformat(calendar_date(query.get("last"), allow_future=True))
            kinds = parse_kinds(query.get("kinds"))
        except HTTPException:
            raise HTTPException(422, "Use valid first and last dates") from None
        except InvalidTimelineRequest as error:
            raise HTTPException(422, str(error)) from None
        try:
            return await run_in_threadpool(
                lambda: compose(
                    clinical=clinical,
                    sync=sync,
                    medicines=medicines,
                    journal=journal,
                    zone=zone,
                    first=first,
                    last=last,
                    kinds=kinds,
                    before=query.get("before") or None,
                    today=today(),
                )
            )
        except InvalidTimelineRequest as error:
            raise HTTPException(422, str(error)) from None
        except (InvalidTag, sqlite3.Error):
            raise HTTPException(503, UNAVAILABLE) from None

    return router
