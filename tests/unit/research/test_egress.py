"""RESEARCH-05 egress client: allowlist, RD9 headers, pacing, caps, retries and RT4 limits."""

import http.client
import socket
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import ClassVar

import pytest

from api.research import egress
from api.research.egress import (
    EgressClient,
    EgressError,
    EgressRequest,
    EgressResponse,
    MalformedResponse,
)

PUBMED = "eutils.ncbi.nlm.nih.gov"
ESEARCH = "/entrez/eutils/esearch.fcgi"
CTGOV = "clinicaltrials.gov"
EPMC = "www.ebi.ac.uk"
JSON = MappingProxyType({"content-type": "application/json; charset=UTF-8"})
START = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)


class FakeTime:
    """Monotonic and wall clocks that only move when the client sleeps."""

    def __init__(self, start: datetime = START):
        self.monotonic = 1000.0
        self.start = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.monotonic

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        self.monotonic += seconds

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.monotonic - 1000.0)


class FakeTransport:
    """Replies from a script, one per call; records what the client sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent: list[EgressRequest] = []

    def __call__(self, request: EgressRequest) -> EgressResponse:
        self.sent.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def ok(body: bytes = b"{}", headers=JSON) -> EgressResponse:
    return EgressResponse(200, headers, body)


def client_for(transport, time=None, **kwargs) -> tuple[EgressClient, FakeTime]:
    time = time or FakeTime()
    client = EgressClient(
        transport=transport, clock=time.clock, sleep=time.sleep, now=time.now, **kwargs
    )
    return client, time


def test_request_carries_fixed_generic_headers_and_an_encoded_query():
    transport = FakeTransport(ok())
    client, _ = client_for(transport)

    client.get(
        PUBMED, ESEARCH, [("db", "pubmed"), ("term", "a[tiab] OR b"), ("tool", "x")], kind="json"
    )

    sent = transport.sent[0]
    assert sent.host == PUBMED
    assert sent.target == f"{ESEARCH}?db=pubmed&term=a%5Btiab%5D%20OR%20b&tool=x"
    assert dict(sent.headers) == {
        "User-Agent": "python-http.client",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    lowered = {name.lower() for name in sent.headers}
    assert not lowered & {"cookie", "referer", "authorization", "from"}
    assert sent.max_bytes == egress.MAX_RESPONSE_BYTES
    assert "term" not in repr(sent)


@pytest.mark.parametrize(
    "host",
    [
        "openrouter.ai",
        "eutils.ncbi.nlm.nih.gov.example.org",
        "EUTILS.NCBI.NLM.NIH.GOV",
        "127.0.0.1",
        "pubmed.ncbi.nlm.nih.gov",
    ],
)
def test_hosts_outside_the_allowlist_are_refused_before_sending(host):
    transport = FakeTransport(ok())
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(host, ESEARCH, kind="json")
    assert raised.value.code == "host-not-allowed"
    assert transport.sent == []


@pytest.mark.parametrize(
    "path",
    [
        "/entrez/eutils/einfo.fcgi",
        "/entrez/eutils/esearch.fcgi/../elink.fcgi",
        "/entrez/eutils/esearch.fcgi?db=x",
        "//evil.example/entrez/eutils/esearch.fcgi",
    ],
)
def test_paths_outside_the_host_pattern_are_refused(path):
    transport = FakeTransport(ok())
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, path, kind="json")
    assert raised.value.code == "path-not-allowed"
    assert transport.sent == []
    assert client.counters()[PUBMED]["refused"] == 1


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ([("email", "x")], "parameter-forbidden"),
        ([("api_key", "x")], "parameter-forbidden"),
        ([("Mailto", "x")], "parameter-forbidden"),
        ([("term", "owner@example.org")], "parameter-forbidden"),
        ([("WebEnv", "x")], "parameter-not-allowed"),
        ([("term", "line\nbreak")], "parameter-invalid"),
        ([("term", "x" * 2001)], "parameter-invalid"),
        ([("term", "[" * 1500)], "url-too-long"),
    ],
)
def test_identifying_unknown_or_oversized_parameters_are_refused(params, code):
    transport = FakeTransport(ok())
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, params, kind="json")
    assert raised.value.code == code
    assert transport.sent == []


def test_a_kind_the_host_does_not_serve_is_refused():
    client, _ = client_for(FakeTransport(ok()))
    with pytest.raises(EgressError) as raised:
        client.get(CTGOV, "/api/v2/studies", kind="xml")
    assert raised.value.code == "kind-not-allowed"


def test_every_policy_allows_no_identifying_parameter():
    for policy in egress.HOSTS.values():
        assert not {name.lower() for name in policy.params} & egress.FORBIDDEN_PARAMS


def test_requests_to_one_host_are_paced_and_other_hosts_are_not_delayed():
    transport = FakeTransport(ok())
    client, time = client_for(transport)

    client.get(PUBMED, ESEARCH, kind="json")
    client.get(PUBMED, ESEARCH, kind="json")
    client.get(CTGOV, "/api/v2/studies", kind="json")
    client.get(CTGOV, "/api/v2/studies", kind="json")

    assert time.sleeps == [0.5, 2.0]


def test_paced_hosts_stay_below_their_published_limits():
    limits = {"pubmed": 3.0, "europepmc": 10.0, "ctgov": 50 / 60, "crossref": 1.0}
    for policy in egress.HOSTS.values():
        if policy.source_id in limits:
            assert 1 / policy.min_interval <= limits[policy.source_id]


def test_daily_cap_counts_earlier_runs_and_resets_on_the_next_utc_day():
    transport = FakeTransport(ok())
    time = FakeTime(datetime(2026, 12, 11, 23, 59, 58, tzinfo=UTC))
    cap = egress.HOSTS[PUBMED].daily_cap
    client, _ = client_for(transport, time, prior_today={PUBMED: cap - 1})

    client.get(PUBMED, ESEARCH, kind="json")
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == "daily-cap"
    assert len(transport.sent) == 1

    time.sleep(5)
    client.get(PUBMED, ESEARCH, kind="json")
    assert client.counters()[PUBMED]["today"] == 1


def test_run_request_and_byte_caps_stop_further_requests():
    client, _ = client_for(FakeTransport(ok()), max_requests=2)
    client.get(PUBMED, ESEARCH, kind="json")
    client.get(EPMC, "/europepmc/webservices/rest/search", kind="json")
    with pytest.raises(EgressError) as raised:
        client.get(CTGOV, "/api/v2/studies", kind="json")
    assert raised.value.code == "run-request-cap"

    client, _ = client_for(FakeTransport(ok(b"{" + b" " * 99 + b"}")), max_bytes=150)
    client.get(PUBMED, ESEARCH, kind="json")
    client.get(PUBMED, ESEARCH, kind="json")
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == "run-byte-cap"
    assert client.bytes_in == 202


def test_429_honours_retry_after_and_every_attempt_is_recorded():
    records = []
    transport = FakeTransport(
        EgressResponse(429, MappingProxyType({"retry-after": "7"}), b""), ok(b"[]")
    )
    client, time = client_for(transport, recorder=records.append)

    response = client.get(
        PUBMED,
        ESEARCH,
        [("term", "constant")],
        kind="json",
        topic_key="exam:ferritin",
        window=(date(2026, 12, 1), date(2026, 12, 11)),
    )

    assert response.body == b"[]"
    assert time.sleeps == [7.0]
    assert [(r.http_status, r.outcome, r.attempt) for r in records] == [
        (429, "rate-limited", 1),
        (200, "ok", 2),
    ]
    assert records[0].path == ESEARCH
    assert records[0].topic_key == "exam:ferritin"
    assert records[0].window_from == date(2026, 12, 1)
    counters = client.counters()[PUBMED]
    assert (counters["requests"], counters["retried"], counters["ok"]) == (2, 1, 1)


def test_retry_after_as_an_http_date_is_honoured():
    when = (START + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    transport = FakeTransport(
        EgressResponse(503, MappingProxyType({"retry-after": when}), b""), ok()
    )
    client, time = client_for(transport)
    client.get(PUBMED, ESEARCH, kind="json")
    assert time.sleeps == [30.0]


def test_5xx_backs_off_exponentially_and_gives_up_after_three_retries():
    html = MappingProxyType({"content-type": "text/html"})
    transport = FakeTransport(EgressResponse(503, html, b"<html>busy</html>"))
    client, time = client_for(transport)

    with pytest.raises(EgressError) as raised:
        client.get(EPMC, "/europepmc/webservices/rest/search", kind="json")

    assert (raised.value.code, raised.value.status) == ("server-error", 503)
    assert len(transport.sent) == 1 + egress.MAX_RETRIES
    assert time.sleeps == [2.0, 4.0, 8.0]
    assert client.counters()[EPMC]["failed"] == 1


def test_a_retry_after_beyond_the_limit_fails_at_once():
    transport = FakeTransport(EgressResponse(429, MappingProxyType({"retry-after": "3600"}), b""))
    client, time = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == "rate-limited"
    assert len(transport.sent) == 1
    assert time.sleeps == []


def test_network_errors_and_timeouts_are_retried_without_leaking_their_text():
    transport = FakeTransport(
        ConnectionResetError("reset while sending term=secret"),
        TimeoutError(),
        http.client.RemoteDisconnected("gone"),
        ok(),
    )
    client, time = client_for(transport)
    client.get(PUBMED, ESEARCH, kind="json")
    assert len(transport.sent) == 4
    assert time.sleeps == [2.0, 4.0, 8.0]

    transport = FakeTransport(OSError("term=secret"))
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert str(raised.value) == "network"
    assert raised.value.__cause__ is None


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (
            EgressResponse(301, MappingProxyType({"location": "https://evil.example/"}), b""),
            "redirect",
        ),
        (EgressResponse(302, MappingProxyType({}), b""), "redirect"),
        (EgressResponse(404, JSON, b"{}"), "http-status"),
        (EgressResponse(403, JSON, b"{}"), "http-status"),
        (
            ok(b"<html>error</html>", MappingProxyType({"content-type": "text/html"})),
            "content-type",
        ),
        (ok(b"{}", MappingProxyType({})), "content-type"),
        (
            ok(b"{}", MappingProxyType({**JSON, "content-encoding": "gzip"})),
            "content-encoding",
        ),
    ],
)
def test_redirects_errors_and_unexpected_bodies_are_rejected_without_retry(response, code):
    transport = FakeTransport(response)
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == code
    assert len(transport.sent) == 1


def test_xml_kind_accepts_ncbi_text_xml():
    transport = FakeTransport(
        ok(b"<x/>", MappingProxyType({"content-type": "text/xml; charset=UTF-8"}))
    )
    client, _ = client_for(transport)
    client.get(PUBMED, "/entrez/eutils/efetch.fcgi", kind="xml")
    assert transport.sent[0].headers["Accept"] == "application/xml, text/xml"


def test_oversized_bodies_are_rejected_and_caps_cannot_be_raised():
    transport = FakeTransport(ok(b"{" + b" " * 2000 + b"}"))
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json", max_bytes=1000)
    assert raised.value.code == "response-too-large"

    transport = FakeTransport(ok())
    client, _ = client_for(transport)
    client.get(PUBMED, ESEARCH, kind="json", max_bytes=egress.MAX_RESPONSE_BYTES * 4)
    assert transport.sent[0].max_bytes == egress.MAX_RESPONSE_BYTES


def test_transport_refusals_are_final():
    transport = FakeTransport(EgressError("response-too-large", 200))
    client, _ = client_for(transport)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == "response-too-large"
    assert len(transport.sent) == 1


def test_a_client_cannot_be_widened_beyond_the_allowlist():
    extra = dict(egress.HOSTS)
    extra["example.org"] = egress.HOSTS[PUBMED]
    with pytest.raises(ValueError):
        EgressClient(transport=FakeTransport(ok()), hosts=extra)


def test_counters_report_every_allowed_host_for_the_status_page():
    client, _ = client_for(FakeTransport(ok(b"{}")))
    client.get(PUBMED, ESEARCH, kind="json")
    counters = client.counters()
    assert set(counters) == set(egress.HOSTS)
    assert "openrouter.ai" not in counters
    assert counters[PUBMED] | {} == {
        "source_id": "pubmed",
        "requests": 1,
        "ok": 1,
        "retried": 0,
        "failed": 0,
        "refused": 0,
        "bytes_in": 2,
        "today": 1,
        "daily_cap": egress.HOSTS[PUBMED].daily_cap,
        "last_status": 200,
    }


# ---------------------------------------------------------------------------------------------
# The real transport


@pytest.fixture
def no_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a socket")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_the_real_transport_is_refused_under_pytest(no_sockets):
    request = EgressRequest(PUBMED, ESEARCH, MappingProxyType({}), 1.0, 1024)
    with pytest.raises(EgressError) as raised:
        egress.https_transport(request)
    assert raised.value.code == "network-disabled"

    # A client built without a transport gets the real one, which is refused the same way.
    client = EgressClient(sleep=lambda _: None)
    with pytest.raises(EgressError) as raised:
        client.get(PUBMED, ESEARCH, kind="json")
    assert raised.value.code == "network-disabled"


def test_the_offline_variable_also_refuses_the_real_transport(monkeypatch, no_sockets):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv(egress.OFFLINE_VARIABLE, "1")
    request = EgressRequest(PUBMED, ESEARCH, MappingProxyType({}), 1.0, 1024)
    with pytest.raises(EgressError) as raised:
        egress.https_transport(request)
    assert raised.value.code == "network-disabled"


class FakeHTTPResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self._headers = headers
        self._body = body

    def getheaders(self):
        return self._headers

    def read(self, amount):
        chunk, self._body = self._body[:amount], self._body[amount:]
        return chunk


class FakeConnection:
    made: ClassVar[list["FakeConnection"]] = []
    reply = FakeHTTPResponse(200, [], b"")

    def __init__(self, host, port, timeout, context):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.requests = []
        self.closed = False
        FakeConnection.made.append(self)

    def request(self, method, target, headers):
        self.requests.append((method, target, headers))

    def getresponse(self):
        return FakeConnection.reply

    def close(self):
        self.closed = True


@pytest.fixture
def fake_connection(monkeypatch, no_sockets):
    """The real transport's code path with http.client replaced; still no socket.

    pytest sets PYTEST_CURRENT_TEST again when the test body starts, so each test calls
    `allow` itself to lift the guard for the duration of its body.
    """
    monkeypatch.delenv(egress.OFFLINE_VARIABLE, raising=False)
    monkeypatch.setattr(egress.http.client, "HTTPSConnection", FakeConnection)
    FakeConnection.made = []
    FakeConnection.allow = staticmethod(
        lambda: monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    )
    return FakeConnection


def test_real_transport_verifies_tls_drops_cookies_and_sends_get(fake_connection):
    fake_connection.allow()
    fake_connection.reply = FakeHTTPResponse(
        200,
        [
            ("Content-Type", "application/json"),
            ("Set-Cookie", "JSESSIONID=synthetic"),
            ("Vary", "a"),
            ("Vary", "b"),
        ],
        b'{"ok": true}',
    )
    request = EgressRequest(
        EPMC, "/europepmc/webservices/rest/search?query=x", {"A": "b"}, 5.0, 1024
    )

    response = egress.https_transport(request)

    made = fake_connection.made[0]
    assert (made.host, made.port, made.timeout) == (EPMC, 443, 5.0)
    assert made.context.verify_mode is egress.ssl.CERT_REQUIRED
    assert made.context.check_hostname is True
    assert made.context.minimum_version >= egress.ssl.TLSVersion.TLSv1_2
    assert made.requests == [("GET", "/europepmc/webservices/rest/search?query=x", {"A": "b"})]
    assert made.closed
    assert response.status == 200
    assert response.body == b'{"ok": true}'
    assert "set-cookie" not in response.headers
    assert response.headers["vary"] == "a, b"


def test_real_transport_stops_reading_past_the_byte_cap(fake_connection):
    fake_connection.allow()
    fake_connection.reply = FakeHTTPResponse(200, [], b"x" * 300_000)
    request = EgressRequest(PUBMED, ESEARCH, {}, 5.0, 100_000)
    with pytest.raises(EgressError) as raised:
        egress.https_transport(request)
    assert raised.value.code == "response-too-large"
    assert fake_connection.made[0].closed

    fake_connection.reply = FakeHTTPResponse(200, [("Content-Length", "999999")], b"")
    with pytest.raises(EgressError) as raised:
        egress.https_transport(request)
    assert raised.value.code == "response-too-large"


def test_real_transport_refuses_hosts_outside_the_allowlist(fake_connection):
    fake_connection.allow()
    request = EgressRequest("example.org", "/", {}, 5.0, 1024)
    with pytest.raises(EgressError) as raised:
        egress.https_transport(request)
    assert raised.value.code == "host-not-allowed"
    assert fake_connection.made == []


def test_real_transport_returns_redirects_for_the_client_to_reject(fake_connection):
    fake_connection.allow()
    fake_connection.reply = FakeHTTPResponse(302, [("Location", "https://evil.example/")], b"")
    response = egress.https_transport(EgressRequest(PUBMED, ESEARCH, {}, 5.0, 1024))
    assert response.status == 302
    assert len(fake_connection.made) == 1


# ---------------------------------------------------------------------------------------------
# Response decoding


def test_parse_json_refuses_malformed_non_utf8_nan_and_deep_documents():
    assert egress.parse_json(b'{"a": [1, 2]}') == {"a": [1, 2]}
    for body in (b"{", b"\xff\xfe{}", b'{"a": NaN}', b"[" * 100_000 + b"]" * 100_000):
        with pytest.raises(MalformedResponse) as raised:
            egress.parse_json(body)
        assert raised.value.code == "malformed-json"


def test_parse_xml_allows_the_ncbi_external_doctype_only():
    body = (
        b'<?xml version="1.0" ?>\n<!DOCTYPE PubmedArticleSet PUBLIC "-//NLM//DTD PubMedArticle, '
        b'1st January 2025//EN" "https://dtd.nlm.nih.gov/ncbi/pubmed/out/pubmed_250101.dtd">\n'
        b"<PubmedArticleSet><A>&#xa9; &amp;</A></PubmedArticleSet>"
    )
    root = egress.parse_xml(body, "PubmedArticleSet")
    assert root.find("A").text == "© &"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b'<!DOCTYPE Other SYSTEM "x.dtd"><PubmedArticleSet/>', "xml-declaration-refused"),
        (
            b"<!DOCTYPE PubmedArticleSet [<!ELEMENT a ANY>]><PubmedArticleSet/>",
            "xml-declaration-refused",
        ),
        (
            b'<!DOCTYPE PubmedArticleSet SYSTEM "x.dtd"><PubmedArticleSet>&undefined;</PubmedArticleSet>',
            "xml-declaration-refused",
        ),
        (b"<Other/>", "xml-unexpected-root"),
        (
            b"<PubmedArticleSet>" + b"<a>" * 70 + b"</a>" * 70 + b"</PubmedArticleSet>",
            "xml-too-large",
        ),
        (b"<PubmedArticleSet><a></PubmedArticleSet>", "malformed-xml"),
        (b"", "malformed-xml"),
    ],
)
def test_parse_xml_refuses_declarations_wrong_roots_and_deep_documents(body, code):
    with pytest.raises(MalformedResponse) as raised:
        egress.parse_xml(body, "PubmedArticleSet")
    assert raised.value.code == code


def test_parse_xml_caps_the_element_count(monkeypatch):
    monkeypatch.setattr(egress, "MAX_XML_ELEMENTS", 10)
    with pytest.raises(MalformedResponse) as raised:
        egress.parse_xml(b"<r>" + b"<a/>" * 20 + b"</r>", "r")
    assert raised.value.code == "xml-too-large"
