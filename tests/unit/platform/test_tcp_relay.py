"""CONT-27: receiver TCP relay (CONTAINER_PLATFORM.md 3.2). Loopback sockets and fake upstreams
on ephemeral ports only; nothing here connects to a real receiver."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import socket
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Self

import pytest

from api.platform import tcp_relay
from api.platform.tcp_relay import ConfigError, Relay, RelayConfig, config_from_env

LOOPBACK = "127.0.0.1"
UNSPECIFIED = str(ipaddress.IPv4Address(0))  # the refused bind-all address
CANARY = b"CANARY-upload-token-7f3a9 Bearer synthetic-secret"
SRC = Path(__file__).resolve().parents[3] / "src"

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class Upstream:
    """A fake receiver on an ephemeral loopback port that records what it saw."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.connections = 0
        self.received: list[bytes] = []
        self.server: asyncio.Server | None = None

    async def __aenter__(self) -> Self:
        async def wrapped(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connections += 1
            try:
                await self.handler(reader, writer)
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.transport.abort()

        self.server = await asyncio.start_server(wrapped, LOOPBACK, 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    @property
    def port(self) -> int:
        assert self.server is not None
        return self.server.sockets[0].getsockname()[1]


async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()
    await asyncio.sleep(0.2)


def config(port: int, **overrides: object) -> RelayConfig:
    values: dict[str, object] = {
        "listen_hosts": (LOOPBACK,),
        "listen_port": 0,
        "target_host": LOOPBACK,
        "target_port": port,
        "max_connections": 64,
        "idle_timeout": 30.0,
        "connect_timeout": 5.0,
    }
    values.update(overrides)
    return RelayConfig(**values)  # type: ignore[arg-type]


class RecordingConnector:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> tcp_relay.Streams:
        self.calls.append((host, port))
        return await asyncio.open_connection(host, port)


async def started(cfg: RelayConfig, connect: tcp_relay.Connector | None = None) -> Relay:
    relay = Relay(cfg, connect=connect)
    await relay.start()
    return relay


async def dial(relay: Relay) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    host, port = relay.addresses[0]
    return await asyncio.open_connection(host, port)


async def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def run(coro: Awaitable[None]) -> None:
    asyncio.run(asyncio.wait_for(coro, 60))  # type: ignore[arg-type]


# --- bytes pass untouched ---------------------------------------------------------------------


def test_bytes_pass_untouched_both_ways() -> None:
    payload = bytes(range(256)) * 64 + b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + CANARY

    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port))
            try:
                reader, writer = await dial(relay)
                writer.write(payload)
                await writer.drain()
                writer.write_eof()
                assert await reader.read() == payload
                writer.close()
            finally:
                await relay.close()

    run(body())


def test_eight_mib_upload_passes_intact() -> None:
    payload = os.urandom(8 * 1024 * 1024)
    seen = hashlib.sha256()
    sizes: list[int] = []

    async def sink(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        total = 0
        while data := await reader.read(65536):
            seen.update(data)
            total += len(data)
        sizes.append(total)
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        await writer.drain()
        writer.write_eof()
        await asyncio.sleep(0.2)

    async def body() -> None:
        async with Upstream(sink) as upstream:
            relay = await started(config(upstream.port))
            try:
                reader, writer = await dial(relay)
                writer.write(payload)
                await writer.drain()
                writer.write_eof()
                assert await reader.read() == b"HTTP/1.1 200 OK\r\n\r\n"
                writer.close()
                await wait_for(lambda: relay.codes.get("closed") == 1)
            finally:
                await relay.close()

    run(body())
    assert sizes == [len(payload)]
    assert seen.digest() == hashlib.sha256(payload).digest()


# --- fixed target -----------------------------------------------------------------------------


def test_target_comes_from_config_never_from_client_bytes() -> None:
    connector = RecordingConnector()
    attempts = [
        b"CONNECT example.org:443 HTTP/1.1\r\nHost: example.org:443\r\n\r\n",
        b"GET http://192.168.65.254:3110/ HTTP/1.1\r\nHost: 127.0.0.1:3110\r\n\r\n",
        b"PROXY TCP4 10.0.0.1 10.0.0.2 1 3110\r\n",
    ]

    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port), connector)
            try:
                for attempt in attempts:
                    reader, writer = await dial(relay)
                    writer.write(attempt)
                    writer.write_eof()
                    assert await reader.read() == attempt
                    writer.close()
                assert upstream.connections == len(attempts)
            finally:
                await relay.close()
            assert connector.calls == [(LOOPBACK, upstream.port)] * len(attempts)

    run(body())


