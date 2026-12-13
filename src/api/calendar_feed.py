"""The health calendar feed (NUTRITION_AND_CALENDAR.md 6.1 to 6.4, CAL-01).

One RFC 5545 file with the test checklist and appointment reminders, the accepted meal plans,
the planned training sessions and the recorded Apple workouts. Building it takes three steps:

* :func:`collect_feed` (pure) turns store data into :class:`FeedEvent` values and the
  ``calendar_entry`` rows to stamp;
* the planning store stamps those rows (``stamp_calendar``), which gives each UID its SEQUENCE
  and DTSTAMP, and prunes cancellations that have run their course;
* :func:`render_feed` (pure) writes the file.

:func:`build_feed` runs the three steps against the stores, and :func:`create_calendar_router`
serves ``GET /v1/calendar/feed.ics`` for CAL-02 to mount on the owner app.

Rules carried from the design reviews:

* C-1: test checklist events keep ``personal_clinical``'s DESCRIPTION exactly, at every level.
  A date the owner typed in an exam plan (PANEL_EXAM_PLANNING.md section 7, EXAMS-10) is one
  all-day event without RRULE under the exam's own test UID, with the C-1 text that design adds
  (:data:`TYPED_DATE_DESCRIPTION`). One exam has one plan, so a change of mode updates the same
  event and bumps its SEQUENCE; mode "none", a removed plan or a used date cancels it.
* C-2: nothing from the medicine or journal stores is read, so no medicine, supplement, dose,
  schedule or journal text can reach the feed. No nutrient amount, target, test name, value,
  heart rate, route, LOCATION, ATTENDEE or URL is written either.
* C-3: minimal reminder titles read "Health reminder". CLASS:PRIVATE is written but is not
  relied on.
* M7: every TEXT value goes through :func:`ics_text` before ``fold_line``. The only property
  parameter is the constant ``VALUE=DATE``.
* N-2: the future meals of a ``needs_review`` plan are STATUS:CANCELLED. A meal already
  cancelled stays cancelled once its time has passed, so it does not reappear.

UIDs are ``ph-<kind>-<32 hex>@personal-health``: the first 16 bytes of
``HMAC-SHA256(K_cal, kind || 0x00 || reference)`` with ``K_cal`` derived from ``store-key``
under ``calendar uid v1`` (6.3, L4), so they are the same on SQLite and PostgreSQL. References
are concatenated as written in 6.3: ``exam_key`` (repeat interval or typed date alike);
``"appointment"``; ``plan_id + day + slot``;
``day + "training"``; and, for workouts, ``"apple" + start + end`` in UTC basic format, because
neither sync store lists a workout's external identifier (see the CAL-01 report).
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .clinical_exams import valid_interval
from .goal_planning import SESSION_TYPES, WEEKDAYS, with_plan_sessions
from .health_overview import reporting_zone
from .localdb.config import derive_key
from .localdb.contracts import LocalStorageError, LocalStorageUnavailable
from .owner_request import owner_only
from .personal_clinical import _ITEM_SUMMARY, fold_line, repeat_rule

# --------------------------------------------------------------------------- constants

FEED_ROUTE = "/v1/calendar/feed.ics"
PRODID = "-//Personal Health//Health Calendar//EN"
FILE_NAME = "health-calendar.ics"
UID_PURPOSE = "calendar uid v1"
UID_DOMAIN = "@personal-health"

KINDS = ("test", "appointment", "meal", "training", "workout")
PRIVACY_LEVELS = ("minimal", "standard", "detailed")
DEFAULT_PRIVACY = "minimal"

MAX_EVENTS = 2_000
MAX_BYTES = 1024 * 1024
MEAL_MINUTES = 30
PLAN_PAST_DAYS = 7
PLAN_FUTURE_DAYS = 28
WORKOUT_DAYS = 30
#: How long a removed item, and every legacy test UID after the switch, is sent as cancelled.
CANCEL_DAYS = 60
#: A stored entry that is no longer emitted and has not changed for this long has left every
#: window; it is marked for pruning so the table does not grow without end.
RETIRE_DAYS = 90
MAX_RETIRE = 500
WORKOUT_PAGE = 100
MAX_WORKOUT_PAGES = MAX_EVENTS // WORKOUT_PAGE + 1
MAX_TITLE = 80
MAX_FOOD_NAME = 200

HEALTH_REMINDER = "Health reminder"
TEST_TITLE = _ITEM_SUMMARY  # "Test checklist reminder", as personal_clinical writes it
APPOINTMENT_TITLE = "Appointment reminder"
OPEN_APP = "Open Personal Health for the details."
#: C-1: personal_clinical's checklist DESCRIPTION, word for word, keyed by recurrence source.
TEST_DESCRIPTIONS = {
    "owner": (
        "Repeat interval you set. When to test is your clinician's decision."
        " Open Personal Health for the details."
    ),
    "document": (
        "Repeat interval taken from a saved test request. When to test is your clinician's"
        " decision. Open Personal Health for the details."
    ),
}
#: C-1 addition (PANEL_EXAM_PLANNING.md section 7, amends ADR-019 6.1): a date the owner typed.
TYPED_DATE_DESCRIPTION = (
    "Date you set. When to test is your clinician's decision. Open Personal Health for the details."
)
MEAL_TITLE = "Meal"
TRAINING_TITLE = "Training session"
WORKOUT_TITLE = "Workout"
#: The page's slot names (nutrition_ui.js `slotNames`), used when a meal has no label.
SLOT_TITLES = {
    "breakfast": "Breakfast",
    "snack_1": "Snack 1",
    "lunch": "Lunch",
    "snack_2": "Snack 2",
    "dinner": "Dinner",
    "snack_3": "Snack 3",
}
SESSION_TITLES = {
    "run": "Run",
    "walk": "Walk",
    "cycle": "Cycle",
    "swim": "Swim",
    "strength": "Strength",
    "hiit": "HIIT",
    "yoga": "Yoga",
    "sport": "Sport",
    "other": "Session",
}
#: Marks when this feed first replaced the legacy test UIDs (6.3). Not an event; never pruned.
SWITCH_UID = "ph-legacy-switch-v1" + UID_DOMAIN
SWITCH_STATE = hashlib.sha256(b"calendar legacy switch v1").hexdigest()
#: A reminder whose cancellation has run its course. Reminders have no window, so the row is kept
#: (never pruned) and its SEQUENCE keeps counting if the same exam or appointment comes back.
DORMANT_STATE = hashlib.sha256(b"calendar dormant v1").hexdigest()

_UNAVAILABLE = "Local storage unavailable"
_BAD_TIMEZONE = "Use a known IANA timezone, for example Europe/London"
_BAD_QUERY = "Send only one timezone parameter"
# CR-FIX-1 (L2): a feed without a zone is refused, never silently built in UTC.
_MISSING_TIMEZONE = "Add ?timezone= with your IANA time zone, for example ?timezone=Europe/London"
_NO_STORE = {"Cache-Control": "no-store"}
_STORAGE_ERRORS = (LocalStorageError, InvalidTag, sqlite3.Error)
_LEGACY_UID = re.compile(r"[0-9a-f]{32}")
# L-6: a legacy UID and DTSTAMP from the clinical store reach the file only in these forms.
_LEGACY_FULL_UID = re.compile(r"[0-9a-f]{32}" + re.escape(UID_DOMAIN))
_LEGACY_STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_PLAN_ID = re.compile(r"[0-9a-f]{32}")
_STAMP = "%Y%m%dT%H%M%SZ"
# M7: CR, every other C0 control (LF is kept and escaped), DEL, the C1 controls, U+2028,
# U+2029 and lone surrogates (which cannot be written as UTF-8) are removed.
_REMOVED = {
    **dict.fromkeys(code for code in range(0x20) if code != 0x0A),
    **dict.fromkeys(range(0x7F, 0xA0)),
    0x2028: None,
    0x2029: None,
    **dict.fromkeys(range(0xD800, 0xE000)),
}


# --------------------------------------------------------------------------- text and keys


def ics_text(value: str) -> str:
    """One RFC 5545 TEXT value (section 3.3.11), safe to put after a property name (M7).

    Control characters go first, then ``\\``, ``;``, ``,`` and LF are escaped. Folding is left
    to ``fold_line``.
    """
    cleaned = str(value).translate(_REMOVED)
    return (
        cleaned.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def _plain(value: object, maximum: int) -> str:
    """Owner or source text for a title: one line, without controls, at most `maximum` long."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.translate(_REMOVED).split())[:maximum]


