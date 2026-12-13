"""CONT-09: write-only owner-entered secrets (CONTAINER_PLATFORM.md 5.3, 4.10 L5 and L7).

Synthetic keys only. The canary must never appear in a response, a log line or a status row.
"""

from __future__ import annotations

import io
import json
import logging
import os
import stat
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from test_system_routes import (
    BASE,
    FakeOps,
    container_rule,
    make_context,
    owner_client,
    writes,
)

from api.platform import secrets_api, system_routes
from api.research import model_client

CANARY = "sk-or-v1-" + "Canary0Synthetic0Value0Do0Not0Echo0" + "x" * 8
OTHER = "sk-or-v1-" + "B" * 40
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def key_response(data: dict, status: int = 200) -> model_client.HttpResponse:
    body = json.dumps({"data": data}).encode()
    return model_client.HttpResponse(status, body, {"Content-Type": "application/json"})


class Transport:
    """A fake ``GET /api/v1/key`` endpoint. ``label`` carries the canary to prove it is dropped."""

    def __init__(self, *responses: model_client.HttpResponse | Exception) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        self.calls.append(request.path)
        assert request.path == model_client.KEY_PATH
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


UNLIMITED = key_response({"label": CANARY[:20], "limit": None, "limit_remaining": None})
LIMITED = key_response({"label": CANARY, "limit": 10, "limit_remaining": 4.5, "limit_reset": None})
EMPTY = key_response({"label": "x", "limit": 10, "limit_remaining": 0, "limit_reset": None})


def roots(tmp_path):
    made = {}
    for volume in (secrets_api.DASHBOARD_KEYS, secrets_api.JOB_KEYS):
        folder = tmp_path / volume
        folder.mkdir()
        made[volume] = folder
    return made


def inline_checker(files, transport):
    return secrets_api.KeyChecker(
        files, transport=transport, run=lambda work: work(), sleep=lambda _s: None,
        now=lambda: NOW,
    )  # fmt: skip


def app_for(tmp_path, transport, ops=None):
    files = secrets_api.SecretFiles(roots(tmp_path))
    ops = ops or FakeOps()
    ctx = make_context(tmp_path, ops, files=files, checker=inline_checker(files, transport))
    app = FastAPI()
    app.state.peer_rule = container_rule()
    app.state.uploads_paused = False
    app.include_router(system_routes.create_system_router(ctx))
    return app, files, ops


# --------------------------------------------------------------------------- values and lines


def test_lookup_accepts_page_and_file_names_only():
    assert secrets_api.lookup("openrouter-job").file_name == "openrouter-job-key"
    assert secrets_api.lookup("openrouter-askme-key").name == "openrouter-askme"
    for name in ("store-key", "openrouter", "../openrouter-job", None, "OPENROUTER-JOB"):
        assert secrets_api.lookup(name) is None


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("", "empty"),
        ("x" * 257, "too_long"),
        ("sk-or-v1-short", "invalid_format"),
        ("sk-or-v1-" + "a" * 30 + " b", "invalid_format"),
        ("not-an-openrouter-key-at-all-0123456789", "invalid_format"),
        (12345, "empty"),
    ],
)
def test_validation_refuses_with_fixed_codes_and_no_value(value, code):
    spec = secrets_api.lookup("openrouter-ask")
    with pytest.raises(secrets_api.SecretError) as caught:
        secrets_api.validate_value(spec, value)
    assert caught.value.code == code
    assert str(caught.value) == code


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (CANARY.encode() + b"\r\n", CANARY),
        (CANARY.encode() + b"\n", CANARY),
        (CANARY.encode(), CANARY),
        (b"\xef\xbb\xbf" + CANARY.encode() + b"\r\n", CANARY),
        (CANARY.encode() + b"\n\r\n  \n", CANARY),
    ],
)
def test_read_line_strips_one_line_ending(raw, expected):
    assert secrets_api.read_line(io.BytesIO(raw)) == expected


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"", "empty"),
        (b"\r\n", "empty"),
        (b"\n" + CANARY.encode(), "multiple_lines"),
        (CANARY.encode() + b"\n" + OTHER.encode() + b"\n", "multiple_lines"),
        (b"a" * 2000 + b"\n", "too_long"),
        (b"a" * 2000, "too_long"),
        ("sk-or-v1-é".encode() + b"\n", "not_ascii"),
    ],
)
def test_read_line_refusals(raw, code):
    with pytest.raises(secrets_api.SecretError) as caught:
        secrets_api.read_line(io.BytesIO(raw))
    assert caught.value.code == code


