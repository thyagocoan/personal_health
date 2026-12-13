"""RESEARCH-08 OpenRouter model client, and the `prices` and `parity` subcommands.

Every test uses an injected fake transport; the real transport refuses to run under pytest.
"""

import hashlib
import importlib.util
import json
import pickle
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

from api import openrouter_client
from api.research import embedding, model_client, spend
from api.research.model_client import (
    ApiKey,
    HttpRequest,
    HttpResponse,
    ModelClient,
    ModelClientError,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CHAT = "anthropic/claude-haiku-5.5"
ANSWER = "anthropic/claude-sonnet-5.5"
EMBED = "intfloat/multilingual-e5-large"
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
ITEM = "6f1c2a8e-3b7d-4c51-9e0a-2d4b6c8e0f12"
JSON = {"Content-Type": "application/json"}
SCHEMA = {
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {"type": "string"}}},
    "required": ["terms"],
    "additionalProperties": False,
}
MESSAGES = [
    {
        "role": "system",
        "content": [
            {"type": "text", "text": "Fixed prompt.", "cache_control": {"type": "ephemeral"}}
        ],
    },
    {"role": "user", "content": "Synthetic public abstract text."},
]


def public_lists():
    price = {"prompt": "0.0000001", "completion": "0.0000005"}
    embed_price = {"prompt": "0.00000001", "completion": "0"}
    return {
        "models": {
            "data": [
                {"id": CHAT, "canonical_slug": f"{CHAT}-20261007", "pricing": price},
                {"id": ANSWER, "canonical_slug": f"{ANSWER}-20260928", "pricing": price},
            ]
        },
        "embedding_models": {
            "data": [{"id": EMBED, "canonical_slug": f"{EMBED}-20251117", "pricing": embed_price}]
        },
        "zdr": {
            "data": [
                {
                    "model_id": CHAT,
                    "provider_name": "Google",
                    "tag": "google-vertex/global",
                    "pricing": price,
                    "supported_parameters": ["max_tokens", "response_format"],
                    "safety_retention": False,
                },
                {
                    "model_id": ANSWER,
                    "provider_name": "Amazon Bedrock",
                    "tag": "amazon-bedrock",
                    "pricing": price,
                    "supported_parameters": ["max_tokens", "response_format"],
                    "safety_retention": False,
                },
                {
                    "model_id": EMBED,
                    "provider_name": "DeepInfra",
                    "tag": "deepinfra/fp32",
                    "pricing": embed_price,
                    "supported_parameters": [],
                    "safety_retention": False,
                },
            ]
        },
    }


def price_table(now=NOW):
    lists = public_lists()
    return spend.build_price_table(
        lists["models"], lists["embedding_models"], lists["zdr"], [CHAT, ANSWER, EMBED], now=now
    )


class FakeTransport:
    """Replies in order; a reply may be a response, an exception or a function of the request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply(request) if callable(reply) else reply

    def bodies(self):
        return [json.loads(r.body) for r in self.requests if r.body]


def ok(payload, headers=JSON) -> HttpResponse:
    return HttpResponse(200, json.dumps(payload).encode(), headers)


def chat_reply(content='{"terms": ["vitamin D"]}', **extra):
    payload = {
        "id": "gen-1",
        "model": f"{CHAT}-20261007",
        "provider": "Google",
        "choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
        ],
        "usage": {
            "prompt_tokens": 900,
            "completion_tokens": 40,
            "prompt_tokens_details": {"cached_tokens": 600},
            "cost": 0.00011,
        },
    }
    payload.update(extra)
    return ok(payload)


def fake_vector(text: str) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big")
    return (np.random.default_rng(seed).normal(size=embedding.DIMENSION) * 3.0).tolist()


def embed_reply(order=None, model=EMBED, provider="DeepInfra", cost=0.000002, mutate=None):
    def reply(request: HttpRequest) -> HttpResponse:
        inputs = json.loads(request.body)["input"]
        indexes = list(range(len(inputs))) if order is None else order(len(inputs))
        data = [
            {"object": "embedding", "index": i, "embedding": fake_vector(inputs[i])}
            for i in indexes
        ]
        payload = {
            "object": "list",
            "model": model,
            "provider": provider,
            "data": data,
            "usage": {
                "prompt_tokens": 7 * len(inputs),
                "total_tokens": 7 * len(inputs),
                "cost": cost,
            },
        }
        if mutate:
            mutate(payload)
        return ok(payload)

    return reply


class Sleeps(list):
    def __call__(self, seconds):
        self.append(seconds)


def client_for(transport, *, records=(), caps=None, table=None, now=NOW, key=CANARY):
    ledger = spend.MemoryLedger(records)
    guard = spend.SpendGuard(ledger, caps, now=lambda: now)
    sleeps = Sleeps()
    client = ModelClient(
        ApiKey(key) if key else None,
        table or price_table(),
        guard,
        transport=transport,
        clock=lambda: 0.0,
        sleep=sleeps,
        now=lambda: now,
    )
    return client, ledger, sleeps


def summary(client, **kwargs):
    values = {
        "feature": "summary",
        "model": CHAT,
        "messages": MESSAGES,
        "schema_name": "summary_v1",
        "schema": SCHEMA,
        "max_tokens": 700,
        "item_ids": [ITEM],
    }
    values.update(kwargs)
    return client.chat(**values)


# ---------------------------------------------------------------------- policy and privacy


def test_provider_policy_is_the_lab_cross_check_policy():
    assert dict(model_client.PROVIDER_POLICY) == openrouter_client.PROVIDER_POLICY


def test_chat_request_carries_the_provider_block_one_model_and_strict_schema():
    transport = FakeTransport(chat_reply())
    client, ledger, _ = client_for(transport)
    result = summary(client)
    (request,) = transport.requests
    body = json.loads(request.body)
    assert (request.method, request.host, request.path) == (
        "POST",
        "openrouter.ai",
        model_client.CHAT_PATH,
    )
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert body["model"] == CHAT and "models" not in body and "route" not in body
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "summary_v1", "strict": True, "schema": SCHEMA},
    }
    assert body["max_tokens"] == 700 and "temperature" not in body
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert result.content == {"terms": ["vitamin D"]}
    assert result.model == f"{CHAT}-20261007" and result.provider == "Google"
    (row,) = ledger.records
    assert (row.feature, row.model, row.provider, row.outcome, row.http_status) == (
        "summary",
        CHAT,
        "Google",
        "ok",
        200,
    )
    assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (900, 40, 600)
    assert row.cost_usd == Decimal("0.000110") and row.item_ids == (ITEM,) and row.item_count == 1
    assert row.includes_owner_question is False and row.question_chars is None


def test_embedding_request_carries_the_provider_block_and_passage_prefix_only():
    transport = FakeTransport(embed_reply())
    client, ledger, _ = client_for(transport)
    result = client.embed_passages(
        ["Synthetic passage one.", "Outro texto sintético."], model=EMBED
    )
    (body,) = transport.bodies()
    assert transport.requests[0].path == model_client.EMBEDDINGS_PATH
    assert body == {
        "model": EMBED,
        "input": ["passage: Synthetic passage one.", "passage: Outro texto sintético."],
        "provider": {"data_collection": "deny", "zdr": True, "require_parameters": True},
    }
    assert np.allclose(np.linalg.norm(result.vectors, axis=1), 1.0, atol=1e-5)
    assert result.vectors.dtype == np.float32 and np.all(result.raw_norms > 10)
    (row,) = ledger.records
    assert (row.feature, row.item_count, row.item_ids, row.prompt_tokens) == (
        "embed_bulk",
        2,
        (),
        14,
    )


def test_headers_are_generic_and_the_key_goes_only_to_keyed_routes():
    transport = FakeTransport(chat_reply(), *(ok({"data": []}) for _ in range(3)))
    client, _, _ = client_for(transport)
    summary(client)
    client.fetch_public_lists()
    keyed, *public = transport.requests
    assert keyed.headers["Authorization"] == f"Bearer {CANARY}"
    assert keyed.headers["User-Agent"] == "python-http.client"
    for request in transport.requests:
        names = {name.lower() for name in request.headers}
        assert not names & {"referer", "http-referer", "x-title", "cookie", "x-openrouter-title"}
    assert [r.path for r in public] == [
        model_client.MODELS_PATH,
        model_client.EMBEDDING_MODELS_PATH,
        model_client.ZDR_PATH,
    ]
    assert all("Authorization" not in r.headers and r.method == "GET" for r in public)


def test_the_key_never_appears_in_representations_errors_or_records(tmp_path):
    key = ApiKey(CANARY)
    assert CANARY not in repr(key) and CANARY not in str(key)
    with pytest.raises(TypeError):
        pickle.dumps(key)
    transport = FakeTransport(HttpResponse(401, b'{"error": {"message": "bad key"}}', JSON))
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "key-rejected"
    request = transport.requests[0]
    texts = [repr(request), repr(client), str(caught.value), repr(caught.value)]
    texts += [json.dumps(r.to_json()) for r in ledger.records]
    assert all(CANARY not in text for text in texts)
    assert CANARY.encode() not in request.body


def test_invalid_keys_and_key_files(tmp_path):
    for bad in ("short", "has space in the key value here", "", None):
        with pytest.raises(ModelClientError):
            ApiKey(bad)
    path = tmp_path / "openrouter-job-key"
    with pytest.raises(ModelClientError) as caught:
        model_client.read_key_file(path)
    assert caught.value.code == "key-missing"
    path.write_text(f"﻿{CANARY}\n", "utf-8")
    assert model_client.read_key_file(path).authorization() == f"Bearer {CANARY}"
    path.write_bytes(b"x" * 5000)
    with pytest.raises(ModelClientError):
        model_client.read_key_file(path)


def test_only_allow_listed_routes_can_be_built():
    with pytest.raises(ModelClientError):
        HttpRequest("POST", "/api/v1/responses", {}, b"{}", 10.0)
    with pytest.raises(ModelClientError):
        HttpRequest("GET", model_client.CHAT_PATH, {}, None, 10.0)


def test_real_transport_refuses_to_run_under_pytest():
    request = HttpRequest("GET", model_client.ZDR_PATH, {}, None, 1e12)
    with pytest.raises(ModelClientError) as caught:
        model_client.https_transport(request)
    assert caught.value.code == "network-disabled"


# ---------------------------------------------------------------------- refusals before sending


def test_caps_are_checked_before_anything_is_sent():
    spent = spend.ModelRequestRecord(
        at=NOW,
        feature="summary",
        model=CHAT,
        outcome="ok",
        includes_owner_question=False,
        cost_usd=Decimal("1.9999"),
    )
    transport = FakeTransport()
    client, ledger, _ = client_for(transport, records=[spent])
    with pytest.raises(spend.CapReached) as caught:
        summary(client)
    assert caught.value.code == "daily-cap"
    assert transport.requests == [] and len(ledger.records) == 1


def test_stale_prices_unknown_models_and_unsupported_parameters_send_nothing():
    transport = FakeTransport()
    stale = price_table(now=NOW - timedelta(days=2))
    client, _, _ = client_for(transport, table=stale)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "prices-stale"
    client, _, _ = client_for(transport)
    for kwargs, code in (
        ({"model": "openai/gpt-x"}, "model-not-priced"),
        ({"temperature": 0}, "parameter-unsupported"),
        ({"model": EMBED}, "model-kind-mismatch"),
    ):
        with pytest.raises(ModelClientError) as caught:
            summary(client, **kwargs)
        assert caught.value.code == code
    with pytest.raises(ModelClientError) as caught:
        client.embed_passages(["text"], model=CHAT)
    assert caught.value.code == "model-kind-mismatch"
    assert transport.requests == []


def reasoning_table():
    """The public lists with `reasoning` listed for the chat model's ZDR endpoint."""
    lists = public_lists()
    lists["zdr"]["data"][0]["supported_parameters"].append("reasoning")
    return spend.build_price_table(
        lists["models"], lists["embedding_models"], lists["zdr"], [CHAT, ANSWER, EMBED], now=NOW
    )


