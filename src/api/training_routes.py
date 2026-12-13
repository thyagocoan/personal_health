"""Owner-only training routes: the workout list, one workout's detail and its page (ADR-017).

Mounted on the loopback dashboard only, behind its loopback, Host and Origin middleware, which
also assigns every security header (`Cache-Control: no-store` included). The detail page is the
one response that may carry the tile policy, and only when the owner's map mode allows tiles;
the middleware overwrites anything else (design section 3.4, M1).

Neither payload carries a tile template or a download link (L3, M4), and the list carries no
route data at all.
"""

import re
import sqlite3
from bisect import bisect_left
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from statistics import median

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import plan_comparison
from .health_overview import reporting_zone
from .localdb.contracts import LocalStorageError
from .owner_request import owner_only
from .sync_store import SyncStore, UnreadableWorkoutDetail, decode_workout_cursor
from .training_preferences import (
    TrainingPreferenceStore,
    UnreadableTrainingPreference,
    create_preferences_router,
)

# The only map host. TILE_CSP in local_sync.py is built from it, and the hard-coded
# TILE_TEMPLATE in workout_map.js must name the same host (a unit test checks both).
TILE_HOST = "tile.openstreetmap.org"
ATTRIBUTION = {
    "text": "© OpenStreetMap contributors",
    "href": "https://www.openstreetmap.org/copyright",
}
SCHEMA_VERSION = 1
LIST_ROUTE = "/v1/training/workouts"
PAGE_ROUTE = "/training/workouts"
# Read at request time, so the page can be added (TRAINING-09) without a code change.
PAGE_FILE = Path(__file__).resolve().parent / "workout_ui.html"
MAX_CURSOR_CHARACTERS = 128
DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 100
WORKOUT_REF = re.compile(r"[0-9a-f]{32}")
_PAGE_SIZE = re.compile(r"[1-9][0-9]{0,2}")
# Health Auto Export's time grouping, inferred from the spacing of its own series.
GROUPING_SECONDS = {"second": 1, "minute": 60}
# The most one heart-rate reading counts for in a zone: one Minutes-grouping interval, the
# longest Health Auto Export groups by. A longer gap counts in no zone (design section 3.2).
MAX_READING_STEP_SECONDS = GROUPING_SECONDS["minute"]
MIN_READING_STEP_SECONDS = 1
_GROUPED_SERIES = ("heart_rate", "active_energy", "distance", "power", "heart_rate_recovery")
UNAVAILABLE = "Local storage unavailable"
# One workout's stored detail does not open; the rest of the store reads normally.
DETAIL_UNREADABLE = "Workout details could not be read"
NOT_FOUND = "Workout not found"
# Fixed messages: a rejected request is never echoed back (L6).
BAD_CURSOR = "Invalid workout list cursor"
BAD_PAGE_SIZE = f"Choose a whole-number page size from 1 to {MAX_PAGE_SIZE}"
BAD_TIMEZONE = "Unknown reporting timezone"
# Planned and recorded, by week (EXT-14, HEALTH_RECORD_EXTENSIONS.md 7.2).
PLAN_ROUTE = "/v1/training/plan-comparison"
BAD_WEEKS = f"Choose a whole number of weeks from 1 to {plan_comparison.MAX_WEEKS}"
_WEEKS = re.compile(r"[1-9][0-9]?")
# Workout list pages read for one comparison, at most (100 workouts a page).
MAX_COMPARISON_PAGES = 50


def _single(request: Request, name: str, message: str) -> str | None:
    values = request.query_params.getlist(name)
    if len(values) > 1:
        raise HTTPException(422, message)
    return values[0] if values else None


def _zone(request: Request):
    try:
        return reporting_zone(_single(request, "timezone", BAD_TIMEZONE) or "UTC")
    except ValueError:
        raise HTTPException(422, BAD_TIMEZONE) from None


def _page_size(request: Request) -> int:
    raw = _single(request, "limit", BAD_PAGE_SIZE)
    if raw is None:
        return DEFAULT_PAGE_SIZE
    if _PAGE_SIZE.fullmatch(raw) is None or int(raw) > MAX_PAGE_SIZE:
        raise HTTPException(422, BAD_PAGE_SIZE)
    return int(raw)


def _cursor(request: Request) -> str | None:
    cursor = _single(request, "cursor", BAD_CURSOR)
    if not cursor:
        return None
    if len(cursor) > MAX_CURSOR_CHARACTERS:
        raise HTTPException(422, BAD_CURSOR)
    try:
        decode_workout_cursor(cursor)
    except ValueError:
        raise HTTPException(422, BAD_CURSOR) from None
    return cursor


