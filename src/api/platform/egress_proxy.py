"""Egress proxy: the platform's single way out to the internet (CONTAINER_PLATFORM.md 3.4; CONT-25).

A small asyncio HTTP CONNECT proxy, standard library only. Two listeners, each bound to its own
network address and holding its own allowlist (``egress_allowlists``):

  research   port 3128 on ``proxy-research``   (research-worker)
  dashboard  port 3129 on ``proxy-dashboard``  (dashboard: ``openrouter.ai`` only)

Rules:
  - Only ``CONNECT <host>:443 HTTP/1.x``. Every other method gets 405; any port but 443 gets 403.
  - The host must match the listener's allowlist exactly (or its one listed wildcard). IP
    literals, including inet_aton forms such as ``127.1`` or ``0x7f.1``, are refused.
  - The proxy resolves the name itself, IPv4 only (``AF_INET``; IPv6 is off on every network).
    Each answer is normalised (an IPv4-mapped IPv6 address becomes its IPv4 address; any other
    IPv6 address is refused). If any address is not ``is_global``, or is multicast, reserved,
    private, loopback or link-local, or lies in a refused range (0/8, 100.64/10, 192.0.0/24,
    198.18/15, the Docker ranges 172.16/12 and 192.168.65/24 that ``host.docker.internal`` and
    the host gateway resolve to, and the optional ``PHI_DOCKER_SUBNET`` list), the request is
    refused. The proxy then connects to a normalised address it checked, so DNS rebinding
    between check and connect does not apply.
  - No TLS inspection. Bytes are relayed as they are; a half-close is passed on with
    ``write_eof``. A tunnel with no bytes either way for 5 minutes is closed.
  - Limits: request head 8 KiB, 1 KiB per line, 32 header lines, 10 s to send the head, 5 s to
    resolve, 10 s to connect, a connection cap per listener.
  - One log line per connection: listener, host, decision code, bytes each way, duration.
    Header lines are read and discarded; paths, headers and tunnel bytes are never logged. A
    host that fails name syntax is logged as ``-``.

Entry point: ``python -m api.platform.egress_proxy [--check]`` (``config_from_env``). Exit codes:
0 stopped cleanly (or ``--check`` reached every listener), 1 ``--check`` failed, 2 invalid
configuration, 3 a listener could not bind.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import signal
import socket
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .egress_allowlists import DASHBOARD, DASHBOARD_PORT, RESEARCH, RESEARCH_PORT, Allowlist

LOG = logging.getLogger("api.platform.egress_proxy")

UPSTREAM_PORT = 443
CHUNK_BYTES = 65_536

Resolver = Callable[[str], Awaitable[Sequence[str]]]
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]
IPNetwork = ipaddress.IPv4Network

# Refused whatever ``is_global`` says (it already covers most of these).
REFUSED_NETWORKS: tuple[ipaddress.IPv4Network, ...] = tuple(
    ipaddress.IPv4Network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
# Docker: the default bridge and user-network pool, and Docker Desktop's internal network, where
# ``host.docker.internal`` (192.168.65.254) and the host gateway live. ``PHI_DOCKER_SUBNET`` adds
# the platform's own subnets if they are configured outside these.
DOCKER_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.65.0/24"),
)

STATUS: Mapping[str, tuple[int, str]] = {
    "bad_request": (400, "Bad Request"),
    "host_invalid": (400, "Bad Request"),
    "ip_literal": (403, "Forbidden"),
    "port_not_allowed": (403, "Forbidden"),
    "host_not_allowed": (403, "Forbidden"),
    "address_refused": (403, "Forbidden"),
    "method_not_allowed": (405, "Method Not Allowed"),
    "head_timeout": (408, "Request Timeout"),
    "head_too_large": (431, "Request Header Fields Too Large"),
    "resolve_failed": (502, "Bad Gateway"),
    "connect_failed": (502, "Bad Gateway"),
    "busy": (503, "Service Unavailable"),
    "connect_timeout": (504, "Gateway Timeout"),
}

_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?:{_LABEL}\.)+{_LABEL}")
# Last labels that inet_aton would read as a number (decimal, octal or hex).
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)")


class ConfigError(ValueError):
    """Invalid proxy configuration; ``code`` is a fixed string safe to print."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Refusal(Exception):
    def __init__(self, code: str, host: str = "-") -> None:
        super().__init__(code)
        self.code = code
        self.host = host


