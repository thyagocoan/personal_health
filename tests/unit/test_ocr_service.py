"""The `ocr` service and its dashboard client (CONT-11, CONTAINER_PLATFORM.md 8.1).

The client is tested against fake connections and one real loopback server that answers
with canned JSON; the service in-process with FastAPI's test client and fake jobs. The one
real endpoint check needs pdftotext and is skipped without it. Every PDF is synthetic.
"""

import http.client
import importlib.util
import json
import logging
import random
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from api import clinical_exams, ocr_service, ocr_tesseract
from api import pdf_render_poppler as poppler

_PDF = b"%PDF-1.4\n% synthetic fixture\n"
_GENERATOR = Path(__file__).resolve().parents[1] / "fixtures" / "ocr_synthetic" / "generate.py"
_OCR_PAGE = f"{clinical_exams.OCR_LINES_MARKER}\n100 200 400 240\tFerritin"
_URL = "http://ocr:8080"
_RENDER_URL = "http://ocr-render:8080"
_DEFAULT_READINESS = (ocr_service.RENDER_READY_SECONDS, ocr_service.RENDER_POLL_SECONDS)


@pytest.fixture(autouse=True)
def _no_render_service_or_role_from_the_environment(monkeypatch):
    """No test inherits a render URL or a role; the render readiness wait is short here."""
    monkeypatch.delenv(ocr_service.RENDER_URL_VARIABLE, raising=False)
    monkeypatch.delenv(ocr_service.ROLE_VARIABLE, raising=False)
    monkeypatch.setattr(ocr_service, "RENDER_READY_SECONDS", 0.3)
    monkeypatch.setattr(ocr_service, "RENDER_POLL_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def ended(monkeypatch):
    """No render process built here ends the test run: its end is only recorded."""
    calls: list[float] = []
    monkeypatch.setattr(ocr_service, "_end_process", lambda: calls.append(time.monotonic()))
    return calls


# --------------------------------------------------------------------------- client


def test_service_url_must_be_plain_http_to_a_host():
    assert ocr_service.service_url("http://ocr:8080") == "http://ocr:8080"
    assert ocr_service.service_url(" http://ocr:8080/ ") == "http://ocr:8080"
    assert ocr_service.service_url("http://ocr") == "http://ocr"
    for bad in (
        "",
        None,
        "https://ocr:8080",
        "http://user:pass@ocr:8080",
        "http://ocr:8080/v1",
        "http://ocr:8080?x=1",
        "http://ocr:8080#x",
        "http://:8080",
        "http://ocr:99999",
        "file:///etc/passwd",
    ):
        assert ocr_service.service_url(bad) is None, bad


class _Socket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class _Answer:
    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    def read(self, size):
        return self.body[:size]


class _FakeConnections:
    """Stands in for http.client: records each request and returns a canned answer."""

    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def __call__(self, host, port):
        fake = self

        class _Connection:
            sock = _Socket()

            def connect(self):
                answer = fake.answers.get("connect")
                if isinstance(answer, Exception):
                    raise answer

            def request(self, method, target, body=None, headers=None):
                fake.requests.append(
                    {
                        "host": host,
                        "port": port,
                        "method": method,
                        "target": target,
                        "body": body,
                        "headers": headers,
                        "socket": self.sock,
                    }
                )

            def getresponse(self):
                endpoint = fake.requests[-1]["target"].split("?")[0].rsplit("/", 1)[1]
                answer = fake.answers[endpoint]
                if isinstance(answer, list):  # one answer per request; the last one repeats
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer if isinstance(answer, _Answer) else _Answer(answer)

            def close(self):
                if fake.requests:
                    fake.requests[-1]["closed"] = True

        return _Connection()


def _client(monkeypatch, answers, url=_URL):
    # One fake answers for both services; tests of the routing itself set their own URLs.
    for variable in (ocr_service.URL_VARIABLE, ocr_service.RENDER_URL_VARIABLE):
        if url is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, url)
    connections = _FakeConnections(answers)
    monkeypatch.setattr(ocr_service, "_connection", connections)
    return connections


_GOOD = {
    "text": {
        "format": ocr_service.FORMAT,
        "mode": "layout",
        "page_count": 2,
        "text_layer": "present",
        "pages": ["Page 1", "Page 2"],
    },
    "ocr": {
        "format": ocr_service.FORMAT,
        "engine": "tesseract",
        "text": _OCR_PAGE,
        "pages_read": 1,
        "pages_total": 1,
    },
    "render": {"format": ocr_service.FORMAT, "listing": "pages 1\npage 1 png AAAA"},
}


def test_client_sends_the_bytes_from_memory_with_fixed_requests(monkeypatch):
    connections = _client(monkeypatch, _GOOD)
    assert ocr_service.remote_text(_PDF) == ocr_service.TextLayer(["Page 1", "Page 2"], 2)
    assert ocr_service.remote_ocr(_PDF, language="en-US", timeout=12.7) == _OCR_PAGE
    assert ocr_service.remote_render(_PDF, priority="background") == "pages 1\npage 1 png AAAA"
    text, ocr, render = connections.requests
    assert (text["host"], text["port"], text["method"]) == ("ocr", 8080, "POST")
    assert text["target"] == "/v1/text?mode=layout&seconds=10"
    assert text["body"] == _PDF and text["closed"]
    assert text["headers"] == {"Content-Type": "application/pdf", "X-PHI-Priority": "interactive"}
    assert ocr["target"] == "/v1/ocr?language=en-US&seconds=12"
    assert render["target"] == "/v1/render?seconds=45"
    assert render["headers"]["X-PHI-Priority"] == "background"
    # Read timeouts of 8.1, longer when the job itself may take longer.
    assert [request["socket"].timeouts[-1] for request in connections.requests] == [30, 90, 93]
    assert ocr_service.CONNECT_SECONDS == 2


def test_ocr_reading_keeps_the_page_counts_and_checks_them(monkeypatch):
    long = dict(_GOOD["ocr"], pages_total=40)
    _client(monkeypatch, {"ocr": long})
    reading = ocr_service.remote_ocr_reading(_PDF, language="pt-BR")
    assert reading == ocr_tesseract.OcrReading(_OCR_PAGE, 1, 40)
    two = _OCR_PAGE + "\f" + _OCR_PAGE
    for bad in (
        {"pages_read": 2},  # does not match the pages in the text
        {"pages_read": 0},
        {"pages_read": True},
        {"pages_total": 0},
        {"pages_total": "40"},
        {"pages_total": 100_000},
        {"pages_read": 17, "pages_total": 40, "text": "\f".join([_OCR_PAGE] * 17)},
        {"pages_read": None},
    ):
        _client(monkeypatch, {"ocr": dict(_GOOD["ocr"]) | bad})
        assert ocr_service.remote_ocr_reading(_PDF, language="pt-BR") is None, bad
        assert ocr_service.remote_ocr(_PDF, language="pt-BR") is None
    _client(monkeypatch, {"ocr": dict(_GOOD["ocr"], text=two, pages_read=2, pages_total=2)})
    assert ocr_service.remote_ocr(_PDF, language="pt-BR") == two


def test_client_sends_nothing_it_should_not(monkeypatch):
    connections = _client(monkeypatch, _GOOD, url=None)
    assert ocr_service.remote_text(_PDF) is None
    for url in ("https://ocr:8080", "http://ocr:8080/path"):
        _client(monkeypatch, _GOOD, url=url)
        assert ocr_service.remote_ocr(_PDF, language="pt-BR") is None
    connections = _client(monkeypatch, _GOOD)
    assert ocr_service.remote_text(b"synthetic") is None
    assert ocr_service.remote_text(b"%PDF-" + b"0" * clinical_exams.MAX_PDF_BYTES) is None
    assert ocr_service.remote_text(_PDF, mode="html") is None
    assert ocr_service.remote_text(_PDF, priority="urgent") is None
    assert ocr_service.remote_ocr(_PDF, language="deu") is None
    assert ocr_service.remote_ocr(_PDF, language="pt-BR", timeout=0.5) is None
    assert ocr_service.remote_render(_PDF, timeout=float("nan")) is None
    assert connections.requests == []


