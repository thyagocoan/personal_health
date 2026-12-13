"""Which peer may talk to the dashboard and the receiver (CONTAINER_PLATFORM.md 3.1, 3.2; CONT-05).

One rule, built once per process and used by both places that check a peer: the dashboard
middleware in ``api.local_sync`` and ``api.owner_request.owner_only`` (through
``app.state.peer_rule``), plus the receiver's upload route.

**Host mode** (``PHI_RUNTIME`` unset; the Windows sign-in tasks until CONT-22). Today's rule,
unchanged: the dashboard accepts the peer ``127.0.0.1`` only, and the receiver a peer inside the
profile's ``network``. The owner Origin is ``http://127.0.0.1:<api.local_sync.LOCAL_PORT>``.

**Container mode** (``PHI_RUNTIME=container``, set by the platform image). Docker Desktop does
not preserve the client address, so the loopback and subnet tests cannot work (3.1 T1, 3.2):

* ``GET /healthz`` is answered from ``127.0.0.1`` (the container's own health check) with
  ``{"ok": true}`` and nothing else. ``127.0.0.1`` is trusted for nothing else.
* Every other request needs a peer in the trusted set:

  - **dashboard** (edge network ``PHI_EDGE_DASHBOARD_SUBNET``): the default gateway read from
    ``/proc/net/route``, or ``PHI_TRUSTED_PEERS`` when set (an override for a peer measured in
    rehearsal);
  - **receiver behind the relay** (``PHI_RELAY_SUBNET`` set): ``PHI_TRUSTED_PEERS``, required,
    the relay's static ``relay-net`` address. ``relay-net`` is internal, so it has no gateway;
  - **receiver without the relay** (``PHI_EDGE_RECEIVER_SUBNET``): as the dashboard.

* **L6 validation, refusing start-up with ``trusted_peer_invalid``:** each ``PHI_TRUSTED_PEERS``
  entry must be a single IPv4 address (no CIDR, no name) inside the configured subnet, and not
  its network or broadcast address (nor its first address behind the relay, which belongs to
  the Docker bridge). On an edge network the gateway read from ``/proc/net/route`` must equal
  the subnet's first address (network address + 1, where Docker puts the gateway); a missing,
  ambiguous or different gateway refuses, with or without ``PHI_TRUSTED_PEERS``.
* The owner Origin is ``http://127.0.0.1:<PHI_PUBLIC_PORT>`` (default 3110: the port published
  on the host, which is also the container port; rehearsals publish elsewhere and set it).
* Host names are never part of this rule. ``TrustedHostMiddleware`` keeps ``127.0.0.1`` for the
  dashboard and the profile's ``bind`` address for the receiver; service names (``postgres``,
  ``qdrant``) are used only for outbound connections (``api.localdb.config``, L6).

``PHI_SERVE_ADDRESS`` is the service's own static address on that network, which the serve
entrypoint binds beside ``127.0.0.1`` (:func:`serve_address`).

Errors are :class:`TrustError` with a fixed code; no environment value is echoed.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

RUNTIME_VARIABLE = "PHI_RUNTIME"
TRUSTED_PEERS_VARIABLE = "PHI_TRUSTED_PEERS"
PUBLIC_PORT_VARIABLE = "PHI_PUBLIC_PORT"
EDGE_DASHBOARD_SUBNET_VARIABLE = "PHI_EDGE_DASHBOARD_SUBNET"
EDGE_RECEIVER_SUBNET_VARIABLE = "PHI_EDGE_RECEIVER_SUBNET"
RELAY_SUBNET_VARIABLE = "PHI_RELAY_SUBNET"
SERVE_ADDRESS_VARIABLE = "PHI_SERVE_ADDRESS"

SERVICES = ("dashboard", "receiver")
LOOPBACK = "127.0.0.1"
HEALTH_PATH = "/healthz"
DEFAULT_PUBLIC_PORT = 3110
MAX_TRUSTED_PEERS = 4
ROUTE_FILE = Path("/proc/net/route")
MAX_ROUTE_BYTES = 64 * 1024

TRUSTED_PEER_INVALID = "trusted_peer_invalid"
PUBLIC_PORT_INVALID = "public_port_invalid"
SERVE_ADDRESS_INVALID = "serve_address_invalid"

# /proc/net/route flags (linux/route.h).
_RTF_UP = 0x0001
_RTF_GATEWAY = 0x0002
#: Networks a Docker bridge subnet may use; anything else is a configuration mistake.
_PRIVATE = tuple(
    ipaddress.IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)

RouteReader = Callable[[], str]


class TrustError(ValueError):
    """Start-up refused. ``code`` is fixed text; the message is the code only."""

    def __init__(self, code: str = TRUSTED_PEER_INVALID) -> None:
        self.code = code
        super().__init__(code)


def container_mode(environ: Mapping[str, str] | None = None) -> bool:
    """``PHI_RUNTIME=container`` (the same test as ``api.openrouter_client.container_mode``)."""
    environ = os.environ if environ is None else environ
    return (environ.get(RUNTIME_VARIABLE) or "").strip().lower() == "container"


def _address(host: str | None) -> ipaddress.IPv4Address | None:
    """The peer as IPv4 (an IPv4-mapped IPv6 peer is normalised); ``None`` for anything else."""
    if not isinstance(host, str):
        return None
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address):
        return parsed.ipv4_mapped
    return parsed


@dataclass(frozen=True)
class PeerRule:
    """The peer rule of one service. Build it with :func:`peer_rule`, not directly.

    ``kind``: ``loopback`` (host dashboard), ``network`` (host receiver), ``edge`` or ``relay``
    (container mode).
    """

    service: str
    kind: str
    peers: frozenset[ipaddress.IPv4Address] = frozenset()
    network: ipaddress.IPv4Network | None = None
    subnet: ipaddress.IPv4Network | None = None
    public_port: int | None = None

    @property
    def container(self) -> bool:
        return self.kind in ("edge", "relay")

    def allows(self, host: str | None) -> bool:
        """Whether a request from ``host`` may proceed (the health check aside)."""
        if self.kind == "loopback":
            return host == LOOPBACK  # today's exact test
        if self.kind == "network":
            try:  # today's test; an IPv6 peer is never inside the IPv4 profile network
                return ipaddress.ip_address(host) in self.network
            except ValueError:
                return False
        address = _address(host)
        return address is not None and address in self.peers

    def allows_health(self, host: str | None, method: str, path: str) -> bool:
        """``GET /healthz`` from the container itself (container mode only)."""
        return self.container and method == "GET" and path == HEALTH_PATH and host == LOOPBACK

    def owner_origin(self, local_port: int) -> str:
        """The only Origin the dashboard accepts. ``local_port`` is ``LOCAL_PORT`` in host mode,
        read at request time so a test harness may move it."""
        port = self.public_port if self.container else local_port
        return f"http://{LOOPBACK}:{port}"


def host_rule(service: str, network: str | None = None) -> PeerRule:
    """Today's rule: loopback for the dashboard, the profile ``network`` for the receiver."""
    if service == "dashboard":
        return PeerRule(service, "loopback")
    if service == "receiver":
        if network is None:
            raise ValueError("the receiver needs its profile network")
        return PeerRule(service, "network", network=ipaddress.IPv4Network(network))
    raise ValueError("unknown service")