@pytest.mark.parametrize(
    "setting", [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"enabled": False}]
)
def test_allow_listed_reasoning_is_sent_when_the_model_supports_it(setting):
    transport = FakeTransport(chat_reply())
    client, _, _ = client_for(transport, table=reasoning_table())
    summary(client, reasoning=setting)
    (body,) = transport.bodies()
    assert body["reasoning"] == setting and body["max_tokens"] == 700
    transport = FakeTransport(chat_reply())
    client, _, _ = client_for(transport, table=reasoning_table())
    summary(client)
    assert "reasoning" not in transport.bodies()[0]


@pytest.mark.parametrize(
    "setting",
    [
        {"effort": "minimal"},
        {"effort": "xhigh"},
        {"effort": "LOW"},
        {"effort": "low", "exclude": True},
        {"enabled": True},
        {"enabled": 0},
        {"max_tokens": 100},
        {},
        "low",
        ["effort", "low"],
    ],
)
def test_reasoning_outside_the_allow_list_sends_nothing(setting):
    transport = FakeTransport()
    client, ledger, _ = client_for(transport, table=reasoning_table())
    with pytest.raises(ModelClientError) as caught:
        summary(client, reasoning=setting)
    assert caught.value.code == "reasoning-invalid"
    assert transport.requests == [] and ledger.records == []


def test_reasoning_is_refused_before_sending_when_the_model_does_not_list_it():
    transport = FakeTransport()
    client, ledger, _ = client_for(transport)  # ZDR endpoints list no `reasoning`
    with pytest.raises(ModelClientError) as caught:
        summary(client, reasoning={"effort": "low"})
    assert caught.value.code == "parameter-unsupported"
    assert transport.requests == [] and ledger.records == []


def test_reasoning_does_not_lower_the_worst_case_output():
    transport = FakeTransport(chat_reply(usage={"prompt_tokens": 10}))
    client, ledger, _ = client_for(transport, table=reasoning_table())
    result = summary(client, reasoning={"effort": "low"})
    bound = len(transport.requests[0].body) + model_client.CHAT_OVERHEAD_TOKENS
    expected = spend.to_usd(Decimal("0.0000001") * bound + Decimal("0.0000005") * 700)
    assert result.cost_usd == expected == ledger.records[0].cost_usd
    # A cap just under that worst case refuses the call before anything is sent.
    transport = FakeTransport()
    client, _, _ = client_for(
        transport,
        table=reasoning_table(),
        caps=spend.Caps(daily_usd=expected - Decimal("0.000001")),
    )
    with pytest.raises(spend.CapReached):
        summary(client, reasoning={"effort": "low"})
    assert transport.requests == []


def test_calls_need_a_key_and_spend_control():
    transport = FakeTransport()
    client, _, _ = client_for(transport, key=None)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "key-missing"
    bare = ModelClient(ApiKey(CANARY), transport=transport)
    with pytest.raises(ModelClientError) as caught:
        bare.embed_passages(["text"], model=EMBED)
    assert caught.value.code == "spend-control-missing"
    assert transport.requests == []


@pytest.mark.parametrize(
    "messages",
    [
        [],
        "plain string",
        [{"role": "tool", "content": "x"}],
        [{"role": "user", "content": "x", "name": "owner"}],
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:"}}]}],
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": "x", "cache_control": {"type": "persist"}}],
            }
        ],
        [{"role": "user", "content": ""}],
    ],
)
def test_only_plain_text_messages_are_accepted(messages):
    transport = FakeTransport()
    client, _, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client, messages=messages)
    assert caught.value.code == "messages-invalid"
    assert transport.requests == []


def test_ask_features_record_only_the_question_length():
    transport = FakeTransport(chat_reply())
    client, ledger, _ = client_for(transport)
    summary(client, feature="expand", question_chars=57, item_ids=[])
    (row,) = ledger.records
    assert row.includes_owner_question and row.question_chars == 57
    assert set(row.as_row()) == set(spend.ModelRequestRecord.__dataclass_fields__)
    for kwargs in (
        {"feature": "answer", "question_chars": None},
        {"feature": "summary", "question_chars": 12},
        {"feature": "embed_bulk"},
        {"max_tokens": 0},
        {"max_tokens": model_client.MAX_OUTPUT_TOKENS + 1},
        {"schema_name": "Bad Name"},
        {"schema": {"type": "array"}},
        {"item_ids": ["not-a-uuid"]},
    ):
        with pytest.raises(ModelClientError):
            summary(client, **kwargs)
    assert len(transport.requests) == 1


def test_embedding_input_limits():
    client, _, _ = client_for(FakeTransport())
    for texts, code in (
        ("one string", "input-not-a-list"),
        ([], "batch-size-invalid"),
        (["x"] * (model_client.MAX_EMBED_BATCH + 1), "batch-size-invalid"),
        (["  "], "input-empty"),
        (["x" * (embedding.MAX_PASSAGE_CHARS + 1)], "input-too-long"),
    ):
        with pytest.raises(ModelClientError) as caught:
            client.embed_passages(texts, model=EMBED)
        assert caught.value.code == code


# ---------------------------------------------------------------------- untrusted responses


def test_embedding_rows_are_reordered_by_index():
    texts = ["first synthetic", "second synthetic", "third synthetic"]
    transport = FakeTransport(embed_reply(order=lambda n: list(reversed(range(n)))))
    client, _, _ = client_for(transport)
    result = client.embed_passages(texts, model=EMBED)
    expected = embedding.l2_normalise(np.asarray([fake_vector("passage: " + t) for t in texts]))
    assert np.allclose(result.vectors, expected, atol=1e-6)


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda p: p["data"].pop(), "count-mismatch"),
        (lambda p: p["data"][0].update(index=1), "invalid-response"),
        (lambda p: p["data"][0].update(embedding=[0.1] * 10), "invalid-vector"),
        (lambda p: p["data"][0]["embedding"].__setitem__(0, "x"), "invalid-vector"),
        (lambda p: p["data"][0].update(embedding="AAAA"), "invalid-vector"),
        (lambda p: p.update(model="baai/bge-m3"), "model-mismatch"),
        (lambda p: p.update(model=f"{EMBED}-v2"), "model-mismatch"),
        (lambda p: p.pop("model"), "model-mismatch"),
        (lambda p: p.update(provider="Some Retaining Host"), "provider-not-compliant"),
        (lambda p: p.update(error={"message": "x"}), "provider-error"),
    ],
)
def test_unusable_embedding_responses_are_rejected_and_still_recorded(mutate, code):
    transport = FakeTransport(embed_reply(mutate=mutate))
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        client.embed_passages(["one", "two"], model=EMBED)
    assert caught.value.code == code
    (row,) = ledger.records
    assert row.outcome == code and row.http_status == 200 and row.cost_usd == Decimal("0.000002")
    assert len(transport.requests) == 1


def test_non_finite_and_zero_vectors_are_rejected():
    zero = {"model": EMBED, "data": [{"index": 0, "embedding": [0.0] * 1024}]}
    client, _, _ = client_for(FakeTransport(ok(zero)))
    with pytest.raises(ModelClientError) as caught:
        client.embed_passages(["one"], model=EMBED)
    assert caught.value.code == "output-zero-vector"
    # Python's json reads 1e999 as infinity.
    vector = "1.0," * 1023 + "1e999"
    body = f'{{"model": "{EMBED}", "data": [{{"index": 0, "embedding": [{vector}]}}]}}'
    client, _, _ = client_for(FakeTransport(HttpResponse(200, body.encode(), JSON)))
    with pytest.raises(ModelClientError) as caught:
        client.embed_passages(["one"], model=EMBED)
    assert caught.value.code == "invalid-vector"