@pytest.mark.parametrize(
    "answer",
    [
        _GOOD["text"] | {"format": "other"},
        _GOOD["text"] | {"pages": "x"},
        _GOOD["text"] | {"pages": [1]},
        _GOOD["text"] | {"pages": None},
        _GOOD["text"] | {"pages": ["x"] * (clinical_exams.MAX_PAGES + 1)},
        _GOOD["text"] | {"pages": ["x" * (clinical_exams.MAX_TEXT_BYTES + 1)]},
        _GOOD["text"] | {"page_count": "2"},
        _GOOD["text"] | {"page_count": True},
        _GOOD["text"] | {"page_count": -1},
        ["not", "an", "object"],
        _Answer(b"not json"),
        _Answer(b"\xff\xfe"),
        _Answer(_GOOD["text"], status=413),
        _Answer(b" " * (clinical_exams.MAX_TEXT_BYTES * 6 + 70 * 1024)),
        OSError("synthetic network failure"),
        TimeoutError("synthetic read timeout"),
    ],
)
def test_client_rejects_malformed_or_oversized_text_answers(monkeypatch, answer):
    _client(monkeypatch, {"text": answer})
    assert ocr_service.remote_text(_PDF) is None


def test_client_rejects_bad_ocr_and_render_answers(monkeypatch):
    oversized = "x" * (clinical_exams.MAX_TEXT_BYTES + 1)
    for ocr in (_GOOD["ocr"] | {"text": oversized}, {"format": ocr_service.FORMAT}):
        _client(monkeypatch, {"ocr": ocr})
        assert ocr_service.remote_ocr(_PDF, language="pt-BR") is None
    _client(monkeypatch, {"render": _GOOD["render"] | {"listing": 7}})
    assert ocr_service.remote_render(_PDF) is None
    _client(monkeypatch, {"connect": ConnectionRefusedError("synthetic"), **_GOOD})
    assert ocr_service.remote_render(_PDF) is None


def test_only_a_background_caller_hears_that_the_service_is_busy(monkeypatch):
    _client(monkeypatch, {"text": _Answer({"detail": "busy"}, status=503)})
    assert ocr_service.remote_text(_PDF) is None
    with pytest.raises(ocr_service.OcrServiceBusy):
        ocr_service.remote_text(_PDF, priority="background")


def test_a_refused_or_reset_connection_is_retried_once(monkeypatch):
    connections = _client(monkeypatch, dict(_GOOD))
    original = connections.__call__
    failures = [ConnectionRefusedError("worker restarting")]

    def flaky(host, port):
        connection = original(host, port)
        if failures:
            error = failures.pop(0)

            def refuse():
                raise error

            connection.connect = refuse
        return connection

    monkeypatch.setattr(ocr_service, "_connection", flaky)
    assert ocr_service.remote_text(_PDF) == ocr_service.TextLayer(["Page 1", "Page 2"], 2)
    assert len(connections.requests) == 1
    # A reset while the answer is read is retried as well.
    connections.answers["text"] = ConnectionResetError("synthetic reset")
    calls = []

    def reset_once(host, port):
        calls.append(1)
        if len(calls) == 2:
            connections.answers["text"] = _GOOD["text"]
        return original(host, port)

    monkeypatch.setattr(ocr_service, "_connection", reset_once)
    assert ocr_service.remote_text(_PDF) is not None and len(calls) == 2
    # Only once: a second refusal gives no reading, and other errors are not retried.
    failures.extend([ConnectionRefusedError("a"), ConnectionRefusedError("b")])
    monkeypatch.setattr(ocr_service, "_connection", flaky)
    assert ocr_service.remote_text(_PDF) is None and failures == []
    calls.clear()
    connections.answers["text"] = TimeoutError("synthetic timeout")

    def counted(host, port):
        calls.append(1)
        return original(host, port)

    monkeypatch.setattr(ocr_service, "_connection", counted)
    assert ocr_service.remote_text(_PDF) is None and len(calls) == 1


class _Health(BaseHTTPRequestHandler):
    answer: ClassVar[bytes] = b'{"ok": true, "ocr": true, "render": true}'

    def do_GET(self):
        self.send_response(200 if self.path == "/healthz" else 404)
        self.send_header("Content-Length", str(len(_Health.answer)))
        self.end_headers()
        self.wfile.write(_Health.answer)

    def log_message(self, *_):
        return


