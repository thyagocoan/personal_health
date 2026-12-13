"""Owner-only Apple vitals routes (EXT-08, HEALTH_RECORD_EXTENSIONS.md 4.6).

* ``GET /v1/health/metrics/history?family=&timezone=&days=7|30|90|365`` answers the store's
  ``metric_history`` payload (4.4) for the window ending today in the reporting zone.
* ``GET /v1/health/metrics/units`` answers the store's ``metric_units`` diagnostics: names,
  unit labels and counts only.

The routes read the sync store through its contract methods only, so the SQLite store and its
PostgreSQL replacement give the same payload. Nothing here writes or sends data anywhere.

Errors follow HEALTH_PAGE_AND_CHAT.md section 3: a rejected query is a 422 with a fixed message
that never echoes it; a PostgreSQL storage error answers its public body (503 with a reason, and
``Retry-After`` while starting); an unreadable SQLite row answers 503 "Local storage
unavailable" without a reason. The window is checked here, before the store is called, so a
ValueError from the store (a damaged row that does not decode) is a storage error, never a 422
(CR-FIX-1, L4). Every answer is ``Cache-Control: no-store``.

The router is not mounted here; EXT-23 mounts it on the owner app only.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .apple_metric_history import validate_window
from .apple_metric_rules import FAMILIES
from .health_overview import reporting_zone
from .localdb.contracts import LocalStorageError, LocalStorageUnavailable
from .owner_request import owner_only

HISTORY_ROUTE = "/v1/health/metrics/history"
UNITS_ROUTE = "/v1/health/metrics/units"
DAYS = (7, 30, 90, 365)
DEFAULT_DAYS = 30

UNAVAILABLE = "Local storage unavailable"
# Fixed messages: a rejected request is never echoed back.
BAD_FAMILY = "Choose a metric family"
BAD_TIMEZONE = "Unknown reporting timezone"
BAD_DAYS = "Choose days: 7, 30, 90 or 365"
BAD_WINDOW = "Invalid history window"
_STORAGE_ERRORS = (LocalStorageError, InvalidTag, sqlite3.Error)
_NO_STORE = {"Cache-Control": "no-store"}
_DAY_VALUES = {str(days): days for days in DAYS}


class _BadQuery(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _single(request: Request, name: str, message: str) -> str | None:
    values = request.query_params.getlist(name)
    if len(values) > 1:
        raise _BadQuery(message)
    return values[0] if values else None


def _family(request: Request) -> str:
    family = _single(request, "family", BAD_FAMILY)
    if family not in FAMILIES:
        raise _BadQuery(BAD_FAMILY)
    return family


def _zone(request: Request) -> ZoneInfo:
    try:
        return reporting_zone(_single(request, "timezone", BAD_TIMEZONE) or "UTC")
    except ValueError:
        raise _BadQuery(BAD_TIMEZONE) from None


def _days(request: Request) -> int:
    raw = _single(request, "days", BAD_DAYS)
    if raw is None:
        return DEFAULT_DAYS
    if raw not in _DAY_VALUES:
        raise _BadQuery(BAD_DAYS)
    return _DAY_VALUES[raw]


def _storage_error(error: Exception) -> JSONResponse:
    """The section 3 bodies: generic text and an allowlisted reason code only."""
    if isinstance(error, LocalStorageUnavailable):
        headers = {**error.headers(), **_NO_STORE}
        return JSONResponse(error.public_body(), status_code=503, headers=headers)
    if isinstance(error, LocalStorageError):
        return JSONResponse(error.public_body(), status_code=error.status_code, headers=_NO_STORE)
    # SQLite: an unreadable row or a storage error, with the same detail and no reason code.
    return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=_NO_STORE)


def _rejected(message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=422, headers=_NO_STORE)


def create_health_metrics_router(sync, *, clock: Callable[[], datetime] | None = None) -> APIRouter:
    """The two vitals routes, owner-only. ``sync`` is any ``SyncStoreContract``; ``clock`` is
    for tests."""
    now = clock or (lambda: datetime.now(UTC))
    router = APIRouter(dependencies=[Depends(owner_only)])

    async def answer(compute: Callable[[], dict]) -> JSONResponse:
        try:
            payload = await run_in_threadpool(compute)
        except _STORAGE_ERRORS as error:
            return _storage_error(error)
        except ValueError as error:
            # The query and the window were checked before the call (L4): a ValueError here
            # comes from stored data (for example a JSON decode error on a damaged row).
            return _storage_error(error)
        return JSONResponse(payload, headers=_NO_STORE)

    @router.get(HISTORY_ROUTE)
    async def metric_history(request: Request):
        try:
            family = _family(request)
            zone = _zone(request)
            days = _days(request)
        except _BadQuery as error:
            return _rejected(error.message)
        try:
            last = now().astimezone(zone).date()
            first = last - timedelta(days=days - 1)
            validate_window(family, zone, first, last)
        except (ValueError, OverflowError):
            return _rejected(BAD_WINDOW)
        return await answer(lambda: sync.metric_history(family, zone, first, last))

    @router.get(UNITS_ROUTE)
    async def metric_units():
        return await answer(sync.metric_units)

    return router
