"""Bound upload bodies before parsing, with or without a declared length."""

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from api import apple_export_http
from api.apple_export_http import read_limited_body


def read(chunks, **headers):
    pending = list(chunks)

    async def receive():
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [
            (name.replace("_", "-").encode(), value.encode("latin-1"))
            for name, value in {"content_type": "application/json", **headers}.items()
        ],
    }
    return asyncio.run(read_limited_body(Request(scope, receive), "application/json"))


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(apple_export_http, "MAX_BODY_BYTES", 10)


def test_body_without_a_declared_length_is_cut_off_at_the_limit(small_limit):
    assert read([b"12345", b"67890"]) == b"1234567890"
    assert read([b"12345", b"67890"], content_type="Application/JSON; charset=utf-8")
    with pytest.raises(HTTPException) as refused:
        read([b"12345", b"67890", b"1"])
    assert refused.value.status_code == 413
    # A declared length that understates the body does not raise the limit.
    with pytest.raises(HTTPException) as refused:
        read([b"12345678901"], content_length="5")
    assert refused.value.status_code == 413


def test_declared_length_over_the_limit_is_refused_before_reading(small_limit):
    with pytest.raises(HTTPException) as refused:
        read([], content_length="11")
    assert refused.value.status_code == 413
    assert read([b"1234567890"], content_length="10") == b"1234567890"


@pytest.mark.parametrize("length", ["abc", "-1", "1e3", "1 0", "²", "12345678901"])
def test_malformed_declared_length_is_a_bad_request(length):
    with pytest.raises(HTTPException) as refused:
        read([b"{}"], content_length=length)
    assert refused.value.status_code == 400


def test_other_media_types_are_refused():
    with pytest.raises(HTTPException) as refused:
        read([b"{}"], content_type="text/plain")
    assert refused.value.status_code == 415