def test_default_target_is_receiver_8743() -> None:
    cfg = config_from_env({"PHI_RELAY_LISTEN": "172.29.31.10"})
    assert (cfg.target_host, cfg.target_port) == ("receiver", 8743)
    assert cfg.listen_port == 8743


def test_probe_without_bytes_never_dials_upstream() -> None:
    connector = RecordingConnector()

    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port), connector)
            try:
                port = relay.addresses[0][1]
                assert await asyncio.to_thread(tcp_relay.check, config(0, listen_port=port)) == 0
                await wait_for(lambda: relay.codes.get("no_data") == 1)
            finally:
                await relay.close()
            assert connector.calls == []
            assert upstream.connections == 0

    run(body())


# --- half-close -------------------------------------------------------------------------------


def test_half_close_passes_eof_and_keeps_the_other_direction() -> None:
    saw_eof = asyncio.Event()

    async def reply_after_eof(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.read()  # until the client's EOF arrives through the relay
        saw_eof.set()
        await asyncio.sleep(0.1)
        writer.write(b"reply-after-eof:" + request)
        await writer.drain()
        writer.write_eof()
        await asyncio.sleep(0.2)

    async def body() -> None:
        async with Upstream(reply_after_eof) as upstream:
            relay = await started(config(upstream.port))
            try:
                reader, writer = await dial(relay)
                writer.write(b"request")
                await writer.drain()
                writer.write_eof()
                await asyncio.wait_for(saw_eof.wait(), 5)
                assert await reader.read() == b"reply-after-eof:request"
                writer.close()
                await wait_for(lambda: relay.codes.get("closed") == 1)
            finally:
                await relay.close()

    run(body())


def test_upstream_half_close_reaches_client_and_client_can_still_send() -> None:
    got: list[bytes] = []

    async def banner_then_read(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(5)
        writer.write(b"bye")
        await writer.drain()
        writer.write_eof()  # upstream stops sending, keeps reading
        got.append(await reader.read())

    async def body() -> None:
        async with Upstream(banner_then_read) as upstream:
            relay = await started(config(upstream.port))
            try:
                reader, writer = await dial(relay)
                writer.write(b"hello")
                await writer.drain()
                assert await reader.read() == b"bye"  # EOF from upstream arrived
                writer.write(b"more-after-their-eof")
                await writer.drain()
                writer.write_eof()
                await wait_for(lambda: bool(got))
                writer.close()
            finally:
                await relay.close()

    run(body())
    assert got == [b"more-after-their-eof"]


# --- connection cap ---------------------------------------------------------------------------


def test_connection_cap_refuses_extra_connections_and_recovers() -> None:
    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port, max_connections=2))
            try:
                held = []
                for _ in range(2):
                    reader, writer = await dial(relay)
                    writer.write(b"x")
                    assert await reader.readexactly(1) == b"x"
                    held.append((reader, writer))
                assert relay.active == 2

                reader, writer = await dial(relay)
                try:
                    data = await asyncio.wait_for(reader.read(), 5)
                except ConnectionError:
                    data = b""
                assert data == b""
                assert relay.refused == 1
                writer.close()

                held[0][1].close()
                await wait_for(lambda: relay.active == 1)
                reader, writer = await dial(relay)
                writer.write(b"y")
                assert await reader.readexactly(1) == b"y"
                writer.close()
                for _, w in held[1:]:
                    w.close()
            finally:
                await relay.close()
            assert upstream.connections == 3

    run(body())


# --- idle timeout -----------------------------------------------------------------------------


