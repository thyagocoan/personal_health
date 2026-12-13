"""Next dates for exams on Blood panels (PANEL_EXAM_PLANNING.md 3.2 and 4, EXAMS-04).

Pure functions only: no clock, no store, no network. "Today" is always the owner's local date,
worked out by the caller from the browser's time zone (:func:`local_today`), never read here.

Precedence for one exam, first match wins (3.2):

1. the owner's exam plan (`interval` from the owner or from a publication, `date`, or `none`);
2. the owner's earlier interval on the newest request item for the exam (legacy `override`);
3. the interval printed on the newest request (`recurrence`);
4. for a member test of a panel (``clinical_exams.PANEL_MEMBERS``), the panel's plan by 1 to 3;
5. nothing.

An interval from 1 counts from the newest saved sample of the exam or its panel members; with
no sample there is no date. Intervals from 2 and 3 keep the earlier anchor, the later of the
request date and the newest sample, so no existing date moves. A typed date is used up only by
a sample dated after the day it was typed.

Everything returned is codes, dates as ISO strings and values copied from the inputs. The page
renders the fixed texts of 3.2 and 3.5; nothing here is prose.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import clinical_exams, panel_crosscheck

#: Plan modes the owner can store for an exam (6.1).
MODES = ("interval", "date", "none")
#: Where an interval stored in an exam plan came from (6.1).
INTERVAL_SOURCES = ("owner", "evidence")
#: The `next.state` values (3.2).
STATES = ("upcoming", "today", "passed", "date_used", "no_sample", "none")
#: The `next.source` values; None when no source applies (precedence 5).
#: "owner" and "evidence" are interval plans, "date" a typed date, "none" the owner's choice of
#: no next date, and "request" an interval from a test request (precedence 2 or 3).
SOURCES = ("owner", "evidence", "date", "none", "request")
#: The `next.anchor_kind` values: what the date counts from.
ANCHOR_KINDS = ("sample", "request")

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+){0,2}")


# --------------------------------------------------------------------------- dates


def add_interval(start: date, every: int, unit: str) -> date:
    """Calendar arithmetic: a month after 31 January is the last day of February.

    A year is twelve months, so a year after 29 February is 28 February. This is the single
    implementation; ``personal_clinical.add_interval`` is to become an alias of it (6.2).
    """
    if unit == "days":
        return start + timedelta(days=every)
    if unit == "weeks":
        return start + timedelta(weeks=every)
    if unit not in ("months", "years"):
        raise ValueError("unit must be days, weeks, months or years")
    months = every * 12 if unit == "years" else every
    index = start.year * 12 + start.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(start.day, monthrange(year, month + 1)[1]))


def local_today(instant: datetime, timezone: str) -> date:
    """The calendar date of `instant` in the IANA zone `timezone` (the browser's zone).

    `instant` must be timezone-aware; the caller takes it from its own clock. Raises
    ValueError for a naive instant or a missing, malformed or unknown zone name, so a route
    can answer 422.
    """
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError("instant must be a timezone-aware datetime")
    if not isinstance(timezone, str) or len(timezone) > 64 or not _ZONE_NAME.fullmatch(timezone):
        raise ValueError("unknown time zone")
    try:
        zone = ZoneInfo(timezone)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        # A directory of the zone database, such as "America", fails with an OS error.
        raise ValueError("unknown time zone") from None
    return instant.astimezone(zone).date()


def as_date(value: object) -> date | None:
    """A calendar date from a `date` or a strict ``YYYY-MM-DD`` string; None otherwise."""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _check_today(today: object) -> date:
    if isinstance(today, datetime) or not isinstance(today, date):
        raise TypeError("today must be a date worked out from the owner's time zone")
    return today


def state_for(next_date: date, today: date) -> str:
    """`upcoming`, `today` or `passed`, comparing two plain dates."""
    if next_date > today:
        return "upcoming"
    return "today" if next_date == today else "passed"


# --------------------------------------------------------------------------- samples


def panels_of(exam_key: str) -> tuple[str, ...]:
    """The panels whose members include `exam_key`, in ``PANEL_MEMBERS`` order."""
    return tuple(
        panel for panel, members in clinical_exams.PANEL_MEMBERS.items() if exam_key in members
    )


def last_sample(latest: Mapping[str, object], exam_key: str) -> date | None:
    """The newest saved sample date of the exam or of its panel members.

    `latest` maps exam keys to their newest saved result date (``_latest_results`` in the
    stores); values may be dates or ISO strings, and anything else is ignored.
    """
    keys = (exam_key, *clinical_exams.PANEL_MEMBERS.get(exam_key, ()))
    days = [day for key in keys if (day := as_date(latest.get(key))) is not None]
    return max(days) if days else None


def sample_since_request(item: Mapping, latest: Mapping[str, object]) -> str | None:
    """Section 4 hint for a checklist item: the newest sample date of its exam when it is on or
    after the request date, else None.

    None also for items without an exam (owner questions, "Review this test request") and for
    requests without a date, where "on or after" cannot be decided.
    """
    exam_key = item.get("exam_key")
    source = item.get("source_document")
    if not isinstance(exam_key, str) or not isinstance(source, Mapping):
        return None
    requested = as_date(source.get("date"))
    sample = last_sample(latest, exam_key)
    if requested is None or sample is None or sample < requested:
        return None
    return sample.isoformat()


# --------------------------------------------------------------------------- plans


def _interval(value: object) -> tuple[int, str] | None:
    if not isinstance(value, Mapping):
        return None
    every, unit = value.get("every"), value.get("unit")
    return (every, unit) if clinical_exams.valid_interval(every, unit) else None


def plan_fields(plan: Mapping) -> dict:
    """Check one stored exam plan and return its fields with dates as `date` values.

    Accepted shapes (6.1 column names): ``{"mode": "interval", "every", "unit",
    "interval_source": "owner" | "evidence", "set_on", "evidence"}``, ``{"mode": "date",
    "target_date", "set_on"}`` and ``{"mode": "none", "set_on"}``. Dates are `date` values or
    ``YYYY-MM-DD`` strings. Raises ValueError for anything else: stores validate on write, so
    an invalid plan here is a caller's bug and must not be read as "no plan".
    """
    if not isinstance(plan, Mapping) or plan.get("mode") not in MODES:
        raise ValueError("plan mode must be interval, date or none")
    set_on = as_date(plan.get("set_on"))
    if set_on is None:
        raise ValueError("plan set_on must be a date")
    fields: dict = {"mode": plan["mode"], "set_on": set_on}
    if plan["mode"] == "interval":
        interval = _interval(plan)
        source = plan.get("interval_source")
        if interval is None or source not in INTERVAL_SOURCES:
            raise ValueError("interval plan needs every, unit and interval_source")
        evidence = plan.get("evidence")
        if (source == "evidence") != isinstance(evidence, Mapping):
            raise ValueError("an evidence snapshot goes with interval_source evidence only")
        fields.update(
            every=interval[0],
            unit=interval[1],
            interval_source=source,
            evidence=dict(evidence) if source == "evidence" else None,
        )
    elif plan["mode"] == "date":
        target = as_date(plan.get("target_date"))
        if target is None:
            raise ValueError("date plan needs target_date")
        fields["target_date"] = target
    return fields


def newest_request(requests: Iterable[Mapping], exam_key: str) -> Mapping | None:
    """The checklist item of the newest test request listing `exam_key`, or None.

    `requests` is the checklist (``status()["followup"]``), which already holds one item per
    exam; if several match, the newest request date wins, then the larger document id, as
    ``_read_followup`` orders requests.
    """
    found = [item for item in requests if item.get("exam_key") == exam_key]
    if not found:
        return None
    return max(found, key=lambda item: (str(_source(item).get("date") or ""), _source(item)["id"]))


def _source(item: Mapping) -> dict:
    source = item.get("source_document")
    if not isinstance(source, Mapping):
        return {"id": "", "title": None, "date": None}
    return {
        "id": str(source.get("id") or ""),
        "title": source.get("title"),
        "date": source.get("date"),
    }


def _request_view(item: Mapping) -> dict:
    """The request item behind a date from precedence 2 or 3, with its printed interval."""
    source = _source(item)
    recurrence = item.get("recurrence") if isinstance(item.get("recurrence"), Mapping) else {}
    printed = _interval(recurrence)
    return {
        "item_id": item.get("id"),
        "document_id": source["id"] or None,
        "title": source["title"],
        "date": _iso(as_date(source["date"])),
        "every": printed[0] if printed else None,
        "unit": printed[1] if printed else None,
        "source_text": recurrence.get("source_text"),
        "source_page": recurrence.get("source_page"),
        "scope": recurrence.get("scope"),
    }


def _newer_request(plan: dict, item: Mapping | None) -> dict | None:
    """3.2 "A newer request": the newest request is dated after the plan was saved and prints
    a different interval. For a `date` or `none` plan any printed interval differs."""
    if item is None:
        return None
    printed = _interval(item.get("recurrence"))
    requested = as_date(_source(item)["date"])
    if printed is None or requested is None or requested <= plan["set_on"]:
        return None
    if plan["mode"] == "interval" and printed == (plan["every"], plan["unit"]):
        return None
    view = _request_view(item)
    return {key: view[key] for key in ("item_id", "document_id", "title", "date", "every", "unit")}


# --------------------------------------------------------------------------- resolver


def _next(**fields) -> dict:
    entry = {
        "date": None,
        "state": "none",
        "source": None,
        "every": None,
        "unit": None,
        "anchor_date": None,
        "anchor_kind": None,
        "typed_date": None,
        "set_on": None,
        "request": None,
        "legacy_override": False,
        "evidence": None,
        "inherited_from": None,
        "newer_request": None,
    }
    entry.update(fields)
    return entry


def _from_plan(exam_key: str, plan: dict, item, today: date, latest: Mapping) -> dict:
    sample = last_sample(latest, exam_key)
    # Every plan-based entry says when the plan was saved (ER3: the date_used text names it).
    common = {"set_on": plan["set_on"].isoformat(), "newer_request": _newer_request(plan, item)}
    if plan["mode"] == "none":
        return _next(state="none", source="none", **common)
    if plan["mode"] == "date":
        target = plan["target_date"].isoformat()
        if sample is not None and sample > plan["set_on"]:
            # Used up: the typed date gives no next date, and no calendar entry, any more. The
            # sample that used it is the anchor.
            return _next(
                state="date_used",
                source="date",
                typed_date=target,
                anchor_date=sample.isoformat(),
                anchor_kind="sample",
                **common,
            )
        return _next(
            date=target,
            state=state_for(plan["target_date"], today),
            source="date",
            typed_date=target,
            **common,
        )
    interval = {
        "source": plan["interval_source"],
        "every": plan["every"],
        "unit": plan["unit"],
        "evidence": plan["evidence"],
        **common,
    }
    if sample is None:
        return _next(state="no_sample", **interval)
    due = add_interval(sample, plan["every"], plan["unit"])
    return _next(
        date=due.isoformat(),
        state=state_for(due, today),
        anchor_date=sample.isoformat(),
        anchor_kind="sample",
        **interval,
    )


def _from_request(
    exam_key: str, item: Mapping, interval: tuple[int, str], legacy: bool, today, latest
) -> dict:
    every, unit = interval
    requested = as_date(_source(item)["date"])
    sample = last_sample(latest, exam_key)
    fields = {
        "source": "request",
        "every": every,
        "unit": unit,
        "request": _request_view(item),
        "legacy_override": legacy,
    }
    if requested is None and sample is None:
        return _next(state="no_sample", **fields)
    if sample is not None and (requested is None or sample >= requested):
        anchor, kind = sample, "sample"
    else:
        anchor, kind = requested, "request"
    due = add_interval(anchor, every, unit)
    return _next(
        date=due.isoformat(),
        state=state_for(due, today),
        anchor_date=anchor.isoformat(),
        anchor_kind=kind,
        **fields,
    )


def _own(
    exam_key: str,
    today: date,
    latest: Mapping,
    plans: Mapping[str, Mapping],
    requests: list[Mapping],
) -> dict | None:
    """Precedence 1 to 3 for one exam key, or None when none applies."""
    item = newest_request(requests, exam_key)
    if (plan := plans.get(exam_key)) is not None:
        return _from_plan(exam_key, plan_fields(plan), item, today, latest)
    if item is None:
        return None
    if (override := _interval(item.get("override"))) is not None:
        return _from_request(exam_key, item, override, True, today, latest)
    if (printed := _interval(item.get("recurrence"))) is not None:
        return _from_request(exam_key, item, printed, False, today, latest)
    return None


def resolve(
    exam_key: str,
    *,
    today: date,
    latest: Mapping[str, object],
    plans: Mapping[str, Mapping],
    requests: Iterable[Mapping],
) -> dict:
    """The `next` entry for one exam (section 8), by the precedence in 3.2.

    * `today`: the owner's local date (:func:`local_today`), a `date`, never a `datetime`.
    * `latest`: exam key -> newest saved sample date (``_latest_results``).
    * `plans`: exam key -> stored exam plan (``exam_plans()``; shapes in :func:`plan_fields`).
    * `requests`: the checklist items (``status()["followup"]``); only items with an
      `exam_key` are used, with their `id`, `source_document`, `recurrence` and `override`.

    Returns ``{"date", "state", "source", "every", "unit", "anchor_date", "anchor_kind",
    "typed_date", "set_on", "request", "legacy_override", "evidence", "inherited_from",
    "newer_request"}``. `date` is set only for `upcoming`, `today` and `passed`; for
    `date_used` it is None, the used date is in `typed_date`, the day it was typed in
    `set_on`, and the sample that used it in `anchor_date` (ER3). `set_on` is the plan's save
    date for every entry from an owner plan (the panel's, when inherited), else None.

    One exam at a time: there is deliberately no helper that counts, summarises or orders
    exams by state (ER5).
    """
    today = _check_today(today)
    requests = list(requests)
    own = _own(exam_key, today, latest, plans, requests)
    if own is not None:
        return own
    for panel in panels_of(exam_key):
        inherited = _own(panel, today, latest, plans, requests)
        if inherited is not None:
            return {**inherited, "inherited_from": panel}
    return _next()


# --------------------------------------------------------------------------- pending (4)


def candidate_exam_key(row: Mapping) -> str | None:
    """The exam of a review candidate: its own key, else the exam its name names.

    Mirrors ``personal_clinical._result_key_of`` (a parity test keeps them equal): a row the
    second reading could not place (`name_mapping` "none") is never given an exam.
    """
    key = row.get("exam_key")
    if isinstance(key, str) and clinical_exams.exam_label(key):
        return key
    if panel_crosscheck.name_unmapped(dict(row)):
        return None
    return clinical_exams.exam_key_for_name(str(row.get("name") or ""))


def pending_by_exam(
    documents: Iterable[Mapping], reviews: Mapping[str, Mapping | None]
) -> dict[str, list[dict]]:
    """Values waiting for review, per exam key (section 4), without any value.

    `documents` are ``status()["documents"]`` summaries; only those with ``pending_count > 0``
    are read. `reviews` maps a document id to its ``review(id)`` result. Each pending,
    unapproved candidate is grouped by :func:`candidate_exam_key`; candidates with no exam are
    left out (they have no row to show on), and so are by-hand rows (`by_hand`), which the
    owner types from the report and cannot approve. Each entry is ``{"document_id", "title", "date",
    "count", "ai_only"}``: `date` is the newest candidate date, else the document date;
    `ai_only` is true when every pending value of that exam in that document was read by the AI
    model only. Lists are ordered newest date first, then by document id.
    """
    documents = list(documents)
    grouped: dict[str, dict[str, dict]] = {}
    for document in documents:
        pending = document.get("pending_count")
        identifier = document.get("id")
        if type(pending) is not int or pending <= 0 or not isinstance(identifier, str):
            continue
        review = reviews.get(identifier)
        if not isinstance(review, Mapping):
            continue
        for row in review.get("candidates") or []:
            # A by-hand row of a scanned report has no value and can never be approved, so it
            # is not a value waiting for review (OCR-AGREE-12 D1).
            if not isinstance(row, Mapping) or row.get("approved") or row.get("by_hand"):
                continue
            exam_key = candidate_exam_key(row)
            if exam_key is None:
                continue
            entry = grouped.setdefault(exam_key, {}).setdefault(
                identifier,
                {
                    "document_id": identifier,
                    "title": document.get("title"),
                    "dates": [],
                    "count": 0,
                    "ai_only": True,
                },
            )
            entry["count"] += 1
            entry["ai_only"] = entry["ai_only"] and row.get("source") == "model"
            if (day := as_date(row.get("date"))) is not None:
                entry["dates"].append(day)
    dated = {document.get("id"): document.get("date") for document in documents}
    result: dict[str, list[dict]] = {}
    for exam_key, by_document in sorted(grouped.items()):
        lines = []
        for identifier, entry in by_document.items():
            day = max(entry.pop("dates"), default=None)
            if day is None:
                day = as_date(dated.get(identifier))
            lines.append({**entry, "date": _iso(day)})
        lines.sort(key=lambda line: line["document_id"])
        lines.sort(key=lambda line: line["date"] or "", reverse=True)
        result[exam_key] = lines
    return result