def calendar_uid_key(root_key: bytes) -> bytes:
    """``K_cal``: the one key purpose shared by both backends (6.3, L4)."""
    return derive_key(root_key, UID_PURPOSE)


def event_uid(uid_key: bytes, kind: str, reference: str) -> str:
    if kind not in KINDS:
        raise ValueError("unknown calendar kind")
    message = kind.encode("ascii") + b"\x00" + reference.encode("utf-8")
    return f"ph-{kind}-{hmac.digest(uid_key, message, 'sha256')[:16].hex()}{UID_DOMAIN}"


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_STAMP)


def _local(day: date, clock: str, zone: ZoneInfo) -> datetime:
    """A wall-clock time on `day` in `zone`, in UTC. A time skipped by a daylight-saving change
    reads with the offset before the change (``fold=0``), so it lands just after the gap."""
    hours, minutes = map(int, clock.split(":"))
    return datetime.combine(day, time(hours, minutes), zone).astimezone(UTC)


def _stamp_text(value: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return _utc(moment)


# --------------------------------------------------------------------------- events


@dataclass(frozen=True)
class FeedEvent:
    """One VEVENT before stamping.

    `lines` are the unfolded content lines between UID/DTSTAMP/SEQUENCE and END:VEVENT,
    VALARM included; their SHA-256 is the entry's state. Legacy cancellations are not stamped:
    they carry their own `sequence` and `dtstamp`.
    """

    uid: str
    kind: str
    lines: tuple[str, ...]
    sort_key: str
    priority: int
    distance: float
    cancel_until: date | None = None
    legacy: bool = False
    sequence: int | None = None
    dtstamp: str | None = None

    @property
    def state_sha256(self) -> str:
        return hashlib.sha256("\n".join(self.lines).encode("utf-8")).hexdigest()

    def stamp_row(self) -> dict:
        return {
            "uid": self.uid,
            "kind": self.kind,
            "state_sha256": self.state_sha256,
            "cancel_until": None if self.cancel_until is None else self.cancel_until.isoformat(),
        }


def _content(
    start: date | datetime,
    end: datetime | None,
    title: str,
    description: str | None,
    *,
    rule: str | None = None,
    alarm: bool = False,
    cancelled: bool = False,
) -> tuple[str, ...]:
    if isinstance(start, datetime):
        lines = [f"DTSTART:{_utc(start)}"]
        if end is not None:
            lines.append(f"DTEND:{_utc(end)}")
    else:
        lines = [f"DTSTART;VALUE=DATE:{start:%Y%m%d}"]
    lines.append(f"SUMMARY:{ics_text(title)}")
    if description is not None and not cancelled:
        lines.append(f"DESCRIPTION:{ics_text(description)}")
    lines += ["CLASS:PRIVATE", "TRANSP:TRANSPARENT"]
    if cancelled:
        lines.append("STATUS:CANCELLED")
        return tuple(lines)
    if rule is not None:
        lines.append(rule)
    if alarm:
        lines += [
            "BEGIN:VALARM",
            "TRIGGER:-P1D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{ics_text(title)}",
            "END:VALARM",
        ]
    return tuple(lines)


def _sort_key(start: date | datetime) -> str:
    return _utc(start) if isinstance(start, datetime) else f"{start:%Y%m%d}"


def _distance(start: date | datetime, now: datetime) -> float:
    moment = start if isinstance(start, datetime) else datetime.combine(start, time(), UTC)
    return abs((moment - now).total_seconds())


def _event(uid, kind, start, now, lines, *, priority=1, **extra) -> FeedEvent:
    return FeedEvent(
        uid=uid,
        kind=kind,
        lines=lines,
        sort_key=_sort_key(start),
        priority=priority,
        distance=_distance(start, now),
        **extra,
    )


def _reminder_title(privacy: str, full: str) -> str:
    return HEALTH_REMINDER if privacy == "minimal" else full


def _iso_day(value: object) -> date | None:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ----- clinical reminders


def _test_events(clinical: dict, uid_key: bytes, privacy: str, now: datetime) -> list[FeedEvent]:
    events = []
    title = _reminder_title(privacy, TEST_TITLE)
    for entry in clinical.get("tests") or []:
        if entry.get("cancelled") or not isinstance(entry.get("exam_key"), str):
            continue
        start = _iso_day(entry.get("start"))
        every, unit, anchor = entry.get("every"), entry.get("unit"), entry.get("anchor_day")
        # As personal_clinical._item_event: "owner" is "you set", anything else a request.
        description = TEST_DESCRIPTIONS["owner" if entry.get("source") == "owner" else "document"]
        if start is None or not valid_interval(every, unit):
            continue
        if anchor is not None and (type(anchor) is not int or not 29 <= anchor <= 31):
            anchor = None
        uid = event_uid(uid_key, "test", entry["exam_key"])
        rule = repeat_rule(start, every, unit, anchor)
        lines = _content(start, None, title, description, rule=rule, alarm=True)
        events.append(_event(uid, "test", start, now, lines, priority=0))
    return events


def _typed_date_events(
    clinical: dict, taken: set[str], uid_key: bytes, privacy: str, now: datetime
) -> list[FeedEvent]:
    """One all-day event per date the owner typed and has not used up (section 7).

    `clinical["dates"]` is ``[{"exam_key", "date"}]``; an older store without it gives none. The
    UID is the exam's test UID, as for a repeat interval, so a change of mode is an update of
    the same event. A UID already in `taken` (an exam the checklist also lists) is left to that
    entry, and a malformed or repeated entry is skipped.
    """
    events = []
    title = _reminder_title(privacy, TEST_TITLE)
    dates = clinical.get("dates")
    for entry in dates if isinstance(dates, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("exam_key"), str):
            continue
        start = _iso_day(entry.get("date"))
        if start is None or not entry["exam_key"]:
            continue
        uid = event_uid(uid_key, "test", entry["exam_key"])
        if uid in taken:
            continue
        taken.add(uid)
        lines = _content(start, None, title, TYPED_DATE_DESCRIPTION, alarm=True)
        events.append(_event(uid, "test", start, now, lines, priority=0))
    return events


def _appointment_event(
    clinical: dict, uid_key: bytes, privacy: str, now: datetime
) -> FeedEvent | None:
    reminder = clinical.get("reminder")
    if not isinstance(reminder, dict):
        return None
    start = _iso_day(reminder.get("next_date"))
    interval = reminder.get("interval_days")
    if start is None or (interval is not None and (type(interval) is not int or interval < 1)):
        return None
    rule = None if interval is None else f"RRULE:FREQ=DAILY;INTERVAL={interval}"
    title = _reminder_title(privacy, APPOINTMENT_TITLE)
    lines = _content(start, None, title, OPEN_APP, rule=rule, alarm=True)
    uid = event_uid(uid_key, "appointment", "appointment")
    return _event(uid, "appointment", start, now, lines, priority=0)


def _legacy_events(clinical: dict, privacy: str, now: datetime) -> list[FeedEvent]:
    """Every test UID of the running backend's own derivation, and the appointment's, as
    cancelled (6.3). Their SEQUENCE is one more than the backend's own."""
    found = []
    reminder = clinical.get("reminder")
    entries = [(entry, "test", entry.get("start")) for entry in clinical.get("tests") or []]
    if isinstance(reminder, dict):
        entries.append((reminder, "appointment", reminder.get("next_date")))
    for entry, kind, start_text in entries:
        uid, sequence = entry.get("uid"), entry.get("sequence")
        start = _iso_day(start_text)
        stamp = entry.get("timestamp")
        if (
            not isinstance(uid, str)
            or not _LEGACY_UID.fullmatch(uid)
            or type(sequence) is not int
            or sequence < 0
            or start is None
            or not isinstance(stamp, str)
            or not _LEGACY_STAMP.fullmatch(stamp)
            or not _LEGACY_FULL_UID.fullmatch(uid + UID_DOMAIN)
        ):
            continue  # L-6: a malformed entry is left out; the rest of the feed is unchanged
        title = _reminder_title(privacy, TEST_TITLE if kind == "test" else APPOINTMENT_TITLE)
        lines = _content(start, None, title, None, cancelled=True)
        found.append(
            _event(
                uid + UID_DOMAIN,
                kind,
                start,
                now,
                lines,
                priority=0,
                legacy=True,
                sequence=sequence + 1,
                dtstamp=stamp,
            )
        )
    return found


# ----- meals


def _slot_title(meal: dict, nutrition_profile: dict | None) -> str:
    label = _plain(meal.get("label"), MAX_TITLE)
    if not label:
        labels = (nutrition_profile or {}).get("meal_schedule_labels") or {}
        label = _plain(labels.get(meal.get("slot")), MAX_TITLE) if isinstance(labels, dict) else ""
    return label or SLOT_TITLES.get(meal.get("slot"), MEAL_TITLE)


def _grams(value: object) -> str | None:
    if type(value) is int:
        return str(value)
    if type(value) is float and math.isfinite(value) and abs(value) < 1e6:
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return None


def _meal_description(meal: dict) -> str:
    lines = []
    for item in meal.get("items") or []:
        if not isinstance(item, dict):
            continue
        name, grams = _plain(item.get("food_name"), MAX_FOOD_NAME), _grams(item.get("grams"))
        if name and grams is not None:
            lines.append(f"{name}, {grams} g")
    return "\n".join([*lines, OPEN_APP])


def _shown_plans(plans: list[dict]) -> list[dict]:
    """The newest accepted or needs_review version of each lineage.

    A needs_review version that was never accepted (a draft that failed the N-2 re-check) is
    not shown: its meals were never accepted, so they never reach the calendar.
    """
    newest: dict[str, dict] = {}
    for plan in plans:
        state = plan.get("state")
        if state not in {"accepted", "needs_review"}:
            continue
        if state == "needs_review" and not plan.get("accepted_at"):
            continue
        lineage = plan.get("plan_id")
        if not isinstance(lineage, str) or not _PLAN_ID.fullmatch(lineage):
            continue
        if type(plan.get("version")) is not int:
            continue
        if lineage not in newest or plan["version"] > newest[lineage]["version"]:
            newest[lineage] = plan
    return [newest[key] for key in sorted(newest)]


def _meal_parts(meal: object, first: date, last: date, zone: ZoneInfo):
    if not isinstance(meal, dict):
        return None
    day, clock, slot = _iso_day(meal.get("day")), meal.get("start_local"), meal.get("slot")
    if day is None or not first <= day <= last or slot not in SLOT_TITLES:
        return None
    if not isinstance(clock, str) or not _CLOCK.fullmatch(clock):
        return None
    return day, _local(day, clock, zone), slot


def _meal_events(
    plans: list[dict],
    nutrition_profile: dict | None,
    stored: dict[str, dict],
    uid_key: bytes,
    privacy: str,
    now: datetime,
    zone: ZoneInfo,
    first: date,
    last: date,
) -> list[FeedEvent]:
    events = []
    for plan in _shown_plans(plans):
        review = plan["state"] == "needs_review"
        for meal in plan.get("meals") or []:
            parts = _meal_parts(meal, first, last, zone)
            if parts is None:
                continue
            day, start, slot = parts
            uid = event_uid(uid_key, "meal", plan["plan_id"] + day.isoformat() + slot)
            if privacy == "minimal":
                title, description = MEAL_TITLE, OPEN_APP
            elif privacy == "standard":
                title, description = _slot_title(meal, nutrition_profile), OPEN_APP
            else:
                title, description = (
                    _slot_title(meal, nutrition_profile),
                    _meal_description(meal),
                )
            end = start + timedelta(minutes=MEAL_MINUTES)
            confirmed = _content(start, end, title, description)
            cancelled = _content(start, end, title, description, cancelled=True)
            lines = confirmed
            if review:
                # N-2: future meals are cancelled; one already cancelled stays so after its time.
                was = (stored.get(uid) or {}).get("state_sha256")
                cancelled_state = hashlib.sha256("\n".join(cancelled).encode()).hexdigest()
                if start >= now or was == cancelled_state:
                    lines = cancelled
            events.append(_event(uid, "meal", start, now, lines))
    return events


def _meal_candidates(
    plans: list[dict], uid_key: bytes, zone: ZoneInfo, first: date, last: date
) -> dict[str, date]:
    """Every meal UID any plan version has in the window, with its day: a stored one that is not
    emitted now was removed or superseded."""
    found = {}
    for plan in plans:
        lineage = plan.get("plan_id")
        if not isinstance(lineage, str) or not _PLAN_ID.fullmatch(lineage):
            continue
        for meal in plan.get("meals") or []:
            parts = _meal_parts(meal, first, last, zone)
            if parts is not None:
                day, _, slot = parts
                found[event_uid(uid_key, "meal", lineage + day.isoformat() + slot)] = day
    return found


# ----- planned training


def _session(day: object) -> dict | None:
    if not isinstance(day, dict) or day.get("type") not in SESSION_TYPES:
        return None
    if day["type"] == "rest":
        return None
    minutes = day.get("minutes")
    if type(minutes) is not int or not 1 <= minutes <= 600:
        return None
    clock = day.get("start_time")
    return {
        "type": day["type"],
        "minutes": minutes,
        "start_time": clock if isinstance(clock, str) and _CLOCK.fullmatch(clock) else None,
    }


def _instant(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)


def _past_plan(day: date, revisions: list[dict], zone: ZoneInfo) -> dict | None:
    """The weekly plan in effect at the end of `day`, from the plan revisions (7.1)."""
    end = datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC)
    found, plan = False, None
    for revision in revisions:
        saved = _instant(revision.get("saved_at")) if isinstance(revision, dict) else None
        if saved is not None and saved < end:
            found, plan = True, revision.get("plan")
    if not found:
        first = revisions[0] if isinstance(revisions[0], dict) else {}
        plan = first.get("plan") if first.get("seeded") else None
    return plan if isinstance(plan, dict) else None


