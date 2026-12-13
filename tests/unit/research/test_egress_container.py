"""CONT-08b: the literature egress's own real transport tunnels through the egress proxy in
container mode (CONTAINER_PLATFORM §3.4 H1), after every allowlist check. Host mode is unchanged.

Synthetic only: `http.client.HTTPSConnection` is replaced by a fake and sockets are refused, so
nothing leaves the process. The real transport refuses to run under pytest, so each test lifts
that guard for its own body only.
"""

from __future__ import annotations

import io
import socket
from datetime import date
from types import SimpleNamespace
from typing import ClassVar

import pytest

from api.research import egress
from api.research.egress import EgressClient, EgressError, EgressRequest
from api.research.sources import Window, pubmed

PUBMED = "eutils.ncbi.nlm.nih.gov"
ESEARCH = "/entrez/eutils/esearch.fcgi?db=pubmed"
PROXY = "http://egress-proxy:3128"


class FakeConnection:
    made: ClassVar[list[FakeConnection]] = []

    def __init__(self, host, port, *, timeout, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.tunnel = None
        self.sent: list[tuple] = []
        self.closed = False
        FakeConnection.made.append(self)

    def set_tunnel(self, host, port=None, headers=None):
        self.tunnel = (host, port, headers)

    def request(self, method, target, body=None, headers=None):
        self.sent.append((method, target, body, sorted((headers or {}).items())))

    def getresponse(self):
        payload = b'{"esearchresult": {"count": "0", "idlist": []}}'
        headers = [("Content-Type", "application/json"), ("Set-Cookie", "tracking=1")]
        return SimpleNamespace(status=200, read=io.BytesIO(payload).read,
                               getheaders=lambda: headers)  # fmt: skip

    def close(self):
        self.closed = True


@pytest.fixture
def network(monkeypatch):
    """The real transport's code path with http.client replaced and sockets refused."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a socket")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.delenv(egress.OFFLINE_VARIABLE, raising=False)
    monkeypatch.setattr(egress.http.client, "HTTPSConnection", FakeConnection)
    FakeConnection.made = []

    def setup(**environ):
        for name in ("PHI_RUNTIME", "HTTPS_PROXY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in environ.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    return setup


def test_container_mode_tunnels_through_the_egress_proxy(network):
    network(PHI_RUNTIME="container", HTTPS_PROXY=PROXY)
    response = egress.https_transport(EgressRequest(PUBMED, ESEARCH, {"A": "b"}, 5.0, 1024))
    conn = FakeConnection.made[0]
    assert (conn.host, conn.port, conn.timeout) == ("egress-proxy", 3128, 5.0)
    assert conn.tunnel == (PUBMED, 443, None)
    # TLS and certificate checks stay end to end with the literature host.
    assert conn.context.verify_mode is egress.ssl.CERT_REQUIRED
    assert conn.context.check_hostname is True
    assert conn.context.minimum_version >= egress.ssl.TLSVersion.TLSv1_2
    assert conn.sent == [("GET", ESEARCH, None, [("A", "b")])]
    assert response.status == 200 and "set-cookie" not in response.headers and conn.closed


def test_host_mode_connects_directly_even_with_a_proxy_variable(network):
    network(HTTPS_PROXY=PROXY)
    egress.https_transport(EgressRequest(PUBMED, ESEARCH, {}, 5.0, 1024))
    conn = FakeConnection.made[0]
    assert (conn.host, conn.port, conn.tunnel) == (PUBMED, 443, None)


def test_the_host_allowlist_runs_before_any_connection(network):
    network(PHI_RUNTIME="container", HTTPS_PROXY=PROXY)
    with pytest.raises(EgressError) as caught:
        egress.https_transport(EgressRequest("example.org", "/", {}, 5.0, 1024))
    assert caught.value.code == "host-not-allowed" and FakeConnection.made == []
    # The client's own allowlist refuses first, before its transport is even called.
    client = EgressClient(sleep=lambda _: None)
    with pytest.raises(EgressError):
        client.get("example.org", "/", kind="json")
    assert FakeConnection.made == []


@pytest.mark.parametrize(
    ("proxy", "code"),
    [(None, "proxy-missing"), ("", "proxy-missing"), ("https://egress-proxy:3128", "proxy-invalid"),
     ("http://user:pw@egress-proxy:3128", "proxy-invalid"), ("http://[::1]:3128", "proxy-invalid")],
)  # fmt: skip
def test_an_unusable_proxy_setting_refuses_before_anything_is_sent(network, proxy, code):
    network(PHI_RUNTIME="container", **({} if proxy is None else {"HTTPS_PROXY": proxy}))
    with pytest.raises(EgressError) as caught:
        egress.https_transport(EgressRequest(PUBMED, ESEARCH, {}, 5.0, 1024))
    assert caught.value.code == code and FakeConnection.made == []
    assert "user" not in str(caught.value) and "pw" not in str(caught.value)


def test_the_real_transport_still_refuses_under_pytest_in_container_mode(monkeypatch):
    monkeypatch.setenv("PHI_RUNTIME", "container")
    monkeypatch.setenv("HTTPS_PROXY", PROXY)
    with pytest.raises(EgressError) as caught:
        egress.https_transport(EgressRequest(PUBMED, ESEARCH, {}, 1.0, 1024))
    assert caught.value.code == "network-disabled"


def test_two_synthetic_owners_produce_identical_egress(network):
    """The bytes a research request sends depend on the request only, never on the owner."""
    captured = {}
    for owner in ("owner-a", "owner-b"):
        FakeConnection.made = []
        network(PHI_RUNTIME="container", HTTPS_PROXY=PROXY, OWNER_SYNTHETIC_NAME=owner)
        client = EgressClient(sleep=lambda _: None)  # the default, real transport
        window = Window(date(2026, 12, 1), date(2026, 12, 11))
        client.get(pubmed.HOST, pubmed.ESEARCH, pubmed.esearch_params("vitamin d[mh]", window),
                   kind="json")  # fmt: skip
        captured[owner] = [(c.host, c.port, c.tunnel, c.sent) for c in FakeConnection.made]
    assert captured["owner-a"] == captured["owner-b"]
    assert captured["owner-a"][0][:3] == ("egress-proxy", 3128, (PUBMED, 443, None))