def test_served_model_may_be_the_canonical_slug_or_dated_version():
    for served in (EMBED, f"{EMBED}-20251117", f"{EMBED}-20270101"):
        transport = FakeTransport(embed_reply(model=served, provider=None))
        client, ledger, _ = client_for(transport)
        assert client.embed_passages(["one"], model=EMBED).model == served
        assert ledger.records[0].provider is None


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (chat_reply(content="not json"), "invalid-json"),
        (chat_reply(content="[1, 2]"), "invalid-json"),
        (chat_reply(error={"code": 502, "message": "upstream"}), "provider-error"),
        (chat_reply(model="openai/gpt-fallback"), "model-mismatch"),
        (chat_reply(provider="Unlisted Provider"), "provider-not-compliant"),
        (
            chat_reply(choices=[{"finish_reason": "length", "message": {"content": "{"}}]),
            "truncated",
        ),
        (
            chat_reply(choices=[{"finish_reason": "content_filter", "message": {"content": "{}"}}]),
            "provider-error",
        ),
        (chat_reply(choices=[]), "invalid-response"),
        (
            chat_reply(choices=[{"message": {"content": "{}", "tool_calls": [{"id": "x"}]}}]),
            "invalid-response",
        ),
        (chat_reply(content="x" * (model_client.MAX_CONTENT_CHARS + 1)), "invalid-response"),
        (HttpResponse(200, b"<html>", {"Content-Type": "text/html"}), "invalid-response"),
        (HttpResponse(200, b"\xff\xfe", JSON), "invalid-response"),
    ],
)
def test_unusable_chat_responses_are_rejected(reply, code):
    transport = FakeTransport(reply)
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == code
    assert ledger.records[0].outcome == code and len(transport.requests) == 1


def test_fenced_json_is_accepted():
    transport = FakeTransport(chat_reply(content='```json\n{"terms": []}\n```'))
    client, _, _ = client_for(transport)
    assert summary(client).content == {"terms": []}


def test_missing_usage_cost_records_the_worst_case():
    payload_reply = chat_reply(usage={"prompt_tokens": 10})
    transport = FakeTransport(payload_reply)
    client, ledger, _ = client_for(transport)
    result = summary(client)
    body_bytes = len(transport.requests[0].body)
    bound = body_bytes + model_client.CHAT_OVERHEAD_TOKENS
    expected = spend.to_usd(Decimal("0.0000001") * bound + Decimal("0.0000005") * 700)
    assert result.cost_usd == expected == ledger.records[0].cost_usd


def test_oversized_response_is_rejected():
    big = HttpResponse(
        200, b" " * (model_client.MAX_RESPONSE_BYTES[model_client.CHAT_PATH] + 1), JSON
    )
    client, _, _ = client_for(FakeTransport(big))
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "response-too-large"


# ---------------------------------------------------------------------- statuses and retries


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "request-rejected"),
        (401, "key-rejected"),
        (402, "credits-exhausted"),
        (403, "forbidden"),
        (404, "model-unavailable"),
        (503, "no-compliant-provider"),
        (302, "unexpected-status"),
    ],
)
def test_final_statuses_fail_closed_without_retry_and_cost_nothing(status, code):
    transport = FakeTransport(HttpResponse(status, b'{"error": {}}', {"Location": "https://x"}))
    client, ledger, sleeps = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert (caught.value.code, caught.value.http_status, caught.value.requests) == (code, status, 1)
    assert len(transport.requests) == 1 and sleeps == []
    (row,) = ledger.records
    assert (row.outcome, row.http_status, row.cost_usd) == (code, status, Decimal(0))


def test_rate_limit_is_retried_after_the_requested_pause():
    transport = FakeTransport(
        HttpResponse(429, b"{}", {"Retry-After": "7", **JSON}),
        HttpResponse(502, b"{}", JSON),
        chat_reply(),
    )
    client, ledger, sleeps = client_for(transport)
    result = summary(client)
    assert result.requests == 3 and sleeps == [7.0, 4.0]
    assert [r.outcome for r in ledger.records] == ["rate-limited", "provider-error", "ok"]
    assert len({r.body for r in transport.requests}) == 1


def test_retry_pause_is_capped_and_attempts_are_limited():
    transport = FakeTransport(
        *(HttpResponse(500, b"{}", {"Retry-After": "3600"}) for _ in range(3))
    )
    client, ledger, sleeps = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "provider-error" and caught.value.requests == 3
    assert sleeps == [model_client.MAX_RETRY_AFTER_SECONDS] * 2
    assert len(ledger.records) == 3


def test_errors_carry_what_every_attempt_recorded_in_the_ledger():
    transport = FakeTransport(
        HttpResponse(429, b"{}", JSON),
        ConnectionResetError(),
        chat_reply(content="not json"),
    )
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "invalid-json" and caught.value.requests == 3
    assert [r.outcome for r in ledger.records] == ["rate-limited", "network-error", "invalid-json"]
    assert ledger.records[2].cost_usd == Decimal("0.000110")
    assert caught.value.cost_usd == sum(r.cost_usd for r in ledger.records) > Decimal("0.000110")
    # A success reports the same total over its attempts.
    transport = FakeTransport(ConnectionResetError(), chat_reply())
    client, ledger, _ = client_for(transport)
    result = summary(client)
    assert result.cost_usd == sum(r.cost_usd for r in ledger.records)
    # Nothing sent, nothing recorded, nothing carried.
    client, _, _ = client_for(FakeTransport(), caps=None, table=reasoning_table())
    with pytest.raises(ModelClientError) as caught:
        summary(client, reasoning={"effort": "none"})
    assert caught.value.cost_usd == Decimal(0)


def test_timeout_is_final_and_counts_the_worst_case():
    transport = FakeTransport(TimeoutError())
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "timeout"
    (row,) = ledger.records
    assert row.outcome == "timeout" and row.cost_usd > 0 and row.http_status is None


def test_connection_errors_are_retried_and_drop_their_text():
    transport = FakeTransport(ConnectionResetError(f"reset while sending {CANARY}"), embed_reply())
    client, ledger, _ = client_for(transport)
    client.embed_passages(["one"], model=EMBED)
    assert [r.outcome for r in ledger.records] == ["network-error", "ok"]


def test_retries_stop_when_a_cap_is_reached():
    transport = FakeTransport(ConnectionResetError(), ConnectionResetError())
    # Room for one worst case (about $0.00046 here) but not two.
    client, ledger, _ = client_for(transport, caps=spend.Caps(daily_usd=Decimal("0.0008")))
    with pytest.raises(spend.CapReached):
        summary(client)
    assert len(transport.requests) == 1
    assert Decimal("0.0004") < ledger.records[0].cost_usd <= Decimal("0.0008")


# ---------------------------------------------------------------------- public lists and key info


def test_public_lists_and_key_info():
    lists = public_lists()
    transport = FakeTransport(ok(lists["models"]), ok(lists["embedding_models"]), ok(lists["zdr"]))
    client = ModelClient(transport=transport, clock=lambda: 0.0, sleep=Sleeps())
    assert client.fetch_public_lists() == lists
    key_data = {
        "data": {
            "label": "sk-or-v1-abc...xyz",
            "limit": 20,
            "limit_remaining": 19.5,
            "limit_reset": "monthly",
            "usage_daily": 0.1,
            "usage_monthly": 0.5,
        }
    }
    transport = FakeTransport(ok(key_data))
    client = ModelClient(ApiKey(CANARY), transport=transport, clock=lambda: 0.0)
    info = client.key_info()
    assert info == {
        "limit": 20,
        "limit_remaining": 19.5,
        "usage_daily": 0.1,
        "usage_monthly": 0.5,
        "limit_reset": "monthly",
    }
    assert transport.requests[0].headers["Authorization"] == f"Bearer {CANARY}"
    with pytest.raises(ModelClientError) as caught:
        ModelClient(transport=FakeTransport()).key_info()
    assert caught.value.code == "key-missing"


# ---------------------------------------------------------------------- research_model.py prices and parity