def test_healthcheck_command_calls_the_bound_address(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv(ocr_service.BIND_VARIABLE, "127.0.0.1")
        monkeypatch.setenv(ocr_service.PORT_VARIABLE, str(server.server_port))
        assert ocr_service.healthcheck() == 0
        _Health.answer = b'{"ok": false}'
        assert ocr_service.healthcheck() == 1
        _Health.answer = b"not json"
        assert ocr_service.healthcheck() == 1
        monkeypatch.setenv(ocr_service.PORT_VARIABLE, "99999")
        assert ocr_service.healthcheck() == 1
    finally:
        server.shutdown()
        server.server_close()
    monkeypatch.setenv(ocr_service.PORT_VARIABLE, str(server.server_port))
    assert ocr_service.healthcheck(timeout=1) == 1


class _Canned(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        _Canned.seen.append(
            (self.path, self.headers.get("X-PHI-Priority"), self.rfile.read(length))
        )
        body = json.dumps(_GOOD["text"]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        return


def test_client_talks_to_a_real_loopback_server_and_ignores_proxy_settings(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Canned)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv(ocr_service.URL_VARIABLE, f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        assert ocr_service.remote_text(_PDF, mode="raw") == ocr_service.TextLayer(
            ["Page 1", "Page 2"], 2
        )
    finally:
        server.shutdown()
        server.server_close()
    assert _Canned.seen == [("/v1/text?mode=raw&seconds=10", "interactive", _PDF)]


# --------------------------------------------------------------------------- reasons (C12)

_TEXT_BODY_CAP = clinical_exams.MAX_TEXT_BYTES * 6 + 64 * 1024
_RENDER_CAP = clinical_exams.RENDER_TOTAL_BYTES * 4 // 3 + 64 * 1024


class _Scripted:
    """A loopback stand-in for the service: each POST is answered by ``answer(endpoint)``.

    ``answer`` gives ``(status, JSON value or bytes)``, ``("raw", bytes)`` written without
    any HTTP framing, or ``("sleep", seconds)`` for no answer at all. With ``gate`` set, every
    request waits for it before answering, so tests can hold calls in flight.
    """

    def __init__(self):
        self.answer = lambda endpoint: (200, _GOOD[endpoint])
        self.gate: threading.Event | None = None
        self.seen: list[tuple[str, str | None]] = []
        script = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                endpoint = self.path.split("?")[0].rsplit("/", 1)[1]
                script.seen.append((endpoint, self.headers.get(ocr_service.PRIORITY_HEADER)))
                if script.gate is not None:
                    script.gate.wait(10)
                kind, value = script.answer(endpoint)
                if kind == "sleep":
                    time.sleep(value)
                    return
                if kind == "raw":
                    self.wfile.write(value)
                    return
                body = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(kind)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # The client hangs up after its byte cap; the server's broken pipe is expected.
        self.server.handle_error = lambda request, address: None
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        if self.gate is not None:
            self.gate.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def scripted(monkeypatch):
    fake = _Scripted()
    monkeypatch.setenv(ocr_service.URL_VARIABLE, fake.url)
    monkeypatch.setenv(ocr_service.RENDER_URL_VARIABLE, fake.url)
    yield fake
    fake.close()


def test_reasons_are_a_closed_set():
    assert ocr_service.REASONS == {
        "ok",
        "unreachable",
        "busy",
        "refused",
        "oversized",
        "malformed",
        "error",
    }


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((200, _GOOD["text"]), "ok"),
        ((503, {"detail": "busy"}), "busy"),
        ((413, {"detail": "too_large"}), "refused"),
        ((415, {"detail": "not_pdf"}), "refused"),
        ((422, {"detail": "seconds"}), "refused"),
        ((403, {"detail": "forbidden"}), "error"),
        ((404, {"detail": "not found"}), "error"),
        ((500, {"detail": "synthetic"}), "error"),
        ((204, b""), "error"),
        (("raw", b"NOT-HTTP synthetic\r\n\r\n"), "error"),
        ((200, b" " * (_TEXT_BODY_CAP + 1)), "oversized"),
        ((200, _GOOD["text"] | {"pages": ["x"] * (clinical_exams.MAX_PAGES + 1)}), "oversized"),
        (
            (200, _GOOD["text"] | {"pages": ["x" * (clinical_exams.MAX_TEXT_BYTES + 1)]}),
            "oversized",
        ),
        ((200, b"not json"), "malformed"),
        ((200, b"\xff\xfe"), "malformed"),
        # Deeper than the JSON decoder's recursion limit: before the fix it raised.
        ((200, b"[" * 100_000), "malformed"),
        ((200, ["not", "an", "object"]), "malformed"),
        ((200, _GOOD["text"] | {"format": "other"}), "malformed"),
        ((200, _GOOD["text"] | {"pages": "x"}), "malformed"),
        ((200, _GOOD["text"] | {"pages": [1]}), "malformed"),
        ((200, _GOOD["text"] | {"page_count": True}), "malformed"),
        ((200, _GOOD["text"] | {"page_count": -1}), "malformed"),
    ],
)
def test_text_result_gives_the_reason_from_a_loopback_server(scripted, answer, reason):
    scripted.answer = lambda endpoint: answer
    value, got = ocr_service.remote_text_result(_PDF)
    assert got == reason
    if reason == "ok":
        assert value == ocr_service.TextLayer(["Page 1", "Page 2"], 2)
    else:
        assert value is None
    # The None-returning form is unchanged.
    assert ocr_service.remote_text(_PDF) == value
    assert len(scripted.seen) == 2  # no retry for any of these


def test_ocr_and_render_results_give_the_reason_from_a_loopback_server(scripted):
    cases = [
        ("ocr", (200, _GOOD["ocr"]), "ok"),
        ("ocr", (200, _GOOD["ocr"] | {"text": "x" * (clinical_exams.MAX_TEXT_BYTES + 1)}), "oversized"),
        ("ocr", (200, _GOOD["ocr"] | {"text": 7}), "malformed"),
        ("ocr", (200, _GOOD["ocr"] | {"pages_read": 2}), "malformed"),
        ("ocr", (200, _GOOD["ocr"] | {"pages_total": "1"}), "malformed"),
        ("ocr", (413, {"error": "pdf_too_large"}), "refused"),
        ("ocr", (503, {"detail": "busy"}), "busy"),
        ("ocr", (500, {"detail": "synthetic"}), "error"),
        ("render", (200, _GOOD["render"]), "ok"),
        ("render", (200, _GOOD["render"] | {"listing": None}), "malformed"),
        ("render", (200, _GOOD["render"] | {"listing": "x" * (_RENDER_CAP + 1)}), "oversized"),
        ("render", (413, {"error": "pdf_too_large"}), "refused"),
    ]  # fmt: skip
    for endpoint, answer, reason in cases:
        scripted.answer = lambda _endpoint, answer=answer: answer
        if endpoint == "ocr":
            text, got = ocr_service.remote_ocr_result(_PDF, language="pt-BR")
            reading, again = ocr_service.remote_ocr_reading_result(_PDF, language="en-US")
            assert again == got
            assert (reading.text if reading else None) == text
            assert ocr_service.remote_ocr(_PDF, language="pt-BR") == text
        else:
            text, got = ocr_service.remote_render_result(_PDF)
            assert ocr_service.remote_render(_PDF) == text
        assert got == reason, (endpoint, answer[0], reason)
        assert (text is not None) == (reason == "ok")


def test_busy_is_a_reason_for_every_priority_and_an_exception_only_in_the_old_form(scripted):
    scripted.answer = lambda endpoint: (503, {"detail": "busy"})
    for priority in ("interactive", "background"):
        assert ocr_service.remote_text_result(_PDF, priority=priority) == (None, "busy")
        assert ocr_service.remote_ocr_result(_PDF, language="pt-BR", priority=priority) == (
            None,
            "busy",
        )
        assert ocr_service.remote_render_result(_PDF, priority=priority) == (None, "busy")
    assert ocr_service.remote_text(_PDF) is None
    for call in (
        lambda: ocr_service.remote_text(_PDF, priority="background"),
        lambda: ocr_service.remote_ocr(_PDF, language="pt-BR", priority="background"),
        lambda: ocr_service.remote_ocr_reading(_PDF, language="pt-BR", priority="background"),
        lambda: ocr_service.remote_render(_PDF, priority="background"),
    ):
        with pytest.raises(ocr_service.OcrServiceBusy):
            call()


def test_a_read_timeout_is_unreachable_and_not_retried(monkeypatch, scripted):
    scripted.answer = lambda endpoint: ("sleep", 1.0)
    monkeypatch.setattr(ocr_service, "_read_seconds", lambda path, seconds: 0.2)
    value, reason = ocr_service.remote_text_result(_PDF, priority="background")
    assert (value, reason) == (None, "unreachable") and ocr_service.stalled(reason)
    assert scripted.seen == [("text", "background")]


def test_a_service_that_hangs_up_twice_after_connecting_has_stalled(scripted):
    # The worker dies mid-request (no answer at all), again on the one retry.
    scripted.answer = lambda endpoint: ("raw", b"")
    value, reason = ocr_service.remote_ocr_result(_PDF, language="pt-BR", priority="background")
    assert (value, reason) == (None, "unreachable") and ocr_service.stalled(reason)
    assert len(scripted.seen) == 2
    # The old form still gives None.
    assert ocr_service.remote_ocr(_PDF, language="pt-BR", priority="background") is None


def test_a_closed_port_or_no_url_is_unreachable(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv(ocr_service.URL_VARIABLE, f"http://127.0.0.1:{port}")
    # Refused twice (or, on Windows, a connect timeout first): either way unreachable, and
    # not stalled: the service is down, which says nothing about the document.
    value, reason = ocr_service.remote_text_result(_PDF, priority="background")
    assert (value, reason) == (None, "unreachable") and not ocr_service.stalled(reason)
    monkeypatch.delenv(ocr_service.URL_VARIABLE)
    value, reason = ocr_service.remote_text_result(_PDF)
    assert (value, reason) == (None, "unreachable") and not ocr_service.stalled(reason)
    assert ocr_service.remote_ocr_result(_PDF, language="pt-BR", priority="background") == (
        None,
        "unreachable",
    )
    # The old form gives None, never OcrServiceBusy, for a service that is not there.
    assert ocr_service.remote_render(_PDF, priority="background") is None
    monkeypatch.setenv(ocr_service.URL_VARIABLE, "https://ocr:8080")
    assert ocr_service.remote_render_result(_PDF) == (None, "unreachable")


@pytest.mark.parametrize(
    ("failures", "reason", "attempts"),
    [
        ([ConnectionRefusedError("a"), ConnectionRefusedError("b")], "unreachable", 2),
        ([ConnectionResetError("a"), BrokenPipeError("b")], "unreachable", 2),
        ([ConnectionRefusedError("worker restarting")], "ok", 2),
        ([TimeoutError("synthetic connect timeout")], "unreachable", 1),
        ([socket.gaierror("synthetic name not found")], "unreachable", 1),
        ([OSError("synthetic no route")], "unreachable", 1),
        ([http.client.BadStatusLine("synthetic")], "error", 1),
        ([ValueError("synthetic")], "error", 1),
    ],
)
def test_connection_failures_map_to_a_reason(monkeypatch, failures, reason, attempts):
    """Failures while connecting: a service that is down is never ``stalled``."""
    connections = _client(monkeypatch, _GOOD)
    original = connections.__call__
    opened = []

    def flaky(host, port):
        opened.append(1)
        connection = original(host, port)
        if failures:
            error = failures.pop(0)

            def fail():
                raise error

            connection.connect = fail
        return connection

    monkeypatch.setattr(ocr_service, "_connection", flaky)
    value, got = ocr_service.remote_text_result(_PDF)
    assert got == reason and len(opened) == attempts
    assert (value is not None) == (reason == "ok")
    assert not ocr_service.stalled(got)


@pytest.mark.parametrize(
    ("failures", "reason", "stalled", "attempts"),
    [
        # Reset after connecting, again on the retry: the worker died with this document.
        ([ConnectionResetError("a"), ConnectionResetError("b")], "unreachable", True, 2),
        ([BrokenPipeError("a"), ConnectionResetError("b")], "unreachable", True, 2),
        ([TimeoutError("synthetic read timeout")], "unreachable", True, 1),
        ([ConnectionAbortedError("synthetic abort")], "unreachable", True, 1),
        # One reset, then the retry answers.
        ([ConnectionResetError("worker restarting")], "ok", False, 2),
        # Reset once connected, then the retry is refused: the service went down.
        ([ConnectionResetError("a"), "refuse"], "unreachable", False, 2),
        ([http.client.IncompleteRead(b"")], "error", False, 1),
    ],
)
def test_failures_after_connecting_are_stalled(monkeypatch, failures, reason, stalled, attempts):
    connections = _client(monkeypatch, _GOOD)
    original = connections.__call__
    opened = []

    def flaky(host, port):
        opened.append(1)
        connection = original(host, port)
        if failures:
            error = failures.pop(0)

            def fail(*args, **kwargs):
                raise ConnectionRefusedError("synthetic") if error == "refuse" else error

            if error == "refuse":
                connection.connect = fail
            else:
                connection.getresponse = fail
        return connection

    monkeypatch.setattr(ocr_service, "_connection", flaky)
    value, got = ocr_service.remote_text_result(_PDF)
    assert got == reason and ocr_service.stalled(got) is stalled and len(opened) == attempts
    assert (value is not None) == (reason == "ok")
    assert ocr_service.stalled("unreachable") is False  # a plain reason string is never stalled


def test_input_the_service_would_refuse_is_refused_without_a_request(monkeypatch):
    connections = _client(monkeypatch, _GOOD)
    too_large = b"%PDF-" + b"0" * clinical_exams.MAX_PDF_BYTES
    for value, reason in (
        ocr_service.remote_text_result(b"synthetic"),
        ocr_service.remote_text_result(too_large),
        ocr_service.remote_text_result(_PDF, mode="html"),
        ocr_service.remote_text_result(_PDF, priority="urgent"),
        ocr_service.remote_ocr_result(_PDF, language="deu"),
        ocr_service.remote_ocr_result(_PDF, language="pt-BR", timeout=0.5),
        ocr_service.remote_ocr_reading_result(b"", language="pt-BR"),
        ocr_service.remote_render_result(_PDF, timeout=float("nan")),
    ):
        assert (value, reason) == (None, "refused")
    # A document the service would refuse is refused even when no service is configured.
    _client(monkeypatch, _GOOD, url=None)
    assert ocr_service.remote_text_result(b"synthetic") == (None, "refused")
    assert connections.requests == []


def test_interactive_calls_in_flight_are_counted_across_threads(scripted):
    scripted.gate = threading.Event()
    calls = [
        lambda: ocr_service.remote_text(_PDF),
        lambda: ocr_service.remote_text_result(_PDF, mode="raw"),
        lambda: ocr_service.remote_ocr(_PDF, language="pt-BR"),
        lambda: ocr_service.remote_ocr_reading(_PDF, language="en-US"),
        lambda: ocr_service.remote_render(_PDF),
        # Background work is not counted.
        lambda: ocr_service.remote_text_result(_PDF, priority="background"),
        lambda: ocr_service.remote_render(_PDF, priority="background"),
    ]
    results: list = [None] * len(calls)

    def run(index, call):
        results[index] = call()

    assert ocr_service.interactive_in_flight() == 0
    threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 10
    while len(scripted.seen) < len(calls) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(scripted.seen) == len(calls)
    assert ocr_service.interactive_in_flight() == 5
    scripted.gate.set()
    for thread in threads:
        thread.join(10)
    assert ocr_service.interactive_in_flight() == 0
    assert all(result is not None for result in results)
    assert results[1][1] == "ok" and results[5][1] == "ok"


def test_the_count_is_exact_under_contention(monkeypatch):
    workers = 48
    barrier = threading.Barrier(workers + 1)
    release = threading.Event()

    def held(*args, **kwargs):
        barrier.wait(10)
        release.wait(10)
        return None, "error"

    monkeypatch.setattr(ocr_service, "_post", held)
    kinds = [
        lambda: ocr_service.remote_text(_PDF),
        lambda: ocr_service.remote_ocr(_PDF, language="pt-BR"),
        lambda: ocr_service.remote_ocr_result(_PDF, language="en-US"),
        lambda: ocr_service.remote_render_result(_PDF),
    ]
    threads = [threading.Thread(target=kinds[n % len(kinds)]) for n in range(workers)]
    for thread in threads:
        thread.start()
    barrier.wait(10)
    # Every worker is inside its call; each counts once, remote_ocr included.
    assert ocr_service.interactive_in_flight() == workers
    release.set()
    for thread in threads:
        thread.join(10)
    assert ocr_service.interactive_in_flight() == 0


def test_a_call_that_raises_still_gives_its_count_back(monkeypatch):
    inside = []

    def explode(*args, **kwargs):
        inside.append(ocr_service.interactive_in_flight())
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(ocr_service, "_post", explode)
    calls = [
        lambda priority: ocr_service.remote_text(_PDF, priority=priority),
        lambda priority: ocr_service.remote_text_result(_PDF, priority=priority),
        lambda priority: ocr_service.remote_ocr(_PDF, language="pt-BR", priority=priority),
        lambda priority: ocr_service.remote_ocr_result(_PDF, language="pt-BR", priority=priority),
        lambda priority: ocr_service.remote_ocr_reading(_PDF, language="pt-BR", priority=priority),
        lambda priority: ocr_service.remote_ocr_reading_result(
            _PDF, language="pt-BR", priority=priority
        ),
        lambda priority: ocr_service.remote_render(_PDF, priority=priority),
        lambda priority: ocr_service.remote_render_result(_PDF, priority=priority),
    ]
    for priority, expected in (("interactive", 1), ("background", 0)):
        inside.clear()
        for call in calls:
            with pytest.raises(RuntimeError):
                call(priority)
            assert ocr_service.interactive_in_flight() == 0
        assert inside == [expected] * len(calls)


# --------------------------------------------------------------------------- admission


def test_interactive_work_goes_first_and_background_work_takes_one_slot():
    scheduler = ocr_service.Scheduler(slots=2)
    assert scheduler.acquire("background", 1)
    # A second background job waits, and gives up when its wait runs out.
    started = time.monotonic()
    assert not scheduler.acquire("background", 0.2)
    assert time.monotonic() - started >= 0.2
    # An interactive job still gets the other slot at once.
    assert scheduler.acquire("interactive", 0.2)
    # With both slots taken, an interactive job waits for one job, not for the queue.
    results = []
    waiter = threading.Thread(target=lambda: results.append(scheduler.acquire("interactive", 5)))
    waiter.start()
    time.sleep(0.1)
    scheduler.release("background")
    waiter.join(5)
    assert results == [True] and scheduler.background == 0 and scheduler.running == 2
    scheduler.release("interactive")
    scheduler.release("interactive")
    assert scheduler.running == 0


def test_background_work_waits_while_an_interactive_request_is_queued():
    scheduler = ocr_service.Scheduler(slots=2)
    assert scheduler.acquire("interactive", 1) and scheduler.acquire("interactive", 1)
    order = []
    background = threading.Thread(
        target=lambda: order.append(("background", scheduler.acquire("background", 5)))
    )
    interactive = threading.Thread(
        target=lambda: order.append(("interactive", scheduler.acquire("interactive", 5)))
    )
    background.start()
    time.sleep(0.05)
    interactive.start()
    time.sleep(0.05)
    scheduler.release("interactive")
    interactive.join(5)
    # The freed slot went to the interactive request although the background one came first.
    assert order == [("interactive", True)]
    scheduler.release("interactive")
    background.join(5)
    assert order[-1] == ("background", True)


def test_background_requests_time_out_after_thirty_seconds():
    assert ocr_service.BACKGROUND_WAIT_SECONDS == 30
    assert ocr_service.MAX_CONCURRENT == 2


def test_peer_rule_admits_only_the_dashboard_and_rechecks_it(monkeypatch):
    answers = [frozenset({"172.30.0.2"}), frozenset({"172.30.0.3"}), frozenset()]
    lookups = []

    def resolve(name):
        lookups.append(name)
        return answers[len(lookups) - 1]

    now = [100.0]
    monkeypatch.setattr(ocr_service, "_resolve", resolve)
    monkeypatch.setattr(ocr_service.time, "monotonic", lambda: now[0])
    rule = ocr_service.PeerRule("dashboard", "172.30.0.0/24", own="172.30.0.5")
    assert rule.allows("172.30.0.2", "/v1/ocr")
    assert not rule.allows("172.30.0.9", "/v1/ocr")
    assert rule.allows("127.0.0.1", "/healthz") and not rule.allows("127.0.0.1", "/v1/ocr")
    # The service's own bound address may ask for /healthz, and nothing else.
    assert rule.allows("172.30.0.5", "/healthz") and not rule.allows("172.30.0.5", "/v1/ocr")
    assert not rule.allows(None, "/healthz")
    now[0] += 59
    assert rule.allows("172.30.0.2", "/v1/text") and lookups == ["dashboard"]
    now[0] += 1
    # Re-resolved after 60 s: the dashboard moved, the old address is refused.
    assert not rule.allows("172.30.0.2", "/v1/text") and rule.allows("172.30.0.3", "/v1/text")
    now[0] += 60
    # A failed lookup admits nobody until the next check.
    assert not rule.allows("172.30.0.3", "/v1/text")


@pytest.mark.parametrize(
    ("answers", "network"),
    [
        (frozenset({"172.30.0.2", "172.30.0.3"}), "172.30.0.0/24"),  # several addresses
        (frozenset({"172.31.0.2"}), "172.30.0.0/24"),  # outside ocr-net
        (frozenset({"172.30.0.2"}), None),  # no subnet configured
        (frozenset({"172.30.0.2"}), "not-a-subnet"),
        (frozenset({"dashboard"}), "172.30.0.0/24"),  # not an address
        (frozenset(), "172.30.0.0/24"),  # does not resolve
    ],
)
def test_peer_rule_fails_closed(monkeypatch, answers, network):
    monkeypatch.setattr(ocr_service, "_resolve", lambda name: answers)
    rule = ocr_service.PeerRule("dashboard", network)
    assert rule.addresses() == frozenset()
    assert not any(rule.allows(address, "/v1/text") for address in answers)
    assert ocr_service.PeerRule(None, "172.30.0.0/24").addresses() == frozenset()


# --------------------------------------------------------------------------- service app


_DASHBOARD = "172.30.0.2"


def _as_dashboard(monkeypatch):
    monkeypatch.setenv(ocr_service.PEER_VARIABLE, "dashboard")
    monkeypatch.setenv(ocr_service.NET_VARIABLE, "172.30.0.0/24")
    monkeypatch.setattr(ocr_service, "_resolve", lambda name: frozenset({_DASHBOARD}))


def _dashboard():
    return TestClient(ocr_service.create_app(), client=(_DASHBOARD, 50000))


@pytest.fixture
def service(monkeypatch):
    _as_dashboard(monkeypatch)
    jobs = []

    def fake(kind):
        def job(data, **options):
            jobs.append((kind, data, options))
            return {"format": ocr_service.FORMAT, kind: None}

        return job

    monkeypatch.setattr(ocr_service, "text_job", fake("pages"))
    monkeypatch.setattr(ocr_service, "ocr_job", fake("text"))
    monkeypatch.setattr(ocr_service, "render_job", fake("listing"))
    return _dashboard(), jobs


def test_service_endpoints_apply_their_own_caps(service):
    client, jobs = service
    assert client.get("/healthz").json()["ok"] is True
    assert client.post("/v1/text?mode=raw&seconds=10", content=_PDF).status_code == 200
    assert client.post("/v1/ocr?language=en-US&seconds=24", content=_PDF).status_code == 200
    headers = {"X-PHI-Priority": "background"}
    assert client.post("/v1/render?seconds=45", content=_PDF, headers=headers).status_code == 200
    assert [(kind, options) for kind, _, options in jobs] == [
        ("pages", {"mode": "raw", "seconds": 10}),
        ("text", {"language": "en-US", "seconds": 24}),
        ("listing", {"seconds": 45}),
    ]
    too_large = b"%PDF-" + b"0" * clinical_exams.MAX_PDF_BYTES
    for path, body, status, extra in (
        ("/v1/text?seconds=10", too_large, 413, {}),
        ("/v1/text?seconds=10", b"synthetic", 415, {}),
        ("/v1/text?mode=html&seconds=10", _PDF, 422, {}),
        ("/v1/text?seconds=11", _PDF, 422, {}),
        ("/v1/text", _PDF, 422, {}),
        ("/v1/text?seconds=nan", _PDF, 422, {}),
        ("/v1/text?seconds=10", _PDF, 422, {"X-PHI-Priority": "urgent"}),
        ("/v1/ocr?language=deu&seconds=5", _PDF, 422, {}),
        ("/v1/ocr?language=pt-BR&seconds=25", _PDF, 422, {}),
        ("/v1/render?seconds=46", _PDF, 422, {}),
    ):
        assert client.post(path, content=body, headers=extra).status_code == status, path
    assert len(jobs) == 3
    assert client.get("/docs").status_code in {403, 404}


def test_service_refuses_other_peers(monkeypatch, service):
    _, jobs = service
    names = []

    def resolve(name):
        names.append(name)
        return frozenset({"172.30.0.2"})

    monkeypatch.setattr(ocr_service, "_resolve", resolve)
    monkeypatch.delenv(ocr_service.PEER_VARIABLE)
    stranger = TestClient(ocr_service.create_app(), client=("172.30.0.9", 50000))
    assert stranger.post("/v1/text?seconds=10", content=_PDF).status_code == 403
    assert stranger.get("/healthz").status_code == 403
    # The default peer is the dashboard's service name.
    assert names == ["dashboard"]
    # The dashboard itself gets in; the service's own address only reaches /healthz,
    # which says nothing but ok, ocr and render.
    monkeypatch.setenv(ocr_service.BIND_VARIABLE, "172.30.0.5")
    assert _dashboard().post("/v1/text?seconds=10", content=_PDF).status_code == 200
    own = TestClient(ocr_service.create_app(), client=("172.30.0.5", 50000))
    assert set(own.get("/healthz").json()) == {"ok", "ocr", "render"}
    assert own.post("/v1/text?seconds=10", content=_PDF).status_code == 403
    # A name that does not resolve admits nobody.
    monkeypatch.setattr(ocr_service, "_resolve", lambda name: frozenset())
    assert _dashboard().post("/v1/text?seconds=10", content=_PDF).status_code == 403
    assert len(jobs) == 1


def test_service_says_busy_when_no_slot_frees_in_time(monkeypatch, service):
    monkeypatch.setattr(ocr_service.Scheduler, "acquire", lambda self, priority, timeout: False)
    client = _dashboard()
    answer = client.post(
        "/v1/text?seconds=10", content=_PDF, headers={"X-PHI-Priority": "background"}
    )
    assert answer.status_code == 503 and answer.json()["detail"] == "busy"


def test_a_slot_is_taken_before_the_body_is_read(monkeypatch, service):
    order = []
    original = ocr_service.Scheduler.acquire

    def acquire(self, priority, timeout):
        order.append("slot")
        return original(self, priority, timeout)

    monkeypatch.setattr(ocr_service.Scheduler, "acquire", acquire)
    monkeypatch.setattr(
        ocr_service, "text_job", lambda data, **options: order.append("job") or {"format": "x"}
    )
    client = _dashboard()

    def body():
        order.append("body")
        yield _PDF

    assert client.post("/v1/text?seconds=10", content=body()).status_code == 200
    assert order == ["slot", "body", "job"]
    # A refused body still gives the slot back.
    order.clear()
    assert client.post("/v1/text?seconds=10", content=b"synthetic").status_code == 415
    assert client.post("/v1/text?seconds=10", content=_PDF).status_code == 200


def test_documents_over_the_caps_are_refused_as_too_large(monkeypatch, service, caplog):
    monkeypatch.setattr(
        ocr_service,
        "ocr_job",
        lambda data, **options: {"format": ocr_service.FORMAT, "error": "pdf_too_large"},
    )
    client = _dashboard()
    with caplog.at_level(logging.INFO, logger="phi.ocr"):
        answer = client.post("/v1/ocr?language=pt-BR&seconds=24", content=_PDF)
    assert answer.status_code == 413 and answer.json()["error"] == "pdf_too_large"
    # The log has the endpoint, priority and outcome; never the document.
    (record,) = [record for record in caplog.records if record.name == "phi.ocr"]
    message = record.getMessage()
    assert " ocr interactive " in message and "outcome=pdf_too_large" in message
    assert "PDF" not in message and "synthetic" not in message


# --------------------------------------------------------------------------- jobs


def test_jobs_work_on_a_private_copy_on_the_tmpfs_that_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv(poppler.WORK_DIR_VARIABLE, str(tmp_path))
    seen = []

    def read_pdf(path, **options):
        seen.append((path.read_bytes(), path.parent.parent, options))
        return ocr_tesseract.OcrReading(_OCR_PAGE, 1, 3)

    monkeypatch.setattr(ocr_service, "_refused", lambda *a, **k: False)
    monkeypatch.setattr(ocr_service.ocr_tesseract, "read_pdf", read_pdf)
    result = ocr_service.ocr_job(_PDF, language="pt-BR", seconds=5)
    assert result == {
        "format": ocr_service.FORMAT,
        "engine": "tesseract",
        "text": _OCR_PAGE,
        "pages_read": 1,
        "pages_total": 3,
    }
    data, parent, options = seen[0]
    assert data == _PDF and parent == tmp_path and options["work_parent"].parent == tmp_path
    assert options["max_pages"] == clinical_exams.OCR_MAX_PAGES
    assert options["limit"] == clinical_exams.MAX_TEXT_BYTES and options["timeout"] <= 5
    assert list(tmp_path.iterdir()) == []
    assert ocr_service.ocr_job(b"synthetic", language="pt-BR", seconds=5)["text"] is None

    monkeypatch.setattr(ocr_service, "_refused", lambda *a, **k: True)
    assert ocr_service.ocr_job(_PDF, language="pt-BR", seconds=5)["error"] == "pdf_too_large"
    assert ocr_service.render_job(_PDF, seconds=5)["error"] == "pdf_too_large"
    assert len(seen) == 1 and list(tmp_path.iterdir()) == []


def test_pre_flight_uses_pdfinfo_before_any_drawing(tmp_path, monkeypatch):
    calls = []

    def run(arguments, timeout, *, limit, limits=None):
        calls.append(arguments)
        return (
            b"Pages:          17\nPage    1 size: 595 x 842 pts\nPage    2 size: 9000 x 842 pts\n"
        )

    monkeypatch.setattr(poppler, "tools", lambda: ("pdfinfo", "pdftoppm"))
    monkeypatch.setattr(poppler, "run_bounded", run)
    pdf = tmp_path / "copy.pdf"
    pdf.write_bytes(_PDF)
    deadline = time.monotonic() + 5
    # 17 pages are read up to the cap; a page to be drawn over 5,000 pt is refused.
    assert not ocr_service._refused(pdf, deadline, max_pages=1, pixels=lambda size: 1)
    assert ocr_service._refused(pdf, deadline, max_pages=16, pixels=lambda size: 1)
    assert calls[-1] == ["pdfinfo", "-f", "1", "-l", "16", str(pdf)]


def _generator():
    spec = importlib.util.spec_from_file_location("ocr_synthetic_generate", _GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not poppler.find_tool("pdftotext"), reason="pdftotext unavailable")
def test_text_endpoint_reads_a_real_pdf(tmp_path, monkeypatch):
    monkeypatch.setenv(poppler.WORK_DIR_VARIABLE, str(tmp_path))
    _as_dashboard(monkeypatch)
    generator = _generator()
    report = generator.build_report(2, random.Random(7))
    client = _dashboard()
    answer = client.post(
        "/v1/text?mode=raw&seconds=10", content=generator.text_pdf(report["pages"])
    ).json()
    assert answer["format"] == ocr_service.FORMAT and answer["text_layer"] == "present"
    assert len(answer["pages"]) == len(report["pages"])
    findings = clinical_exams.classify_exam_text("\f".join(answer["pages"]))
    assert len(findings["candidates"]) == len(report["rows"])
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------- C1 (OCR-AGREE-07)


def _routed(monkeypatch, answers, *, render=_RENDER_URL, connect_failures=()):
    """Fake connections that record (host, port) and fail `connect` with the given errors."""
    monkeypatch.setenv(ocr_service.URL_VARIABLE, _URL)
    if render is None:
        monkeypatch.delenv(ocr_service.RENDER_URL_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(ocr_service.RENDER_URL_VARIABLE, render)
    connections = _FakeConnections(answers)
    failures = list(connect_failures)
    opened = []

    def connection(host, port):
        opened.append((host, port))
        made = connections(host, port)
        if failures:
            error = failures.pop(0)

            def fail():
                raise error

            made.connect = fail
        return made

    monkeypatch.setattr(ocr_service, "_connection", connection)
    return connections, opened


def test_render_goes_only_to_the_render_service(monkeypatch):
    connections, opened = _routed(monkeypatch, _GOOD)
    assert ocr_service.remote_render(_PDF) == _GOOD["render"]["listing"]
    assert ocr_service.remote_text(_PDF) is not None
    assert ocr_service.remote_ocr(_PDF, language="pt-BR") == _OCR_PAGE
    # Text and OCR stay on the `ocr` service; only rendering goes to `ocr-render`.
    assert opened == [("ocr-render", 8080), ("ocr", 8080), ("ocr", 8080)]
    # Without PHI_OCR_RENDER_URL nothing is rendered and nothing is sent to `ocr` instead.
    connections, opened = _routed(monkeypatch, _GOOD, render=None)
    assert ocr_service.remote_render_result(_PDF) == (None, "unreachable")
    for bad in ("https://ocr-render:8080", "http://ocr-render:8080/v1/render"):
        monkeypatch.setenv(ocr_service.RENDER_URL_VARIABLE, bad)
        assert ocr_service.remote_render_result(_PDF) == (None, "unreachable")
    assert opened == [] and connections.requests == []


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("synthetic restarting"),
        ConnectionResetError("synthetic restarting"),
        socket.gaierror("synthetic name not found while the container restarts"),
        TimeoutError("synthetic connect timeout"),
    ],
)
def test_render_waits_for_the_restarting_render_service(monkeypatch, error):
    """The single-use service restarts after each render: the client waits for it (10.2)."""
    connections, opened = _routed(monkeypatch, _GOOD, connect_failures=[error] * 3)
    started = time.monotonic()
    assert ocr_service.remote_render_result(_PDF) == (_GOOD["render"]["listing"], "ok")
    assert len(opened) == 4 and len(connections.requests) == 1
    assert time.monotonic() - started >= 3 * ocr_service.RENDER_POLL_SECONDS * 0.9


def test_render_gives_up_after_the_readiness_wait_and_sends_nothing(monkeypatch):
    connections, opened = _routed(
        monkeypatch, _GOOD, connect_failures=[ConnectionRefusedError("down")] * 1000
    )
    started = time.monotonic()
    assert ocr_service.remote_render_result(_PDF) == (None, "unreachable")
    elapsed = time.monotonic() - started
    assert ocr_service.RENDER_READY_SECONDS * 0.8 <= elapsed < ocr_service.RENDER_READY_SECONDS + 2
    assert len(opened) > 2 and connections.requests == []
    # The other endpoints keep their one retry: a service that is down is not waited for.
    connections, opened = _routed(
        monkeypatch, _GOOD, connect_failures=[ConnectionRefusedError("down")] * 1000
    )
    assert ocr_service.remote_text_result(_PDF) == (None, "unreachable") and len(opened) == 2


def test_the_readiness_wait_is_about_twenty_seconds_by_default():
    # Read before the fixture shortens them for speed.
    assert _DEFAULT_READINESS == (20, 0.5)
    # Longer than the render process's minimum lifetime, which also needs a restart after it.
    assert _DEFAULT_READINESS[0] > ocr_service.RENDER_MIN_LIFETIME_SECONDS


@pytest.mark.parametrize(
    ("ocr", "render", "separate"),
    [
        (_URL, _RENDER_URL, True),
        (_URL, None, False),
        (_URL, "ftp://ocr-render", False),
        (_URL, _URL, False),
        (_URL, "http://ocr:8080/", False),
        ("http://ocr", "http://OCR:80", False),
        ("http://ocr:8080", "http://ocr:8081", True),
        (None, _RENDER_URL, True),
    ],
)
def test_a_separate_renderer_is_a_render_url_apart_from_the_ocr_url(
    monkeypatch, ocr, render, separate
):
    for variable, value in (
        (ocr_service.URL_VARIABLE, ocr),
        (ocr_service.RENDER_URL_VARIABLE, render),
    ):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    assert ocr_service.separate_renderer() is separate


def test_a_service_role_refuses_misrouted_paths(monkeypatch, service):
    _, jobs = service
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, "render")
    render = _dashboard()
    assert render.post("/v1/render?seconds=45", content=_PDF).status_code == 200
    for path in ("/v1/text?seconds=10", "/v1/ocr?language=pt-BR&seconds=10"):
        answer = render.post(path, content=_PDF)
        assert (answer.status_code, answer.json()) == (404, {"detail": "not_served"})
    # Its healthcheck is a process check: any HTTP request would use up its single request.
    assert render.get("/healthz").status_code == 404
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, " OCR ")
    ocr = _dashboard()
    assert ocr.post("/v1/render?seconds=45", content=_PDF).status_code == 404
    assert ocr.post("/v1/text?seconds=10", content=_PDF).status_code == 200
    assert ocr.get("/healthz").status_code == 200
    # Unset serves every path, as before; a peer that is not the dashboard still gets 403.
    monkeypatch.delenv(ocr_service.ROLE_VARIABLE)
    assert _dashboard().post("/v1/render?seconds=45", content=_PDF).status_code == 200
    assert [kind for kind, _, _ in jobs] == ["listing", "pages", "listing"]
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, "render")
    stranger = TestClient(ocr_service.create_app(), client=("172.30.0.9", 50000))
    assert stranger.post("/v1/text?seconds=10", content=_PDF).status_code == 403


