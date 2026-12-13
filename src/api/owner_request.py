"""Request boundary shared by the owner's local clinical and profile routes."""

import asyncio
import json
import re
from datetime import date

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

MAX_FIELDS_BYTES = 4096
EARLIEST_DATE = date(1900, 1, 1)
_ORIGIN_HOST = re.compile(r"127\.0\.0\.1(?::[0-9]{1,5})?")


def _peer_allowed(request: Request) -> bool:
    """The peer test of `api.platform.trust`, shared with the dashboard middleware.

    The owner app puts its rule in `app.state.peer_rule` (CONT-05). Without one (a router
    mounted on a bare app, as in tests) the host rule applies: the peer must be 127.0.0.1.
    """
    app = request.scope.get("app")
    rule = getattr(getattr(app, "state", None), "peer_rule", None)
    if rule is None:
        return request.client.host == "127.0.0.1"
    return rule.allows(request.client.host)


def owner_only(request: Request) -> None:
    """Allow loopback reads and same-origin browser writes from this computer only.

    In container mode "loopback" is the trusted peer of `api.platform.trust` (the edge
    gateway); the Host, Origin and Sec-Fetch-Site checks are unchanged (3.1).
    """
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    site = request.headers.get("sec-fetch-site")
    if (
        request.client is None
        or not _peer_allowed(request)
        or _ORIGIN_HOST.fullmatch(host) is None
        or site not in {None, "none", "same-origin"}
        or origin not in {None, f"http://{host}"}
        or (request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin != f"http://{host}")
    ):
        raise HTTPException(403, "Clinical records require this computer")


async def read_body(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length and (len(length) > 10 or not length.isascii() or not length.isdecimal()):
        raise HTTPException(400, "Invalid content length")
    if length and int(length) > limit:
        raise HTTPException(413, "Request exceeds the size limit")
    body = bytearray()
    try:
        async with asyncio.timeout(20):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, "Request exceeds the size limit")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Upload timed out") from None
    except ClientDisconnect:
        raise HTTPException(400, "Upload was interrupted") from None
    return bytes(body)


def media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def parse_fields(raw: bytes, allowed: set[str]) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(422, "Invalid clinical record fields") from None
    if not isinstance(data, dict) or data.keys() - allowed:
        raise HTTPException(422, "Invalid clinical record fields")
    return data


async def read_fields(request: Request, allowed: set[str]) -> dict:
    if media_type(request) != "application/json":
        raise HTTPException(415, "Use an application/json request")
    return parse_fields(await read_body(request, MAX_FIELDS_BYTES), allowed)


def clean_text(value: object, maximum: int, *, optional: bool = False) -> str:
    if value is None and optional:
        return ""
    if not isinstance(value, str):
        raise HTTPException(422, "Invalid clinical record fields")
    value = value.strip()
    if (
        len(value) > maximum
        or (not value and not optional)
        or any(
            ord(char) < 32 or 127 <= ord(char) < 160 or 0xD800 <= ord(char) <= 0xDFFF
            for char in value
        )
    ):
        raise HTTPException(422, "Invalid clinical record fields")
    return value


def calendar_date(value: object, *, allow_future: bool = False) -> str:
    """Validate an ISO date from 1900 onwards; dates after today need `allow_future`."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise HTTPException(422, "Use a valid calendar date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, "Use a valid calendar date") from None
    if parsed < EARLIEST_DATE:
        raise HTTPException(422, "Use a date from 1900 onwards")
    if not allow_future and parsed > date.today():
        raise HTTPException(422, "Use a date that is today or earlier")
    return parsed.isoformat()