def _training_events(
    training_profile: dict | None,
    revisions: list[dict] | None,
    uid_key: bytes,
    privacy: str,
    now: datetime,
    zone: ZoneInfo,
    today: date,
    first: date,
    last: date,
) -> list[FeedEvent]:
    """One event per planned day (6.3: per date, never a weekly rule).

    Today and later follow the current plan. An earlier day follows the revision in effect then;
    revisions keep no start time, so a past day keeps the current start time only while its
    weekday's session type and minutes are unchanged, and is all-day otherwise.
    """
    current = (with_plan_sessions(training_profile) or {}).get("training_plan")
    current = current if isinstance(current, dict) else None
    events = []
    day = first
    while day <= last:
        weekday = WEEKDAYS[day.weekday()]
        today_on = _session((current or {}).get(weekday))
        if day >= today or not revisions:
            session = today_on
        else:
            past = _session((_past_plan(day, revisions, zone) or {}).get(weekday))
            session = past
            if past is not None:
                keeps = today_on is not None and (today_on["type"], today_on["minutes"]) == (
                    past["type"],
                    past["minutes"],
                )
                session = {**past, "start_time": today_on["start_time"] if keeps else None}
        if session is not None:
            if session["start_time"] is None:
                start, end = day, None
            else:
                start = _local(day, session["start_time"], zone)
                end = start + timedelta(minutes=session["minutes"])
            if privacy == "minimal":
                title = TRAINING_TITLE
            else:
                name = SESSION_TITLES[session["type"]]
                title = f"{name} · {session['minutes']} min (planned)"
            uid = event_uid(uid_key, "training", day.isoformat() + "training")
            lines = _content(start, end, title, OPEN_APP)
            events.append(_event(uid, "training", start, now, lines))
        day += timedelta(days=1)
    return events