@pytest.mark.parametrize("role", ["both", "renderer", "ocr,render"])
def test_an_unknown_service_role_stops_the_service(monkeypatch, role):
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, role)
    with pytest.raises(ValueError, match="PHI_OCR_ROLE"):
        ocr_service.create_app()


# --------------------------------------------------------------------------- one render (CONT-14)


_USED = _Answer({"detail": "render_used"}, 503)
_LISTING = {"format": ocr_service.FORMAT, "listing": "pages 1\npage 1 png AAAA"}


def _wait_for(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def _render_role(monkeypatch, lifetime=0):
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, "render")
    monkeypatch.setattr(ocr_service, "RENDER_MIN_LIFETIME_SECONDS", lifetime)


def test_a_render_process_renders_once_and_refuses_every_later_request(monkeypatch, service, ended):
    _, jobs = service
    _render_role(monkeypatch)
    app = ocr_service.create_app()
    dashboard = TestClient(app, client=(_DASHBOARD, 50000))
    stranger = TestClient(app, client=("172.30.0.9", 50000))
    # A stranger or a misrouted path is refused before the single use is taken.
    assert stranger.post("/v1/render?seconds=45", content=_PDF).status_code == 403
    assert dashboard.post("/v1/text?seconds=10", content=_PDF).status_code == 404
    assert dashboard.get("/healthz").status_code == 404
    assert ended == [] and jobs == []
    first = dashboard.post("/v1/render?seconds=45", content=_PDF)
    assert first.status_code == 200 and [kind for kind, _, _ in jobs] == ["listing"]
    for _ in range(3):
        later = dashboard.post("/v1/render?seconds=45", content=_PDF)
        assert (later.status_code, later.json()) == (503, {"detail": "render_used"})
        assert later.headers["connection"] == "close"
    # A bad request after the first is refused the same way, and nothing else rendered.
    assert dashboard.post("/v1/render?seconds=99", content=b"x").status_code == 503
    assert len(jobs) == 1
    # The process is told to end once, after the first response.
    assert _wait_for(lambda: len(ended) == 1)
    time.sleep(0.05)
    assert len(ended) == 1