def series_grouping(series: dict | None) -> str | None:
    """Infer Health Auto Export's time grouping from the spacing of its own series.

    The median gap between consecutive samples is used, so pauses do not change the answer.
    Route-derived speed and elevation are left out: they follow the GPS rate, not the
    grouping. None when no series has two samples.
    """
    gaps = []
    for name in _GROUPED_SERIES:
        entry = (series or {}).get(name)
        points = entry.get("points") if isinstance(entry, dict) else None
        offsets = sorted(
            point[0]
            for point in points or []
            if isinstance(point, list) and point and isinstance(point[0], int | float)
        )
        gaps.extend(later - earlier for earlier, later in pairwise(offsets) if later > earlier)
    if not gaps:
        return None
    return "second" if median(gaps) < 30 else "minute"


def _heart_samples(points: list | None) -> list[tuple]:
    """(offset, average) pairs of a heart-rate series, in time order; others are skipped."""
    return sorted(
        (point[0], point[1])
        for point in points or []
        if isinstance(point, list)
        and len(point) >= 2
        and isinstance(point[0], int | float)
        and isinstance(point[1], int | float)
    )


def reading_step(points: list | None, grouping: str | None) -> float:
    """How long one heart-rate reading counts for, in seconds.

    It is the median gap between consecutive readings, from 1 s up to one minute, so readings
    a few seconds apart under Seconds grouping each count for their real spacing, not 1 s.
    The grouping label alone is only the fallback when there are fewer than two readings.
    """
    offsets = [offset for offset, _ in _heart_samples(points)]
    gaps = [later - earlier for earlier, later in pairwise(offsets) if later > earlier]
    if not gaps:
        return GROUPING_SECONDS.get(grouping, MAX_READING_STEP_SECONDS)
    return min(max(median(gaps), MIN_READING_STEP_SECONDS), MAX_READING_STEP_SECONDS)


def zone_seconds(points: list, upper: list[int], step: float, elapsed: float | None) -> list[int]:
    """Seconds spent in each of the owner's zones, from the heart-rate series.

    Each sample covers at most `step` seconds (see `reading_step`): a longer gap counts in no
    zone. Zone 1 is up to and including the first upper bound; the last zone is above the
    last bound. A sample without an average is skipped. Only time inside the workout counts:
    a sample taken before the start counts from offset 0, and none counts past `elapsed`.
    """
    totals = [0.0] * (len(upper) + 1)
    samples = _heart_samples(points)
    for index, (offset, value) in enumerate(samples):
        end = offset + step
        if index + 1 < len(samples):
            end = min(end, samples[index + 1][0])
        if elapsed is not None:
            end = min(end, elapsed)
        span = end - max(offset, 0)
        if span > 0:
            totals[bisect_left(upper, value)] += span
    return [round(total) for total in totals]


def _heart_points(series: dict | None) -> list | None:
    heart = (series or {}).get("heart_rate")
    points = heart.get("points") if isinstance(heart, dict) else None
    return points if isinstance(points, list) and points else None


def _zones(preference: dict | None, series: dict | None, step: float | None, elapsed):
    """The owner's zones applied to this workout, or None (design section 3.2).

    Only zones the owner saved, and only with a heart-rate series; never a formula.
    """
    upper = (preference or {}).get("hr_zone_upper")
    points = _heart_points(series)
    if not upper or not points or step is None:
        return None
    limit = elapsed if isinstance(elapsed, int | float) and elapsed > 0 else None
    return {
        "source": "profile",
        "updated_at": preference["updated_at"],
        "upper_bpm": list(upper),
        "seconds": zone_seconds(points, upper, step, limit),
    }


def _map(preference: dict | None) -> dict:
    if preference is None:
        # Fails closed: never the default, never tiles (3.2, 3.3).
        return {
            "mode": "off",
            "max_zoom": None,
            "setting": "unreadable",
            "attribution": ATTRIBUTION,
        }
    return {
        "mode": preference["map_mode"],
        "max_zoom": preference["map_max_zoom"],
        "setting": "saved" if preference["saved"] else "default",
        "attribution": ATTRIBUTION,
    }


def _readable_preference(preferences: TrainingPreferenceStore) -> dict | None:
    try:
        return preferences.get()
    except UnreadableTrainingPreference:
        return None


def _weeks(request: Request) -> int:
    raw = _single(request, "weeks", BAD_WEEKS)
    if raw is None:
        return plan_comparison.DEFAULT_WEEKS
    if _WEEKS.fullmatch(raw) is None or int(raw) > plan_comparison.MAX_WEEKS:
        raise HTTPException(422, BAD_WEEKS)
    return int(raw)


def _comparison_workouts(store: SyncStore, zone, first: str) -> list[dict]:
    """Apple workouts listed in `zone`, newest first, down to the local date `first`."""
    workouts, cursor, seen = [], None, set()
    for _ in range(MAX_COMPARISON_PAGES):
        page = store.list_workouts(cursor, MAX_PAGE_SIZE, zone)
        listed = page["workouts"]
        workouts.extend(listed)
        cursor = page.get("next_cursor")
        # Newest first: once a page reaches before the window, older pages are not needed.
        if not cursor or cursor in seen or (listed and listed[-1]["local_date"] < first):
            break
        seen.add(cursor)
    return workouts