def test_idle_connection_is_closed_on_both_sides() -> None:
    upstream_eof = asyncio.Event()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read()
        finally:
            upstream_eof.set()

    async def body() -> None:
        async with Upstream(silent) as upstream:
            relay = await started(config(upstream.port, idle_timeout=0.3))
            try:
                reader, writer = await dial(relay)
                writer.write(b"x")
                await writer.drain()
                try:
                    data = await asyncio.wait_for(reader.read(), 5)
                except ConnectionError:
                    data = b""
                assert data == b""
                await asyncio.wait_for(upstream_eof.wait(), 5)
                await wait_for(lambda: relay.codes.get("idle_timeout") == 1)
                writer.close()
            finally:
                await relay.close()

    run(body())


def test_idle_before_first_byte_is_closed_without_dialling() -> None:
    connector = RecordingConnector()

    async def body() -> None:
        relay = await started(config(9, idle_timeout=0.2), connector)
        try:
            reader, writer = await dial(relay)
            try:
                data = await asyncio.wait_for(reader.read(), 5)
            except ConnectionError:
                data = b""
            assert data == b""
            await wait_for(lambda: relay.codes.get("idle_timeout") == 1)
            writer.close()
        finally:
            await relay.close()
        assert connector.calls == []

    run(body())


def test_one_way_traffic_keeps_the_connection_alive() -> None:
    received = bytearray()

    async def sink(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            received.extend(data)
        writer.write(b"done")
        await writer.drain()
        writer.write_eof()
        await asyncio.sleep(0.2)

    async def body() -> None:
        async with Upstream(sink) as upstream:
            relay = await started(config(upstream.port, idle_timeout=0.3))
            try:
                reader, writer = await dial(relay)
                for _ in range(10):  # 1 s of uploads, upstream silent, idle limit 0.3 s
                    writer.write(b"chunk")
                    await writer.drain()
                    await asyncio.sleep(0.1)
                writer.write_eof()
                assert await reader.read() == b"done"
                writer.close()
                await wait_for(lambda: relay.codes.get("closed") == 1)
            finally:
                await relay.close()
            assert relay.codes.get("idle_timeout") is None

    run(body())
    assert bytes(received) == b"chunk" * 10


# --- backpressure -----------------------------------------------------------------------------


def test_backpressure_stops_reading_while_upstream_does_not_read() -> None:
    payload = os.urandom(64 * 1024 * 1024)
    release = asyncio.Event()
    seen = hashlib.sha256()
    sizes: list[int] = []

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await release.wait()
        total = 0
        while data := await reader.read(65536):
            seen.update(data)
            total += len(data)
        sizes.append(total)

    upstream_writers: list[asyncio.StreamWriter] = []

    async def recording(host: str, port: int) -> tcp_relay.Streams:
        streams = await asyncio.open_connection(host, port)
        upstream_writers.append(streams[1])
        return streams

    async def body() -> None:
        async with Upstream(slow) as upstream:
            relay = await started(config(upstream.port), recording)
            try:
                _reader, writer = await dial(relay)
                writer.write(payload)
                # The relay must not pull 64 MiB into memory while the upstream reads nothing:
                # its user-space buffer towards the upstream stays near one chunk. (The client's
                # own drain is no signal on Windows, where the kernel accepts the whole send.)
                await wait_for(lambda: bool(upstream_writers))
                peak = 0
                for _ in range(20):
                    await asyncio.sleep(0.05)
                    peak = max(peak, upstream_writers[0].transport.get_write_buffer_size())
                assert 0 < peak <= 4 * tcp_relay.CHUNK
                assert not sizes
                release.set()
                await asyncio.wait_for(writer.drain(), 30)
                writer.write_eof()
                await wait_for(lambda: bool(sizes), timeout=30)
                writer.close()
            finally:
                await relay.close()

    run(body())
    assert sizes == [len(payload)]
    assert seen.digest() == hashlib.sha256(payload).digest()


# --- upstream failures ------------------------------------------------------------------------


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def test_upstream_unavailable_closes_client(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="api.platform.tcp_relay")

    async def body() -> None:
        relay = await started(config(_closed_port()))
        try:
            reader, writer = await dial(relay)
            writer.write(CANARY)
            await writer.drain()
            try:
                data = await asyncio.wait_for(reader.read(), 10)
            except ConnectionError:
                data = b""
            assert data == b""
            await wait_for(lambda: relay.codes.get("upstream_unavailable") == 1, timeout=10)
            writer.close()
        finally:
            await relay.close()

    run(body())
    assert "code=upstream_unavailable" in caplog.text
    assert CANARY.decode() not in caplog.text


def test_upstream_connect_timeout() -> None:
    async def never(host: str, port: int) -> tcp_relay.Streams:
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    async def body() -> None:
        relay = await started(config(9, connect_timeout=0.2), never)
        try:
            reader, writer = await dial(relay)
            writer.write(b"x")
            await writer.drain()
            try:
                data = await asyncio.wait_for(reader.read(), 5)
            except ConnectionError:
                data = b""
            assert data == b""
            await wait_for(lambda: relay.codes.get("upstream_timeout") == 1)
            writer.close()
        finally:
            await relay.close()

    run(body())


# --- logging ----------------------------------------------------------------------------------


def test_logs_hold_codes_counts_and_durations_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port))
            try:
                reader, writer = await dial(relay)
                writer.write(CANARY)
                writer.write_eof()
                assert await reader.read() == CANARY
                writer.close()
                await wait_for(lambda: relay.codes.get("closed") == 1)
            finally:
                await relay.close()

    run(body())
    relay_records = [r for r in caplog.records if r.name == "api.platform.tcp_relay"]
    assert relay_records
    line = next(r.getMessage() for r in relay_records if "code=closed" in r.getMessage())
    assert f"bytes_up={len(CANARY)}" in line
    assert f"bytes_down={len(CANARY)}" in line
    assert "duration_ms=" in line
    assert LOOPBACK not in line
    for record in caplog.records:
        text = record.getMessage() + (record.exc_text or "")
        assert CANARY.decode() not in text
        assert "upload-token" not in text
        assert record.exc_info is None