def default_gateways(text: str) -> list[ipaddress.IPv4Address]:
    """Gateways of the default routes in ``/proc/net/route`` text, in file order.

    Columns: ``Iface Destination Gateway Flags RefCnt Use Metric Mask ...``; addresses are the
    kernel's 32-bit value printed in host byte order, little-endian on every Docker Desktop VM
    (x86-64 and arm64). A malformed line refuses rather than being skipped.
    """
    gateways: list[ipaddress.IPv4Address] = []
    for number, line in enumerate(text.splitlines()):
        fields = line.split()
        if number == 0 or not fields:
            continue  # the header
        if len(fields) < 8:
            raise TrustError()
        try:
            destination, gateway, flags, mask = (
                int(fields[1], 16),
                int(fields[2], 16),
                int(fields[3], 16),
                int(fields[7], 16),
            )
        except ValueError:
            raise TrustError() from None
        if not all(0 <= value <= 0xFFFFFFFF for value in (destination, gateway, mask)):
            raise TrustError()
        if (
            destination == 0
            and mask == 0
            and flags & (_RTF_UP | _RTF_GATEWAY) == (_RTF_UP | _RTF_GATEWAY)
        ):
            gateways.append(ipaddress.IPv4Address(socket.inet_ntoa(struct.pack("<L", gateway))))
    return gateways