# --------------------------------------------------------------------------- files


def test_write_replaces_the_key_file_atomically_and_delete_removes_it(tmp_path):
    files = secrets_api.SecretFiles(roots(tmp_path))
    spec = secrets_api.lookup("openrouter-job")
    files.write(spec, CANARY)
    path = tmp_path / secrets_api.JOB_KEYS / "openrouter-job-key" / "key"
    assert path.read_text() == CANARY + "\n"
    files.write(spec, OTHER)
    assert path.read_text() == OTHER + "\n"
    # Nothing but the key is left in the folder: no staging file survives.
    assert sorted(p.name for p in path.parent.iterdir()) == ["key"]
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == secrets_api.KEY_MODE
    assert files.stamp(spec) is not None and files.set_at(spec) is not None
    assert files.delete(spec) is True
    assert not path.exists() and files.delete(spec) is False
    assert files.stamp(spec) is None


def test_write_refuses_a_missing_volume_and_a_linked_folder(tmp_path):
    files = secrets_api.SecretFiles({secrets_api.DASHBOARD_KEYS: tmp_path / "absent"})
    with pytest.raises(secrets_api.SecretError) as caught:
        files.write(secrets_api.lookup("openrouter-ask"), CANARY)
    assert (caught.value.code, caught.value.status) == ("store_unavailable", 503)

    made = roots(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        (made[secrets_api.DASHBOARD_KEYS] / "openrouter-ask-key").symlink_to(
            elsewhere, target_is_directory=True
        )
    except OSError:
        pytest.skip("symbolic links are not available to this account")
    files = secrets_api.SecretFiles(made)
    with pytest.raises(secrets_api.SecretError) as caught:
        files.write(secrets_api.lookup("openrouter-ask"), CANARY)
    assert caught.value.code == "store_unavailable"
    assert list(elsewhere.iterdir()) == []


# --------------------------------------------------------------------------- key status


@pytest.mark.parametrize(
    ("response", "fields"),
    [
        (UNLIMITED, {"verify_code": "ok", "limit_remaining_usd": None, "unlimited": True}),
        (LIMITED, {"verify_code": "ok", "limit_remaining_usd": "4.50", "unlimited": False}),
        (EMPTY, {"verify_code": "no_credit", "limit_remaining_usd": "0.00", "unlimited": False}),
        (key_response({}, 401), {"verify_code": "invalid"}),
        (key_response({}, 403), {"verify_code": "invalid"}),
        (key_response({}, 402), {"verify_code": "no_credit"}),
        (key_response({}, 429), {"verify_code": "rate_limited"}),
        (OSError("down"), {"verify_code": "unreachable"}),
    ],
)
def test_key_checker_maps_the_key_endpoint_and_never_keeps_the_label(tmp_path, response, fields):
    files = secrets_api.SecretFiles(roots(tmp_path))
    spec = secrets_api.lookup("openrouter-askme")
    files.write(spec, CANARY)
    seen = []
    checker = secrets_api.KeyChecker(
        files, transport=Transport(response), run=lambda work: work(), sleep=lambda _s: None,
        now=lambda: NOW, on_result=lambda s, f, at: seen.append((s.name, dict(f), at)),
    )  # fmt: skip
    status = checker.status(spec)
    for name, value in fields.items():
        assert status[name] == value
    assert status["verified_at"] == NOW.isoformat()
    assert seen and seen[0][0] == "openrouter-askme"
    assert CANARY[:20] not in json.dumps(status) and "label" not in status


def test_key_checker_is_pending_while_a_background_check_runs_and_rechecks_a_new_key(tmp_path):
    files = secrets_api.SecretFiles(roots(tmp_path))
    spec = secrets_api.lookup("openrouter-ask")
    assert secrets_api.KeyChecker(files).status(spec) is None  # no key file
    files.write(spec, CANARY)
    queued = []
    transport = Transport(UNLIMITED)
    checker = secrets_api.KeyChecker(
        files, transport=transport, run=queued.append, sleep=lambda _s: None
    )
    assert checker.status(spec)["verify_code"] == "pending"
    assert checker.status(spec)["verify_code"] == "pending"
    assert len(queued) == 1  # one check at a time
    queued.pop()()
    assert checker.status(spec)["verify_code"] == "ok"
    assert len(transport.calls) == 1 and not queued  # cached
    files.write(spec, OTHER + "x")
    checker.invalidate(spec)
    assert checker.status(spec)["verify_code"] == "pending"


# --------------------------------------------------------------------------- routes


def test_secret_routes_are_write_only_and_the_canary_appears_in_no_response(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    app, files, ops = app_for(tmp_path, Transport(LIMITED))
    client = owner_client(app)
    bodies = []

    put = client.put(f"{BASE}/secrets/openrouter-job", json={"value": CANARY}, headers=writes())
    assert put.status_code == 204
    bodies.append(put.text)
    listing = client.get(f"{BASE}/secrets")
    assert listing.status_code == 200
    bodies.append(listing.text)
    entries = {item["name"]: item for item in listing.json()["secrets"]}
    assert set(entries) == {"openrouter-job", "openrouter-ask", "openrouter-lab",
                            "openrouter-askme"}  # fmt: skip
    job = entries["openrouter-job"]
    assert job["set"] is True and job["set_at"] and job["label"] is None
    assert (job["verify_code"], job["limit_remaining_usd"]) == ("ok", "4.50")
    assert entries["openrouter-ask"] == {
        "name": "openrouter-ask", "set": False, "set_at": None, "verified_at": None,
        "verify_code": None, "label": None, "limit_remaining_usd": None, "unlimited": False,
    }  # fmt: skip
    assert ops.secret_rows["openrouter-job"]["set_at"] is not None
    assert ops.steps["openrouter_keys"]["state"] == "done"

    for value in (CANARY + " ", CANARY + "é", "x" * 300, CANARY[:15]):
        refused = client.put(
            f"{BASE}/secrets/openrouter-ask", json={"value": value}, headers=writes()
        )
        assert refused.status_code == 422
        assert refused.json()["code"] in ("invalid_format", "too_long")
        bodies.append(refused.text)
    unknown = client.put(f"{BASE}/secrets/store-key", json={"value": CANARY}, headers=writes())
    assert (unknown.status_code, unknown.json()) == (404, {"code": "unknown_secret"})
    bodies.append(unknown.text)
    extra = client.put(
        f"{BASE}/secrets/openrouter-ask", json={"value": CANARY, "x": 1}, headers=writes()
    )
    assert extra.status_code == 422
    bodies.append(extra.text)
    big = client.put(
        f"{BASE}/secrets/openrouter-ask",
        content=json.dumps({"value": CANARY + "y" * 2000}),
        headers={**writes(), "Content-Type": "application/json"},
    )
    assert (big.status_code, big.json()) == (413, {"code": "too_large"})
    bodies.append(big.text)
    # No GET returns a value, and there is no route that reads one.
    assert client.get(f"{BASE}/secrets/openrouter-job").status_code == 405
    gone = client.delete(f"{BASE}/secrets/openrouter-job", headers=writes())
    assert gone.status_code == 204
    assert client.delete(f"{BASE}/secrets/openrouter-job", headers=writes()).status_code == 404
    assert ops.secret_rows["openrouter-job"]["set_at"] is None

    for text in [*bodies, caplog.text, json.dumps(ops.secret_rows, default=str)]:
        assert CANARY not in text and CANARY[9:30] not in text
    assert files.stamp(secrets_api.lookup("openrouter-job")) is None


def test_secret_writes_are_rate_limited(tmp_path):
    app, _files, _ops = app_for(tmp_path, Transport(UNLIMITED))
    client = owner_client(app)
    codes = [
        client.put(
            f"{BASE}/secrets/openrouter-lab", json={"value": OTHER}, headers=writes()
        ).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [204] * 10 and codes[10] == 429


def test_secret_routes_need_the_owner_origin_for_writes(tmp_path):
    app, _files, _ops = app_for(tmp_path, Transport(UNLIMITED))
    client = owner_client(app)
    for headers in (
        {},
        {"Origin": "http://evil.invalid"},
        {**writes(), "Sec-Fetch-Site": "cross-site"},
    ):
        response = client.put(
            f"{BASE}/secrets/openrouter-ask", json={"value": CANARY}, headers=headers
        )
        assert response.status_code == 403 and CANARY not in response.text
    other = TestClient(app, base_url="http://127.0.0.1:3110", client=("172.29.31.5", 5))
    assert other.get(f"{BASE}/secrets").status_code == 403
