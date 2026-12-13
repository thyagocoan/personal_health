"""Shared HTTP transport for Apple Health Auto Export uploads."""

import asyncio

from fastapi import HTTPException, Request

from .apple_auto_export_payload import MAX_BODY_BYTES

APPLE_EXPORT_ROUTE = "/v1/imports/apple-health-auto-export"


async def read_limited_body(request: Request, media_type: str) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != media_type:
        raise HTTPException(415, "Unsupported content type")
    content_length = request.headers.get("content-length", "")
    if content_length and (
        len(content_length) > 10 or not content_length.isascii() or not content_length.isdigit()
    ):
        raise HTTPException(400, "Invalid content length")
    if content_length and int(content_length) > MAX_BODY_BYTES:
        raise HTTPException(413, "Upload exceeds the size limit")
    body = bytearray()
    try:
        async with asyncio.timeout(20):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise HTTPException(413, "Upload exceeds the size limit")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Upload timed out") from None
    return bytes(body)