def read_route_file(path: Path = ROUTE_FILE) -> str:
    """The kernel routing table of this container (tests inject their own text instead)."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_ROUTE_BYTES + 1)
    except OSError:
        raise TrustError() from None
    if len(raw) > MAX_ROUTE_BYTES:
        raise TrustError()
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        raise TrustError() from None


def _subnet(environ: Mapping[str, str], variable: str) -> ipaddress.IPv4Network:
    value = (environ.get(variable) or "").strip()
    try:
        subnet = ipaddress.IPv4Network(value, strict=True)
    except ValueError:
        raise TrustError() from None
    # Room for network, gateway, at least one host and broadcast; inside a private block.
    if subnet.prefixlen > 29 or not any(subnet.subnet_of(block) for block in _PRIVATE):
        raise TrustError()
    return subnet


def _first_address(subnet: ipaddress.IPv4Network) -> ipaddress.IPv4Address:
    return subnet.network_address + 1


def _trusted_peers(
    environ: Mapping[str, str], subnet: ipaddress.IPv4Network, *, relay: bool
) -> frozenset[ipaddress.IPv4Address]:
    raw = environ.get(TRUSTED_PEERS_VARIABLE)
    if raw is None or not raw.strip():
        return frozenset()
    peers = set()
    items = raw.split(",")
    if len(items) > MAX_TRUSTED_PEERS:
        raise TrustError()
    for item in items:
        text = item.strip()
        # IPv4Address refuses a CIDR, a name, IPv6 and leading zeros; nothing is resolved.
        try:
            address = ipaddress.IPv4Address(text)
        except ValueError:
            raise TrustError() from None
        if (
            address not in subnet
            or address in (subnet.network_address, subnet.broadcast_address)
            or (relay and address == _first_address(subnet))
        ):
            raise TrustError()
        peers.add(address)
    return frozenset(peers)


def _gateway(read_routes: RouteReader) -> ipaddress.IPv4Address:
    gateways = set(default_gateways(read_routes()))
    if len(gateways) != 1:
        raise TrustError()
    return gateways.pop()


def public_port(environ: Mapping[str, str]) -> int:
    """``PHI_PUBLIC_PORT`` (default 3110): the host port the owner's browser uses."""
    raw = environ.get(PUBLIC_PORT_VARIABLE)
    if raw is None or not raw.strip():
        return DEFAULT_PUBLIC_PORT
    text = raw.strip()
    if not text.isascii() or not text.isdigit() or len(text) > 5 or text.startswith("0"):
        raise TrustError(PUBLIC_PORT_INVALID)
    port = int(text)
    if not 1 <= port <= 65535:
        raise TrustError(PUBLIC_PORT_INVALID)
    return port


def container_rule(
    service: str,
    *,
    environ: Mapping[str, str] | None = None,
    read_routes: RouteReader | None = None,
) -> PeerRule:
    """The container-mode rule of ``service`` (see the module doc). Raises :class:`TrustError`."""
    environ = os.environ if environ is None else environ
    read_routes = read_routes or read_route_file
    if service == "dashboard":
        subnet = _subnet(environ, EDGE_DASHBOARD_SUBNET_VARIABLE)
        kind = "edge"
    elif service == "receiver":
        relay = (environ.get(RELAY_SUBNET_VARIABLE) or "").strip()
        variable = RELAY_SUBNET_VARIABLE if relay else EDGE_RECEIVER_SUBNET_VARIABLE
        subnet = _subnet(environ, variable)
        kind = "relay" if relay else "edge"
    else:
        raise ValueError("unknown service")
    peers = _trusted_peers(environ, subnet, relay=kind == "relay")
    if kind == "edge":
        gateway = _gateway(read_routes)
        if gateway != _first_address(subnet):
            raise TrustError()
        peers = peers or frozenset({gateway})
    elif not peers:
        raise TrustError()  # behind the relay the relay's address must be named
    return PeerRule(
        service,
        kind,
        peers=peers,
        subnet=subnet,
        public_port=public_port(environ) if service == "dashboard" else None,
    )


def peer_rule(
    service: str,
    *,
    network: str | None = None,
    environ: Mapping[str, str] | None = None,
    read_routes: RouteReader | None = None,
) -> PeerRule:
    """The rule for this process: :func:`container_rule` when ``PHI_RUNTIME=container``, else
    :func:`host_rule` (``network`` is the receiver profile's ``network``)."""
    if service not in SERVICES:
        raise ValueError("unknown service")
    if container_mode(environ):
        return container_rule(service, environ=environ, read_routes=read_routes)
    return host_rule(service, network)


def serve_address(rule: PeerRule, environ: Mapping[str, str] | None = None) -> str:
    """``PHI_SERVE_ADDRESS``: the service's static address in its configured subnet.

    It must be a single IPv4 address inside the subnet, not its network, broadcast or first
    (gateway) address, and not a trusted peer. Raises :class:`TrustError` with
    ``serve_address_invalid``.
    """
    environ = os.environ if environ is None else environ
    if not rule.container or rule.subnet is None:
        raise TrustError(SERVE_ADDRESS_INVALID)
    try:
        address = ipaddress.IPv4Address((environ.get(SERVE_ADDRESS_VARIABLE) or "").strip())
    except ValueError:
        raise TrustError(SERVE_ADDRESS_INVALID) from None
    subnet = rule.subnet
    if (
        address not in subnet
        or address in (subnet.network_address, subnet.broadcast_address, _first_address(subnet))
        or address in rule.peers
    ):
        raise TrustError(SERVE_ADDRESS_INVALID)
    return str(address)