# ----- recorded workouts


def _workout_events(
    workouts: list[dict], uid_key: bytes, privacy: str, now: datetime
) -> list[FeedEvent]:
    events, seen = [], set()
    earliest = now - timedelta(days=WORKOUT_DAYS)
    for workout in workouts:
        if not isinstance(workout, dict):
            continue
        start, end = _instant(workout.get("start")), _instant(workout.get("end"))
        if start is None or not earliest <= start <= now:
            continue
        seconds = workout.get("duration_seconds")
        if end is None or end <= start:
            if type(seconds) in {int, float} and 0 < seconds < 86_400:
                end = start + timedelta(seconds=seconds)
            else:
                end = start + timedelta(minutes=1)
        if type(seconds) not in {int, float} or not 0 < seconds < 86_400 * 7:
            seconds = (end - start).total_seconds()
        uid = event_uid(uid_key, "workout", "apple" + _utc(start) + _utc(end))
        if uid in seen:
            continue  # the same span from two sources shows once
        seen.add(uid)
        name = _plain(workout.get("name"), MAX_TITLE) or WORKOUT_TITLE
        if privacy == "minimal":
            title = WORKOUT_TITLE
        elif privacy == "standard":
            title = f"{name} (recorded)"
        else:
            title = f"{name} (recorded) · {max(1, round(seconds / 60))} min"
        lines = _content(start, end, title, OPEN_APP)
        events.append(_event(uid, "workout", start, now, lines))
    return events