def load_script():
    spec = importlib.util.spec_from_file_location(
        "research_model_script_08", REPO_ROOT / "scripts" / "research_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parity_corpus_is_200_passages_and_30_questions_without_duplicates():
    script = load_script()
    passages, questions = script.parity_corpus()
    assert len(passages) == len(set(passages)) == 200
    assert len(questions) == len(set(questions)) == 30
    assert all(len(text) < 400 and not text.startswith(("passage:", "query:")) for text in passages)
    assert any("ç" in text or "ã" in text for text in passages)  # Portuguese present
    assert any(text.startswith("¿") for text in questions)  # Spanish present


def test_compare_vectors_passes_identical_and_fails_perturbed_indexes():
    script = load_script()
    rng = np.random.default_rng(7)
    local = embedding.l2_normalise(rng.normal(size=(200, embedding.DIMENSION)))
    questions = embedding.l2_normalise(rng.normal(size=(30, embedding.DIMENSION)))
    same = script.compare_vectors(local, local.copy(), questions)
    assert same["passed"] and same["top_k_same_set"] == 30 and same["cosine_min"] >= 0.999999
    noisy = embedding.l2_normalise(local + rng.normal(scale=0.2, size=local.shape) / 32)
    result = script.compare_vectors(local, noisy, questions)
    assert not result["passed"] and result["cosine_median"] < 0.995


class FakeLocal:
    """Stands in for the pinned local model: the same fake vectors the fake host returns."""

    def embed_passages(self, texts):
        return embedding.l2_normalise(np.asarray([fake_vector("passage: " + t) for t in texts]))

    def embed_queries(self, texts):
        return embedding.l2_normalise(np.asarray([fake_vector("query: " + t) for t in texts]))


def test_parity_runs_with_fake_host_and_local_model_and_writes_the_result(tmp_path):
    script = load_script()
    transport = FakeTransport(*(embed_reply() for _ in range(4)))
    client, ledger, _ = client_for(transport)
    report = script.parity(tmp_path, client=client, local=FakeLocal(), now=lambda: NOW)
    assert report["passed"] and report["passages"] == 200 and report["requests"] == 4
    assert report["cost_usd"] == "0.000008" and report["providers"] == ["DeepInfra"]
    assert all(len(json.loads(r.body)["input"]) == 50 for r in transport.requests)
    sent = [text for body in transport.bodies() for text in body["input"]]
    passages, questions = script.parity_corpus()
    assert sent == ["passage: " + p for p in passages]
    assert not any(q in json.dumps(transport.bodies(), ensure_ascii=False) for q in questions)
    saved = json.loads((tmp_path / "ai" / "parity-result.json").read_text("utf-8"))
    assert saved == report
    assert {r.feature for r in ledger.records} == {"embed_bulk"}


def test_parity_fails_when_the_host_adds_its_own_prefix(tmp_path):
    script = load_script()

    def reply(request):
        inputs = [t.removeprefix("passage: ") for t in json.loads(request.body)["input"]]
        data = [{"index": i, "embedding": fake_vector("query: " + t)} for i, t in enumerate(inputs)]
        return ok({"model": EMBED, "data": data, "usage": {"cost": 0.000001}})

    transport = FakeTransport(*(reply for _ in range(4)))
    client, _, _ = client_for(transport)
    report = script.parity(tmp_path, client=client, local=FakeLocal(), now=lambda: NOW)
    assert not report["passed"]
    assert (
        json.loads((tmp_path / "ai" / "parity-result.json").read_text("utf-8"))["passed"] is False
    )


def test_parity_dry_run_reads_no_key_and_sends_nothing(tmp_path, monkeypatch, capsys):
    script = load_script()

    def refuse(*args, **kwargs):
        raise AssertionError("dry run must not read the key, load the model or send")

    monkeypatch.setattr(script, "_load_key", refuse)
    monkeypatch.setattr(script.embedding, "load_local_embedder", refuse)
    monkeypatch.setattr(model_client, "https_transport", refuse)
    assert script.main(["parity", "--dry-run", "--home", str(tmp_path)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] and plan["passages"] == 200 and plan["requests"] == 4
    assert plan["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert plan["price_source"] == "assumed (price-table-missing)"
    assert Decimal(plan["worst_case_usd"]) < Decimal("0.001")
    price_table(now=datetime.now(UTC)).save(tmp_path / "ai" / "model-prices.json")
    assert script.main(["parity", "--dry-run", "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["price_source"] == "price-table"


def test_prices_writes_the_table_and_one_refresh_record(tmp_path):
    script = load_script()
    lists = public_lists()
    lists["zdr"]["data"] = [e for e in lists["zdr"]["data"] if e["model_id"] != ANSWER]
    transport = FakeTransport(ok(lists["models"]), ok(lists["embedding_models"]), ok(lists["zdr"]))
    client = ModelClient(transport=transport, clock=lambda: 0.0, sleep=Sleeps())
    report = script.prices(tmp_path, client=client, now=lambda: NOW)
    assert not report["all_compliant"]
    assert report["models"][ANSWER] == {
        "kind": "chat",
        "compliant": False,
        "refusal": "no-zdr-endpoint",
    }
    assert report["models"][EMBED]["zdr_providers"] == ["DeepInfra"]
    assert report["models"][CHAT]["temperature"] is False
    table = spend.PriceTable.load(tmp_path / "ai" / "model-prices.json")
    assert table.models[EMBED].compliant
    (row,) = spend.JsonlLedger(tmp_path / "ai" / "model-requests.jsonl").records()
    assert (row.feature, row.model, row.outcome, row.cost_usd) == (
        "price_refresh",
        "openrouter/public-lists",
        "ok",
        0,
    )
    assert all("Authorization" not in r.headers for r in transport.requests)


def test_prices_failure_is_recorded_with_its_class(tmp_path):
    script = load_script()
    transport = FakeTransport(HttpResponse(404, b"{}", JSON))
    client = ModelClient(transport=transport, clock=lambda: 0.0, sleep=Sleeps())
    with pytest.raises(script.FetchError) as caught:
        script.prices(tmp_path, client=client, now=lambda: NOW)
    assert caught.value.code == "model-unavailable"
    (row,) = spend.JsonlLedger(tmp_path / "ai" / "model-requests.jsonl").records()
    assert (row.outcome, row.http_status) == ("model-unavailable", 404)


# ---------------------------------------------------------------------- RESEARCH-12c review fixes


class FailingLedger(spend.MemoryLedger):
    """A ledger that can be read but not written (a full disk, a lost database connection)."""

    def record(self, record):
        raise OSError("disk full while writing a synthetic record")


@pytest.mark.parametrize("spaces", [4000, 60_000])
@pytest.mark.parametrize("tag", ["", "json"])
def test_fenced_reply_of_long_whitespace_is_rejected_quickly(spaces, tag):
    """H1: the fence regex backtracked (4,000 spaces took 53 s); string operations do not."""
    import time

    content = f"```{tag}" + " " * spaces + "```"
    transport = FakeTransport(chat_reply(content=content))
    client, ledger, _ = client_for(transport)
    started = time.perf_counter()
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert time.perf_counter() - started < 0.05
    assert caught.value.code == "invalid-json" and ledger.records[0].outcome == "invalid-json"
    started = time.perf_counter()
    assert model_client._unfence(content) == ""
    assert model_client._unfence("```" + " " * spaces + "x") == "```" + " " * spaces + "x"
    assert time.perf_counter() - started < 0.05


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"terms": []}\n```',
        '```json{"terms": []}```',
        '```\n{"terms": []}\n```',
        '  ```json {"terms": []} ```  ',
        '{"terms": []}',
    ],
)
def test_fence_forms_still_parse(content):
    client, _, _ = client_for(FakeTransport(chat_reply(content=content)))
    assert summary(client).content == {"terms": []}


def test_bare_fences_are_invalid_json():
    for content in ("``````", "```json```", "```"):
        client, _, _ = client_for(FakeTransport(chat_reply(content=content)))
        with pytest.raises(ModelClientError) as caught:
            summary(client)
        assert caught.value.code == "invalid-json"


@pytest.mark.parametrize("reply", ["ok", "invalid", "status", "network"])
def test_failed_ledger_write_keeps_the_reservation_held_and_raises(reply):
    """M1: the spent cost must not be counted nowhere when the ledger cannot be written."""
    replies = {
        "ok": chat_reply(),
        "invalid": chat_reply(content="not json"),
        "status": HttpResponse(400, b"{}", JSON),
        "network": ConnectionResetError(),
    }
    ledger = FailingLedger()
    guard = spend.SpendGuard(ledger, now=lambda: NOW)
    transport = FakeTransport(replies[reply])
    client = ModelClient(ApiKey(CANARY), price_table(), guard, transport=transport,
                         clock=lambda: 0.0, sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert caught.value.code == "ledger-write-failed" and caught.value.requests == 1
    assert len(transport.requests) == 1  # never retried after a failed write
    assert guard.held_usd() > 0  # still counted against the caps in this process
    assert "disk full" not in repr(caught.value) and caught.value.__cause__ is None


def test_huge_embedding_value_is_an_invalid_vector_and_settles_the_reservation():
    """M2: 10**400 made np.asarray raise OverflowError past every handler."""
    transport = FakeTransport(embed_reply(mutate=lambda p: p["data"][0]["embedding"].__setitem__(
        0, 10**400)))  # fmt: skip
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        client.embed_passages(["one"], model=EMBED)
    assert caught.value.code == "invalid-vector"
    (row,) = ledger.records
    assert row.outcome == "invalid-vector" and row.http_status == 200
    assert client.guard.held_usd() == 0


@pytest.mark.parametrize("error", [OverflowError, MemoryError, KeyError, RecursionError])
def test_unexpected_parse_errors_record_the_worst_case(monkeypatch, error):
    """M2: any exception while reading a 200 reply is recorded and raised as a client error."""

    def explode(data, price):
        raise error("synthetic parse failure")

    monkeypatch.setattr(model_client, "_chat_content", explode)
    transport = FakeTransport(chat_reply())
    client, ledger, _ = client_for(transport)
    with pytest.raises(ModelClientError) as caught:
        summary(client)
    assert (caught.value.code, caught.value.http_status, caught.value.requests) == (
        "invalid-response", 200, 1,
    )  # fmt: skip
    (row,) = ledger.records
    bound = len(transport.requests[0].body) + model_client.CHAT_OVERHEAD_TOKENS
    worst = spend.to_usd(Decimal("0.0000001") * bound + Decimal("0.0000005") * 700)
    assert (row.outcome, row.http_status, row.cost_usd) == ("invalid-response", 200, worst)
    assert caught.value.cost_usd == worst and client.guard.held_usd() == 0


def test_no_reservation_leaks_on_an_unexpected_failure_after_sending():
    """M2: the per-attempt finally settles a reservation nothing else accounted for."""
    transport = FakeTransport(HttpResponse("not-a-status", b"{}", JSON))
    client, ledger, _ = client_for(transport)
    with pytest.raises(TypeError):
        summary(client)
    (row,) = ledger.records
    assert row.outcome == "invalid-response" and row.cost_usd > 0
    assert client.guard.held_usd() == 0
    # Refused before sending: released, nothing recorded.
    client, ledger, _ = client_for(FakeTransport(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        summary(client)
    assert ledger.records == [] and client.guard.held_usd() == 0


@pytest.mark.parametrize("value", ["²", "٣", "1e3", "-5", " 7 ", "9" * 400])
def test_retry_after_reads_ascii_digits_only(value):
    """L2: "²".isdigit() is true but float("²") raised ValueError."""
    transport = FakeTransport(
        HttpResponse(429, b"{}", {"Retry-After": value, **JSON}), chat_reply()
    )
    client, _, sleeps = client_for(transport)
    assert summary(client).requests == 2
    expected = {" 7 ": 7.0, "9" * 400: model_client.MAX_RETRY_AFTER_SECONDS}.get(value, 2.0)
    assert sleeps == [expected]


def test_sleep_is_never_negative_when_the_deadline_has_passed():
    """L2: `deadline - clock` below zero made time.sleep raise ValueError."""
    for call in ("chat", "get"):
        times = iter([0.0, 0.0] + [10_000.0] * 10)
        sleeps = Sleeps()
        first = HttpResponse(502, b"{}", JSON) if call == "chat" else HttpResponse(500, b"{}", JSON)
        client = ModelClient(
            ApiKey(CANARY), price_table(), spend.SpendGuard(spend.MemoryLedger(), now=lambda: NOW),
            transport=FakeTransport(first), clock=lambda t=times: next(t), sleep=sleeps,
            now=lambda: NOW,
        )  # fmt: skip
        with pytest.raises(ModelClientError) as caught:
            summary(client) if call == "chat" else client.fetch_public_lists()
        assert caught.value.code == "timeout" and sleeps == [0.0]


@pytest.mark.parametrize("value", [10**400, -(10**400), True, "1", float("nan")])
def test_key_info_refuses_values_that_are_not_finite_numbers(value):
    """L3: np.isfinite(10**400) raised instead of refusing the reply."""
    body = json.dumps({"data": {"limit": value}}).encode()
    client = ModelClient(ApiKey(CANARY), transport=FakeTransport(HttpResponse(200, body, JSON)),
                         clock=lambda: 0.0)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        client.key_info()
    assert caught.value.code == "invalid-response"


def test_cap_reached_on_a_retry_carries_the_recorded_cost_of_earlier_attempts():
    """L6: the earlier attempts are in the ledger before CapReached, and the error says so."""
    transport = FakeTransport(ConnectionResetError(), ConnectionResetError())
    client, ledger, _ = client_for(transport, caps=spend.Caps(daily_usd=Decimal("0.0008")))
    with pytest.raises(spend.CapReached) as caught:
        summary(client)
    (row,) = ledger.records
    assert caught.value.requests == 1 and caught.value.cost_usd == row.cost_usd > 0
    assert client.guard.held_usd() == 0
    # Refused at the first attempt: nothing sent, nothing carried.
    client, _, _ = client_for(FakeTransport(), caps=spend.Caps(daily_usd=Decimal("0.000001")))
    with pytest.raises(spend.CapReached) as caught:
        summary(client)
    assert (caught.value.requests, caught.value.cost_usd) == (0, Decimal(0))


def test_chat_reply_without_a_provider_is_accepted_and_recorded_unconfirmed():
    """Lead decision L4: no provider field is accepted; the ledger row has provider None."""
    payload = json.loads(chat_reply().body)
    del payload["provider"]
    client, ledger, _ = client_for(FakeTransport(ok(payload)))
    assert summary(client).provider is None
    assert ledger.records[0].provider is None and ledger.records[0].outcome == "ok"


def test_docstrings_state_that_unlisted_reasoning_is_refused():
    """L10: the reasoning parameter is refused (parameter-unsupported) unless listed."""
    assert "parameter-unsupported" in ModelClient.chat.__doc__


# ---------------------------------------------------------------------- CHAT-02 (M5)


@pytest.mark.parametrize(
    "feature", ["chat_expand", "chat_rerank", "chat_answer", "nutrition_plan", "nutrition_targets"]
)
def test_record_sets_the_owner_question_flag_from_the_questions_group(feature):
    transport = FakeTransport(chat_reply())
    client, ledger, _ = client_for(transport)
    summary(client, feature=feature, question_chars=31)
    (row,) = ledger.records
    assert row.feature == feature and row.includes_owner_question is True
    assert row.question_chars == 31
    assert (row.includes_owner_data, row.owner_item_count) == (False, None)
    with pytest.raises(ModelClientError) as caught:
        summary(client, feature=feature, question_chars=None)
    assert caught.value.code == "question-chars-invalid" and len(transport.requests) == 1


def reserved_call(client, feature, owner_items):
    call = model_client._Call(
        feature, CHAT, model_client.CHAT_PATH, b"{}", 60.0, Decimal("0.01"),
        price_table().models[CHAT], 0, (), 12, owner_items,
    )  # fmt: skip
    return call, client.guard.reserve(feature, call.worst_case)


@pytest.mark.parametrize("feature", ["chat_expand", "chat_rerank", "nutrition_plan"])
def test_record_marks_owner_data_on_the_allowed_steps(feature):
    client, ledger, _ = client_for(FakeTransport())
    call, reservation = reserved_call(client, feature, 3)
    client._record(call, reservation, outcome="ok", cost=Decimal("0.001"), status=200)
    (row,) = ledger.records
    assert (row.includes_owner_data, row.owner_item_count) == (True, 3)
    assert client.guard.held_usd() == 0


@pytest.mark.parametrize("feature", ["chat_answer", "answer", "summary"])
def test_record_refuses_owner_data_on_the_answer_and_other_steps(feature):
    """M5 with HB-1: `chat_answer` never carries owner data; the row is refused, not written."""
    client, ledger, _ = client_for(FakeTransport())
    call, reservation = reserved_call(client, feature, 1)
    with pytest.raises(spend.SpendError) as caught:
        client._record(call, reservation, outcome="ok", cost=Decimal("0.001"), status=200)
    assert caught.value.code in {"owner-data-flag-invalid", "owner-question-flag-invalid",
                                 "question-chars-invalid"}  # fmt: skip
    assert ledger.records == [] and client.guard.held_usd() == Decimal("0.01")


class OnceBrokenLedger(spend.MemoryLedger):
    def __init__(self):
        super().__init__()
        self.broken = True

    def record(self, record):
        if self.broken:
            raise OSError("synthetic ledger outage quoting a record")
        super().record(record)


def test_ledger_write_failure_latches_and_no_further_call_is_sent():
    """M5: after a send whose row cannot be written, nothing more goes out until it can be."""
    ledger = OnceBrokenLedger()
    guard = spend.SpendGuard(ledger, now=lambda: NOW)
    transport = FakeTransport(chat_reply(), chat_reply(), embed_reply())
    client = ModelClient(ApiKey(CANARY), price_table(), guard, transport=transport,
                         clock=lambda: 0.0, sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        summary(client, feature="chat_answer", question_chars=20)
    assert caught.value.code == "ledger-write-failed" and len(transport.requests) == 1
    assert guard.ledger_latched and guard.held_usd() > 0
    # Every feature is refused before sending, including the job's.
    for call in (
        lambda: summary(client),
        lambda: summary(client, feature="chat_expand", question_chars=20),
        lambda: client.embed_passages(["one"], model=EMBED),
    ):
        with pytest.raises(ModelClientError) as caught:
            call()
        assert (caught.value.code, caught.value.requests) == ("ledger-unavailable", 0)
        assert caught.value.cost_usd == 0 and "outage" not in repr(caught.value)
    assert len(transport.requests) == 1 and ledger.records == []
    # The ledger recovers: the held row is written first, then the next call is sent.
    ledger.broken = False
    summary(client, feature="chat_expand", question_chars=20)
    assert [r.feature for r in ledger.records] == ["chat_answer", "chat_expand"]
    assert not guard.ledger_latched and guard.held_usd() == 0
    assert len(transport.requests) == 2


def test_turn_hold_covers_the_steps_sent_through_the_client():
    """The turn holds all that is left today; the steps draw on it instead of being refused."""
    transport = FakeTransport(chat_reply(), chat_reply())
    records = [spend.ModelRequestRecord(
        at=NOW, feature="chat_answer", model=ANSWER, outcome="ok", includes_owner_question=True,
        question_chars=10, cost_usd=Decimal("2.998"),
    )]  # fmt: skip
    client, ledger, _ = client_for(transport, records=records)  # 0.002 left today
    with client.guard.turn(Decimal("0.002")):
        summary(client, feature="chat_expand", question_chars=20)
        summary(client, feature="chat_rerank", question_chars=20)
        # Outside this turn (another request's thread) nothing is left today.
        refused = []

        def other_request():
            try:
                client.guard.reserve("expand", Decimal("0.002"))
            except spend.CapReached as reached:
                refused.append(reached.code)

        worker = threading.Thread(target=other_request)
        worker.start()
        worker.join()
        assert refused == ["questions-daily-cap"]
    assert [r.feature for r in ledger.records[1:]] == ["chat_expand", "chat_rerank"]
    assert client.guard.held_usd() == 0 and len(transport.requests) == 2


# ---------------------------------------------------------------------- ASKME-03 (M1, M4, C3, C11, L5)

ANSWER_PRICE = {"prompt": "0.000002", "completion": "0.00001"}


def askme_lists(*endpoints):
    """Synthetic chat lists with the Ask me model on the given (provider, tag) ZDR endpoints."""
    endpoints = endpoints or (
        ("Google", "google-vertex/global"),
        ("Amazon Bedrock", "amazon-bedrock"),
    )
    return {
        "models": {"data": [{"id": ANSWER, "canonical_slug": f"{ANSWER}-20260928",
                             "pricing": ANSWER_PRICE}]},
        "zdr": {"data": [
            {"model_id": ANSWER, "provider_name": name, "tag": tag, "pricing": ANSWER_PRICE,
             "supported_parameters": ["max_tokens", "response_format"],
             "safety_retention": False}
            for name, tag in endpoints
        ]},
    }  # fmt: skip


def askme_table(*endpoints, now=NOW):
    lists = askme_lists(*endpoints)
    return spend.build_price_table(lists["models"], {"data": []}, lists["zdr"], [ANSWER], now=now)


def answer_reply(provider="Google", cost=0.03):
    payload = json.loads(chat_reply().body)
    payload.update(model=f"{ANSWER}-20260928", usage={**payload["usage"], "cost": cost})
    if provider is None:
        del payload["provider"]
    else:
        payload["provider"] = provider
    return ok(payload)


def ask_me(client, **kwargs):
    values = {"feature": "askme_answer", "model": ANSWER, "item_ids": (), "item_count": 8,
              "question_chars": 140, "max_tokens": 3000}  # fmt: skip
    values.update(kwargs)
    return summary(client, **values)


def test_askme_sends_strict_routing_and_records_a_row_without_paper_ids():
    transport = FakeTransport(answer_reply())
    client, ledger, _ = client_for(transport, table=askme_table())
    result = ask_me(client, owner_item_count=5)
    (body,) = transport.bodies()
    assert body["provider"] == {
        "data_collection": "deny", "zdr": True, "require_parameters": True,
        "only": ["amazon-bedrock", "google-vertex"], "allow_fallbacks": False,
    }  # fmt: skip
    assert "order" not in body["provider"] and "models" not in body
    assert (result.provider, result.providers, result.attempts) == ("Google", ("Google",), 1)
    (row,) = ledger.records
    assert (row.feature, row.includes_owner_question, row.question_chars) == (
        "askme_answer", True, 140)  # fmt: skip
    assert (row.item_ids, row.item_count) == ((), 8)
    assert (row.includes_owner_data, row.owner_item_count) == (True, 5)
    assert row.provider == "Google" and row.cost_usd == Decimal("0.03")
    # Own data off: the same routing, no owner flag.
    transport = FakeTransport(answer_reply("Amazon Bedrock"))
    client, ledger, _ = client_for(transport, table=askme_table())
    ask_me(client)
    assert transport.bodies()[0]["provider"]["only"] == ["amazon-bedrock", "google-vertex"]
    assert ledger.records[0].includes_owner_data is False


def test_askme_refuses_paper_ids_or_a_missing_question_length_before_sending():
    transport = FakeTransport()
    client, ledger, _ = client_for(transport, table=askme_table())
    for kwargs, code in (
        ({"item_ids": (ITEM,)}, "item-ids-invalid"),  # M3
        ({"question_chars": None}, "question-chars-invalid"),
        ({"owner_item_count": 0}, "owner-item-count-invalid"),
    ):
        with pytest.raises(ModelClientError) as caught:
            ask_me(client, **kwargs)
        assert caught.value.code == code
    assert transport.requests == [] and ledger.records == [] and client.guard.held_usd() == 0


def test_owner_items_route_strictly_on_any_owner_data_step_and_are_refused_elsewhere():
    transport = FakeTransport(chat_reply())
    client, ledger, _ = client_for(transport)
    summary(client, feature="chat_expand", question_chars=20, owner_item_count=2)
    provider = transport.bodies()[0]["provider"]
    assert provider["only"] == ["google-vertex"] and provider["allow_fallbacks"] is False
    assert ledger.records[0].owner_item_count == 2
    for feature in ("chat_answer", "answer"):
        with pytest.raises(ModelClientError) as caught:
            summary(client, feature=feature, question_chars=20, owner_item_count=1)
        assert caught.value.code == "owner-data-flag-invalid"
    assert len(transport.requests) == 1
    # Without owner items a capped step keeps the plain policy.
    transport.replies.append(chat_reply())
    summary(client, feature="chat_answer", question_chars=20)
    assert transport.bodies()[1]["provider"] == dict(model_client.PROVIDER_POLICY)


@pytest.mark.parametrize(
    ("provider", "outcome"),
    [("DeepInfra", "provider-not-compliant"), (None, "provider-not-compliant")],
)
def test_a_strictly_routed_reply_must_name_an_allowed_provider(provider, outcome):
    transport = FakeTransport(answer_reply(provider))
    client, ledger, _ = client_for(transport, table=askme_table())
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.code == outcome and caught.value.requests == 1
    assert caught.value.providers == (provider,)
    (row,) = ledger.records
    # Billed: the reply's own cost is recorded, and nothing is retried.
    assert row.outcome == outcome and row.cost_usd == Decimal("0.03")
    assert len(transport.requests) == 1


def test_unmappable_endpoint_slugs_are_left_out_and_none_left_means_refuse():
    table = askme_table(("Google", "google-vertex"), ("Odd", "Odd.Provider/x"))
    transport = FakeTransport(answer_reply("Odd"))
    client, ledger, _ = client_for(transport, table=table)
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert transport.bodies()[0]["provider"]["only"] == ["google-vertex"]
    assert caught.value.code == "provider-not-compliant"  # its provider is not allowed either
    transport = FakeTransport()
    client, ledger, _ = client_for(transport, table=askme_table(("Odd", "Odd.Provider")))
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.code == "no-routing-slug"
    assert transport.requests == [] and ledger.records == [] and client.guard.held_usd() == 0
    # The mapping: the base slug of each endpoint tag, and the providers those endpoints name.
    assert model_client.strict_routing(askme_table().models[ANSWER]) == (
        ["amazon-bedrock", "google-vertex"], frozenset({"Google", "Amazon Bedrock"}))  # fmt: skip


@pytest.mark.parametrize(("status", "code"), [(402, "credits-exhausted"), (429, "rate-limited")])
def test_askme_never_retries_402_or_429(status, code):
    transport = FakeTransport(HttpResponse(status, b"{}", {"Retry-After": "1", **JSON}))
    client, ledger, sleeps = client_for(transport, table=askme_table())
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert (caught.value.code, caught.value.requests, caught.value.providers) == (code, 1, (None,))
    assert len(transport.requests) == 1 and sleeps == []
    assert [(r.outcome, r.cost_usd) for r in ledger.records] == [(code, Decimal(0))]


def test_askme_retries_408_and_5xx_up_to_three_attempts():
    transport = FakeTransport(
        HttpResponse(408, b"{}", JSON), HttpResponse(502, b"{}", JSON), answer_reply()
    )
    client, ledger, _ = client_for(transport, table=askme_table())
    result = ask_me(client)
    assert (result.attempts, result.providers) == (3, (None, None, "Google"))
    assert [r.outcome for r in ledger.records] == ["provider-timeout", "provider-error", "ok"]
    transport = FakeTransport(*(HttpResponse(s, b"{}", JSON) for s in (500, 504, 502)))
    client, ledger, _ = client_for(transport, table=askme_table())
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.requests == 3 and len(ledger.records) == 3
    assert model_client.FEATURE_RETRY_STATUSES["askme_answer"] == {408, 500, 502, 504}
    assert model_client.RETRY_STATUSES == {408, 429, 500, 502, 504}  # the others unchanged


def test_askme_ignores_every_cap_but_not_the_ledger_latch():
    spent = [spend.ModelRequestRecord(
        at=NOW, feature="chat_answer", model=ANSWER, outcome="ok", includes_owner_question=True,
        question_chars=10, cost_usd=Decimal("20.00"),
    )]  # fmt: skip
    transport = FakeTransport(answer_reply(), chat_reply())
    client, ledger, _ = client_for(transport, records=spent, table=askme_table())
    ask_me(client)  # every cap is reached, yet Ask me is sent
    with pytest.raises(spend.CapReached):
        summary(client, model=ANSWER)  # the $20 month is spent: a summary is refused
    assert len(transport.requests) == 1
    ledger = OnceBrokenLedger()
    guard = spend.SpendGuard(ledger, now=lambda: NOW)
    transport = FakeTransport(answer_reply())
    client = ModelClient(ApiKey(CANARY), askme_table(), guard, transport=transport,
                         clock=lambda: 0.0, sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.code == "ledger-write-failed" and caught.value.providers == ("Google",)
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert (caught.value.code, caught.value.requests) == ("ledger-unavailable", 0)
    assert len(transport.requests) == 1


def test_askme_needs_a_fresh_price_table_and_refuses_safety_retention_models():
    transport = FakeTransport()
    client, _, _ = client_for(transport, table=askme_table(now=NOW - timedelta(hours=37)))
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.code == "prices-stale"
    lists = askme_lists()
    lists["zdr"]["data"][1]["safety_retention"] = True
    table = spend.build_price_table(lists["models"], {"data": []}, lists["zdr"], [ANSWER], now=NOW)
    client, _, _ = client_for(transport, table=table)
    with pytest.raises(ModelClientError) as caught:
        ask_me(client)
    assert caught.value.code == "safety-retention-endpoint" and transport.requests == []


# ---- key selection (C3, M1)


def write_key(path: Path, text: str = CANARY) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="ascii")
    return path


OTHER_KEY = "sk-or-v1-OTHER0123456789abcdefOTHER0123456789abcdef"


def test_askme_key_file_comes_first_then_the_shared_file(tmp_path):
    askme_file, shared = tmp_path / "askme" / "key", tmp_path / "ask" / "key"
    write_key(shared, OTHER_KEY)
    chosen = model_client.select_askme_key(askme_file, shared, container_mode=True)
    assert chosen.source == "shared" and chosen.reason is None
    assert chosen.key.same_as(ApiKey(OTHER_KEY))
    write_key(askme_file)
    chosen = model_client.select_askme_key(askme_file, shared, container_mode=True)
    assert chosen.source == "askme" and chosen.key.same_as(ApiKey(CANARY))
    assert CANARY not in repr(chosen) and OTHER_KEY not in repr(chosen)
    assert model_client.select_askme_key(None, shared, container_mode=True).source == "shared"


@pytest.mark.parametrize("damage", ["empty", "malformed", "too_long", "directory", "not_utf8"])
def test_a_present_but_unreadable_key_file_refuses_and_never_falls_back(tmp_path, damage):
    askme_file, shared = tmp_path / "askme" / "key", write_key(tmp_path / "ask" / "key")
    askme_file.parent.mkdir(parents=True)
    if damage == "empty":
        askme_file.write_bytes(b"")
    elif damage == "malformed":
        askme_file.write_text("not a key", encoding="ascii")
    elif damage == "too_long":
        askme_file.write_bytes(b"k" * (model_client.MAX_KEY_FILE_BYTES + 1))
    elif damage == "directory":
        askme_file.mkdir()
    else:
        askme_file.write_bytes(b"\xff\xfe" + b"\x00k" * 20)
    called = []
    chosen = model_client.select_askme_key(
        askme_file, shared, container_mode=False, fallback=lambda: called.append(1)
    )
    assert (chosen.key, chosen.source, chosen.reason) == (None, "askme", "key-unreadable")
    assert called == []
    # The same rule for the shared file when it is the one present.
    chosen = model_client.select_askme_key(tmp_path / "none", askme_file, container_mode=True)
    assert (chosen.key, chosen.source, chosen.reason) == (None, "shared", "key-unreadable")


def test_no_environment_fallback_in_container_mode(tmp_path):
    called = []

    def fallback():
        called.append(1)
        return ApiKey(OTHER_KEY)

    missing = (tmp_path / "a", tmp_path / "b")
    chosen = model_client.select_askme_key(*missing, container_mode=True, fallback=fallback)
    assert (chosen.key, chosen.source, chosen.reason) == (None, "none", "key-missing")
    assert called == []
    chosen = model_client.select_askme_key(*missing, container_mode=False, fallback=fallback)
    assert chosen.source == "fallback" and chosen.key.same_as(ApiKey(OTHER_KEY))
    chosen = model_client.select_askme_key(*missing, container_mode=False, fallback=lambda: None)
    assert (chosen.source, chosen.reason) == ("none", "key-missing")

    def broken():
        raise OSError(f"cannot read {CANARY}")

    chosen = model_client.select_askme_key(*missing, container_mode=False, fallback=broken)
    assert (chosen.key, chosen.source, chosen.reason) == (None, "fallback", "key-unreadable")
    assert CANARY not in repr(chosen)
    chosen = model_client.select_askme_key(*missing, container_mode=False, fallback=lambda: CANARY)
    assert chosen.reason == "key-unreadable"  # a bare string is not an ApiKey


# ---- key status (L5, M1)


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


def key_reply(**data):
    return ok({"data": {"label": "sk-or-v1-CAN...def", "usage": 1.5, **data}})


def test_key_status_is_cached_for_five_minutes_and_null_limit_is_no_limit(tmp_path):
    clock = Clock()
    transport = FakeTransport(key_reply(limit=None, limit_remaining=None),
                              key_reply(limit=25, limit_remaining=-1, limit_reset="weekly"))  # fmt: skip
    cache = model_client.KeyStatusCache(transport=transport, clock=clock, sleep=Sleeps(),
                                        now=lambda: NOW)  # fmt: skip
    chosen = model_client.select_askme_key(None, write_key(tmp_path / "key"), container_mode=True)
    first = cache.status(chosen)
    assert first.no_limit and first.state == "no_limit" and first.source == "shared"
    assert first.as_dict() == {
        "source": "shared", "state": "no_limit", "no_limit": True, "limit_usd": None,
        "limit_remaining_usd": None, "limit_reset": None, "code": None,
        "checked_at": NOW.isoformat(),
    }  # fmt: skip
    clock.value += 299
    assert cache.status(chosen) is first and len(transport.requests) == 1
    assert transport.requests[0].path == model_client.KEY_PATH
    assert transport.requests[0].headers["Authorization"] == f"Bearer {CANARY}"
    clock.value += 1
    second = cache.status(chosen)
    assert (second.state, second.limit_usd, second.limit_remaining_usd, second.limit_reset) == (
        "limited", "25.00", "0.00", "weekly")  # fmt: skip
    assert "sk-or" not in json.dumps(second.as_dict())  # no label, prefix or key


def test_key_status_rechecks_a_changed_key_and_after_invalidate(tmp_path):
    transport = FakeTransport(*(key_reply(limit=10, limit_remaining=4) for _ in range(3)))
    cache = model_client.KeyStatusCache(transport=transport, clock=Clock(), now=lambda: NOW)
    path = write_key(tmp_path / "key")
    cache.status(model_client.select_askme_key(None, path, container_mode=True))
    cache.status(model_client.select_askme_key(None, path, container_mode=True))
    assert len(transport.requests) == 1
    write_key(path, OTHER_KEY)
    cache.status(model_client.select_askme_key(None, path, container_mode=True))
    assert transport.requests[1].headers["Authorization"] == f"Bearer {OTHER_KEY}"
    cache.invalidate("shared")
    cache.status(model_client.select_askme_key(None, path, container_mode=True))
    assert len(transport.requests) == 3


def test_key_status_prefers_the_effective_budget_and_caches_failures(tmp_path):
    budget = {"limit_usd": 50, "remaining_usd": 17.5, "reset_interval": "monthly"}
    transport = FakeTransport(key_reply(limit=None, effective_budget=budget),
                              HttpResponse(401, b"{}", JSON))  # fmt: skip
    clock = Clock()
    cache = model_client.KeyStatusCache(transport=transport, clock=clock, now=lambda: NOW)
    chosen = model_client.select_askme_key(write_key(tmp_path / "key"), None, container_mode=True)
    status = cache.status(chosen)
    assert (status.state, status.limit_usd, status.limit_remaining_usd, status.limit_reset) == (
        "limited", "50.00", "17.50", "monthly")  # fmt: skip
    clock.value += 300
    failed = cache.status(chosen)
    assert (failed.state, failed.code, failed.no_limit) == ("unverified", "key-rejected", False)
    assert cache.status(chosen) is failed and len(transport.requests) == 2


@pytest.mark.parametrize(
    "data",
    [{"limit": "20"}, {"limit": 10**12}, {"limit": float("inf")}, {"effective_budget": [1]},
     {"limit": 5, "limit_remaining": True}],
)  # fmt: skip
def test_key_limits_refuse_values_that_are_not_finite_amounts(data):
    client = ModelClient(ApiKey(CANARY), transport=FakeTransport(key_reply(**data)),
                         clock=lambda: 0.0)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        client.key_limit()
    assert caught.value.code == "invalid-response"


def test_key_status_without_a_usable_key_sends_nothing(tmp_path):
    transport = FakeTransport()
    cache = model_client.KeyStatusCache(transport=transport, now=lambda: NOW)
    bad = tmp_path / "bad"
    bad.write_text("x", encoding="ascii")
    unreadable = cache.status(model_client.select_askme_key(bad, None, container_mode=True))
    missing = cache.status(model_client.select_askme_key(None, None, container_mode=True))
    assert (unreadable.state, unreadable.code) == ("unreadable", "key-unreadable")
    assert (missing.state, missing.source) == ("missing", "none")
    assert transport.requests == []


# ---- the dashboard's own price table (C11, M4)


def test_dashboard_prices_fetch_the_lists_once_and_never_read_a_file(tmp_path, monkeypatch):
    # A tampered price file sits where the worker would write one; it must never be read.
    tampered = spend.PriceTable(NOW, {}).to_json()
    (tmp_path / "model-prices.json").write_text(json.dumps(tampered), encoding="utf-8")

    def refuse(*args, **kwargs):
        raise AssertionError("the dashboard must not read a price file")

    monkeypatch.setattr(spend.PriceTable, "load", classmethod(refuse))
    lists = askme_lists()
    transport = FakeTransport(ok(lists["models"]), ok(lists["zdr"]))
    now = [NOW]
    prices = model_client.DashboardPrices([ANSWER], transport=transport, clock=Clock(),
                                          sleep=Sleeps(), now=lambda: now[0])  # fmt: skip
    table = prices.table()
    assert [r.path for r in transport.requests] == [model_client.MODELS_PATH, model_client.ZDR_PATH]
    assert all("Authorization" not in r.headers for r in transport.requests)
    assert table.models[ANSWER].providers == ("Amazon Bedrock", "Google")
    now[0] = NOW + timedelta(hours=23)
    assert prices.table() is table and len(transport.requests) == 2
    # The table prices a strictly routed call.
    reply = FakeTransport(answer_reply())
    client, _, _ = client_for(reply, table=table, now=now[0])
    ask_me(client)
    assert reply.bodies()[0]["provider"]["only"] == ["amazon-bedrock", "google-vertex"]


def test_dashboard_prices_refresh_daily_and_a_failed_refresh_keeps_the_old_table():
    lists = askme_lists()
    clock = Clock()
    transport = FakeTransport(ok(lists["models"]), ok(lists["zdr"]),
                              HttpResponse(404, b"{}", JSON),
                              ok(lists["models"]), ok(lists["zdr"]))  # fmt: skip
    now = [NOW]
    prices = model_client.DashboardPrices([ANSWER], transport=transport, clock=clock,
                                          sleep=Sleeps(), now=lambda: now[0])  # fmt: skip
    first = prices.table()
    now[0] = NOW + timedelta(hours=24)
    assert prices.table() is first  # the refresh failed (404): the old table stays
    assert len(transport.requests) == 3
    assert prices.table() is first and len(transport.requests) == 3  # no retry for 5 minutes
    clock.value += model_client.LISTS_RETRY_SECONDS
    second = prices.table()
    assert second is not first and second.fetched_at == now[0]
    # Once 36 hours old, the kept table refuses calls.
    assert not first.fresh(NOW + timedelta(hours=37))


def test_dashboard_prices_without_any_table_raise_and_invalidate_forces_a_refresh():
    transport = FakeTransport(HttpResponse(404, b"{}", JSON))
    prices = model_client.DashboardPrices([ANSWER], transport=transport, clock=Clock(),
                                          sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    with pytest.raises(ModelClientError) as caught:
        prices.table()
    assert caught.value.code == "model-unavailable"
    with pytest.raises(ModelClientError) as caught:
        prices.table()  # within the retry pause: nothing sent
    assert caught.value.code == "prices-unavailable" and len(transport.requests) == 1
    lists = askme_lists()
    transport.replies += [ok(lists["models"]), ok(lists["zdr"]), ok(lists["models"]),
                          ok(lists["zdr"])]  # fmt: skip
    prices.invalidate()
    table = prices.table()
    prices.invalidate()  # a key change
    assert prices.table() is not table and len(transport.requests) == 5
    with pytest.raises(ModelClientError):
        model_client.DashboardPrices(["not a model id"])


# ---- CONT-08b: the real transport through the egress proxy, and the dashboard's price file


class ProxyConnection:
    """A fake `http.client.HTTPSConnection` answering the keyless lists by path."""

    made: ClassVar[list] = []
    answers: ClassVar[dict] = {}

    def __init__(self, host, port, *, timeout, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.tunnel = None
        self.connected = False
        self.sent = []
        self.sock = type("Sock", (), {"settimeout": lambda self, value: None})()
        ProxyConnection.made.append(self)

    def set_tunnel(self, host, port=None, headers=None):
        self.tunnel = (host, port)

    def connect(self):
        self.connected = True

    def request(self, method, path, body=None, headers=None):
        self.sent.append((method, path, dict(headers or {})))

    def getresponse(self):
        import io

        payload = json.dumps(ProxyConnection.answers.get(self.sent[-1][1], {})).encode()
        stream = io.BytesIO(payload)
        response = type("Response", (), {})()
        response.status = 200
        response.read1 = stream.read
        response.getheader = lambda name: {"Content-Type": "application/json"}.get(name)
        return response

    def close(self):
        pass


@pytest.fixture
def proxied(monkeypatch):
    import socket

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a socket")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(model_client.http.client, "HTTPSConnection", ProxyConnection)
    monkeypatch.delenv(model_client.OFFLINE_VARIABLE, raising=False)
    ProxyConnection.made = []
    ProxyConnection.answers = {}

    def setup(**environ):
        for name in ("PHI_RUNTIME", "HTTPS_PROXY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in environ.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # this test body only

    return setup


DASHBOARD_PROXY = {"PHI_RUNTIME": "container", "HTTPS_PROXY": "http://egress-proxy:3129"}


def test_real_transport_tunnels_through_the_proxy_in_container_mode(proxied):
    import time

    proxied(**DASHBOARD_PROXY)
    ProxyConnection.answers = {model_client.MODELS_PATH: {"data": []}}
    request = HttpRequest("GET", model_client.MODELS_PATH, {"Accept": "application/json"}, None,
                          time.monotonic() + 30)  # fmt: skip
    response = model_client.https_transport(request)
    conn = ProxyConnection.made[0]
    assert (conn.host, conn.port, conn.tunnel) == ("egress-proxy", 3129, ("openrouter.ai", 443))
    assert conn.connected and conn.sent[0][:2] == ("GET", model_client.MODELS_PATH)
    assert conn.context.verify_mode is model_client.ssl.CERT_REQUIRED
    assert conn.context.minimum_version >= model_client.ssl.TLSVersion.TLSv1_2
    assert response.status == 200 and json.loads(response.body) == {"data": []}


def test_real_transport_on_the_host_connects_directly(proxied):
    import time

    proxied(HTTPS_PROXY="http://egress-proxy:3129")  # not container mode: ignored
    request = HttpRequest("GET", model_client.ZDR_PATH, {}, None, time.monotonic() + 30)
    model_client.https_transport(request)
    conn = ProxyConnection.made[0]
    assert (conn.host, conn.port, conn.tunnel) == ("openrouter.ai", 443, None)


def test_the_route_allowlist_and_the_proxy_setting_are_checked_before_connecting(proxied):
    import time

    proxied(**DASHBOARD_PROXY)
    request = HttpRequest("GET", model_client.MODELS_PATH, {}, None, time.monotonic() + 30)
    request.path = "/api/v1/other"
    with pytest.raises(ModelClientError) as caught:
        model_client.https_transport(request)
    assert caught.value.code == "route-not-allowed" and ProxyConnection.made == []
    request.path = model_client.MODELS_PATH
    request.host = "evil.example"
    with pytest.raises(ModelClientError) as caught:
        model_client.https_transport(request)
    assert caught.value.code == "route-not-allowed" and ProxyConnection.made == []
    for value, code in ((None, "proxy-missing"), ("http://u:p@egress-proxy:3129", "proxy-invalid")):
        proxied(PHI_RUNTIME="container", **({} if value is None else {"HTTPS_PROXY": value}))
        with pytest.raises(ModelClientError) as caught:
            ModelClient(None).fetch_chat_lists()  # the client's default, real transport
        assert caught.value.code == code and ProxyConnection.made == []


def test_a_refused_proxy_releases_the_reservation_and_records_nothing(proxied):
    proxied(PHI_RUNTIME="container")  # no HTTPS_PROXY
    client, ledger, _ = client_for(None)  # the default, real transport
    for _attempt in range(2):  # released, not held: the second call is refused the same way
        with pytest.raises(ModelClientError) as caught:
            summary(client)
        assert caught.value.code == "proxy-missing" and ProxyConnection.made == []
        assert ledger.records == [] and caught.value.cost_usd == 0


def test_dashboard_price_models_leave_out_the_hosted_embedding():
    models = dict(spend.DEFAULT_MODELS)
    wanted = model_client.dashboard_price_models(models)
    assert spend.DEFAULT_MODELS["embed_bulk"] not in wanted
    assert spend.DEFAULT_MODELS["askme_answer"] in wanted
    assert wanted == tuple(sorted(set(wanted)))


def test_refresh_price_file_writes_the_dashboards_own_table(tmp_path):
    path = tmp_path / "config-ui" / "ai" / "dashboard-model-prices.json"
    lists = askme_lists()
    transport = FakeTransport(ok(lists["models"]), ok(lists["zdr"]))
    now = [NOW]
    assert model_client.price_file_due(path, now=lambda: now[0])
    table = model_client.refresh_price_file(path, [ANSWER], transport=transport,
                                            clock=Clock(), sleep=Sleeps(),
                                            now=lambda: now[0])  # fmt: skip
    assert [r.path for r in transport.requests] == [model_client.MODELS_PATH, model_client.ZDR_PATH]
    assert all("Authorization" not in r.headers for r in transport.requests)  # keyless
    stored = spend.PriceTable.load(path)
    assert stored == table and stored.fetched_at == NOW
    assert stored.models[ANSWER].providers == ("Amazon Bedrock", "Google")
    assert stored.require(ANSWER, NOW).model == ANSWER
    assert not model_client.price_file_due(path, now=lambda: now[0] + timedelta(hours=23))
    assert model_client.price_file_due(path, now=lambda: now[0] + timedelta(hours=24))
    assert model_client.price_file_due(path, now=lambda: now[0] - timedelta(minutes=1))
    path.write_text("{not json", "utf-8")
    assert model_client.price_file_due(path, now=lambda: now[0])


def test_a_failed_price_refresh_leaves_the_file_as_it_was(tmp_path):
    path = tmp_path / "dashboard-model-prices.json"
    lists = askme_lists()
    model_client.refresh_price_file(
        path, [ANSWER], transport=FakeTransport(ok(lists["models"]), ok(lists["zdr"])),
        clock=Clock(), sleep=Sleeps(), now=lambda: NOW,
    )  # fmt: skip
    before = path.read_bytes()
    down = FakeTransport(HttpResponse(404, b"{}", JSON))
    with pytest.raises(ModelClientError) as caught:
        model_client.refresh_price_file(path, [ANSWER], transport=down, clock=Clock(),
                                        sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    assert caught.value.code == "model-unavailable" and path.read_bytes() == before
    broken = FakeTransport(ok({"no": "data"}), ok(lists["zdr"]))
    with pytest.raises(ModelClientError) as caught:
        model_client.refresh_price_file(path, [ANSWER], transport=broken, clock=Clock(),
                                        sleep=Sleeps(), now=lambda: NOW)  # fmt: skip
    assert caught.value.code == "list-invalid" and path.read_bytes() == before
    for wanted in ([], ["not a model id"]):
        with pytest.raises(ModelClientError) as caught:
            model_client.refresh_price_file(path, wanted, transport=down)
        assert caught.value.code == "model-invalid"
    assert len(down.requests) == 1  # nothing more was sent


def test_refresh_price_file_in_container_mode_goes_through_the_dashboard_proxy(proxied, tmp_path):
    proxied(**DASHBOARD_PROXY)
    lists = askme_lists()
    ProxyConnection.answers = {model_client.MODELS_PATH: lists["models"],
                               model_client.ZDR_PATH: lists["zdr"]}  # fmt: skip
    path = tmp_path / "config-ui" / "ai" / "dashboard-model-prices.json"
    model_client.refresh_price_file(path, [ANSWER], now=lambda: NOW)  # default transport
    assert [(c.host, c.port, c.tunnel) for c in ProxyConnection.made] == [
        ("egress-proxy", 3129, ("openrouter.ai", 443))] * 2  # fmt: skip
    assert [c.sent[0][1] for c in ProxyConnection.made] == [model_client.MODELS_PATH,
                                                             model_client.ZDR_PATH]  # fmt: skip
    assert all("Authorization" not in c.sent[0][2] for c in ProxyConnection.made)
    assert spend.PriceTable.load(path).models[ANSWER].compliant
