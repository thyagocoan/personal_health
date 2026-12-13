"""Egress proxy (CONTAINER_PLATFORM.md 3.4 and 14; CONT-25).

Loopback sockets only. The resolver and connector are fakes: the proxy "dials" a public-looking
address, the fake records it and opens a loopback connection to a local upstream instead. No
test touches the internet or the owner's services.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Self

import pytest

from api.platform import egress_allowlists, egress_proxy
from api.platform.egress_allowlists import DASHBOARD, RESEARCH, Allowlist
from api.platform.egress_proxy import (
    Config,
    ConfigError,
    EgressProxy,
    Limits,
    Listener,
    address_refused,
    config_from_env,
)

LOOP = "127.0.0.1"
PUBLIC = "1.1.1.1"  # a global address for the fake resolver; never dialled for real
LOGGER = "api.platform.egress_proxy"
LOG_LINE = re.compile(
    r"listener=(research|dashboard) host=(\S+) code=([a-z_]+) up=(\d+) down=(\d+) ms=(\d+)"
)
SRC = Path(__file__).resolve().parents[3] / "src"


class Harness:
    """Proxy on two loopback listeners plus a scripted loopback upstream."""

    def __init__(
        self,
        resolve: dict[str, list[str]] | None = None,
        *,
        limits: Limits | None = None,
        refused: tuple[ipaddress.IPv4Network, ...] = (),
        connector=None,
        resolver=None,
    ) -> None:
        self.resolve_map = resolve or {}
        self.limits = limits or Limits()
        self.refused = refused
        self.connector = connector
        self.resolver = resolver
        self.resolved: list[str] = []
        self.dialled: list[tuple[str, int]] = []
        self.upstream_received: list[bytes] = []
        self.upstream_closed = asyncio.Event()

    async def _upstream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Server speaks first, then reads until the client half-closes, then answers.
        try:
            writer.write(b"HELLO\n")
            await writer.drain()
            data = await reader.read()
            self.upstream_received.append(data)
            writer.write(b"ECHO:" + data)
            await writer.drain()
        except OSError:
            pass
        finally:
            self.upstream_closed.set()
            writer.close()

    async def _resolve(self, host: str) -> list[str]:
        self.resolved.append(host)
        return self.resolve_map.get(host, [PUBLIC])

    async def _connect(self, address: str, port: int):
        self.dialled.append((address, port))
        return await asyncio.open_connection(LOOP, self.upstream_port)

    async def __aenter__(self) -> Self:
        self.upstream = await asyncio.start_server(self._upstream, LOOP, 0)
        self.upstream_port = self.upstream.sockets[0].getsockname()[1]
        config = Config(
            (Listener("research", LOOP, 0, RESEARCH), Listener("dashboard", LOOP, 0, DASHBOARD)),
            self.refused,
            self.limits,
        )
        self.proxy = EgressProxy(
            config,
            resolver=self.resolver or self._resolve,
            connector=self.connector or self._connect,
        )
        await self.proxy.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.proxy.close()
        self.upstream.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.upstream.wait_closed(), 2)

    def port(self, name: str = "research") -> int:
        return self.proxy.bound(name)[1]


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def connect_line(host: str, version: str = "HTTP/1.1") -> bytes:
    return f"CONNECT {host} {version}\r\nHost: {host}\r\n\r\n".encode()


async def exchange(port: int, data: bytes) -> bytes:
    """Send ``data``, half-close, read until the proxy closes."""
    reader, writer = await asyncio.open_connection(LOOP, port)
    try:
        writer.write(data)
        await writer.drain()
        writer.write_eof()
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


def status_of(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


async def logged(caplog: pytest.LogCaptureFixture, count: int = 1) -> list[re.Match[str]]:
    for _ in range(200):
        lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        matches = [m for line in lines if (m := LOG_LINE.fullmatch(line))]
        if len(matches) >= count:
            return matches
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} log lines, got {lines}")


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)


# --- allowlists ---------------------------------------------------------------------------


def test_research_allowlist_matches_design_and_the_existing_clients() -> None:
    from api import openrouter_client
    from api.research import egress

    expected = {
        *egress.HOSTS,
        openrouter_client.HOST,
        "huggingface.co",
        "auth.docker.io",
        "registry-1.docker.io",
        "api.osv.dev",
        "api.github.com",
    }
    assert RESEARCH.hosts == expected
    assert RESEARCH.wildcard_suffixes == ("hf.co",)
    assert len(egress_allowlists.LITERATURE_HOSTS | {openrouter_client.HOST}) == 7  # ADR-016
    assert DASHBOARD.hosts == {"openrouter.ai"}
    assert DASHBOARD.wildcard_suffixes == ()


@pytest.mark.parametrize(
    ("allowlist", "host", "allowed"),
    [
        (RESEARCH, "cdn-lfs.hf.co", True),
        (RESEARCH, "cas-bridge.xethub.hf.co", True),
        (RESEARCH, "CDN-LFS.HF.CO", True),
        (RESEARCH, "hf.co", False),
        (RESEARCH, ".hf.co", False),
        (RESEARCH, "evilhf.co", False),
        (RESEARCH, "cdn.hf.co.example.com", False),
        (RESEARCH, "huggingface.co.example.com", False),
        (RESEARCH, "sub.huggingface.co", False),
        (RESEARCH, "eutils.ncbi.nlm.nih.gov", True),
        (RESEARCH, "ncbi.nlm.nih.gov", False),
        (DASHBOARD, "openrouter.ai", True),
        (DASHBOARD, "api.openrouter.ai", False),
        (DASHBOARD, "cdn-lfs.hf.co", False),
        (DASHBOARD, "huggingface.co", False),
        (DASHBOARD, "api.crossref.org", False),
    ],
)
def test_allowlist_exact_match_and_one_wildcard(
    allowlist: Allowlist, host: str, allowed: bool
) -> None:
    assert allowlist.allows(host) is allowed


# --- request parsing over the wire -----------------------------------------------------------


@pytest.mark.parametrize(
    ("listener", "host"),
    [
        ("research", "api.crossref.org"),
        ("research", "openrouter.ai"),
        ("research", "cdn-lfs.hf.co"),
        ("research", "registry-1.docker.io"),
        ("dashboard", "openrouter.ai"),
        ("dashboard", "OpenRouter.AI"),
    ],
)
def test_allowed_host_is_tunnelled(caplog, listener: str, host: str) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port(listener), connect_line(f"{host}:443"))
            assert response.startswith(b"HTTP/1.1 200 ")
            assert h.resolved == [host.lower()]
            assert h.dialled == [(PUBLIC, 443)]
            match = (await logged(caplog))[0]
            assert match.group(1, 2, 3) == (listener, host.lower(), "closed")

    run(scenario())


@pytest.mark.parametrize(
    ("listener", "host"),
    [
        ("dashboard", "api.crossref.org"),
        ("dashboard", "huggingface.co"),
        ("dashboard", "cdn-lfs.hf.co"),
        ("dashboard", "auth.docker.io"),
        ("research", "example.com"),
        ("research", "host.docker.internal"),
        ("research", "hf.co"),
        ("research", "openrouter.ai.example.com"),
    ],
)
def test_host_outside_the_listener_allowlist_is_refused(caplog, listener: str, host: str) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port(listener), connect_line(f"{host}:443"))
            assert status_of(response) == 403
            assert h.resolved == [] and h.dialled == []
            assert (await logged(caplog))[0].group(2, 3) == (host, "host_not_allowed")

    run(scenario())


@pytest.mark.parametrize(
    "target",
    [
        "1.1.1.1:443",
        "192.168.65.254:443",
        "127.0.0.1:443",
        "127.1:443",
        "0x7f.1:443",
        "2130706433:443",
        "[::1]:443",
        "::1:443",
        "[2606:4700::1111]:443",
    ],
)
def test_ip_literals_are_refused_before_resolution(target: str) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port("research"), connect_line(target))
            assert status_of(response) == 403
            assert h.resolved == [] and h.dialled == []

    run(scenario())


@pytest.mark.parametrize("target", ["openrouter.ai:80", "openrouter.ai:8443", "openrouter.ai:0443"])
def test_only_port_443(caplog, target: str) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port("dashboard"), connect_line(target))
            assert status_of(response) == 403
            assert h.resolved == []
            assert (await logged(caplog))[0].group(3) == "port_not_allowed"

    run(scenario())


@pytest.mark.parametrize(
    ("raw", "status"),
    [
        (b"GET http://openrouter.ai/ HTTP/1.1\r\nHost: openrouter.ai\r\n\r\n", 405),
        (b"POST /x HTTP/1.1\r\n\r\n", 405),
        (b"connect openrouter.ai:443 HTTP/1.1\r\n\r\n", 405),
        (b"CONNECT openrouter.ai:443 HTTP/2.0\r\n\r\n", 400),
        (b"CONNECT openrouter.ai:443\r\n\r\n", 400),
        (b"CONNECT openrouter.ai HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT :443 HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT  openrouter.ai:443 HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT openrouter.ai.:443 HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT open_router.ai:443 HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT openrouter.ai/x:443 HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT \xc3\xa9.ai:443 HTTP/1.1\r\n\r\n", 400),
        (b"\r\n\r\n", 400),
    ],
)
def test_malformed_or_other_methods_are_refused(raw: bytes, status: int) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port("dashboard"), raw)
            assert status_of(response) == status
            assert h.resolved == [] and h.dialled == []

    run(scenario())


def test_http_1_0_and_bare_lf_requests_are_accepted() -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(
                h.port("dashboard"), b"CONNECT openrouter.ai:443 HTTP/1.0\nHost: x\n\n"
            )
            assert response.startswith(b"HTTP/1.1 200 ")

    run(scenario())


# --- resolution ------------------------------------------------------------------------------

REFUSED_ADDRESSES = [
    # RFC 1918, including the Docker bridge pool and host gateways
    "10.1.2.3",
    "172.16.0.1",
    "172.17.0.1",
    "172.31.255.254",
    "192.168.1.10",
    # Docker Desktop: host.docker.internal and its gateway
    "192.168.65.254",
    "192.168.65.1",
    # loopback, link-local, shared, "this network", IETF protocol, benchmarking
    "127.0.0.1",
    "127.255.0.1",
    "169.254.169.254",
    "100.64.0.1",
    "100.127.255.254",
    "0.0.0.0",
    "0.1.2.3",
    "192.0.0.8",
    "192.0.0.170",
    "192.0.2.1",
    "198.18.0.1",
    "198.19.255.254",
    # multicast, reserved, broadcast
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    # IPv4-mapped forms are normalised, then refused on the IPv4 rule
    "::ffff:192.168.65.254",
    "::ffff:127.0.0.1",
    "::ffff:10.0.0.1",
    "::ffff:169.254.169.254",
    # any other IPv6 (IPv6 is off): NAT64, 6to4, Teredo, loopback, link-local, ULA, global
    "64:ff9b::7f00:1",
    "64:ff9b::c0a8:41fe",
    "64:ff9b::101:101",
    "2002:a00:1::1",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "::",
    "::1",
    "fe80::1",
    "fe80::1%1",
    "fd00::1",
    "ff02::1",
    "2606:4700::6810:1",
    "not-an-address",
]


@pytest.mark.parametrize("address", REFUSED_ADDRESSES)
def test_every_refused_range_after_resolution(caplog, address: str) -> None:
    async def scenario() -> None:
        async with Harness({"openrouter.ai": [address]}) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 403
            assert h.resolved == ["openrouter.ai"]
            assert h.dialled == []
            match = (await logged(caplog))[0]
            assert match.group(2, 3) == ("openrouter.ai", "address_refused")
            assert address not in match.group(0)

    run(scenario())


@pytest.mark.parametrize("address", ["1.1.1.1", "8.8.4.4", "104.18.2.3", "::ffff:1.1.1.1"])
def test_global_addresses_pass_the_check(address: str) -> None:
    assert address_refused(address) is False


def test_docker_subnet_from_the_environment_is_refused() -> None:
    config = config_from_env({**BASE_ENV, "PHI_DOCKER_SUBNET": "8.8.4.0/24, 1.1.1.1"})
    assert address_refused("8.8.4.4", config.refused) is True
    assert address_refused("::ffff:1.1.1.1", config.refused) is True
    assert address_refused("8.8.8.8", config.refused) is False


def test_mapped_address_is_normalised_before_dialling() -> None:
    async def scenario() -> None:
        async with Harness({"openrouter.ai": ["::ffff:1.1.1.1", PUBLIC]}) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert response.startswith(b"HTTP/1.1 200 ")
            assert h.dialled == [(PUBLIC, 443)]

    run(scenario())


def test_system_resolver_asks_for_ipv4_only() -> None:
    async def scenario() -> list[str]:
        loop = asyncio.get_running_loop()

        async def fake_getaddrinfo(host, port, **kwargs):
            calls.append((host, port, kwargs))
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port)),
            ]

        loop.getaddrinfo = fake_getaddrinfo  # no real DNS lookup
        return await egress_proxy.system_resolver("openrouter.ai")

    calls: list = []
    assert run(scenario()) == [PUBLIC]
    assert calls[0][:2] == ("openrouter.ai", 443)
    assert calls[0][2]["family"] == socket.AF_INET


def test_one_refused_address_among_several_refuses_the_name() -> None:
    async def scenario() -> None:
        async with Harness({"api.crossref.org": [PUBLIC, "192.168.65.254"]}) as h:
            response = await exchange(h.port("research"), connect_line("api.crossref.org:443"))
            assert status_of(response) == 403
            assert h.dialled == []

    run(scenario())


def test_configured_host_gateway_address_is_refused() -> None:
    async def scenario() -> None:
        refused = (ipaddress.IPv4Network("1.1.1.0/24"),)
        async with Harness(refused=refused) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 403
            assert h.dialled == []

    run(scenario())


def test_connects_to_the_checked_address_in_order() -> None:
    async def scenario() -> None:
        harness: Harness

        async def connector(address: str, port: int):
            harness.dialled.append((address, port))
            if address == "8.8.4.4":
                raise ConnectionRefusedError
            return await asyncio.open_connection(LOOP, harness.upstream_port)

        harness = Harness({"openrouter.ai": ["8.8.4.4", PUBLIC]}, connector=connector)
        async with harness as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert response.startswith(b"HTTP/1.1 200 ")
            assert h.dialled == [("8.8.4.4", 443), (PUBLIC, 443)]

    run(scenario())


def test_resolver_failure_empty_answer_and_timeout_are_502(caplog) -> None:
    async def failing(host: str) -> list[str]:
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    async def slow(host: str) -> list[str]:
        await asyncio.sleep(10)
        return [PUBLIC]

    async def scenario() -> None:
        for resolver in (failing, slow):
            async with Harness(resolver=resolver, limits=Limits(resolve_timeout=0.2)) as h:
                response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
                assert status_of(response) == 502
        async with Harness({"openrouter.ai": []}) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 502
        codes = {m.group(3) for m in await logged(caplog, 3)}
        assert codes == {"resolve_failed"}

    run(scenario())


def test_connect_failure_is_502_and_connect_timeout_is_504(caplog) -> None:
    async def refused(address: str, port: int):
        raise ConnectionRefusedError

    async def hangs(address: str, port: int):
        await asyncio.sleep(10)

    async def scenario() -> None:
        async with Harness(connector=refused) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 502
        async with Harness(connector=hangs, limits=Limits(connect_timeout=0.2)) as h:
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 504
        codes = [m.group(3) for m in await logged(caplog, 2)]
        assert codes == ["connect_failed", "connect_timeout"]

    run(scenario())


# --- tunnel ----------------------------------------------------------------------------------


def test_tunnel_relays_both_ways_and_passes_the_half_close_on(caplog) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            reader, writer = await asyncio.open_connection(LOOP, h.port("research"))
            writer.write(connect_line("api.openalex.org:443"))
            await writer.drain()
            assert await reader.readuntil(b"\r\n\r\n") == (
                b"HTTP/1.1 200 Connection established\r\n\r\n"
            )
            assert await reader.readline() == b"HELLO\n"
            writer.write(b"x" * 100_000)
            await writer.drain()
            writer.write_eof()  # upstream sees EOF, then still answers
            rest = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            assert rest == b"ECHO:" + b"x" * 100_000
            assert h.upstream_received == [b"x" * 100_000]
            match = (await logged(caplog))[0]
            assert match.group(3) == "closed"
            assert (int(match.group(4)), int(match.group(5))) == (100_000, 6 + 5 + 100_000)

    run(scenario())


def test_bytes_sent_with_the_head_are_forwarded() -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(
                h.port("dashboard"), connect_line("openrouter.ai:443") + b"early-client-hello"
            )
            assert response.endswith(b"HELLO\nECHO:early-client-hello")

    run(scenario())


def test_idle_tunnel_is_closed(caplog) -> None:
    async def scenario() -> None:
        async with Harness(limits=Limits(idle_timeout=0.3)) as h:
            reader, writer = await asyncio.open_connection(LOOP, h.port("dashboard"))
            writer.write(connect_line("openrouter.ai:443"))
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            assert await reader.readline() == b"HELLO\n"
            assert await asyncio.wait_for(reader.read(), 5) == b""  # closed by the proxy
            writer.close()
            await asyncio.wait_for(h.upstream_closed.wait(), 5)
            assert (await logged(caplog))[0].group(3) == "idle_timeout"

    run(scenario())


def test_proxy_close_ends_open_tunnels() -> None:
    async def scenario() -> None:
        async with Harness() as h:
            reader, writer = await asyncio.open_connection(LOOP, h.port("dashboard"))
            writer.write(connect_line("openrouter.ai:443"))
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            assert await reader.readline() == b"HELLO\n"
            await asyncio.wait_for(h.proxy.close(), 5)
            assert await asyncio.wait_for(reader.read(), 5) == b""
            writer.close()

    run(scenario())


# --- limits ----------------------------------------------------------------------------------


def test_connection_cap_per_listener(caplog) -> None:
    async def scenario() -> None:
        async with Harness(limits=Limits(max_connections=1)) as h:
            _held_reader, held = await asyncio.open_connection(LOOP, h.port("dashboard"))
            for _ in range(100):
                if h.proxy._active["dashboard"] == 1:
                    break
                await asyncio.sleep(0.01)
            response = await exchange(h.port("dashboard"), connect_line("openrouter.ai:443"))
            assert status_of(response) == 503
            # The other listener has its own cap.
            other = await exchange(h.port("research"), connect_line("openrouter.ai:443"))
            assert other.startswith(b"HTTP/1.1 200 ")
            held.close()
            codes = [m.group(3) for m in await logged(caplog, 2)]
            assert "busy" in codes

    run(scenario())


@pytest.mark.parametrize(
    "raw",
    [
        b"CONNECT " + b"a" * 1100 + b".org:443 HTTP/1.1\r\n\r\n",
        connect_line("openrouter.ai:443").replace(b"\r\n\r\n", b"\r\nX-A: 1" * 33 + b"\r\n\r\n"),
        b"CONNECT openrouter.ai:443 HTTP/1.1\r\n"
        + b"".join(b"X-Pad: " + b"p" * 1000 + b"\r\n" for _ in range(9))
        + b"\r\n",
        b"CONNECT openrouter.ai:443 HTTP/1.1\r\nX-Long: " + b"z" * 20_000 + b"\r\n\r\n",
    ],
    ids=["long-request-line", "too-many-headers", "head-over-8k", "header-line-over-limit"],
)
def test_head_size_limits(raw: bytes) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(h.port("dashboard"), raw)
            assert status_of(response) == 431
            assert h.resolved == []

    run(scenario())


def test_slow_head_times_out(caplog) -> None:
    async def scenario() -> None:
        async with Harness(limits=Limits(head_timeout=0.2)) as h:
            reader, writer = await asyncio.open_connection(LOOP, h.port("dashboard"))
            writer.write(b"CONNECT openrouter.ai:443 HTTP/1.1\r\n")  # never ends the head
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            assert status_of(response) == 408
            assert (await logged(caplog))[0].group(3) == "head_timeout"

    run(scenario())


def test_tcp_probe_is_logged_at_debug_only(caplog) -> None:
    async def scenario() -> None:
        async with Harness() as h:
            _reader, writer = await asyncio.open_connection(LOOP, h.port("research"))
            writer.close()
            match = (await logged(caplog))[0]
            assert match.group(3) == "empty"
        records = [r for r in caplog.records if r.name == LOGGER]
        assert all(r.levelno == logging.DEBUG for r in records)

    run(scenario())


# --- logs ------------------------------------------------------------------------------------


def test_logs_carry_no_path_header_or_payload(caplog) -> None:
    canary = "CANARY7f3e"
    head = (
        f"CONNECT openrouter.ai:443 HTTP/1.1\r\nHost: openrouter.ai\r\n"
        f"Proxy-Authorization: Basic {canary}\r\nUser-Agent: {canary}\r\n\r\n"
    ).encode()
    refused = [
        f"GET https://openrouter.ai/{canary}/path?q={canary} HTTP/1.1\r\n\r\n".encode(),
        f"CONNECT {canary}/x:443 HTTP/1.1\r\n\r\n".encode(),
        f"CONNECT openrouter.ai:443/{canary} HTTP/1.1\r\n\r\n".encode(),
        f"CONNECT x.{canary.lower()}.org:443 HTTP/1.1\r\nCookie: {canary}\r\n\r\n".encode(),
    ]

    async def scenario() -> None:
        async with Harness() as h:
            response = await exchange(
                h.port("dashboard"), head + f"GET /{canary} HTTP/1.1\r\n".encode()
            )
            assert response.startswith(b"HTTP/1.1 200 ")
            for raw in refused:
                assert status_of(await exchange(h.port("research"), raw)) in (400, 403, 405)
            matches = await logged(caplog, 1 + len(refused))
        lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        assert all(LOG_LINE.fullmatch(line) for line in lines)
        hosts = {m.group(2) for m in matches}
        # Only the denied, well-formed name is logged; it is a host, not a path or header.
        assert hosts == {"openrouter.ai", "-", f"x.{canary.lower()}.org"}
        joined = "\n".join(lines)
        assert canary not in joined
        assert "/path" not in joined and "Basic" not in joined and "Cookie" not in joined

    run(scenario())


# --- configuration and entry point -----------------------------------------------------------

BASE_ENV = {
    "PHI_EGRESS_RESEARCH_ADDRESS": "172.29.40.2",
    "PHI_EGRESS_DASHBOARD_ADDRESS": "172.29.41.2",
}


def test_config_from_env_defaults() -> None:
    config = config_from_env(BASE_ENV)
    research, dashboard = config.listeners
    assert (research.name, research.address, research.port) == ("research", "172.29.40.2", 3128)
    assert research.allowlist is RESEARCH
    assert (dashboard.name, dashboard.address, dashboard.port) == ("dashboard", "172.29.41.2", 3129)
    assert dashboard.allowlist is DASHBOARD
    assert config.refused == ()
    assert config.limits == Limits()
    assert config.limits.idle_timeout == 300.0


def test_config_from_env_optional_values() -> None:
    config = config_from_env(
        {
            **BASE_ENV,
            "PHI_EGRESS_RESEARCH_PORT": "13128",
            "PHI_EGRESS_DASHBOARD_PORT": "13129",
            "PHI_DOCKER_SUBNET": "203.0.113.7, 198.51.100.0/24",
            "PHI_EGRESS_MAX_CONNECTIONS": "16",
        }
    )
    assert [listener.port for listener in config.listeners] == [13128, 13129]
    assert config.refused == (
        ipaddress.ip_network("203.0.113.7/32"),
        ipaddress.ip_network("198.51.100.0/24"),
    )
    assert config.limits.max_connections == 16


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"PHI_EGRESS_RESEARCH_ADDRESS": ""}, "research_address_invalid"),
        ({"PHI_EGRESS_RESEARCH_ADDRESS": "0.0.0.0"}, "research_address_invalid"),
        ({"PHI_EGRESS_RESEARCH_ADDRESS": "egress-proxy"}, "research_address_invalid"),
        ({"PHI_EGRESS_DASHBOARD_ADDRESS": "::"}, "dashboard_address_invalid"),
        ({"PHI_EGRESS_DASHBOARD_ADDRESS": "172.29.41.0/29"}, "dashboard_address_invalid"),
        ({"PHI_EGRESS_RESEARCH_PORT": "70000"}, "research_port_invalid"),
        ({"PHI_EGRESS_DASHBOARD_PORT": "-1"}, "dashboard_port_invalid"),
        ({"PHI_DOCKER_SUBNET": "gateway"}, "docker_subnet_invalid"),
        ({"PHI_DOCKER_SUBNET": "fd00::/8"}, "docker_subnet_invalid"),
        ({"PHI_EGRESS_MAX_CONNECTIONS": "0"}, "max_connections_invalid"),
        (
            {"PHI_EGRESS_DASHBOARD_ADDRESS": "172.29.40.2", "PHI_EGRESS_DASHBOARD_PORT": "3128"},
            "listeners_overlap",
        ),
    ],
)
def test_config_from_env_refuses_bad_values(override: dict[str, str], code: str) -> None:
    env = {**BASE_ENV, **override}
    with pytest.raises(ConfigError) as caught:
        config_from_env(env)
    assert caught.value.code == code


def test_config_requires_both_addresses() -> None:
    with pytest.raises(ConfigError):
        config_from_env({"PHI_EGRESS_RESEARCH_ADDRESS": "172.29.40.2"})


def test_main_exit_codes_for_config_and_check(monkeypatch, capsys) -> None:
    for key in [k for k in os.environ if k.startswith(("PHI_EGRESS_", "PHI_DOCKER_"))]:
        monkeypatch.delenv(key)
    assert egress_proxy.main([]) == 2
    assert "research_address_invalid" in capsys.readouterr().err

    listening = [socket.create_server((LOOP, 0)) for _ in range(2)]
    try:
        ports = [s.getsockname()[1] for s in listening]
        monkeypatch.setenv("PHI_EGRESS_RESEARCH_ADDRESS", LOOP)
        monkeypatch.setenv("PHI_EGRESS_DASHBOARD_ADDRESS", LOOP)
        monkeypatch.setenv("PHI_EGRESS_RESEARCH_PORT", str(ports[0]))
        monkeypatch.setenv("PHI_EGRESS_DASHBOARD_PORT", str(ports[1]))
        assert egress_proxy.main(["--check"]) == 0
        listening[1].close()
        assert egress_proxy.main(["--check"]) == 1
        assert "dashboard_unreachable" in capsys.readouterr().err
    finally:
        for s in listening:
            s.close()


def test_module_entry_point_refuses_missing_config() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PHI_EGRESS_", "PHI_DOCKER_"))}
    env["PYTHONPATH"] = str(SRC)
    result = subprocess.run(
        [sys.executable, "-m", "api.platform.egress_proxy"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr.strip() == "egress-proxy: research_address_invalid"