# ----- removed items


def _removed_events(
    stored: dict[str, dict],
    live: set[str],
    candidates: dict[str, tuple[str, date]],
    privacy: str,
    now: datetime,
    today: date,
) -> tuple[list[FeedEvent], list[dict]]:
    """Cancellations for removed or superseded items (6.3), each sent for CANCEL_DAYS, and the
    rows that put finished reminder cancellations to rest (DORMANT_STATE).

    A meal or session is known to be removed only while its day is in the window; one that has
    merely left the window is never cancelled. Reminders have no window. Workouts are never
    cancelled: one that is no longer listed cannot be told from one older than the window.
    """
    found, dormant = [], []
    titles = {
        "test": _reminder_title(privacy, TEST_TITLE),
        "appointment": _reminder_title(privacy, APPOINTMENT_TITLE),
        "meal": MEAL_TITLE,
        "training": TRAINING_TITLE,
    }
    for uid, entry in stored.items():
        kind = entry.get("kind")
        if uid in live or uid == SWITCH_UID or kind not in titles:
            continue
        if entry.get("state_sha256") == DORMANT_STATE:
            continue
        until = _iso_day(entry.get("cancel_until"))
        if until is not None and until < today:
            # It has run its course: prune_calendar removes a meal or session, a reminder rests.
            if kind in {"test", "appointment"}:
                dormant.append(
                    {"uid": uid, "kind": kind, "state_sha256": DORMANT_STATE, "cancel_until": None}
                )
            continue
        if kind in {"meal", "training"}:
            if uid not in candidates:
                continue
            start = candidates[uid][1]
        else:
            start = None
        until = until or today + timedelta(days=CANCEL_DAYS)
        start = start or until - timedelta(days=CANCEL_DAYS)
        lines = _content(start, None, titles[kind], None, cancelled=True)
        found.append(_event(uid, kind, start, now, lines, cancel_until=until))
    return found, dormant


