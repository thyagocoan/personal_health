"""Configuration, request shape and failure handling of the transcription client.

Every test uses a temporary configuration file and a fake transport; nothing here opens a
connection.
"""

import contextlib
import http.client
import json
import os
import ssl
from base64 import b64decode

import pytest

from api import ocr_agreement, openrouter_client
from api.clinical_exams import PageImage
from api.openrouter_client import (
    FLAG_UNUSABLE,
    ProviderFailure,
    Response,
    config_status,
    parse_env,
    parse_rows,
)

KEY = "sk-or-v1-" + "synthetic0" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic page"
PAGES = [PageImage(1, "image/png", PNG), PageImage(2, "image/jpeg", b"\xff\xd8\xff synthetic")]
ROW = {
    "page": 1,
    "test_name_as_printed": "Ferritina",
    "value_as_printed": "80",
    "unit_as_printed": "ng/mL",
    "reference_range_as_printed": "30 a 400",
    "flag_as_printed": None,
    "collection_date_as_printed": None,
}
# The prompt line signed off by health-safety review HS-BATCH-3 (replacing OCR-AGREE-03 B9),
# verbatim.
FLAG_PROMPT_LINE = (
    "- flag_as_printed: a high, low or abnormal marker printed beside that result or in its "
    "flag column (for example H, L, A, *, ↑ or ↓), copied exactly; null when no such marker is "
    "printed. Do not work out a flag from the value and the range."
)


@pytest.fixture(autouse=True)
def no_network_and_no_real_configuration(tmp_path, monkeypatch):
    def refuse(*arguments, **options):
        raise AssertionError("A test tried to open a network connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", tmp_path / "unset" / ".env")
    monkeypatch.delenv(openrouter_client.KEY_VARIABLE, raising=False)
    monkeypatch.delenv(openrouter_client.MODEL_VARIABLE, raising=False)


def completion(rows=(ROW,), *, content=None, model=None, status=200, usage=None, **choice):
    text = json.dumps({"rows": list(rows)}) if content is None else content
    body = {"choices": [{"finish_reason": "stop", "message": {"content": text}, **choice}]}
    if model:
        body["model"] = model
    if usage is not None:
        body["usage"] = usage
    return Response(status, json.dumps(body).encode())


