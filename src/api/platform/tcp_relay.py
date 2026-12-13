"""Receiver TCP relay (CONTAINER_PLATFORM.md 3.2, platform review M8; CONT-27).

``receiver-relay`` publishes the LAN port on ``edge-receiver`` and copies TCP bytes to the
receiver on the internal ``relay-net``, so the receiver itself has no route out.

- The target is fixed by configuration (``receiver:8743``). Nothing a client sends chooses it.
- No TLS termination and no parsing: bytes pass untouched, and the receiver terminates TLS.
- The upstream is dialled only after the client's first bytes arrive (TLS clients speak first),
  so a health probe that connects and closes never reaches the receiver.
- At most ``max_connections`` connections at once; more are accepted and closed at once.
- A connection with no bytes in either direction for ``idle_timeout`` seconds is closed.
- Half-close: an EOF from one side is passed on, and the other direction keeps flowing.
- Backpressure: each write waits for ``drain()``, so a slow peer stops reading on the other side.
- Logs carry fixed codes, counts and durations only. Payload bytes, addresses and exception text
  never reach a log line.

Standard library only. Entry point, with its configuration from the environment::

    python -m api.platform.tcp_relay            # serve until SIGTERM or SIGINT
    python -m api.platform.tcp_relay --check    # health check: TCP connect to the listener

Environment (see ``config_from_env``):

    PHI_RELAY_LISTEN           required; comma-separated IPv4 addresses to bind (no 0.0.0.0)
    PHI_RELAY_PORT             listen port, default 8743
    PHI_RELAY_TARGET_HOST      default ``receiver``; a host name or IPv4 address
    PHI_RELAY_TARGET_PORT      default 8743
    PHI_RELAY_MAX_CONNECTIONS  default 64 (1 to 1024)
    PHI_RELAY_IDLE_SECONDS     default 120 (1 to 3600)
    PHI_RELAY_CONNECT_SECONDS  default 10 (1 to 120)

Exit codes: 0 stopped (or check passed), 1 check failed, 2 configuration invalid, 3 bind failed.

Per-connection log codes: ``closed`` (both directions ended), ``no_data`` (closed before any
byte; DEBUG only, as the health check does this), ``idle_timeout``, ``upstream_unavailable``,
``upstream_timeout``, ``client_reset``, ``reset_up`` / ``reset_down`` (a socket error in the
client-to-receiver or receiver-to-client direction), ``shutdown`` and ``error``.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import os
import re
import signal
import socket
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

LOG = logging.getLogger("api.platform.tcp_relay")

CHUNK = 64 * 1024
EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_CONFIG = 2
EXIT_BIND = 3
REFUSED_LOG_INTERVAL = 10.0
CLOSE_GRACE = 5.0
CHECK_TIMEOUT = 3.0
MAX_LISTEN_HOSTS = 4

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*")

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
Connector = Callable[[str, int], Awaitable[Streams]]


class ConfigError(ValueError):
    """An environment variable is missing or invalid. Carries the variable name only."""

    def __init__(self, variable: str) -> None:
        super().__init__(f"config_invalid: {variable}")
        self.variable = variable


@dataclass(frozen=True)
class RelayConfig:
    listen_hosts: tuple[str, ...]
    listen_port: int = 8743
    target_host: str = "receiver"
    target_port: int = 8743
    max_connections: int = 64
    idle_timeout: float = 120.0
    connect_timeout: float = 10.0


def _int(environ: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise ConfigError(name)
    value = int(raw)
    if not low <= value <= high:
        raise ConfigError(name)
    return value


def _listen_host(raw: str) -> str:
    try:
        address = ipaddress.IPv4Address(raw)
    except ValueError:
        raise ConfigError("PHI_RELAY_LISTEN") from None
    if (
        address.is_unspecified
        or address.is_multicast
        or address == ipaddress.IPv4Address("255.255.255.255")
    ):
        raise ConfigError("PHI_RELAY_LISTEN")
    return str(address)


def _target_host(raw: str) -> str:
    try:
        address = ipaddress.IPv4Address(raw)
    except ValueError:
        if len(raw) > 253 or not _HOST_NAME.fullmatch(raw):
            raise ConfigError("PHI_RELAY_TARGET_HOST") from None
        return raw
    if address.is_unspecified or address.is_multicast:
        raise ConfigError("PHI_RELAY_TARGET_HOST")
    return str(address)


def config_from_env(environ: Mapping[str, str]) -> RelayConfig:
    """Read and validate the relay configuration. Raises ``ConfigError`` naming the variable."""
    parts = [part.strip() for part in environ.get("PHI_RELAY_LISTEN", "").split(",")]
    if not parts or any(not part for part in parts) or len(parts) > MAX_LISTEN_HOSTS:
        raise ConfigError("PHI_RELAY_LISTEN")
    hosts = tuple(_listen_host(part) for part in parts)
    if len(set(hosts)) != len(hosts):
        raise ConfigError("PHI_RELAY_LISTEN")
    return RelayConfig(
        listen_hosts=hosts,
        listen_port=_int(environ, "PHI_RELAY_PORT", 8743, 1, 65535),
        target_host=_target_host(environ.get("PHI_RELAY_TARGET_HOST", "").strip() or "receiver"),
        target_port=_int(environ, "PHI_RELAY_TARGET_PORT", 8743, 1, 65535),
        max_connections=_int(environ, "PHI_RELAY_MAX_CONNECTIONS", 64, 1, 1024),
        idle_timeout=float(_int(environ, "PHI_RELAY_IDLE_SECONDS", 120, 1, 3600)),
        connect_timeout=float(_int(environ, "PHI_RELAY_CONNECT_SECONDS", 10, 1, 120)),
    )


async def open_upstream(host: str, port: int) -> Streams:
    """Default connector: IPv4 only (IPv6 is off on every platform network, 2.3)."""
    return await asyncio.open_connection(host, port, family=socket.AF_INET, limit=CHUNK)


@dataclass
class _Flow:
    """Per-connection activity clock and byte counts (client to upstream, upstream to client)."""

    last: float
    sent: list[int] = field(default_factory=lambda: [0, 0])


async def _pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    flow: _Flow,
    index: int,
    initial: bytes = b"",
) -> None:
    loop = asyncio.get_running_loop()
    data = initial
    while True:
        if data:
            writer.write(data)
            flow.sent[index] += len(data)
            flow.last = loop.time()
            await writer.drain()
            flow.last = loop.time()
        data = await reader.read(CHUNK)
        if not data:
            break
    # Half-close: pass the EOF on and leave the other direction running.
    if writer.can_write_eof() and not writer.is_closing():
        writer.write_eof()


def _abort(writer: asyncio.StreamWriter | None) -> None:
    if writer is not None and not writer.transport.is_closing():
        writer.transport.abort()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), CLOSE_GRACE)
    except (OSError, TimeoutError):
        _abort(writer)


class Relay:
    """The listeners and the active connections. ``connect`` is injectable for tests."""

    def __init__(self, config: RelayConfig, *, connect: Connector | None = None) -> None:
        self.config = config
        self._connect = connect or open_upstream
        self._servers: list[asyncio.Server] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self.active = 0
        self.accepted = 0
        self.refused = 0
        self.codes: dict[str, int] = {}
        self._refused_logged_at: float | None = None

    @property
    def addresses(self) -> list[tuple[str, int]]:
        return [sock.getsockname()[:2] for server in self._servers for sock in server.sockets]

    async def start(self) -> None:
        try:
            for host in self.config.listen_hosts:
                server = await asyncio.start_server(
                    self._handle,
                    host,
                    self.config.listen_port,
                    family=socket.AF_INET,
                    limit=CHUNK,
                )
                self._servers.append(server)
        except BaseException:
            await self._close_servers()
            raise

    async def _close_servers(self) -> None:
        for server in self._servers:
            server.close()
        for server in self._servers:
            await server.wait_closed()

    async def close(self) -> None:
        for server in self._servers:
            server.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_servers()

    def _note_refused(self) -> None:
        self.refused += 1
        now = asyncio.get_running_loop().time()
        if self._refused_logged_at is None or now - self._refused_logged_at >= (
            REFUSED_LOG_INTERVAL
        ):
            self._refused_logged_at = now
            LOG.warning(
                "relay_refused code=cap_reached refused_total=%d active=%d",
                self.refused,
                self.active,
            )

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.active >= self.config.max_connections:
            self._note_refused()
            _abort(writer)
            return
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self.active += 1
        self.accepted += 1
        loop = asyncio.get_running_loop()
        started = loop.time()
        flow = _Flow(last=started)
        code = "error"
        try:
            code = await self._relay(reader, writer, flow)
        except asyncio.CancelledError:
            code = "shutdown"
        except Exception:  # noqa: BLE001 - a traceback could carry state; log a code only
            code = "error"
        finally:
            self.active -= 1
            if task is not None:
                self._tasks.discard(task)
            if code == "closed":
                await _close(writer)
            else:
                _abort(writer)
            self.codes[code] = self.codes.get(code, 0) + 1
            LOG.log(
                logging.DEBUG if code == "no_data" else logging.INFO,
                "relay_connection code=%s duration_ms=%d bytes_up=%d bytes_down=%d active=%d",
                code,
                int((loop.time() - started) * 1000),
                flow.sent[0],
                flow.sent[1],
                self.active,
            )

    async def _relay(
        self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter, flow: _Flow
    ) -> str:
        cfg = self.config
        loop = asyncio.get_running_loop()
        try:
            first = await asyncio.wait_for(client_r.read(CHUNK), cfg.idle_timeout)
        except TimeoutError:
            return "idle_timeout"
        except OSError:
            return "client_reset"
        if not first:
            return "no_data"
        try:
            # The target comes from configuration only, never from the client's bytes.
            up_r, up_w = await asyncio.wait_for(
                self._connect(cfg.target_host, cfg.target_port), cfg.connect_timeout
            )
        except TimeoutError:
            return "upstream_timeout"
        except OSError:
            return "upstream_unavailable"
        flow.last = loop.time()
        pumps = {
            asyncio.create_task(_pump(client_r, up_w, flow, 0, first)): "reset_up",
            asyncio.create_task(_pump(up_r, client_w, flow, 1)): "reset_down",
        }
        code = "closed"
        try:
            pending = set(pumps)
            while pending and code == "closed":
                remaining = flow.last + cfg.idle_timeout - loop.time()
                if remaining <= 0:
                    code = "idle_timeout"
                    break
                done, pending = await asyncio.wait(
                    pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if task.exception() is not None:
                        code = pumps[task]
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            if code == "closed":
                await _close(up_w)
            else:
                _abort(up_w)
        return code


def _exception_handler(loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
    """Replace asyncio's default handler, which would log reprs and tracebacks."""
    exc = context.get("exception")
    LOG.warning("relay_asyncio code=%s", type(exc).__name__ if exc is not None else "none")