def test_no_second_request_renders_even_while_the_first_is_running(monkeypatch, service, ended):
    _, jobs = service
    _render_role(monkeypatch)
    running, release = threading.Event(), threading.Event()

    def slow(data, **options):
        jobs.append(("listing", data, options))
        running.set()
        release.wait(10)
        # Nothing ends the process before this response is sent.
        assert ended == []
        return _LISTING

    monkeypatch.setattr(ocr_service, "render_job", slow)
    client = _dashboard()
    answers = {}
    first = threading.Thread(
        target=lambda: answers.update(first=client.post("/v1/render?seconds=45", content=_PDF))
    )
    first.start()
    assert running.wait(5)
    others = [
        threading.Thread(
            target=lambda n=n: answers.update(
                {n: client.post("/v1/render?seconds=45", content=_PDF)}
            )
        )
        for n in range(8)
    ]
    for thread in others:
        thread.start()
    for thread in others:
        thread.join(10)
    assert [answers[n].json() for n in range(8)] == [{"detail": "render_used"}] * 8
    assert ended == []
    release.set()
    first.join(10)
    assert answers["first"].status_code == 200 and len(jobs) == 1
    assert _wait_for(lambda: len(ended) == 1)


def test_the_single_use_is_claimed_once_under_contention():
    once = ocr_service.RenderOnce(end=lambda: None)
    barrier = threading.Barrier(32)
    claims = []

    def claim():
        barrier.wait(5)
        claims.append(once.claim())

    threads = [threading.Thread(target=claim) for _ in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert sorted(claims) == [False] * 31 + [True]


def test_a_render_process_lives_at_least_its_minimum_lifetime():
    assert ocr_service.RENDER_MIN_LIFETIME_SECONDS == 10
    assert 9 < ocr_service.RenderOnce(end=lambda: None).remaining() <= 10
    now = [100.0]
    ends = []
    once = ocr_service.RenderOnce(clock=lambda: now[0], end=lambda: ends.append(time.monotonic()))
    now[0] = 109.7  # the render took 9.7 s of the 10
    started = time.monotonic()
    thread = once.finish()
    assert once.finish() is None  # scheduled once only
    time.sleep(0.1)
    assert ends == []
    thread.join(3)
    assert len(ends) == 1 and ends[0] - started >= 0.25
    # Once the lifetime has passed, the end follows the response at once.
    late = ocr_service.RenderOnce(clock=lambda: now[0], end=lambda: ends.append(time.monotonic()))
    now[0] += 60
    late.finish().join(1)
    assert len(ends) == 2


def test_a_stop_signal_ends_the_wait_at_once_without_a_second_end():
    ends, chained = [], []
    once = ocr_service.RenderOnce(end=lambda: ends.append(1), min_lifetime=30)
    thread = once.finish()
    once.stop()
    thread.join(1)
    assert not thread.is_alive() and ends == []
    # SIGTERM (docker stop) reaches the wait through the chained handler, and the previous
    # handler (uvicorn's own, under uvicorn) still runs.
    original = signal.signal(signal.SIGTERM, lambda number, frame: chained.append(number))
    try:
        once = ocr_service.RenderOnce(end=lambda: ends.append(1), min_lifetime=30)
        restore = once.watch_signals()
        thread = once.finish()
        started = time.monotonic()
        signal.raise_signal(signal.SIGTERM)
        thread.join(1)
        assert not thread.is_alive() and time.monotonic() - started < 1
        assert once.stopped() and chained == [signal.SIGTERM] and ends == []
        restore()
        signal.raise_signal(signal.SIGTERM)
        assert chained == [signal.SIGTERM] * 2
    finally:
        signal.signal(signal.SIGTERM, original)


def test_a_shutdown_started_elsewhere_keeps_the_minimum_lifetime_unless_stopped(monkeypatch):
    _as_dashboard(monkeypatch)
    _render_role(monkeypatch, lifetime=1.0)
    app = ocr_service.create_app()
    started = time.monotonic()
    with TestClient(app):
        pass  # the shutdown that uvicorn --limit-max-requests starts
    assert time.monotonic() - started >= 0.9
    app = ocr_service.create_app()
    started = time.monotonic()
    with TestClient(app):
        app.state.render_once.stop()  # what a SIGTERM does
    assert time.monotonic() - started < 0.8
    monkeypatch.setenv(ocr_service.ROLE_VARIABLE, "ocr")
    assert ocr_service.create_app().state.render_once is None


def test_the_client_waits_out_render_used_at_the_same_url(monkeypatch):
    connections, opened = _routed(monkeypatch, {"render": [_USED, _USED, _GOOD["render"]]})
    started = time.monotonic()
    assert ocr_service.remote_render_result(_PDF) == (_GOOD["render"]["listing"], "ok")
    assert time.monotonic() - started >= 2 * ocr_service.RENDER_POLL_SECONDS * 0.9
    assert opened == [("ocr-render", 8080)] * 3 and len(connections.requests) == 3
    # A refused connection and render_used, mixed, are both waited out; never another host.
    connections, opened = _routed(
        monkeypatch,
        {"render": [_USED, _GOOD["render"]]},
        connect_failures=[ConnectionRefusedError("restarting")],
    )
    assert ocr_service.remote_render_result(_PDF) == (_GOOD["render"]["listing"], "ok")
    assert set(opened) == {("ocr-render", 8080)} and len(opened) == 3


def test_the_client_gives_up_on_render_used_after_the_readiness_wait(monkeypatch):
    _, opened = _routed(monkeypatch, {"render": [_USED]})
    started = time.monotonic()
    assert ocr_service.remote_render_result(_PDF) == (None, "busy")
    elapsed = time.monotonic() - started
    assert ocr_service.RENDER_READY_SECONDS * 0.8 <= elapsed < ocr_service.RENDER_READY_SECONDS + 2
    assert set(opened) == {("ocr-render", 8080)} and len(opened) > 2
    # A plain busy is not waited for, and render_used means nothing on the ocr service.
    _, opened = _routed(monkeypatch, {"render": _Answer({"detail": "busy"}, 503)})
    assert ocr_service.remote_render_result(_PDF) == (None, "busy") and len(opened) == 1
    _, opened = _routed(monkeypatch, {"text": _USED})
    assert ocr_service.remote_text_result(_PDF) == (None, "busy") and len(opened) == 1


def test_a_real_render_process_answers_render_used_after_reading_a_large_body(monkeypatch, ended):
    """Over a loopback socket: the 503 comes whole, after a near-cap body, and is waited out."""
    import uvicorn

    _render_role(monkeypatch)
    monkeypatch.setenv(ocr_service.PEER_VARIABLE, "dashboard")
    monkeypatch.setenv(ocr_service.NET_VARIABLE, "127.0.0.0/8")
    monkeypatch.setattr(ocr_service, "_resolve", lambda name: frozenset({"127.0.0.1"}))
    renders = []
    monkeypatch.setattr(
        ocr_service, "render_job", lambda data, **options: renders.append(len(data)) or _LISTING
    )
    app = ocr_service.create_app()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert _wait_for(lambda: server.started, 10)
        port = server.servers[0].sockets[0].getsockname()[1]
        monkeypatch.setenv(ocr_service.RENDER_URL_VARIABLE, f"http://127.0.0.1:{port}")
        assert ocr_service.remote_render_result(_PDF) == (_LISTING["listing"], "ok")
        large = _PDF + b"0" * (clinical_exams.MAX_PDF_BYTES - len(_PDF) - 1)
        assert ocr_service.remote_render_result(large) == (None, "busy")
        assert renders == [len(_PDF)]
        assert _wait_for(lambda: len(ended) == 1)
    finally:
        server.should_exit = True
        thread.join(10)
