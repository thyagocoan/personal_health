"""Owner-only nutrition routes, phase N0 (NUTRITION_AND_CALENDAR.md 3, 4.1, 4.2, 5.1, 5.2; NUT-08).

The routes put the planning store (``PlanningStoreContract``, SQLite or PostgreSQL), the food
library and the pure rules of ``nutrition_plan`` together. There is no AI path here: nothing is
sent anywhere, and no route calls a model.

Rules carried here:

- N-1: owner targets are checked against ``bound_set`` before they are stored. Values outside
  the owner range, and any energy target below the hard energy floor, are refused with fixed
  texts. A plan is accepted only when the portion solver passed against the current targets and
  every planned day is at or above the current floor.
- N-2: every profile save runs the re-check of open plans inside the store's write transaction.
  If the re-check cannot complete, the save answers 503 and nothing changes.
- N-4 and L3: the banner comes from ``clinician_flag`` and ``listed_summary(today)``. A medicines
  list that cannot be read counts as ``any_current = true``, so the stricter banner applies; that
  banner needs no data, so it can always be shown. The server refuses, with 422
  ``clinician_confirmation_required``, an acceptance without the confirmation while the stricter
  banner applies, and the first acceptance of an AI-made plan.
- Lead decision (DB1 3): excluded groups, excluded foods and plan foods come only from the food
  library. Groups must be in the library's own group list and food references must be found by
  ``lookup()``; food names and nutrient snapshots are always the library's, never the caller's.

Errors: a rejected request is a 422 with a fixed message that never echoes it; a revision
conflict is 409 ``revision_conflict``; a PostgreSQL storage error answers its public body (503
with a reason, ``Retry-After`` while starting); an unreadable SQLite row answers 503 "Local
storage unavailable". A missing food library is a calm, fixed state: the food routes answer 200
``{"state": "not_built"}``, and the writes that need it answer 409 ``food_library_not_built``.
Every answer is ``Cache-Control: no-store``.

The router is not mounted here; CAL-02 mounts it on the owner app only.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import re
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import nutrition_plan as rules
from .food_library import (
    SEARCH_MAX_LIMIT,
    FoodLibraryError,
    FoodQueryError,
    allergen_labels,
    allergen_notices,
    planning_nutrients,
)
from .goal_planning import DAY_TYPES
from .health_overview import reporting_zone
from .localdb.contracts import LocalStorageError, LocalStorageUnavailable, RevisionConflict
from .owner_request import media_type, owner_only, read_body
from .planning_store import (
    ALLERGENS,
    BOUND_NUTRIENTS,
    CALENDAR_PRIVACY,
    CLINICIAN_FLAGS,
    GOALS,
    GRAMS,
    INTOLERANCES,
    MAX_EXCLUDED_FOODS,
    MAX_EXCLUDED_GROUPS,
    MAX_FOOD_NAME,
    MAX_GAP_MINUTES,
    MAX_ITEMS_PER_MEAL,
    MAX_LABEL,
    MAX_MEALS_PER_DAY,
    PATTERNS,
    REVIEW_CODES,
    SEXES,
    SLOT_KEYS,
    TARGET_NUTRIENTS,
    InvalidPlanning,
    validate_profile,
    validate_targets,
)

LOGGER = logging.getLogger(__name__)

# --------------------------------------------------------------------------- routes

PREFIX = "/v1/nutrition"
PROFILE_ROUTE = PREFIX + "/profile"
BOUNDS_ROUTE = PREFIX + "/bounds"
BOUND_ROUTE = PREFIX + "/bounds/{nutrient}"
TARGETS_ROUTE = PREFIX + "/targets"
TARGET_HISTORY_ROUTE = PREFIX + "/targets/history"
PLACEMENT_ROUTE = PREFIX + "/placement"
PLANS_ROUTE = PREFIX + "/plans"
PLAN_ROUTE = PREFIX + "/plans/{plan_id}"
PLAN_HISTORY_ROUTE = PLAN_ROUTE + "/history"
PLAN_DIFF_ROUTE = PLAN_ROUTE + "/diff"
PLAN_SOLVE_ROUTE = PLAN_ROUTE + "/solve"
PLAN_ACCEPT_ROUTE = PLAN_ROUTE + "/accept"
LIBRARY_ROUTE = PREFIX + "/library"
FOOD_GROUPS_ROUTE = PREFIX + "/food-groups"
FOODS_ROUTE = PREFIX + "/foods"
FOOD_ROUTE = PREFIX + "/foods/{food_ref}"

DEFAULT_SOURCES = Path(__file__).resolve().parent / "nutrition_sources.json"
MAX_BODY = 16 * 1024
MAX_PLAN_BODY = 128 * 1024
#: Default plan list window: four weeks back and eight weeks ahead of this week's Monday.
PLAN_WINDOW_BACK_DAYS = 28
PLAN_WINDOW_AHEAD_DAYS = 8 * 7 + 6
DEFAULT_SEARCH_LIMIT = 20

# --------------------------------------------------------------------------- fixed texts
# Every text this module writes is here, so the banned-word test can scan them all.

UNAVAILABLE = "Local storage unavailable"
CONFLICT_BODY = {"detail": "Changed elsewhere", "code": "revision_conflict"}
NOT_FOUND = "Not found"
DATA_UNUSABLE = "Stored nutrition data could not be used"

BAD_JSON = "Send a JSON object"
BAD_TIMEZONE = "Unknown reporting timezone"
BAD_REVISION = "Send the revision you last read"
BAD_VERSION = "Send the plan version you last read"
BAD_DATES = "Use valid first and last dates"
BAD_WEEK = "Start the plan week on a Monday"
BAD_PROFILE_BODY = "Send the nutrition profile and the revision you last read"
BAD_BOUND_BODY = "Send the bound's fields and the revision you last read"
BAD_TARGET_BODY = (
    "Send the targets, the clinician confirmation and the target version you last read"
)
BAD_CONFIRMATION = "Send the clinician confirmation as true or false"
BAD_EXCLUDED_FOOD = "Choose excluded foods from the food library"
BAD_EXCLUDED_GROUP = "Choose excluded food groups from the food library's group list"
BAD_MEALS = (
    f"Send up to {MAX_MEALS_PER_DAY} meals a day inside the plan week, each with a slot from the "
    f"list, an optional label and time, and 1 to {MAX_ITEMS_PER_MEAL} foods"
)
BAD_PLAN_FOOD = (
    f"Choose each food from the food library, with {GRAMS[0]} to {GRAMS[1]} g of each"
)
MEAL_TIME_NEEDED = "Set a time for each meal, or add its slot to your meal times for that day"
FOOD_NOT_ALLOWED = (
    "Some foods do not pass your allergy and food entries. Choose other foods from the search."
)
BAD_SEARCH = "Search with 1 to 80 characters and up to 8 words"
BAD_LIMIT = f"Use a limit from 1 to {SEARCH_MAX_LIMIT}"
BAD_DIFF = "Choose two different versions of this plan"
RECHECK_FAILED = (
    "Your plans could not be re-checked against the new entries, so nothing was saved. "
    "Try again."
)
TARGETS_NEEDED = "Save your targets before solving the plan."
TARGETS_REFUSED = "These targets were not saved."
NOT_ACCEPTABLE = "This plan cannot be accepted yet. Edit or solve it first."

FOOD_LIBRARY_TEXTS = {
    "not_built": (
        "The food library is not built yet. Food search and meal plans need it. Your profile, "
        "bounds and targets work without it."
    ),
    "unavailable": (
        "The food library could not be opened, or it does not match its recorded checksum. "
        "Build it again to search foods and plan meals."
    ),
}
#: Owner target refusals (4.1 rules 2 and 3, N-1).
TARGET_TEXTS = {
    "below_floor": (
        "An energy target cannot be below the energy floor (your recorded average resting energy "
        "use). This is a fixed product rule."
    ),
    "outside_bounds": (
        "A target is outside the bounds shown with their sources. Only bounds you enter from "
        "your clinician can widen them, and none can go below the energy floor."
    ),
    "energy_needed_for_percent": (
        "Enter an energy target as well, so this target can be checked against its "
        "percent-of-energy bound."
    ),
    "not_enough_recorded_days": rules.TEXTS["not_enough_recorded_days"],
}
#: N-4 banners, quoted from 4.2.
BANNER_TEXTS = {
    "medicines_or_condition": (
        "Your profile or medicines list shows medicines or a condition that may affect your "
        "diet. These targets were not adjusted for that. Discuss them with your clinician "
        "before use."
    ),
    "not_adjusted": (
        "These targets were not adjusted for any medicines, conditions or lab results. Discuss "
        "them with your clinician before use."
    ),
}
CONFIRMATION_LABEL = "I have discussed, or will discuss, these with my clinician"
CONFIRMATION_REQUIRED = (
    "Tick the box to confirm that you have discussed, or will discuss, these with your clinician."
)
ESTIMATE_NOTE = (
    "Recorded energy use is an estimate from Apple Health and can be inaccurate."
)
#: Why a plan cannot be accepted yet. Solver codes come from `nutrition_plan.SOLVER_CODES`.
ACCEPT_TEXTS = {
    "needs_review": "Edit the plan before accepting it.",
    "not_draft": "Only the newest draft of a plan can be accepted.",
    "food_library_not_built": FOOD_LIBRARY_TEXTS["not_built"],
    "food_library_unavailable": FOOD_LIBRARY_TEXTS["unavailable"],
    "targets_needed": "Save your targets, then solve the plan before accepting it.",
    "not_solved": "Solve this version of the plan before accepting it.",
    "targets_changed": (
        "Your targets changed after this plan was solved. Solve it again before accepting it."
    ),
    "below_floor": rules.TEXTS["plan_below_floor"],
    "energy_floor_unavailable": rules.TEXTS["not_enough_recorded_days"],
    "total_partial": (
        "A day's total is partial because some foods have no value in the source database. "
        "Edit the plan before accepting it."
    ),
    "unknown_food": (
        "A food in this plan is not in the current food library. Edit the plan before accepting "
        "it."
    ),
    "supplement": (
        "A food in this plan is marked as a supplement, and supplements are never planned. Edit "
        "the plan before accepting it."
    ),
}
ACCEPT_CODES = (
    "needs_review",
    "not_draft",
    "food_library_not_built",
    "food_library_unavailable",
    "food_filters",
    "targets_needed",
    "not_solved",
    "targets_changed",
    *rules.SOLVER_CODES,
)

_NO_STORE = {"Cache-Control": "no-store"}
_STORAGE_ERRORS = (LocalStorageError, InvalidTag, sqlite3.Error)
_ID = re.compile(r"[0-9a-f]{32}")
_INT = re.compile(r"(?:0|[1-9][0-9]{0,8})")
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_FOOD_REF = re.compile(r"[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}")
_BUILD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}")
_FILTER_KEYS = ("allergens", "intolerances", "pattern", "excluded_food_refs", "excluded_groups")
#: Filters used when no profile is saved yet (search, solve and totals).
EMPTY_PROFILE = {
    "allergens": [],
    "intolerances": [],
    "pattern": "omnivore",
    "excluded_food_refs": [],
    "excluded_groups": [],
}
_MEAL_KEYS = {"day", "slot", "label", "start_local", "items"}
_ITEM_KEYS = {"food_ref", "grams"}


# --------------------------------------------------------------------------- answers


class _Refusal(Exception):
    """A fixed answer raised anywhere in a route."""

    def __init__(self, status: int, body: dict, headers: dict | None = None):
        super().__init__(status)
        self.status = status
        self.body = body
        self.headers = headers or {}

    def response(self) -> JSONResponse:
        return JSONResponse(
            self.body, status_code=self.status, headers={**self.headers, **_NO_STORE}
        )


def _rejected(message: str, **extra: Any) -> _Refusal:
    return _Refusal(422, {"detail": message, **extra})


class _RecheckFailed(Exception):
    """The N-2 re-check could not complete (503); the store rolls the save back."""


class _LibraryMissing(Exception):
    """The re-check needs the food library and there is none (409); nothing is saved."""

    def __init__(self, state: str):
        super().__init__(state)
        self.state = state


def _library_refusal(state: str) -> _Refusal:
    return _Refusal(
        409,
        {
            "detail": FOOD_LIBRARY_TEXTS[state],
            "code": f"food_library_{state}",
            "food_library": state,
        },
    )


def _storage_error(error: Exception) -> JSONResponse:
    """HEALTH_PAGE_AND_CHAT section 3 bodies: generic text and an allowlisted reason only."""
    if isinstance(error, LocalStorageUnavailable):
        headers = {**error.headers(), **_NO_STORE}
        return JSONResponse(error.public_body(), status_code=503, headers=headers)
    if isinstance(error, LocalStorageError):
        return JSONResponse(error.public_body(), status_code=error.status_code, headers=_NO_STORE)
    return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=_NO_STORE)


def _guarded(function):
    """Map every refusal, HTTP error and storage error to a fixed `no-store` answer."""

    @functools.wraps(function)
    async def wrapper(*args, **kwargs):
        try:
            result = await function(*args, **kwargs)
        except _Refusal as refusal:
            return refusal.response()
        except HTTPException as error:
            return JSONResponse(
                {"detail": error.detail}, status_code=error.status_code, headers=_NO_STORE
            )
        except RevisionConflict:
            return JSONResponse(CONFLICT_BODY, status_code=409, headers=_NO_STORE)
        except _STORAGE_ERRORS as error:
            return _storage_error(error)
        except rules.NutritionPlanError:
            # Stored data the planning rules cannot use; the request itself was checked.
            return JSONResponse({"detail": DATA_UNUSABLE}, status_code=500, headers=_NO_STORE)
        if isinstance(result, Response):
            result.headers["Cache-Control"] = "no-store"
            return result
        return JSONResponse(result, headers=_NO_STORE)

    return wrapper


def _owner(request: Request) -> None:
    """`owner_only`, with the refusal also marked `no-store`."""
    try:
        owner_only(request)
    except HTTPException as error:
        raise HTTPException(error.status_code, error.detail, headers=_NO_STORE) from None


# --------------------------------------------------------------------------- request parsing


async def _json_body(request: Request, limit: int = MAX_BODY) -> dict:
    if media_type(request) != "application/json":
        raise HTTPException(415, "Use an application/json request")
    raw = await read_body(request, limit)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _rejected(BAD_JSON) from None
    if not isinstance(value, dict):
        raise _rejected(BAD_JSON)
    return value


def _single(request: Request, name: str, message: str) -> str | None:
    values = request.query_params.getlist(name)
    if len(values) > 1:
        raise _rejected(message)
    return values[0] if values else None


def _zone(request: Request) -> ZoneInfo:
    try:
        return reporting_zone(_single(request, "timezone", BAD_TIMEZONE) or "UTC")
    except ValueError:
        raise _rejected(BAD_TIMEZONE) from None


def _count(value: object, message: str, *, minimum: int) -> int:
    """A whole number from JSON (int) or a query string (decimal digits only)."""
    if type(value) is int:
        number = value
    elif isinstance(value, str) and _INT.fullmatch(value):
        number = int(value)
    else:
        raise _rejected(message)
    if not minimum <= number < 10**9:
        raise _rejected(message)
    return number


def _iso_day(value: object, message: str) -> date:
    if type(value) is not str or not _ISO_DAY.fullmatch(value):
        raise _rejected(message)
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise _rejected(message) from None
    if day.year < 2000:
        raise _rejected(message)
    return day


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _plan_id(value: str) -> str:
    """An identifier that cannot exist is an unknown plan (404), never a 422 echo."""
    if not _ID.fullmatch(value):
        raise _Refusal(404, {"detail": NOT_FOUND})
    return value


def _bool(value: object) -> bool:
    if type(value) is not bool:
        raise _rejected(BAD_CONFIRMATION)
    return value


def _store_message(error: InvalidPlanning) -> _Refusal:
    # The store's messages are fixed texts that never echo input (planning_store docstring).
    return _rejected(str(error))


# --------------------------------------------------------------------------- the router


def _default_sources() -> object:
    """The source register, read on every call so `usable_as_bound` changes apply at once."""
    try:
        return json.loads(DEFAULT_SOURCES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # then no reference bound is used (NUT-01: "marked unavailable")


def create_nutrition_router(
    planning_store,
    food_library,
    history,
    medicine_store,
    profile_store,
    *,
    clock: Callable[[], datetime] | None = None,
    sources: Callable[[], object] | None = None,
) -> APIRouter:
    """The owner-only nutrition routes (N0).

    - `planning_store`: a ``PlanningStoreContract`` (SQLite ``PlanningStore`` or PostgreSQL).
    - `food_library`: a zero-argument callable returning a ``FoodLibrary`` (or any object with
      its methods), or None while no library is built; it may raise ``FoodLibraryError`` for a
      library that cannot be opened. A library object may also be passed directly, or None.
    - `history`: anything with ``daily_history(zone, first, last)`` (the sync store).
    - `medicine_store`: anything with ``listed_summary(today)``, or None (counts as unreadable).
    - `profile_store`: anything with ``get()`` returning the profile with ``routine`` and
      ``training_plan``.
    - `clock` and `sources` are for tests; `sources` returns the parsed source register.
    """
    now = clock or (lambda: datetime.now(UTC))
    register = sources or _default_sources

    def provide():
        if food_library is None or not callable(food_library):
            return food_library  # None, or a fixed library object
        return food_library()

    router = APIRouter(dependencies=[Depends(_owner)])

    # ----- shared helpers (run in the thread pool)

    def library() -> tuple[str, Any]:
        """("ready", library), ("not_built", None) or ("unavailable", None)."""
        try:
            found = provide()
        except FoodLibraryError as error:
            LOGGER.warning("Food library unavailable (%s)", error.code)
            return "unavailable", None
        return ("ready", found) if found is not None else ("not_built", None)

    def need_library() -> Any:
        state, found = library()
        if found is None:
            raise _library_refusal(state)
        return found

    def today_in(zone: ZoneInfo) -> date:
        return now().astimezone(zone).date()

    def baseline(zone: ZoneInfo, today: date) -> dict:
        first = today - timedelta(days=rules.BASELINE_DAYS)
        rows = history.daily_history(zone, first, today - timedelta(days=1))
        return rules.energy_baseline(rows, today)

    def bounds_for(zone: ZoneInfo, today: date) -> tuple[dict, dict]:
        energy = baseline(zone, today)
        return energy, rules.bound_set(
            register=register(), baseline=energy, clinician=planning_store.bounds()
        )

    def banner(profile: Mapping | None, today: date) -> dict:
        """The N-4 banner. A medicines list that cannot be read counts as listed (L3)."""
        flag = (profile or {}).get("clinician_flag", "not_said")
        medicines = "readable"
        try:
            if medicine_store is None:
                raise LookupError("no medicines store")
            summary = medicine_store.listed_summary(today)
            listed = summary.get("any_current")
            if type(listed) is not bool:
                raise TypeError("listed_summary returned an unexpected value")
        except Exception as error:  # noqa: BLE001 - any failure must fail closed (L3)
            LOGGER.warning("Medicines list unreadable for nutrition (%s)", type(error).__name__)
            listed, medicines = True, "unreadable"
        kind = "medicines_or_condition" if flag == "yes" or listed else "not_adjusted"
        return {
            "kind": kind,
            "text": BANNER_TEXTS[kind],
            "clinician_flag": flag,
            "medicines_list": medicines,
            "confirmation_label": CONFIRMATION_LABEL,
            "confirmation_required": kind == "medicines_or_condition",
        }

    def filters_of(profile: Mapping | None) -> Mapping:
        return profile if profile is not None else EMPTY_PROFILE

    def library_groups(found) -> dict[str, str]:
        """The library's own food groups, by casefold, with the library's spelling."""
        method = getattr(found, "groups", None)
        # A library without a group list offers no groups, so no group can be excluded.
        values = method() if callable(method) else ()
        return {value.casefold(): value for value in values if isinstance(value, str) and value}

    def lookup(found, food_ref: object) -> Mapping | None:
        if type(food_ref) is not str or not _FOOD_REF.fullmatch(food_ref):
            return None
        try:
            record = found.lookup(food_ref)
        except FoodQueryError:
            return None
        return record if isinstance(record, Mapping) else None

    def build_id(found) -> str | None:
        meta = getattr(found, "meta", None)
        value = meta.get("build_id") if isinstance(meta, Mapping) else None
        return value if isinstance(value, str) and _BUILD.fullmatch(value) else None

    def attribution(found) -> list[dict]:
        method = getattr(found, "sources", None)
        return method() if callable(method) else []

    # ----- profile and the N-2 re-check

    def check_profile_foods(fields: dict, stored: Mapping | None) -> dict:
        """Excluded groups and foods only from the food library (lead decision DB1 3)."""
        state, found = library()
        refs = fields["excluded_food_refs"]
        groups = fields["excluded_groups"]
        if found is None:
            # Without a library only entries checked before (the stored ones) can be kept.
            kept_refs = set((stored or {}).get("excluded_food_refs") or [])
            kept_groups = set((stored or {}).get("excluded_groups") or [])
            if not set(refs) <= kept_refs:
                raise _rejected(BAD_EXCLUDED_FOOD, food_library=state)
            if not set(groups) <= kept_groups:
                raise _rejected(BAD_EXCLUDED_GROUP, food_library=state)
            return fields
        known = library_groups(found)
        if any(group.casefold() not in known for group in groups):
            raise _rejected(BAD_EXCLUDED_GROUP)
        if any(lookup(found, ref) is None for ref in refs):
            raise _rejected(BAD_EXCLUDED_FOOD)
        return {**fields, "excluded_groups": [known[group.casefold()] for group in groups]}

    def make_review(stored: Mapping | None) -> Callable:
        state, found = library()
        checked = rules.make_review(found) if found is not None else None

        def review(profile: dict, plans: list[dict]) -> list[dict]:
            if checked is None:
                unchanged = stored is not None and all(
                    profile.get(key) == stored.get(key) for key in _FILTER_KEYS
                )
                if unchanged or not any(plan.get("meals") for plan in plans):
                    return []
                raise _LibraryMissing(state)
            try:
                return checked(profile, plans)
            except Exception as error:  # noqa: BLE001 - any failure refuses the save (N-2)
                LOGGER.warning("Plan re-check failed (%s)", type(error).__name__)
                raise _RecheckFailed from None

        return review

    def save_profile(body: dict, zone: ZoneInfo) -> dict:
        if set(body) != {"profile", "revision"}:
            raise _rejected(BAD_PROFILE_BODY)
        revision = _count(body["revision"], BAD_REVISION, minimum=0)
        try:
            fields = validate_profile(body["profile"])
        except InvalidPlanning as error:
            raise _store_message(error) from None
        stored = planning_store.profile()
        fields = check_profile_foods(fields, stored)
        try:
            saved = planning_store.save_profile(
                fields, revision, make_review(stored), today_in(zone)
            )
        except _LibraryMissing as missing:
            raise _library_refusal(missing.state) from None
        except (_RecheckFailed, InvalidPlanning):
            # The fields were checked above, so a refusal now comes from the re-check (N-2).
            raise _Refusal(503, {"detail": RECHECK_FAILED, "code": "recheck_failed"}) from None
        return saved

    def read_profile() -> dict:
        stored = planning_store.profile()
        state, found = library()
        refs = (stored or {}).get("excluded_food_refs") or []
        excluded = []
        for ref in refs:
            record = lookup(found, ref) if found is not None else None
            excluded.append({"food_ref": ref, "name": None if record is None else record["name"]})
        return {
            "profile": stored,
            "revision": 0 if stored is None else stored["revision"],
            "excluded_foods": excluded,
            "options": {
                "allergens": list(ALLERGENS),
                "intolerances": list(INTOLERANCES),
                "patterns": list(PATTERNS),
                "slot_keys": list(SLOT_KEYS),
                "day_types": list(DAY_TYPES),
                "clinician_flags": list(CLINICIAN_FLAGS),
                "sexes": list(SEXES),
                "goals": list(GOALS),
                "calendar_privacy": list(CALENDAR_PRIVACY),
                "max_gap_minutes": MAX_GAP_MINUTES,
                "max_label": MAX_LABEL,
                "max_excluded_foods": MAX_EXCLUDED_FOODS,
                "max_excluded_groups": MAX_EXCLUDED_GROUPS,
            },
            "notices": allergen_notices(),
            "labels": allergen_labels(),
            "food_library": state,
        }

    # ----- targets (4.1, N-1) and the banner (N-4)

    def save_targets(body: dict, zone: ZoneInfo) -> dict:
        allowed = {*TARGET_NUTRIENTS, "note", "clinician_confirmed", "current_version"}
        if not set(body) <= allowed or "current_version" not in body:
            raise _rejected(BAD_TARGET_BODY)
        current = _count(body["current_version"], BAD_REVISION, minimum=0)
        confirmed = _bool(body.get("clinician_confirmed", False))
        values = {name: body.get(name) for name in TARGET_NUTRIENTS}
        try:
            fields = validate_targets(
                {
                    "origin": "owner",
                    **values,
                    "note": body.get("note"),
                    "clinician_confirmed": confirmed,
                }
            )
        except InvalidPlanning as error:
            raise _store_message(error) from None
        today = today_in(zone)
        _energy, bounds = bounds_for(zone, today)
        checked = rules.check_owner_targets(values, bounds)
        if not checked["ok"]:
            codes = sorted({code for codes in checked["refused"].values() for code in codes})
            raise _rejected(
                TARGETS_REFUSED,
                code="targets_refused",
                refused=checked["refused"],
                messages=[TARGET_TEXTS[code] for code in codes],
                requirement=checked["requirement"],
            )
        shown = banner(planning_store.profile(), today)
        if shown["confirmation_required"] and not confirmed:
            raise _rejected(CONFIRMATION_REQUIRED, code="clinician_confirmation_required")
        try:
            saved = planning_store.add_targets(fields, current)
        except InvalidPlanning as error:
            raise _store_message(error) from None
        return {"targets": saved, "banner": shown}

    def read_targets(zone: ZoneInfo) -> dict:
        today = today_in(zone)
        return {
            "current": planning_store.targets(),
            "banner": banner(planning_store.profile(), today),
        }

    # ----- plans (5.1, 5.2, 5.4)

    def placement(week: date, profile: Mapping | None, zone: ZoneInfo) -> list[dict]:
        stored = profile_store.get() or {}
        return rules.place_meals(
            week_start=week,
            profile=profile or {},
            routine=stored.get("routine"),
            training_plan=stored.get("training_plan"),
            timezone=zone,
        )

    def build_meals(raw: object, week: date, profile: Mapping | None, found, zone) -> list[dict]:
        """Meals from food references and grams; names and snapshots come from the library."""
        if not isinstance(raw, list) or len(raw) > 7 * MAX_MEALS_PER_DAY:
            raise _rejected(BAD_MEALS)
        placed = None
        filters = filters_of(profile)
        meals, refused = [], {}
        for meal in raw:
            if (
                not isinstance(meal, dict)
                or not {"day", "slot", "items"} <= set(meal) <= _MEAL_KEYS
                or type(meal["day"]) is not str
                or type(meal["slot"]) is not str
            ):
                raise _rejected(BAD_MEALS)
            items = meal["items"]
            if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS_PER_MEAL:
                raise _rejected(BAD_MEALS)
            built = []
            for item in items:
                if not isinstance(item, dict) or set(item) != _ITEM_KEYS:
                    raise _rejected(BAD_PLAN_FOOD)
                grams = item["grams"]
                if (
                    type(grams) not in {int, float}
                    or not math.isfinite(grams)
                    or not GRAMS[0] <= grams <= GRAMS[1]
                ):
                    raise _rejected(BAD_PLAN_FOOD)
                record = lookup(found, item["food_ref"])
                if record is None:
                    raise _rejected(BAD_PLAN_FOOD)
                codes = rules.food_review_codes(record["food_ref"], filters, found)
                if codes:
                    refused[record["food_ref"]] = {
                        "food_ref": record["food_ref"],
                        "name": record["name"],
                        "review_codes": codes,
                    }
                built.append(
                    {
                        "food_ref": record["food_ref"],
                        "food_name": str(record["name"])[:MAX_FOOD_NAME],
                        "grams": float(grams),
                        "nutrients": planning_nutrients(dict(record), float(grams))["nutrients"],
                    }
                )
            start = meal.get("start_local")
            if start is not None and (type(start) is not str or not _CLOCK.fullmatch(start)):
                raise _rejected(BAD_MEALS)
            if placed is None:
                placed = {
                    (day["day"], entry["slot"]): entry
                    for day in placement(week, profile, zone)
                    for entry in day["meals"]
                }
            scheduled = placed.get((meal["day"], meal["slot"]))
            if start is None and scheduled is None:
                raise _rejected(MEAL_TIME_NEEDED)
            if start is None or (scheduled is not None and start == scheduled["start_local"]):
                start, basis = scheduled["start_local"], scheduled["timing_basis"]
            else:
                basis = "owner"
            meals.append(
                {
                    "day": meal["day"],
                    "slot": meal["slot"],
                    "label": meal.get("label"),
                    "start_local": start,
                    "timing_basis": basis,
                    "items": built,
                }
            )
        if refused:
            raise _rejected(FOOD_NOT_ALLOWED, code="food_filters", foods=list(refused.values()))
        return meals

    def plan_fields(base: Mapping, meals: list, found, *, solver=None, target_version=None):
        return {
            "week_start": base["week_start"],
            "target_version": target_version,
            "food_build": build_id(found),
            "created_by": base.get("created_by", "owner"),
            "model": base.get("model"),
            "prompt_version": base.get("prompt_version"),
            "share_id": base.get("share_id"),
            "solver": solver,
            "meals": meals,
        }

    def current_target_version() -> int | None:
        targets = planning_store.targets()
        return None if targets is None else targets["version"]

    def create_plan(body: dict, zone: ZoneInfo) -> dict:
        if set(body) != {"week_start", "meals"}:
            raise _rejected(BAD_MEALS)
        week = _iso_day(body["week_start"], BAD_WEEK)
        if week.weekday() != 0:
            raise _rejected(BAD_WEEK)
        found = need_library()
        profile = planning_store.profile()
        meals = build_meals(body["meals"], week, profile, found, zone)
        fields = plan_fields(
            {"week_start": week.isoformat()}, meals, found, target_version=current_target_version()
        )
        try:
            return {"plan": planning_store.create_plan(fields)}
        except InvalidPlanning as error:
            raise _store_message(error) from None

    def revise_plan(plan_id: str, body: dict, zone: ZoneInfo) -> dict:
        if set(body) != {"version", "meals"}:
            raise _rejected(BAD_MEALS)
        version = _count(body["version"], BAD_VERSION, minimum=1)
        newest = planning_store.plan(plan_id, None)
        if newest is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        if newest["version"] != version:
            raise RevisionConflict
        found = need_library()
        profile = planning_store.profile()
        week = date.fromisoformat(newest["week_start"])
        meals = build_meals(body["meals"], week, profile, found, zone)
        fields = plan_fields(newest, meals, found, target_version=current_target_version())
        try:
            revised = planning_store.revise_plan(plan_id, fields, version)
        except InvalidPlanning as error:
            raise _store_message(error) from None
        if revised is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        return {"plan": revised}

    def solve(plan_id: str, body: dict, zone: ZoneInfo) -> dict:
        if set(body) != {"version"}:
            raise _rejected(BAD_VERSION)
        version = _count(body["version"], BAD_VERSION, minimum=1)
        newest = planning_store.plan(plan_id, None)
        if newest is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        if newest["version"] != version:
            raise RevisionConflict
        found = need_library()
        profile = planning_store.profile()
        failing = rules.failing_foods(filters_of(profile), newest, found)
        if failing:
            raise _rejected(
                rules.needs_review_text(failing),
                code="food_filters",
                foods=[_failing_payload(food) for food in failing],
            )
        targets = planning_store.targets()
        if targets is None:
            raise _rejected(TARGETS_NEEDED, code="targets_needed")
        today = today_in(zone)
        floor = rules.hard_energy_floor(baseline(zone, today))
        result = rules.solve_plan(
            newest["meals"],
            {name: targets.get(name) for name in TARGET_NUTRIENTS},
            found,
            energy_floor=floor["value"],
            profile=filters_of(profile),
        )
        fields = plan_fields(
            newest, result["meals"], found, solver=result["solver"],
            target_version=targets["version"],
        )
        try:
            revised = planning_store.revise_plan(plan_id, fields, version)
        except InvalidPlanning as error:
            raise _store_message(error) from None
        if revised is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        return {
            "plan": revised,
            "acceptable": result["acceptable"],
            "codes": result["codes"],
            "messages": result["messages"],
            "filter_notice": result["filter_notice"],
            **{
                key: result[key]
                for key in ("pattern_notice", "intolerance_notice")
                if key in result
            },
        }

    def acceptance(plan: Mapping, newest_version: int, profile, zone, today) -> dict:
        """Why `plan` cannot be accepted now: closed codes with fixed texts (5.2, N-1, N-2)."""
        codes: set[str] = set()
        messages: list[str] = []
        failing: list[dict] = []
        if plan["state"] == "needs_review":
            codes.add("needs_review")
        elif plan["state"] != "draft" or plan["version"] != newest_version:
            codes.add("not_draft")
        state, found = library()
        if found is None:
            codes.add(f"food_library_{state}")
        else:
            failing = rules.failing_foods(filters_of(profile), plan, found)
            if failing:
                codes.add("food_filters")
                messages.append(rules.needs_review_text(failing))
        current = current_target_version()
        solver = plan.get("solver")
        if current is None:
            codes.add("targets_needed")
        elif not isinstance(solver, Mapping):
            codes.add("not_solved")
        elif plan.get("target_version") != current:
            codes.add("targets_changed")
        else:
            stored = solver.get("codes")
            if not isinstance(stored, list) or not set(stored) <= set(rules.SOLVER_CODES):
                codes.add("not_solved")
            else:
                # The floor is checked again below against today's floor.
                codes |= set(stored) - {"below_floor", "energy_floor_unavailable"}
                if "residual_over_limit" in stored:
                    messages.extend(_residual_messages(solver))
        floor = rules.hard_energy_floor(baseline(zone, today))["value"]
        if floor is None:
            codes.add("energy_floor_unavailable")
        elif _below_floor(plan, Decimal(str(floor))):
            codes.add("below_floor")
        ordered = [code for code in ACCEPT_CODES if code in codes]
        messages = [ACCEPT_TEXTS[code] for code in ordered if code in ACCEPT_TEXTS] + messages
        # N3: "Not enough recorded days." is pinned by the design; its context is a field.
        requirement = (
            rules.RECORDED_DAYS_REQUIREMENT if "energy_floor_unavailable" in codes else None
        )
        return {"acceptable": not ordered, "codes": ordered, "messages": messages,
                "requirement": requirement, "failing": failing}

    def confirmation_needed(plan: Mapping, shown: Mapping) -> bool:
        """N-4: while the stricter banner applies, and on the first AI-made plan acceptance."""
        if shown["confirmation_required"]:
            return True
        return plan.get("created_by") == "ai" and planning_store.acceptance_count("ai") == 0

    def read_plan(plan_id: str, version: int | None, zone: ZoneInfo) -> dict:
        lineage = planning_store.plan_history(plan_id)
        if not lineage:
            raise _Refusal(404, {"detail": NOT_FOUND})
        newest = lineage[-1]
        plan = newest if version is None else next(
            (entry for entry in lineage if entry["version"] == version), None
        )
        if plan is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        profile = planning_store.profile()
        today = today_in(zone)
        state, found = library()
        shown = banner(profile, today)
        check = acceptance(plan, newest["version"], profile, zone, today)
        review = None
        if plan["state"] == "needs_review":
            foods = (
                rules.failing_foods(filters_of(profile), plan, found)
                if found is not None
                else None
            )
            review = {
                "codes": [code for code in REVIEW_CODES if code in plan["review_codes"]],
                "foods": None if foods is None else [_failing_payload(food) for food in foods],
                "text": None if not foods else rules.needs_review_text(foods),
            }
        current = current_target_version()
        return {
            "plan": plan,
            "newest_version": newest["version"],
            "totals": rules.plan_totals(plan, profile=filters_of(profile)),
            "origin_label": rules.TEXTS["planned_by_owner"]
            if plan.get("created_by") == "owner"
            else None,
            "banner": shown,
            "targets": {
                "plan_version": plan.get("target_version"),
                "current_version": current,
                "stale": plan.get("target_version") != current,
            },
            "needs_review": review,
            "acceptance": {
                "acceptable": check["acceptable"],
                "codes": check["codes"],
                "messages": check["messages"],
                "requirement": check["requirement"],
                "clinician_confirmation_required": confirmation_needed(plan, shown),
            },
            "food_library": {"state": state, "sources": [] if found is None else attribution(found)},
        }

    def accept(plan_id: str, body: dict, zone: ZoneInfo) -> dict:
        if not set(body) <= {"version", "clinician_confirmed"} or "version" not in body:
            raise _rejected(BAD_VERSION)
        version = _count(body["version"], BAD_VERSION, minimum=1)
        confirmed = _bool(body.get("clinician_confirmed", False))
        newest = planning_store.plan(plan_id, None)
        if newest is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        if newest["version"] != version:
            raise RevisionConflict
        profile = planning_store.profile()
        today = today_in(zone)
        check = acceptance(newest, newest["version"], profile, zone, today)
        if not check["acceptable"]:
            extra = {}
            if check["failing"]:
                extra["foods"] = [_failing_payload(food) for food in check["failing"]]
            raise _rejected(
                check["messages"][0] if check["messages"] else NOT_ACCEPTABLE,
                code="not_acceptable",
                codes=check["codes"],
                messages=check["messages"],
                requirement=check["requirement"],
                **extra,
            )
        shown = banner(profile, today)
        if confirmation_needed(newest, shown) and not confirmed:
            raise _rejected(CONFIRMATION_REQUIRED, code="clinician_confirmation_required")
        try:
            accepted = planning_store.accept_plan(plan_id, version, confirmed)
        except InvalidPlanning as error:
            raise _store_message(error) from None
        if accepted is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        return {"plan": accepted, "banner": shown}

    def diff(plan_id: str, request: Request) -> dict:
        lineage = planning_store.plan_history(plan_id)
        if not lineage:
            raise _Refusal(404, {"detail": NOT_FOUND})
        by_version = {plan["version"]: plan for plan in lineage}
        raw_to = _single(request, "to", BAD_DIFF)
        raw_from = _single(request, "from", BAD_DIFF)
        to = lineage[-1] if raw_to is None else by_version.get(
            _count(raw_to, BAD_DIFF, minimum=1)
        )
        if to is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        if raw_from is not None:
            base = by_version.get(_count(raw_from, BAD_DIFF, minimum=1))
            if base is None:
                raise _Refusal(404, {"detail": NOT_FOUND})
        else:
            # The accepted version when there is one, else the version before `to`.
            accepted = [plan for plan in lineage if plan["state"] == "accepted"]
            base = accepted[-1] if accepted else by_version.get(to["version"] - 1)
            if base is not None and base["version"] == to["version"]:
                base = by_version.get(to["version"] - 1)
        if base is not None and base["version"] == to["version"]:
            raise _rejected(BAD_DIFF)
        profile = filters_of(planning_store.profile())
        return {
            "from": None if base is None else _version_summary(base),
            "to": _version_summary(to),
            "meals": _meal_diff([] if base is None else base["meals"], to["meals"]),
            "totals": {
                "from": None if base is None else rules.plan_totals(base, profile=profile),
                "to": rules.plan_totals(to, profile=profile),
            },
        }

    # ----- food routes: a calm, fixed state while no library is built

    def not_ready(state: str, **empty: Any) -> dict:
        return {"state": state, "detail": FOOD_LIBRARY_TEXTS[state], **empty}

    def search(request: Request) -> dict:
        query = _single(request, "q", BAD_SEARCH)
        raw_limit = _single(request, "limit", BAD_LIMIT)
        limit = DEFAULT_SEARCH_LIMIT if raw_limit is None else _count(
            raw_limit, BAD_LIMIT, minimum=1
        )
        if limit > SEARCH_MAX_LIMIT:
            raise _rejected(BAD_LIMIT)
        if query is None:
            raise _rejected(BAD_SEARCH)
        state, found = library()
        if found is None:
            return not_ready(state, foods=[], hidden=0)
        try:
            results = found.search(query, limit=SEARCH_MAX_LIMIT)
        except FoodQueryError:
            raise _rejected(BAD_SEARCH) from None
        profile = planning_store.profile()
        filters = filters_of(profile)
        shown = [
            result
            for result in results
            if not rules.food_review_codes(result["food_ref"], filters, found)
        ]
        return {
            "state": "ready",
            "foods": shown[:limit],
            "hidden": len(results) - len(shown),
            "profile_saved": profile is not None,
            "notices": allergen_notices(),
            "labels": allergen_labels(),
        }

    def food(food_ref: str) -> dict:
        state, found = library()
        if found is None:
            return not_ready(state, food=None)
        record = lookup(found, food_ref)
        if record is None:
            raise _Refusal(404, {"detail": NOT_FOUND})
        profile = planning_store.profile()
        return {
            "state": "ready",
            "food": record,
            "review_codes": rules.food_review_codes(record["food_ref"], filters_of(profile), found),
        }

    def groups() -> dict:
        state, found = library()
        if found is None:
            return not_ready(state, groups=[])
        return {"state": "ready", "groups": sorted(library_groups(found).values(), key=str.casefold)}

    def library_info() -> dict:
        state, found = library()
        if found is None:
            return not_ready(state, info=None, sources=[], notices=allergen_notices())
        info = getattr(found, "info", None)
        return {
            "state": "ready",
            "info": info() if callable(info) else None,
            "sources": attribution(found),
            "notices": allergen_notices(),
        }

    # ----- the HTTP surface

    @router.get(PROFILE_ROUTE)
    @_guarded
    async def get_profile():
        return await run_in_threadpool(read_profile)

    @router.put(PROFILE_ROUTE)
    @_guarded
    async def put_profile(request: Request):
        zone = _zone(request)
        body = await _json_body(request)
        return await run_in_threadpool(save_profile, body, zone)

    @router.get(BOUNDS_ROUTE)
    @_guarded
    async def get_bounds(request: Request):
        zone = _zone(request)

        def read() -> dict:
            energy, bounds = bounds_for(zone, today_in(zone))
            return {
                "bounds": bounds,
                "baseline": energy,
                "clinician_records": planning_store.bounds(),
                "estimate_note": ESTIMATE_NOTE,
                "nutrients": list(BOUND_NUTRIENTS),
            }

        return await run_in_threadpool(read)

    @router.put(BOUND_ROUTE)
    @_guarded
    async def put_bound(nutrient: str, request: Request):
        if nutrient not in BOUND_NUTRIENTS:
            raise _Refusal(404, {"detail": NOT_FOUND})
        body = await _json_body(request)
        if "revision" not in body:
            raise _rejected(BAD_BOUND_BODY)
        revision = _count(body.pop("revision"), BAD_REVISION, minimum=0)

        def write() -> dict:
            try:
                return {"bound": planning_store.set_bound(nutrient, body, revision)}
            except InvalidPlanning as error:
                raise _store_message(error) from None

        return await run_in_threadpool(write)

    @router.delete(BOUND_ROUTE)
    @_guarded
    async def delete_bound(nutrient: str, request: Request):
        if nutrient not in BOUND_NUTRIENTS:
            raise _Refusal(404, {"detail": NOT_FOUND})
        revision = _count(
            _single(request, "revision", BAD_REVISION), BAD_REVISION, minimum=1
        )
        deleted = await run_in_threadpool(planning_store.delete_bound, nutrient, revision)
        if not deleted:
            raise _Refusal(404, {"detail": NOT_FOUND})
        return Response(status_code=204)

    @router.get(TARGETS_ROUTE)
    @_guarded
    async def get_targets(request: Request):
        zone = _zone(request)
        return await run_in_threadpool(read_targets, zone)

    @router.post(TARGETS_ROUTE)
    @_guarded
    async def post_targets(request: Request):
        zone = _zone(request)
        body = await _json_body(request)
        return await run_in_threadpool(save_targets, body, zone)

    @router.get(TARGET_HISTORY_ROUTE)
    @_guarded
    async def get_target_history():
        return {"versions": await run_in_threadpool(planning_store.target_history)}

    @router.get(PLACEMENT_ROUTE)
    @_guarded
    async def get_placement(request: Request):
        zone = _zone(request)
        raw = _single(request, "week_start", BAD_WEEK)
        week = _monday(now().astimezone(zone).date()) if raw is None else _iso_day(raw, BAD_WEEK)
        if week.weekday() != 0:
            raise _rejected(BAD_WEEK)

        def read() -> dict:
            profile = planning_store.profile()
            return {
                "week_start": week.isoformat(),
                "profile_saved": profile is not None,
                "days": placement(week, profile, zone),
            }

        return await run_in_threadpool(read)

    @router.get(PLANS_ROUTE)
    @_guarded
    async def list_plans(request: Request):
        zone = _zone(request)
        monday = _monday(now().astimezone(zone).date())
        raw_first = _single(request, "first", BAD_DATES)
        raw_last = _single(request, "last", BAD_DATES)
        first = (
            monday - timedelta(days=PLAN_WINDOW_BACK_DAYS)
            if raw_first is None
            else _iso_day(raw_first, BAD_DATES)
        )
        last = (
            monday + timedelta(days=PLAN_WINDOW_AHEAD_DAYS)
            if raw_last is None
            else _iso_day(raw_last, BAD_DATES)
        )

        def read() -> dict:
            try:
                plans = planning_store.plans(first, last)
            except InvalidPlanning as error:
                raise _store_message(error) from None
            return {
                "first": first.isoformat(),
                "last": last.isoformat(),
                "plans": [_version_summary(plan) for plan in plans],
            }

        return await run_in_threadpool(read)

    @router.post(PLANS_ROUTE)
    @_guarded
    async def post_plan(request: Request):
        zone = _zone(request)
        body = await _json_body(request, MAX_PLAN_BODY)
        return await run_in_threadpool(create_plan, body, zone)

    @router.get(PLAN_ROUTE)
    @_guarded
    async def get_plan(plan_id: str, request: Request):
        plan_id = _plan_id(plan_id)
        zone = _zone(request)
        raw = _single(request, "version", BAD_VERSION)
        version = None if raw is None else _count(raw, BAD_VERSION, minimum=1)
        return await run_in_threadpool(read_plan, plan_id, version, zone)

    @router.put(PLAN_ROUTE)
    @_guarded
    async def put_plan(plan_id: str, request: Request):
        plan_id = _plan_id(plan_id)
        zone = _zone(request)
        body = await _json_body(request, MAX_PLAN_BODY)
        return await run_in_threadpool(revise_plan, plan_id, body, zone)

    @router.get(PLAN_HISTORY_ROUTE)
    @_guarded
    async def get_plan_history(plan_id: str):
        plan_id = _plan_id(plan_id)
        lineage = await run_in_threadpool(planning_store.plan_history, plan_id)
        if not lineage:
            raise _Refusal(404, {"detail": NOT_FOUND})
        return {"versions": [_version_summary(plan) for plan in lineage]}

    @router.get(PLAN_DIFF_ROUTE)
    @_guarded
    async def get_plan_diff(plan_id: str, request: Request):
        plan_id = _plan_id(plan_id)
        return await run_in_threadpool(diff, plan_id, request)

    @router.post(PLAN_SOLVE_ROUTE)
    @_guarded
    async def post_solve(plan_id: str, request: Request):
        plan_id = _plan_id(plan_id)
        zone = _zone(request)
        body = await _json_body(request)
        return await run_in_threadpool(solve, plan_id, body, zone)

    @router.post(PLAN_ACCEPT_ROUTE)
    @_guarded
    async def post_accept(plan_id: str, request: Request):
        plan_id = _plan_id(plan_id)
        zone = _zone(request)
        body = await _json_body(request)
        return await run_in_threadpool(accept, plan_id, body, zone)

    @router.get(LIBRARY_ROUTE)
    @_guarded
    async def get_library():
        return await run_in_threadpool(library_info)

    @router.get(FOOD_GROUPS_ROUTE)
    @_guarded
    async def get_food_groups():
        return await run_in_threadpool(groups)

    @router.get(FOODS_ROUTE)
    @_guarded
    async def get_foods(request: Request):
        return await run_in_threadpool(search, request)

    @router.get(FOOD_ROUTE)
    @_guarded
    async def get_food(food_ref: str):
        if not _FOOD_REF.fullmatch(food_ref):
            raise _Refusal(404, {"detail": NOT_FOUND})
        return await run_in_threadpool(food, food_ref)

    return router


# --------------------------------------------------------------------------- pure helpers


def _failing_payload(food: Mapping) -> dict:
    return {
        "food_ref": food["food_ref"],
        "name": food.get("food_name"),
        "review_codes": list(food["review_codes"]),
    }


def _version_summary(plan: Mapping) -> dict:
    solver = plan.get("solver")
    return {
        "plan_id": plan["plan_id"],
        "version": plan["version"],
        "week_start": plan["week_start"],
        "state": plan["state"],
        "review_codes": list(plan.get("review_codes") or []),
        "target_version": plan.get("target_version"),
        "created_by": plan.get("created_by"),
        "created_at": plan.get("created_at"),
        "accepted_at": plan.get("accepted_at"),
        "clinician_confirmed": plan.get("clinician_confirmed"),
        "solved": isinstance(solver, Mapping),
        "solver_acceptable": solver.get("acceptable") if isinstance(solver, Mapping) else None,
        "meal_count": len(plan.get("meals") or []),
    }


def _residual_messages(solver: Mapping) -> list[str]:
    """The N-7 residual sentences, rebuilt from the stored per-day residual lines."""
    messages = []
    for day in solver.get("days") or []:
        for residual in (day.get("residuals") or {}).values() if isinstance(day, Mapping) else []:
            try:
                over = (
                    residual.get("state") == "known"
                    and abs(Decimal(residual["pct"])) > rules.RESIDUAL_LIMIT_PCT
                )
            except (InvalidOperation, KeyError, TypeError, AttributeError):
                continue
            if over and isinstance(residual.get("line"), str):
                messages.append(rules.RESIDUAL_TEXT.format(line=residual["line"]))
    return messages


def _below_floor(plan: Mapping, floor: Decimal) -> bool:
    """True when any day with meals totals less energy than `floor` (5.2, N-1)."""
    totals = rules.plan_totals(plan)
    for day in totals["days"]:
        energy = day["totals"]["energy_kcal"]
        if energy["items"] == 0:
            continue
        amount = Decimal(energy["amount"]) if energy["amount"] is not None else Decimal(0)
        if amount < floor:
            return True
    return False


def _meal_view(meal: Mapping) -> dict:
    return {
        "day": meal["day"],
        "slot": meal["slot"],
        "label": meal.get("label"),
        "start_local": meal["start_local"],
        "timing_basis": meal["timing_basis"],
        "items": [
            {"food_ref": item["food_ref"], "food_name": item["food_name"], "grams": item["grams"]}
            for item in meal["items"]
        ],
    }


def _meal_diff(before: list, after: list) -> dict:
    """Meals added, removed or changed between two versions, keyed by day and slot (5.4)."""
    old = {(meal["day"], meal["slot"]): _meal_view(meal) for meal in before}
    new = {(meal["day"], meal["slot"]): _meal_view(meal) for meal in after}
    return {
        "added": [new[key] for key in sorted(new.keys() - old.keys())],
        "removed": [old[key] for key in sorted(old.keys() - new.keys())],
        "changed": [
            {"day": key[0], "slot": key[1], "from": old[key], "to": new[key]}
            for key in sorted(old.keys() & new.keys())
            if old[key] != new[key]
        ],
    }