def test_shutdown_closes_active_connections() -> None:
    async def body() -> None:
        async with Upstream(echo) as upstream:
            relay = await started(config(upstream.port))
            reader, writer = await dial(relay)
            writer.write(b"x")
            assert await reader.readexactly(1) == b"x"
            await relay.close()
            try:
                data = await asyncio.wait_for(reader.read(), 5)
            except ConnectionError:
                data = b""
            assert data == b""
            assert relay.codes.get("shutdown") == 1
            assert relay.active == 0
            writer.close()

    run(body())


# --- configuration and entry point ------------------------------------------------------------


def test_config_from_env_reads_every_variable() -> None:
    cfg = config_from_env(
        {
            "PHI_RELAY_LISTEN": "172.29.31.10, 127.0.0.1",
            "PHI_RELAY_PORT": "18743",
            "PHI_RELAY_TARGET_HOST": "receiver.relay-net",
            "PHI_RELAY_TARGET_PORT": "9443",
            "PHI_RELAY_MAX_CONNECTIONS": "8",
            "PHI_RELAY_IDLE_SECONDS": "30",
            "PHI_RELAY_CONNECT_SECONDS": "3",
        }
    )
    assert cfg == RelayConfig(
        listen_hosts=("172.29.31.10", "127.0.0.1"),
        listen_port=18743,
        target_host="receiver.relay-net",
        target_port=9443,
        max_connections=8,
        idle_timeout=30.0,
        connect_timeout=3.0,
    )


def test_config_defaults_match_the_design() -> None:
    cfg = config_from_env({"PHI_RELAY_LISTEN": "172.29.31.10"})
    assert cfg.max_connections == 64
    assert cfg.idle_timeout == 120.0
    assert cfg.connect_timeout == 10.0