class Provider:
    """A fake transport that answers from a list and records what it was sent."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def transcribe(provider, *, seconds=120.0, model=openrouter_client.DEFAULT_MODEL):
    clock = iter(range(10_000))
    pauses = []
    result = openrouter_client.transcribe(
        openrouter_client.Config(KEY, model),
        PAGES,
        deadline=seconds,
        transport=provider,
        clock=lambda: next(clock),
        pause=pauses.append,
    )
    return result, pauses


def failure(provider, **options):
    with pytest.raises(ProviderFailure) as raised:
        transcribe(provider, **options)
    assert KEY not in str(raised.value) + repr(raised.value)
    # No earlier exception, whose text might quote the request, is attached to the failure.
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None or raised.value.__suppress_context__
    assert KEY not in repr(raised.value.__context__)
    return raised.value.reason, raised.value.requests


def test_env_parser_reads_only_the_two_variables():
    values = parse_env(
        "# OPENROUTER_API_KEY=commented-out\n"
        "OTHER_SECRET=synthetic-other\n"
        "OPENROUTER_API_KEY=first-value\n"
        "\n"
        "  export OPENROUTER_API_KEY = 'quoted value'  # trailing comment\n"
        'OPENROUTER_MODEL="synthetic/model-1"\n'
        "not a variable line\n"
        "=novalue\n"
    )
    # The last occurrence wins; quotes and surrounding whitespace are removed.
    assert values == {"OPENROUTER_API_KEY": "quoted value", "OPENROUTER_MODEL": "synthetic/model-1"}
    assert parse_env("OPENROUTER_API_KEY=\nOPENROUTER_MODEL=   \n") == {
        "OPENROUTER_API_KEY": "",
        "OPENROUTER_MODEL": "",
    }
    assert parse_env("OPENROUTER_API_KEY=abc # note\r\nOPENROUTER_MODEL=#none\r\n") == {
        "OPENROUTER_API_KEY": "abc",
        "OPENROUTER_MODEL": "",
    }
    # A value that stays open, or has text after its closing quote, is not a value.
    assert parse_env('OPENROUTER_API_KEY=\'open\nOPENROUTER_MODEL="a" b\n') == {
        "OPENROUTER_API_KEY": "",
        "OPENROUTER_MODEL": "",
    }
    assert parse_env("") == {}


def test_configuration_comes_from_the_file_unless_the_process_sets_a_value(tmp_path):
    env_file = tmp_path / ".env"
    assert config_status(env_file, {}) == (None, "key-missing")
    env_file.write_text("OPENROUTER_API_KEY=\nOPENROUTER_MODEL=\n", encoding="utf-8")
    assert config_status(env_file, {}) == (None, "key-missing")

    env_file.write_text(f"# synthetic\nOPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=\n", "utf-8")
    config, problem = config_status(env_file, {})
    assert (config.key, config.model, problem) == (KEY, openrouter_client.DEFAULT_MODEL, None)
    assert openrouter_client.DEFAULT_MODEL == "anthropic/claude-opus-5.5"
    assert KEY not in repr(config) and KEY not in str(config)

    env_file.write_text(
        f'\ufeffOPENROUTER_API_KEY="{KEY}"\nOPENROUTER_MODEL=synthetic/reader-2:beta\n', "utf-8"
    )
    assert config_status(env_file, {})[0].model == "synthetic/reader-2:beta"

    # A process variable that is set and not empty overrides the file; an empty one does not.
    other = "sk-or-v1-" + "processkey" * 4
    overridden = config_status(
        env_file, {"OPENROUTER_API_KEY": other, "OPENROUTER_MODEL": "synthetic/other"}
    )[0]
    assert (overridden.key, overridden.model) == (other, "synthetic/other")
    kept = config_status(env_file, {"OPENROUTER_API_KEY": " ", "OPENROUTER_MODEL": ""})[0]
    assert (kept.key, kept.model) == (KEY, "synthetic/reader-2:beta")
    only_process = config_status(tmp_path / "missing", {"OPENROUTER_API_KEY": other})[0]
    assert (only_process.key, only_process.model) == (other, openrouter_client.DEFAULT_MODEL)
    # Nothing is exported into the process environment.
    assert "OPENROUTER_API_KEY" not in os.environ and "OPENROUTER_MODEL" not in os.environ


@pytest.mark.parametrize(
    ("key", "model", "problem"),
    [
        ("short", "", "key-invalid"),
        ("has a space in the middle of it", "", "key-invalid"),
        ("chave-sintética-" + "a" * 20, "", "key-invalid"),
        ("k" * 513, "", "key-invalid"),
        (KEY, "no-slash", "model-invalid"),
        (KEY, "synthetic/model with space", "model-invalid"),
        (KEY, "https://synthetic.example.invalid/model", "model-invalid"),
    ],
)
def test_values_of_the_wrong_shape_mean_not_configured(tmp_path, key, model, problem):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY='{key}'\nOPENROUTER_MODEL='{model}'\n", "utf-8")
    assert config_status(env_file, {}) == (None, problem)
    assert openrouter_client.read_config(env_file, {}) is None


def test_unreadable_or_oversized_configuration_means_not_configured(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"OPENROUTER_API_KEY=" + KEY.encode() + b"\n\xff\xfe")
    # Changed deliberately (CLIN-FIX-BE L7): a file that is there but cannot be decoded is
    # "key-unreadable", so the owner is not told to add a key that is already written.
    assert config_status(env_file, {}) == (None, "key-unreadable")
    padding = "#" * openrouter_client.MAX_ENV_BYTES
    env_file.write_text(f"OPENROUTER_API_KEY={KEY}\n{padding}\n", "utf-8")
    assert config_status(env_file, {}) == (None, "key-missing")
    assert config_status(tmp_path, {}) == (None, "key-missing")


def test_default_configuration_reads_the_default_file_and_the_process(tmp_path, monkeypatch):
    env_file = tmp_path / "checkout" / ".env"
    env_file.parent.mkdir()
    env_file.write_text(f"OPENROUTER_API_KEY={KEY}\n", "utf-8")
    monkeypatch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
    assert openrouter_client.read_config().key == KEY
    monkeypatch.setenv("OPENROUTER_MODEL", "synthetic/from-process")
    assert openrouter_client.read_config().model == "synthetic/from-process"


def test_request_goes_to_one_host_with_the_no_retention_policy_and_no_identity():
    provider = Provider(completion(model="anthropic/claude-opus-5.5"))
    result, pauses = transcribe(provider)
    assert result.requests == 1 and pauses == [] and len(provider.requests) == 1
    request = provider.requests[0]
    assert (request.host, request.path) == ("openrouter.ai", "/api/v1/chat/completions")
    assert request.headers == {
        "Authorization": f"Bearer {KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "python-http.client",
        "Connection": "close",
    }
    lowered = {name.lower() for name in request.headers}
    assert not lowered & {"http-referer", "referer", "x-title", "x-openrouter-title", "cookie"}
    assert KEY not in repr(request) and KEY.encode() not in request.body
    body = json.loads(request.body)
    assert set(body) == {"model", "messages", "response_format", "provider", "max_tokens"}
    assert body["model"] == "anthropic/claude-opus-5.5"
    # Providers that collect data are excluded, only zero-retention endpoints may serve the
    # request, and no fallback model or provider list widens that.
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    system, user = body["messages"]
    assert system["role"] == "system" and user["role"] == "user"
    prompt = system["content"] + user["content"][0]["text"]
    assert "exactly as printed" in prompt and "rather than guess" in prompt
    assert "Do not interpret" in prompt and "advise" in prompt
    parts = user["content"][1:]
    assert [part["type"] for part in parts] == ["text", "image_url", "text", "image_url"]
    assert [parts[0]["text"], parts[2]["text"]] == ["Page 1", "Page 2"]
    first, second = parts[1]["image_url"]["url"], parts[3]["image_url"]["url"]
    assert first.startswith("data:image/png;base64,") and b64decode(first.split(",")[1]) == PNG
    assert second.startswith("data:image/jpeg;base64,")
    assert result.rows == [
        {
            "page": 1,
            "name": "Ferritina",
            "value": "80",
            "unit": "ng/mL",
            "reference": "30 a 400",
            "flag": None,
            "date": None,
            "section": None,
        }
    ]
    # No usage in the answer: the cost is unknown, not zero.
    assert result.cost is None


def test_each_row_is_asked_for_the_section_it_is_printed_under():
    # Changed deliberately (CROSSCHECK-URINE-2): one more nullable field per row, so a bare
    # "Glucose" under a urine heading is read as the urine test.
    schema = openrouter_client.RESPONSE_SCHEMA["properties"]["rows"]["items"]
    assert schema["properties"]["section_as_printed"] == {"type": ["string", "null"]}
    # Strict mode lists every property as required; absence is written as null.
    assert set(schema["required"]) == set(schema["properties"])
    assert schema["additionalProperties"] is False
    assert "- section_as_printed: the section headings" in openrouter_client.USER_PROMPT
    assert "exactly as printed; null when no heading" in openrouter_client.USER_PROMPT
    body = json.loads(
        openrouter_client.build_request(openrouter_client.Config(KEY, "a/b"), PAGES, 1e12).body
    )
    sent = body["response_format"]["json_schema"]["schema"]["properties"]["rows"]["items"]
    assert "section_as_printed" in sent["required"]
    # The privacy settings are unchanged.
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}

    pages = {1}
    under = {**ROW, "section_as_printed": " URINALYSIS >\tDipstick\x00 "}
    assert parse_rows(json.dumps({"rows": [under]}), pages)[0]["section"] == (
        "URINALYSIS > Dipstick"
    )
    for missing in ("", None):
        row = {**ROW, "section_as_printed": missing}
        assert parse_rows(json.dumps({"rows": [row]}), pages)[0]["section"] is None
    # A model that leaves the field out entirely is still read.
    assert parse_rows(json.dumps({"rows": [ROW]}), pages)[0]["section"] is None
    # Changed deliberately (CROSSCHECK-URINE-3): the section is only a hint, so a section of the
    # wrong type or length is read as no section instead of making the whole reading unusable.
    for wrong in (7, "s" * 301, "s" * 1201, ["URINALYSIS"], {"heading": "URINALYSIS"}):
        rows = parse_rows(json.dumps({"rows": [{**ROW, "section_as_printed": wrong}]}), pages)
        assert rows is not None and rows[0]["section"] is None
        assert (rows[0]["name"], rows[0]["value"]) == ("Ferritina", "80")


def test_an_overlong_section_never_fails_the_reading_and_other_rows_keep_theirs():
    pages = {1}
    deep = " > ".join(["BIOQUÍMICA GERAL E HORMÔNIOS"] * 11) + " > Material: Soro"
    assert len(deep) > 300
    fitting = "URINÁLISE > " + "Sedimentoscopia " * 17
    assert 160 < len(fitting.strip()) <= 300
    rows = parse_rows(
        json.dumps(
            {
                "rows": [
                    {**ROW, "section_as_printed": deep},
                    {**ROW, "test_name_as_printed": "Nitrito", "section_as_printed": fitting},
                ]
            }
        ),
        pages,
    )
    assert [row["section"] for row in rows] == [None, fitting.strip()]
    # The required fields keep their limits: an overlong name still makes the reading unusable.
    long_name = {**ROW, "test_name_as_printed": "n" * 161, "section_as_printed": deep}
    assert parse_rows(json.dumps({"rows": [long_name]}), pages) is None
    # Through the client, the reading with the overlong section completes.
    result, _ = transcribe(Provider(completion([{**ROW, "section_as_printed": deep}])))
    assert result.rows[0]["section"] is None and result.rows[0]["name"] == "Ferritina"


def test_built_in_transport_refuses_any_other_destination():
    request = openrouter_client.build_request(openrouter_client.Config(KEY, "a/b"), PAGES, 1e12)
    for field, value in (("host", "synthetic.example.invalid"), ("path", "/api/v1/other")):
        setattr(request, field, value)
        with pytest.raises(ValueError, match="unexpected destination"):
            openrouter_client._https_transport(request)
        setattr(request, field, getattr(openrouter_client, field.upper()))
    # With the right destination it would connect, which the fixture forbids.
    with pytest.raises(AssertionError, match="network"):
        openrouter_client._https_transport(request)


def test_model_named_by_the_response_is_recorded_when_it_has_a_plain_shape():
    served = "anthropic/claude-opus-5.5-20260921"
    assert transcribe(Provider(completion(model=served)))[0].model == served
    for unusable in (None, "not a model id", "x" * 400):
        result = transcribe(Provider(completion(model=unusable)), model="synthetic/asked")[0]
        assert result.model == "synthetic/asked"


def test_one_more_attempt_after_a_connection_error_rate_limit_or_server_error():
    for first in (
        Response(500, b"synthetic"),
        Response(503, b""),
        Response(429, b"{}"),
        ConnectionResetError("synthetic reset"),
        http.client.RemoteDisconnected("synthetic"),
    ):
        provider = Provider(first, completion())
        result, pauses = transcribe(provider)
        assert result.requests == 2 and len(provider.requests) == 2
        assert pauses == [openrouter_client.RETRY_PAUSE_SECONDS]
        # The retry repeats the same request and nothing else.
        assert provider.requests[0] is provider.requests[1]
    for always in (Response(500, b""), Response(429, b""), OSError("synthetic")):
        provider = Provider(always)
        assert failure(provider) == ("provider-error", 2)
        assert len(provider.requests) == 2


def _with_check(provider, check):
    clock = iter(range(10_000))
    return openrouter_client.transcribe(
        openrouter_client.Config(KEY, openrouter_client.DEFAULT_MODEL),
        PAGES,
        deadline=120.0,
        transport=provider,
        clock=lambda: next(clock),
        pause=lambda seconds: None,
        may_continue=check,
    )


def test_may_continue_is_read_before_the_retry_and_a_stop_ends_the_call():
    """HS-BATCH-3 m2: a stop between the first send and its retry sends nothing more."""

    def broken():
        raise RuntimeError("synthetic unreadable")

    for first in (Response(503, b""), Response(429, b"{}"), OSError("synthetic")):
        for check in (lambda: False, broken, lambda: None):
            provider = Provider(first, completion())
            with pytest.raises(ProviderFailure) as raised:
                _with_check(provider, check)
            assert (raised.value.reason, raised.value.requests) == ("sharing-stopped", 1)
            assert raised.value.reason == openrouter_client.STOPPED
            assert len(provider.requests) == 1
    calls = []
    provider = Provider(Response(503, b""), completion())
    assert _with_check(provider, lambda: calls.append(1) or True).requests == 2
    assert calls == [1]
    # A first send that succeeds, or fails for good, never reads the check.
    for answer in (completion(), Response(401, b"{}")):
        calls.clear()
        with contextlib.suppress(ProviderFailure):
            _with_check(Provider(answer), lambda: calls.append(1) or True)
        assert calls == []


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (Response(400, b'{"error": {"code": 400, "message": "synthetic"}}'), "provider-error"),
        (Response(401, b"{}"), "provider-rejected-key"),
        (Response(402, b"{}"), "provider-error"),
        (Response(403, b"{}"), "provider-error"),
        (Response(404, b'{"error": {"message": "No endpoints found"}}'), "provider-error"),
        (Response(302, b""), "provider-error"),
        (TimeoutError("synthetic"), "provider-timeout"),
    ],
)
def test_client_errors_and_timeouts_are_final(answer, reason):
    provider = Provider(answer)
    assert failure(provider) == (reason, 1)
    assert len(provider.requests) == 1


def test_nothing_is_sent_once_the_budget_is_spent():
    provider = Provider(completion())
    assert failure(provider, seconds=openrouter_client.MINIMUM_ATTEMPT_SECONDS - 1) == (
        "provider-timeout",
        0,
    )
    assert provider.requests == []
    # A slow first failure leaves no time for the second attempt.
    provider = Provider(Response(500, b""))
    assert failure(provider, seconds=openrouter_client.MINIMUM_ATTEMPT_SECONDS + 1.5) == (
        "provider-timeout",
        1,
    )


def test_error_text_from_the_transport_is_never_passed_on():
    def leaky(request):
        raise OSError(f"synthetic failure quoting {request.headers['Authorization']}")

    assert failure(leaky) == ("provider-error", 2)


@pytest.mark.parametrize(
    "answer",
    [
        Response(200, b"not json"),
        Response(200, b"\xff\xfe"),
        Response(200, b"[]"),
        Response(200, b'{"choices": []}'),
        Response(200, b'{"choices": ["synthetic"]}'),
        Response(200, b'{"choices": [{"message": {"content": null}}]}'),
        Response(200, b'{"choices": [{"message": {"content": [{"type": "text"}]}}]}'),
        Response(200, b"[" * 100_000),
        Response(200, b" " * (openrouter_client.MAX_RESPONSE_BYTES + 1)),
        completion(content="I could not read the pages."),
        completion(content='{"rows": "none"}'),
        completion(content='{"result": []}'),
        completion(content='{"rows": [{"page": 1'),
        completion(finish_reason="length"),
        completion(rows=[{**ROW, "page": 3}]),
        completion(rows=[{**ROW, "page": "1"}]),
        completion(rows=[{**ROW, "page": True}]),
        completion(rows=[{**ROW, "value_as_printed": 80}]),
        completion(rows=[{**ROW, "unit_as_printed": None}]),
        completion(rows=[{**ROW, "value_as_printed": "8" * 81}]),
        completion(rows=["Ferritina 80"]),
        completion(rows=[ROW] * (openrouter_client.MAX_ROWS + 1)),
    ],
)
def test_malformed_answers_fail_instead_of_raising(answer):
    assert failure(Provider(answer)) == ("provider-invalid-response", 1)


@pytest.mark.parametrize(
    "answer",
    [
        Response(200, b'{"error": {"code": 502, "message": "synthetic"}}'),
        completion(error={"code": 502, "message": "synthetic"}),
        completion(finish_reason="content_filter"),
        completion(finish_reason="error"),
    ],
)
def test_errors_reported_inside_a_successful_response_are_failures(answer):
    assert failure(Provider(answer)) == ("provider-error", 1)


def test_rows_are_cleaned_and_bounded():
    pages = {1, 2}
    content = json.dumps(
        {
            "rows": [
                {
                    **ROW,
                    "test_name_as_printed": "  Ferri\u200btina\x00\n\tsérica ",
                    "value_as_printed": "8\u202e0",
                    "unit_as_printed": "ng/mL\x1b[0m",
                    "reference_range_as_printed": "",
                    "collection_date_as_printed": " 13/02/2025 ",
                },
                {**ROW, "page": 2, "value_as_printed": "  "},
                {**ROW, "page": 2, "test_name_as_printed": ""},
                {"page": 2, "test_name_as_printed": "TSH", "value_as_printed": "2,5"}
                | {"unit_as_printed": "", "extra": {"ignored": True}},
            ]
        }
    )
    expected = [
        {
            "page": 1,
            "name": "Ferritina sérica",
            "value": "80",
            "unit": "ng/mL[0m",
            "reference": None,
            "flag": None,
            "date": "13/02/2025",
            "section": None,
        },
        {
            "page": 2,
            "name": "TSH",
            "value": "2,5",
            "unit": "",
            "reference": None,
            # The row leaves the flag out: unusable, never read as "no flag printed".
            "flag": FLAG_UNUSABLE,
            "date": None,
            "section": None,
        },
    ]
    assert parse_rows(content, pages) == expected
    # A bare list and a fenced block are read the same way.
    assert parse_rows(json.dumps(json.loads(content)["rows"]), pages) == expected
    assert parse_rows(f"```json\n{content}\n```", pages) == expected
    assert parse_rows('{"rows": []}', pages) == []
    assert parse_rows("", pages) is None and parse_rows("null", pages) is None
    assert parse_rows(json.dumps({"rows": [ROW] * openrouter_client.MAX_ROWS}), pages)
    long_name = {**ROW, "test_name_as_printed": "n" * 161}
    assert parse_rows(json.dumps({"rows": [long_name]}), pages) is None


def test_built_in_transport_verifies_the_certificate_and_bounds_time_and_size(monkeypatch):
    made = []

    class Channel:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, seconds):
            self.timeouts.append(seconds)

    class Reply:
        status = 200

        def __init__(self):
            self.reads = 0

        def read1(self, size):
            self.reads += 1
            return b"x" * size

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            self.host, self.port, self.timeout, self.context = host, port, timeout, context
            self.sock, self.sent, self.closed, self.reply = None, None, False, Reply()
            made.append(self)

        def connect(self):
            self.sock = Channel()

        def request(self, method, path, *, body, headers):
            self.sent = (method, path, body, headers)

        def getresponse(self):
            return self.reply

        def close(self):
            self.closed = True

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    now = [1000.0]
    monkeypatch.setattr(openrouter_client.time, "monotonic", lambda: now[0])
    request = openrouter_client.build_request(openrouter_client.Config(KEY, "a/b"), PAGES, 1060.0)
    response = openrouter_client._https_transport(request)
    (connection,) = made
    assert (connection.host, connection.port) == ("openrouter.ai", 443)
    assert connection.context.verify_mode == ssl.CERT_REQUIRED
    assert connection.context.check_hostname is True
    assert connection.timeout == openrouter_client.CONNECT_SECONDS and connection.closed
    assert connection.sent == ("POST", "/api/v1/chat/completions", request.body, request.headers)
    # Every step after connecting may use what is left of the budget and no more.
    assert set(connection.sock.timeouts) == {60.0}
    # An endless answer is cut off just past the size limit instead of being read to the end.
    assert response.status == 200
    assert openrouter_client.MAX_RESPONSE_BYTES < len(response.body)
    assert len(response.body) <= openrouter_client.MAX_RESPONSE_BYTES + 64 * 1024
    assert connection.reply.reads == openrouter_client.MAX_RESPONSE_BYTES // (64 * 1024) + 1

    # With the budget spent nothing is connected or sent.
    made.clear()
    now[0] = 1060.0
    with pytest.raises(TimeoutError):
        openrouter_client._https_transport(request)
    assert made == []
    # A budget that runs out between two steps stops the exchange there.
    now[0] = 1000.0

    class Slow(Connection):
        def request(self, method, path, *, body, headers):
            super().request(method, path, body=body, headers=headers)
            now[0] = 1061.0

    monkeypatch.setattr(http.client, "HTTPSConnection", Slow)
    with pytest.raises(TimeoutError):
        openrouter_client._https_transport(request)
    assert made[0].closed and made[0].reply.reads == 0


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_a_utf16_configuration_with_a_byte_order_mark_is_read(tmp_path, encoding):
    env_file = tmp_path / ".env"
    text = f"OPENROUTER_API_KEY={KEY}\r\nOPENROUTER_MODEL=synthetic/reader-2\r\n"
    bom = {"utf-16-le": "\ufeff", "utf-16-be": "\ufeff"}.get(encoding, "")
    env_file.write_bytes((bom + text).encode(encoding))
    assert env_file.read_bytes()[:2] in {b"\xff\xfe", b"\xfe\xff"}
    config, problem = config_status(env_file, {})
    assert (config.key, config.model, problem) == (KEY, "synthetic/reader-2", None)


@pytest.mark.parametrize(
    "raw",
    [
        # A UTF-16 byte order mark followed by an odd number of bytes.
        b"\xff\xfe" + "OPENROUTER_API_KEY=x".encode("utf-16-le") + b"\x00",
        # A lone UTF-16 surrogate.
        b"\xff\xfe" + b"\x00\xd8" + "=x".encode("utf-16-le"),
        b"OPENROUTER_API_KEY=\xc3\x28",
    ],
)
def test_an_undecodable_configuration_is_reported_as_unreadable(tmp_path, raw):
    env_file = tmp_path / ".env"
    env_file.write_bytes(raw)
    assert config_status(env_file, {}) == (None, "key-unreadable")
    assert openrouter_client.read_config(env_file, {}) is None
    # A key set for the process still wins over a file that cannot be read.
    config, problem = config_status(env_file, {"OPENROUTER_API_KEY": KEY})
    assert (config.key, problem) == (KEY, None)
    # A UTF-16 file without a byte order mark is not guessed at: it holds no readable line.
    env_file.write_bytes(f"OPENROUTER_API_KEY={KEY}\n".encode("utf-16-le"))
    assert config_status(env_file, {}) == (None, "key-missing")


def test_every_configuration_reason_is_listed():
    assert openrouter_client.CONFIG_REASONS == (
        "key-missing",
        "key-unreadable",
        "key-invalid",
        "model-invalid",
    )


def test_each_row_is_asked_for_the_flag_as_printed_and_nothing_else_changes():
    # OCR-AGREE-05 (OCR_AGREEMENT 5.2): one more nullable, required field and one prompt line.
    assert FLAG_PROMPT_LINE + "\n" in openrouter_client.USER_PROMPT
    schema = openrouter_client.RESPONSE_SCHEMA["properties"]["rows"]["items"]
    assert schema["properties"]["flag_as_printed"] == {"type": ["string", "null"]}
    assert (
        set(schema["required"])
        == set(schema["properties"])
        == {
            "page",
            "test_name_as_printed",
            "value_as_printed",
            "unit_as_printed",
            "reference_range_as_printed",
            "flag_as_printed",
            "collection_date_as_printed",
            "section_as_printed",
        }
    )
    assert schema["additionalProperties"] is False
    body = json.loads(
        openrouter_client.build_request(openrouter_client.Config(KEY, "a/b"), PAGES, 1e12).body
    )
    sent = body["response_format"]["json_schema"]["schema"]
    assert sent == openrouter_client.RESPONSE_SCHEMA
    assert FLAG_PROMPT_LINE in body["messages"][1]["content"][0]["text"]
    # Model, routing and retention settings are unchanged.
    assert set(body) == {"model", "messages", "response_format", "provider", "max_tokens"}
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert body["max_tokens"] == 16000
    assert openrouter_client.DEFAULT_MODEL == "anthropic/claude-opus-5.5"


@pytest.mark.parametrize(
    ("printed", "flag"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("H", "H"),
        ("↑", "↑"),
        (" L\x00 ", "L"),
        ("HHHHHHHH", "HHHHHHHH"),
        # Over the 8-character cap: kept as unusable, never cut short or read as absent.
        ("HHHHHHHHH", FLAG_UNUSABLE),
        ("H" * 33, FLAG_UNUSABLE),
        ("H" * 5000, FLAG_UNUSABLE),
        # Not text: unusable, not absent (security review L1).
        (True, FLAG_UNUSABLE),
        (False, FLAG_UNUSABLE),
        (1, FLAG_UNUSABLE),
        (0, FLAG_UNUSABLE),
        (1.5, FLAG_UNUSABLE),
        (["H"], FLAG_UNUSABLE),
        ({"flag": "H"}, FLAG_UNUSABLE),
    ],
)
def test_the_printed_flag_is_parsed_and_an_unusable_one_never_becomes_absent(printed, flag):
    rows = parse_rows(json.dumps({"rows": [{**ROW, "flag_as_printed": printed}]}), {1})
    # A flag of any shape never fails the reading; the other fields are kept.
    assert rows is not None and len(rows) == 1
    assert (rows[0]["name"], rows[0]["value"], rows[0]["reference"]) == (
        "Ferritina",
        "80",
        "30 a 400",
    )
    assert rows[0]["flag"] == flag
    token = ocr_agreement.flag_token(ocr_agreement.model_reading(rows[0])["flag"])
    if flag is None:
        assert token is None
    elif flag == FLAG_UNUSABLE:
        assert token is ocr_agreement.UNUSABLE
        # Never agrees, not with an absent flag and not with itself.
        assert not ocr_agreement.flags_agree(None, rows[0]["flag"])
        assert not ocr_agreement.flags_agree(rows[0]["flag"], rows[0]["flag"])
    else:
        assert token == flag
        assert ocr_agreement.flags_agree(flag, rows[0]["flag"])


def test_a_left_out_flag_is_unusable_and_the_sentinel_is_never_a_usable_flag():
    without = {name: value for name, value in ROW.items() if name != "flag_as_printed"}
    rows = parse_rows(json.dumps({"rows": [without]}), {1})
    assert rows[0]["flag"] == FLAG_UNUSABLE
    assert len(FLAG_UNUSABLE) > ocr_agreement.MAX_FLAG_CHARS
    assert openrouter_client.MAX_FLAG_CHARS == ocr_agreement.MAX_FLAG_CHARS
    assert ocr_agreement.flag_token(FLAG_UNUSABLE) is ocr_agreement.UNUSABLE
    # Through the client the reading completes, with the flag unusable.
    result, _ = transcribe(Provider(completion([without])))
    assert result.rows[0]["flag"] == FLAG_UNUSABLE and result.rows[0]["value"] == "80"


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        ({"cost": 0.0123, "total_tokens": 900}, 0.0123),
        ({"cost": 0}, 0.0),
        ({"cost": 2}, 2.0),
        (None, None),
        ({}, None),
        ({"cost": None}, None),
        ({"cost": "0.01"}, None),
        ({"cost": True}, None),
        ({"cost": -0.5}, None),
        ({"cost": [0.01]}, None),
        ({"cost": 10**400}, None),
        ("0.01", None),
        ([{"cost": 0.01}], None),
    ],
)
def test_the_cost_of_each_response_is_recorded_or_left_unknown(usage, cost):
    result, _ = transcribe(Provider(completion(usage=usage)))
    assert result.cost == cost and type(result.cost) is type(cost)


@pytest.mark.parametrize("number", [b"NaN", b"Infinity", b"-Infinity", b"1e400"])
def test_a_cost_that_is_not_a_finite_number_is_unknown(number):
    rows = json.dumps(json.dumps({"rows": [ROW]})).encode()
    body = b'{"choices": [{"finish_reason": "stop", "message": {"content": ' + rows + b"}}],"
    body += b' "usage": {"cost": ' + number + b"}}"
    result, _ = transcribe(Provider(Response(200, body)))
    assert result.cost is None and result.rows[0]["name"] == "Ferritina"


def test_the_cost_of_an_unusable_answer_is_kept_on_the_failure():
    spent = {"cost": 0.031}
    reason, requests = failure(Provider(completion(content="not rows", usage=spent)))
    assert (reason, requests) == ("provider-invalid-response", 1)
    with pytest.raises(ProviderFailure) as raised:
        transcribe(Provider(completion(error={"code": 502}, usage=spent)))
    assert (raised.value.reason, raised.value.cost) == ("provider-error", 0.031)
    with pytest.raises(ProviderFailure) as raised:
        transcribe(Provider(completion(finish_reason="length", usage=spent)))
    assert raised.value.cost == 0.031
    # A failure with no usable usage figure, or no 200 at all, has an unknown cost.
    for answer in (completion(content="not rows"), Response(500, b""), Response(401, b"{}")):
        with pytest.raises(ProviderFailure) as raised:
            transcribe(Provider(answer))
        assert raised.value.cost is None
    # After a retry the cost is that of the answer read.
    result, _ = transcribe(Provider(Response(503, b""), completion(usage={"cost": 0.02})))
    assert (result.requests, result.cost) == (2, 0.02)


class _PageWithExtras:
    """A page that also carries text the client must never send."""

    def __init__(self, number, media_type, data, **extras):
        self.number, self.media_type, self.data = number, media_type, data
        for name, value in extras.items():
            setattr(self, name, value)


def test_canary_no_ocr_text_title_or_key_leaves_in_the_body_or_headers():
    # Egress canary (OCR_AGREEMENT 7 and 11.3): only the fixed prompts, page labels and page
    # images are sent; local OCR text and the document title never are, and the key appears
    # only in the Authorization header.
    ocr_canary = "CANARY-OCR-Hemoglobina 13,5 g/dL H"
    title_canary = "CANARY-TITLE-synthetic-report.pdf"
    pages = [
        _PageWithExtras(
            number,
            media_type,
            data,
            text=ocr_canary,
            ocr_text=ocr_canary,
            candidates=[{"value": ocr_canary}],
            title=title_canary,
            name=title_canary,
        )
        for number, media_type, data in ((1, "image/png", PNG), (2, "image/jpeg", b"\xff\xd8"))
    ]
    provider = Provider(completion())
    openrouter_client.transcribe(
        openrouter_client.Config(KEY, openrouter_client.DEFAULT_MODEL),
        pages,
        deadline=120.0,
        transport=provider,
        clock=lambda: 0.0,
        pause=lambda seconds: None,
    )
    (request,) = provider.requests
    body_text = request.body.decode("utf-8")
    decoded = json.dumps(json.loads(request.body), ensure_ascii=False)
    for canary in (ocr_canary, title_canary, "CANARY", KEY):
        assert canary not in body_text and canary not in decoded
        assert canary.encode() not in request.body
    header_text = "\n".join(f"{name}: {value}" for name, value in request.headers.items())
    for canary in (ocr_canary, title_canary, "CANARY"):
        assert canary not in header_text
    assert [name for name, value in request.headers.items() if KEY in value] == ["Authorization"]
    assert set(request.headers) == {
        "Authorization",
        "Content-Type",
        "Accept",
        "User-Agent",
        "Connection",
    }
    lowered = {name.lower() for name in request.headers}
    assert not lowered & {"http-referer", "referer", "x-title", "x-openrouter-title", "cookie"}
    # Every text part is a fixed prompt or a page label; every image is exactly a page's bytes.
    body = json.loads(request.body)
    system, user = body["messages"]
    assert system["content"] == openrouter_client.SYSTEM_PROMPT
    texts = [part["text"] for part in user["content"] if part["type"] == "text"]
    assert texts == [openrouter_client.USER_PROMPT, "Page 1", "Page 2"]
    images = [part["image_url"]["url"] for part in user["content"] if part["type"] == "image_url"]
    assert [b64decode(url.split(",", 1)[1]) for url in images] == [PNG, b"\xff\xd8"]
    assert {part["type"] for part in user["content"]} == {"text", "image_url"}
