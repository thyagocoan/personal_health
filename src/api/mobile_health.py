"""Portable, authenticated API for the native Personal Health companion."""

import os
import re
import secrets
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .apple_daily_totals import APPLE_DAILY_EXPORT_ROUTE, receive_apple_export
from .apple_export_http import APPLE_EXPORT_ROUTE
from .health_overview import reporting_zone
from .sync_store import SyncStore

MOBILE_OVERVIEW_ROUTE = "/v1/mobile/overview"
MOBILE_READ_FILENAME = "mobile-read-token"
_LATEST_METRICS = (
    "heart_rate",
    "resting_heart_rate",
    "heart_rate_variability",
    "vo2_max",
    "blood_oxygen_saturation",
    "respiratory_rate",
    "apple_sleeping_wrist_temperature",
    "apple_stand_hour",
)
_TREND_FIELDS = (
    "day",
    "steps",
    "sleep_hours",
    "active_energy_kcal",
    "basal_energy_kcal",
    "exercise_minutes",
    "distance_km",
)


def mobile_overview(store: SyncStore, zone: ZoneInfo) -> dict:
    """Project version 1 without record identifiers, data sources or archived details."""
    status = store.status(zone, require_interval_consistency=True)
    latest = status["latest"]
    body = status["body"]
    return {
        "schema_version": 1,
        "last_upload": status["last_upload"],
        "trend": [{key: day[key] for key in _TREND_FIELDS} for day in status["trend"]],
        "latest": {
            metric: {key: latest[metric][key] for key in ("start", "value", "unit")}
            for metric in _LATEST_METRICS
            if metric in latest
        },
        "body": {key: body[key] for key in ("weight_kg", "height_m", "bmi")},
        "workout_count": status["workouts"]["apple"],
    }


def _read_token(path: Path, *, optional: bool = False) -> bytes | None:
    try:
        with path.open("rb") as file:
            raw = file.read(131)
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError("The mobile read token file is required.") from None
    token = raw.rstrip(b"\r\n")
    if len(raw) == 131 or not re.fullmatch(rb"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Mobile API tokens must be high-entropy URL-safe values.")
    return token


def _authorize(request: Request, token: bytes) -> None:
    if request.headers.get("origin") is not None or request.headers.get("sec-fetch-site") is not None:
        raise HTTPException(403, "Mobile API requires a native client")
    values = request.headers.getlist("authorization")
    if len(values) != 1 or not secrets.compare_digest(
        values[0].encode("latin-1"), b"Bearer " + token
    ):
        raise HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})


def create_mobile_app(
    *, data_dir: Path | None = None, secrets_dir: Path | None = None
) -> FastAPI:
    """Build the service with separate on-disk storage and credential mounts."""
    data_dir = data_dir or Path(os.environ.get("PHI_MOBILE_DATA_DIR", "/data"))
    secrets_dir = secrets_dir or Path(os.environ.get("PHI_MOBILE_SECRET_DIR", "/run/mobile-secrets"))
    read_token = _read_token(secrets_dir / MOBILE_READ_FILENAME)
    upload_token = _read_token(secrets_dir / "upload-token", optional=True)
    if read_token == upload_token:
        raise ValueError("Mobile reads and Apple Health uploads require distinct tokens.")
    with (secrets_dir / "store-key").open("rb") as file:
        root_key = file.read(33)
    if len(root_key) != 32:
        raise ValueError("The store key must contain exactly 32 binary bytes.")
    store = SyncStore(data_dir, root_key=root_key)
    try:
        store.initialize(verify_key=True)
    except InvalidTag:
        raise ValueError("The store key does not match the data directory.") from None

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def no_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(InvalidTag)
    async def store_error(_request: Request, _error: Exception):
        return JSONResponse({"detail": "Local storage unavailable"}, status_code=503)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get(MOBILE_OVERVIEW_ROUTE)
    async def overview(request: Request, timezone: str = "UTC"):
        _authorize(request, read_token)
        try:
            zone = reporting_zone(timezone)
        except ValueError:
            raise HTTPException(422, "Invalid reporting timezone") from None
        return await run_in_threadpool(mobile_overview, store, zone)

    if upload_token is not None:

        # The daily route labels completed-day totals, so a partial total for today is
        # neither shown as final nor replaced by a larger resend.
        @app.post(APPLE_EXPORT_ROUTE)
        @app.post(APPLE_DAILY_EXPORT_ROUTE)
        async def apple_export(request: Request):
            _authorize(request, upload_token)
            return await receive_apple_export(request, store)

    return app