def _plan_comparison(store, profile, zone, weeks: int, now: datetime) -> dict:
    today = now.astimezone(zone).date()
    first, _ = plan_comparison.window(today, weeks)
    revisions = profile.plan_revisions()
    daily = store.daily_history(zone, first, today)
    workouts = _comparison_workouts(store, zone, first.isoformat())
    return plan_comparison.compare(revisions, workouts, daily, zone=zone, today=today, weeks=weeks)


def create_training_router(
    store: SyncStore,
    preferences: TrainingPreferenceStore,
    *,
    tile_csp: str,
    profile=None,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    """The training data routes, the detail page and the preference routes.

    `tile_csp` is the policy the detail page asks for when the owner's map mode allows tiles;
    the middleware in local_sync.py keeps it only on that page and only on a 200. With a
    `profile` store (any `ProfileStoreContract`), `GET /v1/training/plan-comparison` is added;
    `clock` is for tests.
    """
    router = APIRouter(dependencies=[Depends(owner_only)])
    router.include_router(create_preferences_router(preferences))
    now = clock or (lambda: datetime.now(UTC))

    if profile is not None:

        @router.get(PLAN_ROUTE)
        async def plan_comparison_route(request: Request):
            zone = _zone(request)
            weeks = _weeks(request)
            try:
                return await run_in_threadpool(_plan_comparison, store, profile, zone, weeks, now())
            except LocalStorageError:
                raise  # the 503 of LOCAL_STORAGE.md 1.4, answered by the app
            except (InvalidTag, sqlite3.Error, ValueError, KeyError, TypeError):
                # An unreadable revision or record; nothing partial is returned.
                raise HTTPException(503, UNAVAILABLE) from None

    @router.get(LIST_ROUTE)
    async def list_workouts(request: Request):
        cursor = _cursor(request)
        limit = _page_size(request)
        zone = _zone(request)
        try:
            listed = await run_in_threadpool(store.list_workouts, cursor, limit, zone)
        except LocalStorageError:
            # PostgreSQL: the app answers the 503 of LOCAL_STORAGE.md 1.4 with the reason code.
            raise
        except (InvalidTag, sqlite3.Error):
            raise HTTPException(503, UNAVAILABLE) from None
        return {"schema_version": SCHEMA_VERSION, **listed}

    @router.get(LIST_ROUTE + "/{ref}")
    async def workout(ref: str, request: Request):
        if WORKOUT_REF.fullmatch(ref) is None:
            raise HTTPException(404, NOT_FOUND)
        zone = _zone(request)
        try:
            found = await run_in_threadpool(store.workout_detail, ref, zone)
        except UnreadableWorkoutDetail:
            # This one workout's sealed rows do not open; the store itself is fine.
            raise HTTPException(503, DETAIL_UNREADABLE) from None
        except LocalStorageError:
            raise  # the 503 of LOCAL_STORAGE.md 1.4, answered by the app
        except (InvalidTag, sqlite3.Error):
            raise HTTPException(503, UNAVAILABLE) from None
        if found is None:
            raise HTTPException(404, NOT_FOUND)
        preference = await run_in_threadpool(_readable_preference, preferences)
        series = found.get("series")
        grouping = series_grouping(series)
        heart = _heart_points(series)
        step = reading_step(heart, grouping) if heart else None
        payload = {"schema_version": SCHEMA_VERSION, **found}
        if isinstance(series, dict):
            # The computed keys come last, so a stored key of the same name cannot replace them.
            payload["series"] = {**series, "grouping": grouping, "heart_rate_step_seconds": step}
        elapsed = found.get("elapsed_seconds") or found.get("duration_seconds")
        payload["zones"] = _zones(preference, series, step, elapsed)
        payload["map"] = _map(preference)
        return payload

    @router.get(PAGE_ROUTE + "/{ref}")
    async def workout_page(ref: str):
        if WORKOUT_REF.fullmatch(ref) is None or not PAGE_FILE.is_file():
            raise HTTPException(404, NOT_FOUND)
        try:
            # Only the workout's own record is read; its detail is never opened here.
            found = await run_in_threadpool(store.workout_exists, ref)
        except (InvalidTag, sqlite3.Error, LocalStorageError):
            # The page still loads; its data request reports the storage error. No tiles.
            found = None
        if found is False:
            raise HTTPException(404, NOT_FOUND)
        preference = await run_in_threadpool(_readable_preference, preferences)
        tiles = (
            found is True and preference is not None and preference["map_mode"] in {"ask", "auto"}
        )
        # Without the tile policy the middleware sends DEFAULT_CSP (off, unreadable, errors).
        headers = {"Content-Security-Policy": tile_csp} if tiles else None
        return FileResponse(PAGE_FILE, media_type="text/html", headers=headers)

    return router