@dataclass(frozen=True)
class Listener:
    name: str
    address: str
    port: int
    allowlist: Allowlist


@dataclass(frozen=True)
class Limits:
    max_connections: int = 64
    head_timeout: float = 10.0
    resolve_timeout: float = 5.0
    connect_timeout: float = 10.0
    idle_timeout: float = 300.0
    max_line_bytes: int = 1_024
    max_head_bytes: int = 8_192
    max_header_lines: int = 32


@dataclass(frozen=True)
class Config:
    listeners: tuple[Listener, ...]
    refused: tuple[IPNetwork, ...] = ()
    limits: Limits = field(default_factory=Limits)


def normalise_address(address: str) -> ipaddress.IPv4Address | None:
    """The IPv4 address to check and dial, or None. IPv4-mapped IPv6 becomes IPv4; any other
    IPv6 address (IPv6 is off on every network) and unparseable input give None."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        return ip.ipv4_mapped
    return ip


def address_refused(address: str, extra: Iterable[IPNetwork] = ()) -> bool:
    """True when a resolved address must not be dialled."""
    ip = normalise_address(address)
    if ip is None or not ip.is_global:
        return True
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return True
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return True
    return any(ip in net for net in (*REFUSED_NETWORKS, *DOCKER_NETWORKS, *extra))


def parse_request_line(line: bytes, allowlist: Allowlist) -> str:
    """Return the allowed host of a ``CONNECT`` request line, or raise ``_Refusal``."""
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError:
        raise _Refusal("bad_request") from None
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    parts = text.split(" ")
    if not parts or not _TOKEN.fullmatch(parts[0]):
        raise _Refusal("bad_request")
    if parts[0] != "CONNECT":
        raise _Refusal("method_not_allowed")
    if len(parts) != 3 or parts[2] not in ("HTTP/1.1", "HTTP/1.0"):
        raise _Refusal("bad_request")
    host, sep, port = parts[1].rpartition(":")
    if not sep or not host or not port:
        raise _Refusal("bad_request")
    if host.startswith("[") or ":" in host:
        raise _Refusal("ip_literal")
    host = host.lower()
    if _is_ip_literal(host):
        raise _Refusal("ip_literal", host)
    if len(host) > 253 or not _HOSTNAME.fullmatch(host):
        raise _Refusal("host_invalid")
    if port != str(UPSTREAM_PORT):
        raise _Refusal("port_not_allowed", host)
    if not allowlist.allows(host):
        raise _Refusal("host_not_allowed", host)
    return host


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return bool(_NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1]))
    return True


async def system_resolver(host: str) -> list[str]:
    """Resolve ``host`` with the container's resolver, IPv4 only."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host,
        UPSTREAM_PORT,
        family=socket.AF_INET,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def direct_connector(
    address: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(address, port)


async def _close(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    with contextlib.suppress(OSError, RuntimeError):
        writer.close()
    with contextlib.suppress(OSError, RuntimeError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 5)


class EgressProxy:
    """Both listeners in one event loop. ``resolver`` and ``connector`` are injectable."""

    def __init__(
        self,
        config: Config,
        *,
        resolver: Resolver = system_resolver,
        connector: Connector = direct_connector,
    ) -> None:
        self._config = config
        self._limits = config.limits
        self._resolver = resolver
        self._connector = connector
        self._servers: dict[str, asyncio.Server] = {}
        self._active: dict[str, int] = {listener.name: 0 for listener in config.listeners}
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        try:
            for listener in self._config.listeners:
                self._servers[listener.name] = await asyncio.start_server(
                    lambda r, w, lst=listener: self._handle(lst, r, w),
                    listener.address,
                    listener.port,
                    limit=self._limits.max_head_bytes,
                )
        except BaseException:
            await self.close()
            raise

    def bound(self, name: str) -> tuple[str, int]:
        sockname = self._servers[name].sockets[0].getsockname()
        return str(sockname[0]), int(sockname[1])

    async def close(self) -> None:
        for server in self._servers.values():
            server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for server in self._servers.values():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(server.wait_closed(), 5)
        self._servers.clear()

    async def _handle(
        self, listener: Listener, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        started = time.monotonic()
        host, code, sent, received = "-", "empty", 0, 0
        upstream: asyncio.StreamWriter | None = None
        over_cap = self._active[listener.name] >= self._limits.max_connections
        self._active[listener.name] += 1
        try:
            try:
                if over_cap:
                    raise _Refusal("busy")
                line = await self._read_head(reader)
                host = parse_request_line(line, listener.allowlist)
                addresses = await self._resolve(host)
                up_reader, upstream = await self._connect(host, addresses)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                sent, received, code = await self._tunnel(reader, writer, up_reader, upstream)
            except _Refusal as refusal:
                code = refusal.code
                if refusal.host != "-":
                    host = refusal.host
                if code in STATUS:
                    await self._send_status(writer, code)
                    await self._linger(reader)
            except OSError:
                code = "reset"
            except Exception:  # noqa: BLE001 - one connection ends; asyncio never prints it
                code = "error"
        finally:
            self._active[listener.name] -= 1
            LOG.log(
                logging.DEBUG if code == "empty" else logging.INFO,
                "listener=%s host=%s code=%s up=%d down=%d ms=%d",
                listener.name,
                host,
                code,
                sent,
                received,
                int((time.monotonic() - started) * 1000),
            )
            await _close(upstream)
            await _close(writer)
            if task is not None:
                self._tasks.discard(task)

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes:
        limits = self._limits
        request_line: bytes | None = None
        total = header_lines = 0
        try:
            async with asyncio.timeout(limits.head_timeout):
                while True:
                    try:
                        line = await reader.readuntil(b"\n")
                    except asyncio.IncompleteReadError as exc:
                        empty = total == 0 and not exc.partial
                        raise _Refusal("empty" if empty else "bad_request") from None
                    except asyncio.LimitOverrunError:
                        raise _Refusal("head_too_large") from None
                    total += len(line)
                    if len(line) > limits.max_line_bytes or total > limits.max_head_bytes:
                        raise _Refusal("head_too_large")
                    if request_line is None:
                        request_line = line
                    elif line in (b"\r\n", b"\n"):
                        return request_line
                    else:
                        header_lines += 1
                        if header_lines > limits.max_header_lines:
                            raise _Refusal("head_too_large")
        except TimeoutError:
            raise _Refusal("head_timeout") from None

    async def _resolve(self, host: str) -> list[str]:
        try:
            async with asyncio.timeout(self._limits.resolve_timeout):
                addresses = list(dict.fromkeys(await self._resolver(host)))
        except (TimeoutError, OSError, UnicodeError):
            raise _Refusal("resolve_failed", host) from None
        if not addresses:
            raise _Refusal("resolve_failed", host)
        if any(address_refused(a, self._config.refused) for a in addresses):
            raise _Refusal("address_refused", host)
        return list(dict.fromkeys(str(normalise_address(a)) for a in addresses))

    async def _connect(
        self, host: str, addresses: Sequence[str]
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            async with asyncio.timeout(self._limits.connect_timeout):
                for address in addresses:
                    with contextlib.suppress(OSError):
                        return await self._connector(address, UPSTREAM_PORT)
        except TimeoutError:
            raise _Refusal("connect_timeout", host) from None
        raise _Refusal("connect_failed", host)

    async def _tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> tuple[int, int, str]:
        loop = asyncio.get_running_loop()
        counts = [0, 0]
        last = [loop.time()]

        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter, slot: int) -> None:
            while data := await src.read(CHUNK_BYTES):
                last[0] = loop.time()
                counts[slot] += len(data)
                dst.write(data)
                await dst.drain()
            if dst.can_write_eof():
                with contextlib.suppress(OSError, RuntimeError):
                    dst.write_eof()

        pending = {
            asyncio.create_task(pump(client_reader, upstream_writer, 0)),
            asyncio.create_task(pump(upstream_reader, client_writer, 1)),
        }
        code = "closed"
        try:
            while pending:
                remaining = last[0] + self._limits.idle_timeout - loop.time()
                if remaining <= 0:
                    code = "idle_timeout"
                    break
                done, pending = await asyncio.wait(
                    pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                failed = [t for t in done if not t.cancelled() and t.exception() is not None]
                if failed:
                    code = "reset"
                    break
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        return counts[0], counts[1], code

    @staticmethod
    async def _send_status(writer: asyncio.StreamWriter, code: str) -> None:
        status, reason = STATUS[code]
        head = f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            writer.write(head.encode("ascii"))
            await asyncio.wait_for(writer.drain(), 5)
            if writer.can_write_eof():
                writer.write_eof()

    @staticmethod
    async def _linger(reader: asyncio.StreamReader) -> None:
        """Discard what the client still sends for up to a second, so closing a socket with
        unread input does not reset the connection before the client reads the refusal."""
        with contextlib.suppress(OSError, TimeoutError, asyncio.LimitOverrunError):
            async with asyncio.timeout(1.0):
                while await reader.read(CHUNK_BYTES):
                    pass


def _bind_address(value: str | None, code: str) -> str:
    try:
        ip = ipaddress.ip_address((value or "").strip())
    except ValueError:
        raise ConfigError(code) from None
    if ip.is_unspecified or ip.is_multicast:
        raise ConfigError(code)
    return str(ip)


def _int(value: str | None, default: int, low: int, high: int, code: str) -> int:
    if value is None or not value.strip():
        return default
    if not value.strip().isdigit() or not low <= int(value) <= high:
        raise ConfigError(code)
    return int(value)


def config_from_env(env: Mapping[str, str]) -> Config:
    """Read the configuration from the environment (CONT-14 sets these in compose)."""
    research = Listener(
        "research",
        _bind_address(env.get("PHI_EGRESS_RESEARCH_ADDRESS"), "research_address_invalid"),
        _int(env.get("PHI_EGRESS_RESEARCH_PORT"), RESEARCH_PORT, 1, 65535, "research_port_invalid"),
        RESEARCH,
    )
    dashboard = Listener(
        "dashboard",
        _bind_address(env.get("PHI_EGRESS_DASHBOARD_ADDRESS"), "dashboard_address_invalid"),
        _int(
            env.get("PHI_EGRESS_DASHBOARD_PORT"), DASHBOARD_PORT, 1, 65535, "dashboard_port_invalid"
        ),
        DASHBOARD,
    )
    if (research.address, research.port) == (dashboard.address, dashboard.port):
        raise ConfigError("listeners_overlap")
    refused: list[IPNetwork] = []
    for item in (env.get("PHI_DOCKER_SUBNET") or "").split(","):
        if item.strip():
            try:
                refused.append(ipaddress.IPv4Network(item.strip(), strict=False))
            except ValueError:
                raise ConfigError("docker_subnet_invalid") from None
    cap = _int(env.get("PHI_EGRESS_MAX_CONNECTIONS"), 64, 1, 1024, "max_connections_invalid")
    return Config((research, dashboard), tuple(refused), Limits(max_connections=cap))


def _check(config: Config) -> int:
    for listener in config.listeners:
        try:
            with socket.create_connection((listener.address, listener.port), timeout=3):
                pass
        except OSError:
            print(f"egress-proxy: {listener.name}_unreachable", file=sys.stderr)
            return 1
    return 0


async def _serve(config: Config) -> None:
    proxy = EgressProxy(config)
    await proxy.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
    for listener in config.listeners:
        LOG.info("listening listener=%s port=%d", listener.name, listener.port)
    try:
        await stop.wait()
    finally:
        await proxy.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m api.platform.egress_proxy")
    parser.add_argument("--check", action="store_true", help="TCP-probe both listeners")
    args = parser.parse_args(argv)
    try:
        config = config_from_env(os.environ)
    except ConfigError as exc:
        print(f"egress-proxy: {exc.code}", file=sys.stderr)
        return 2
    if args.check:
        return _check(config)
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        asyncio.run(_serve(config))
    except OSError:
        print("egress-proxy: bind_failed", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