async def serve(config: RelayConfig, *, stop: asyncio.Event | None = None) -> int:
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_exception_handler)
    relay = Relay(config)
    try:
        await relay.start()
    except OSError:
        LOG.error("relay_start code=bind_failed")
        return EXIT_BIND
    stop = stop or asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # Windows event loops have no signal handlers; the container is Linux.
    LOG.info(
        "relay_start code=listening listeners=%d max_connections=%d idle_seconds=%d",
        len(relay.addresses),
        config.max_connections,
        int(config.idle_timeout),
    )
    try:
        await stop.wait()
    finally:
        await relay.close()
        LOG.info(
            "relay_stop code=stopped accepted=%d refused=%d",
            relay.accepted,
            relay.refused,
        )
    return EXIT_OK


def check(config: RelayConfig) -> int:
    """Health check: a TCP connect to the first listener, closed without sending a byte."""
    try:
        with socket.create_connection(
            (config.listen_hosts[0], config.listen_port), timeout=CHECK_TIMEOUT
        ):
            pass
    except OSError:
        return EXIT_CHECK_FAILED
    return EXIT_OK


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m api.platform.tcp_relay",
        description="TCP pass-through from the receiver's LAN port to the receiver.",
    )
    parser.add_argument(
        "--check", action="store_true", help="connect to the listener once and exit 0 or 1"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        config = config_from_env(os.environ if environ is None else environ)
    except ConfigError as exc:
        LOG.error("relay_config code=config_invalid variable=%s", exc.variable)
        return EXIT_CONFIG
    if args.check:
        return check(config)
    try:
        return asyncio.run(serve(config))
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