@pytest.mark.parametrize(
    ("env", "variable"),
    [
        ({}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": ""}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": UNSPECIFIED}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "::"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "receiver"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "172.29.31.10,"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "127.0.0.1,127.0.0.1"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "224.0.0.1"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_LISTEN": "1.1.1.1,1.1.1.2,1.1.1.3,1.1.1.4,1.1.1.5"}, "PHI_RELAY_LISTEN"),
        ({"PHI_RELAY_PORT": "0"}, "PHI_RELAY_PORT"),
        ({"PHI_RELAY_PORT": "65536"}, "PHI_RELAY_PORT"),
        ({"PHI_RELAY_PORT": "87 43"}, "PHI_RELAY_PORT"),
        ({"PHI_RELAY_PORT": "-1"}, "PHI_RELAY_PORT"),
        ({"PHI_RELAY_TARGET_HOST": "receiver:8743"}, "PHI_RELAY_TARGET_HOST"),
        ({"PHI_RELAY_TARGET_HOST": "http://receiver"}, "PHI_RELAY_TARGET_HOST"),
        ({"PHI_RELAY_TARGET_HOST": UNSPECIFIED}, "PHI_RELAY_TARGET_HOST"),
        ({"PHI_RELAY_TARGET_HOST": "Receiver"}, "PHI_RELAY_TARGET_HOST"),
        ({"PHI_RELAY_TARGET_PORT": "70000"}, "PHI_RELAY_TARGET_PORT"),
        ({"PHI_RELAY_MAX_CONNECTIONS": "0"}, "PHI_RELAY_MAX_CONNECTIONS"),
        ({"PHI_RELAY_MAX_CONNECTIONS": "2000"}, "PHI_RELAY_MAX_CONNECTIONS"),
        ({"PHI_RELAY_IDLE_SECONDS": "0"}, "PHI_RELAY_IDLE_SECONDS"),
        ({"PHI_RELAY_IDLE_SECONDS": "1.5"}, "PHI_RELAY_IDLE_SECONDS"),
        ({"PHI_RELAY_CONNECT_SECONDS": "121"}, "PHI_RELAY_CONNECT_SECONDS"),
    ],
)
def test_config_refuses_bad_values(env: dict[str, str], variable: str) -> None:
    merged = {"PHI_RELAY_LISTEN": "172.29.31.10", **env} if variable != "PHI_RELAY_LISTEN" else env
    with pytest.raises(ConfigError) as caught:
        config_from_env(merged)
    assert caught.value.variable == variable


def test_main_refuses_bad_config_with_exit_2(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="api.platform.tcp_relay")
    assert tcp_relay.main([], {"PHI_RELAY_LISTEN": "not-an-address-CANARY"}) == 2
    assert "code=config_invalid variable=PHI_RELAY_LISTEN" in caplog.text
    assert "CANARY" not in caplog.text


def test_check_exit_codes() -> None:
    async def body() -> None:
        relay = await started(config(9))
        try:
            port = relay.addresses[0][1]
            env = {"PHI_RELAY_LISTEN": LOOPBACK, "PHI_RELAY_PORT": str(port)}
            assert await asyncio.to_thread(tcp_relay.main, ["--check"], env) == 0
        finally:
            await relay.close()
        env = {"PHI_RELAY_LISTEN": LOOPBACK, "PHI_RELAY_PORT": str(_closed_port())}
        assert await asyncio.to_thread(tcp_relay.main, ["--check"], env) == 1

    run(body())


def test_serve_stops_on_event_and_reports_bind_failure() -> None:
    async def body() -> None:
        stop = asyncio.Event()
        stop.set()
        assert await tcp_relay.serve(config(9), stop=stop) == 0

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
            taken.bind((LOOPBACK, 0))
            taken.listen()
            port = taken.getsockname()[1]
            assert await tcp_relay.serve(config(9, listen_port=port)) == 3

    run(body())


def test_module_entry_point_runs() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PHI_RELAY_")}
    env["PYTHONPATH"] = str(SRC)
    result = subprocess.run(  # noqa: S603, RUF100 - fixed interpreter and module, no shell
        [sys.executable, "-m", "api.platform.tcp_relay"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "code=config_invalid variable=PHI_RELAY_LISTEN" in result.stdout