# --------------------------------------------------------------------------- collection


@dataclass(frozen=True)
class CollectedFeed:
    """What :func:`collect_feed` decided: the events and the rows to stamp."""

    events: tuple[FeedEvent, ...]
    stamp_rows: tuple[dict, ...]
    privacy: str
    truncated: bool


def _estimate(event: FeedEvent) -> int:
    # UID, DTSTAMP, SEQUENCE, BEGIN and END lines take at most 160 octets with their CRLFs.
    return 160 + sum(len(fold_line(line).encode("utf-8")) + 2 for line in event.lines)


def collect_feed(
    *,
    clinical: dict,
    nutrition_profile: dict | None,
    plans: list[dict],
    training_profile: dict | None,
    plan_revisions: list[dict] | None,
    workouts: list[dict],
    stored: list[dict],
    uid_key: bytes,
    now: datetime,
    zone: ZoneInfo,
) -> CollectedFeed:
    """Every event of the feed, before stamping. Pure: no store is called.

    - `clinical`: ``ClinicalStore.calendar_events()``; its ``dates`` (EXAMS-05) may be absent.
    - `nutrition_profile`: ``PlanningStore.profile()`` (privacy level and slot labels).
    - `plans`: ``PlanningStore.plans(first, last)`` for the meal window.
    - `training_profile`: ``ProfileStore.get()``; `plan_revisions`: its ``plan_revisions()``,
      or None when they cannot be read (past days then follow the current plan).
    - `workouts`: list items of ``SyncStore.list_workouts``, newest first or in any order.
    - `stored`: ``PlanningStore.calendar_entries()``.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    privacy = (nutrition_profile or {}).get("calendar_privacy")
    privacy = privacy if privacy in PRIVACY_LEVELS else DEFAULT_PRIVACY
    today = now.astimezone(zone).date()
    first = today - timedelta(days=PLAN_PAST_DAYS)
    last = today + timedelta(days=PLAN_FUTURE_DAYS)
    by_uid = {entry["uid"]: entry for entry in stored if isinstance(entry, dict) and "uid" in entry}

    live = _test_events(clinical, uid_key, privacy, now)
    live += _typed_date_events(clinical, {event.uid for event in live}, uid_key, privacy, now)
    appointment = _appointment_event(clinical, uid_key, privacy, now)
    if appointment is not None:
        live.append(appointment)
    live += _meal_events(plans, nutrition_profile, by_uid, uid_key, privacy, now, zone, first, last)
    live += _training_events(
        training_profile, plan_revisions, uid_key, privacy, now, zone, today, first, last
    )
    live += _workout_events(workouts, uid_key, privacy, now)
    live_uids = {event.uid for event in live}
    candidates = {
        uid: ("meal", day)
        for uid, day in _meal_candidates(plans, uid_key, zone, first, last).items()
    }
    day = first
    while day <= last:
        candidates[event_uid(uid_key, "training", day.isoformat() + "training")] = ("training", day)
        day += timedelta(days=1)
    removed, dormant = _removed_events(by_uid, live_uids, candidates, privacy, now, today)

    events = [*live, *removed, *_legacy_events(clinical, privacy, now)]
    # Limits (6.4): reminders first, then the events nearest to now.
    events.sort(key=lambda event: (event.priority, event.distance, event.uid))
    kept, size = [], 200
    for event in events:
        cost = _estimate(event)
        if len(kept) == MAX_EVENTS or size + cost > MAX_BYTES:
            break
        kept.append(event)
        size += cost
    truncated = len(kept) < len(events)

    rows = [event.stamp_row() for event in kept if not event.legacy]
    # Sent every time: an unchanged row comes back with its first stamp, the switch time.
    rows.append(
        {"uid": SWITCH_UID, "kind": "test", "state_sha256": SWITCH_STATE, "cancel_until": None}
    )
    rows += dormant
    keep = {row["uid"] for row in rows} | live_uids | {event.uid for event in removed}
    retire_before = now - timedelta(days=RETIRE_DAYS)
    retired = 0
    for uid, entry in sorted(by_uid.items()):
        if retired == MAX_RETIRE or uid in keep:
            continue
        # Reminders are never retired, so their SEQUENCE never starts again from 0.
        if entry.get("cancel_until") is not None or entry.get("kind") not in {
            "meal",
            "training",
            "workout",
        }:
            continue
        stamped = _instant(entry.get("stamped_at"))
        if stamped is not None and stamped < retire_before:
            rows.append(
                {
                    "uid": uid,
                    "kind": entry["kind"],
                    "state_sha256": entry["state_sha256"],
                    "cancel_until": today.isoformat(),
                }
            )
            retired += 1
    kept.sort(key=lambda event: (event.sort_key, event.uid))
    return CollectedFeed(tuple(kept), tuple(rows), privacy, truncated)


# --------------------------------------------------------------------------- rendering


def render_feed(
    collected: CollectedFeed, stamped: list[dict], now: datetime, zone: ZoneInfo
) -> str:
    """The calendar file. Pure.

    `stamped` is what ``stamp_calendar`` returned for ``collected.stamp_rows``. Legacy UIDs are
    cancelled until CANCEL_DAYS after the switch row was first stamped, then left out.
    """
    by_uid = {entry["uid"]: entry for entry in stamped}
    switch = by_uid.get(SWITCH_UID)
    switched = _instant(switch["stamped_at"]) if switch else None
    switch_day = (switched or now).astimezone(zone).date()
    today = now.astimezone(zone).date()
    legacy_open = today < switch_day + timedelta(days=CANCEL_DAYS)
    switch_stamp = _utc(switched or now)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN"]
    for event in collected.events:
        if event.legacy:
            if not legacy_open:
                continue
            if not (
                _LEGACY_FULL_UID.fullmatch(event.uid)
                and isinstance(event.dtstamp, str)
                and _LEGACY_STAMP.fullmatch(event.dtstamp)
            ):
                continue  # L-6: never written into UID: or DTSTAMP: unchecked
            sequence, dtstamp = event.sequence, max(event.dtstamp or "", switch_stamp)
        else:
            entry = by_uid.get(event.uid)
            dtstamp = _stamp_text(entry.get("stamped_at")) if entry else None
            if entry is None or dtstamp is None:
                continue  # never happens with a store that honours the contract
            sequence = entry["sequence"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{event.uid}",
            f"DTSTAMP:{dtstamp}",
            f"SEQUENCE:{int(sequence)}",
            *event.lines,
            "END:VEVENT",
        ]
    lines += ["END:VCALENDAR", ""]
    return "\r\n".join(map(fold_line, lines))


# --------------------------------------------------------------------------- stores


def recent_workouts(sync_store, now: datetime, zone: ZoneInfo) -> list[dict]:
    """The list items of workouts that started in the last WORKOUT_DAYS, newest first."""
    earliest = now - timedelta(days=WORKOUT_DAYS)
    found, cursor = [], None
    for _ in range(MAX_WORKOUT_PAGES):
        page = sync_store.list_workouts(cursor, WORKOUT_PAGE, zone)
        items = page.get("workouts") or []
        found += items
        cursor = page.get("next_cursor")
        oldest = _instant(items[-1].get("start")) if items else None
        if cursor is None or oldest is None or oldest < earliest:
            break
    return found


def build_feed(
    *,
    clinical_store,
    planning_store,
    profile_store,
    sync_store,
    uid_key: bytes,
    now: datetime,
    zone: ZoneInfo,
) -> str:
    """Collect, stamp, prune and render. Store errors propagate (the router answers 503)."""
    today = now.astimezone(zone).date()
    first = today - timedelta(days=PLAN_PAST_DAYS)
    last = today + timedelta(days=PLAN_FUTURE_DAYS)
    clinical = clinical_store.calendar_events()
    nutrition_profile = planning_store.profile()
    plans = planning_store.plans(first, last)
    training_profile = profile_store.get()
    try:
        revisions = profile_store.plan_revisions()
    except InvalidTag:
        revisions = None  # an unreadable revision: past days follow the current plan
    workouts = recent_workouts(sync_store, now, zone)
    stored = planning_store.calendar_entries()
    collected = collect_feed(
        clinical=clinical,
        nutrition_profile=nutrition_profile,
        plans=plans,
        training_profile=training_profile,
        plan_revisions=revisions,
        workouts=workouts,
        stored=stored,
        uid_key=uid_key,
        now=now,
        zone=zone,
    )
    stamped = planning_store.stamp_calendar(list(collected.stamp_rows))
    planning_store.prune_calendar(today)
    return render_feed(collected, stamped, now, zone)


# --------------------------------------------------------------------------- router


def _owner(request: Request) -> None:
    """`owner_only`, with the refusal also marked `no-store`."""
    try:
        owner_only(request)
    except HTTPException as error:
        raise HTTPException(error.status_code, error.detail, headers=_NO_STORE) from None


def _storage_error(error: Exception) -> JSONResponse:
    """The 503 storage contract: generic text and an allowlisted reason only."""
    if isinstance(error, LocalStorageUnavailable):
        headers = {**error.headers(), **_NO_STORE}
        return JSONResponse(error.public_body(), status_code=503, headers=headers)
    if isinstance(error, LocalStorageError):
        return JSONResponse(error.public_body(), status_code=error.status_code, headers=_NO_STORE)
    return JSONResponse({"detail": _UNAVAILABLE}, status_code=503, headers=_NO_STORE)


def create_calendar_router(
    *,
    clinical_store,
    planning_store,
    profile_store,
    sync_store,
    root_key: bytes,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    """``GET /v1/calendar/feed.ics`` for the owner app (CAL-02 mounts it).

    - `clinical_store`: a ``ClinicalStoreContract`` (``calendar_events``).
    - `planning_store`: a ``PlanningStoreContract`` (profile, plans and calendar entries).
    - `profile_store`: a ``ProfileStoreContract`` (``get`` and ``plan_revisions``).
    - `sync_store`: anything with ``list_workouts(cursor, limit, timezone)``.
    - `root_key`: the 32-byte ``store-key``; ``K_cal`` is derived here (6.3).
    - `clock`: for tests.

    Query: ``timezone`` (IANA name), required, exactly once; nothing else. Answers 200
    ``text/calendar`` as an attachment, 422 for a bad or missing query, 403 off this computer,
    503 for storage (with the ``storage`` reason and ``Retry-After`` while starting). Every
    answer is ``Cache-Control: no-store``.
    """
    uid_key = calendar_uid_key(root_key)
    now = clock or (lambda: datetime.now(UTC))
    router = APIRouter(dependencies=[Depends(_owner)])

    @router.get(FEED_ROUTE)
    async def calendar_feed(request: Request):
        params = request.query_params
        if set(params) - {"timezone"} or len(params.getlist("timezone")) > 1:
            return JSONResponse({"detail": _BAD_QUERY}, status_code=422, headers=_NO_STORE)
        if not params.get("timezone"):
            return JSONResponse({"detail": _MISSING_TIMEZONE}, status_code=422, headers=_NO_STORE)
        try:
            zone = reporting_zone(params["timezone"])
        except ValueError:
            return JSONResponse({"detail": _BAD_TIMEZONE}, status_code=422, headers=_NO_STORE)
        try:
            text = await run_in_threadpool(
                build_feed,
                clinical_store=clinical_store,
                planning_store=planning_store,
                profile_store=profile_store,
                sync_store=sync_store,
                uid_key=uid_key,
                now=now(),
                zone=zone,
            )
        except _STORAGE_ERRORS as error:
            return _storage_error(error)
        return Response(
            text.encode("utf-8"),
            media_type="text/calendar",
            headers={
                "Content-Disposition": f'attachment; filename="{FILE_NAME}"',
                **_NO_STORE,
            },
        )

    return router
