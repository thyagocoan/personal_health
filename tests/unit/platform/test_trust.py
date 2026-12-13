"""Peer trust of the dashboard and the receiver (CONTAINER_PLATFORM.md 3.1, 3.2 L6; CONT-05).

Synthetic addresses only; /proc/net/route is injected as text, so these run on Windows.
"""

import socket
import struct

import pytest

from api.platform import trust
from api.platform.trust import TrustError

EDGE = "172.29.31.0/29"  # design default: gateway .1, dashboard .2
EDGE_RECEIVER = "172.29.31.8/29"  # gateway .9, relay .10
RELAY = "172.29.31.16/29"  # internal relay-net: relay .18, receiver .19
HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"


def hexed(address: str) -> str:
    """An address as /proc/net/route prints it on a little-endian host."""
    return format(struct.unpack("<L", socket.inet_aton(address))[0], "08X")


def route_line(iface, destination, gateway, flags, mask):
    return "\t".join(
        (
            iface,
            hexed(destination),
            hexed(gateway),
            format(flags, "04X"),
            "0",
            "0",
            "0",
            hexed(mask),
            "0",
            "0",
            "0",
        )
    )


def routes(*gateways, link="172.29.31.0"):
    """A routing table with one default route per gateway plus a link route."""
    lines = [HEADER]
    for number, gateway in enumerate(gateways):
        lines.append(route_line(f"eth{number}", "0.0.0.0", gateway, 0x0003, "0.0.0.0"))
    lines.append(route_line("eth0", link, "0.0.0.0", 0x0001, "255.255.255.248"))
    return "\n".join(lines) + "\n"


def reader(*gateways):
    return lambda: routes(*gateways)


def never_read():
    raise AssertionError("the routing table must not be read behind the relay")


def container(**values):
    return {"PHI_RUNTIME": "container", **values}


def dashboard(read=None, **values):
    environ = container(PHI_EDGE_DASHBOARD_SUBNET=EDGE, **values)
    return trust.container_rule(
        "dashboard", environ=environ, read_routes=read or reader("172.29.31.1")
    )


def refused(code=trust.TRUSTED_PEER_INVALID):
    return pytest.raises(TrustError, match=f"^{code}$")


# --------------------------------------------------------------------------- host mode


def test_host_mode_keeps_todays_rules():
    rule = trust.peer_rule("dashboard", environ={})
    assert (rule.kind, rule.container) == ("loopback", False)
    assert rule.allows("127.0.0.1")
    for peer in ("127.0.0.2", "::1", "::ffff:127.0.0.1", "172.29.31.1", None, "testclient"):
        assert not rule.allows(peer), peer
    # /healthz is no exception in host mode, and the Origin follows LOCAL_PORT.
    assert not rule.allows_health("127.0.0.1", "GET", "/healthz")
    assert rule.owner_origin(45123) == "http://127.0.0.1:45123"

    receiver = trust.peer_rule("receiver", network="192.168.50.0/24", environ={})
    assert receiver.kind == "network"
    assert receiver.allows("192.168.50.7")
    for peer in ("192.168.51.7", "::ffff:192.168.50.7", "not-an-address", None):
        assert not receiver.allows(peer), peer
    with pytest.raises(ValueError):
        trust.peer_rule("receiver", environ={})
    with pytest.raises(ValueError):
        trust.peer_rule("ocr", environ={})


def test_container_mode_is_only_phi_runtime_container():
    assert trust.container_mode({"PHI_RUNTIME": " Container "})
    for value in ("", "host", "containers", "1"):
        assert not trust.container_mode({"PHI_RUNTIME": value})
    # A container setting without PHI_RUNTIME changes nothing.
    rule = trust.peer_rule("dashboard", environ={"PHI_EDGE_DASHBOARD_SUBNET": EDGE})
    assert rule.kind == "loopback"


# --------------------------------------------------------------------------- the routing table


def test_default_gateways_come_from_the_default_routes_only():
    assert trust.default_gateways(routes("172.29.31.1")) == [
        trust.ipaddress.IPv4Address("172.29.31.1")
    ]
    assert trust.default_gateways(routes()) == []
    down = HEADER + "\n" + route_line("eth0", "0.0.0.0", "172.29.31.1", 0x0002, "0.0.0.0")
    assert trust.default_gateways(down) == []
    for broken in (HEADER + "\neth0\tzz\t00000000\t0003\t0\t0\t0\t00000000", HEADER + "\neth0 1"):
        with refused():
            trust.default_gateways(broken)


def test_an_unreadable_routing_table_refuses(tmp_path):
    with refused():
        trust.read_route_file(tmp_path / "absent")
    big = tmp_path / "route"
    big.write_bytes(b"x" * (trust.MAX_ROUTE_BYTES + 1))
    with refused():
        trust.read_route_file(big)
    good = tmp_path / "good"
    good.write_text(routes("172.29.31.1"), encoding="ascii")
    assert trust.default_gateways(trust.read_route_file(good))


# --------------------------------------------------------------------------- dashboard (3.1)


def test_the_edge_gateway_is_the_only_trusted_dashboard_peer():
    rule = dashboard()
    assert (rule.kind, rule.container, rule.public_port) == ("edge", True, 3110)
    assert rule.allows("172.29.31.1")
    assert rule.allows("::ffff:172.29.31.1")  # an IPv4-mapped peer is the same peer
    for peer in ("172.29.31.2", "172.29.31.3", "127.0.0.1", "192.168.65.254", "", None, "x"):
        assert not rule.allows(peer), peer
    assert rule.owner_origin(45123) == "http://127.0.0.1:3110"


def test_healthz_is_answered_from_loopback_only():
    rule = dashboard()
    assert rule.allows_health("127.0.0.1", "GET", "/healthz")
    assert not rule.allows_health("172.29.31.1", "GET", "/healthz")
    assert not rule.allows_health("127.0.0.1", "POST", "/healthz")
    assert not rule.allows_health("127.0.0.1", "GET", "/healthz/")
    assert not rule.allows_health("127.0.0.1", "GET", "/v1/sync/status")


def test_the_public_port_sets_the_owner_origin():
    assert dashboard(PHI_PUBLIC_PORT="54321").owner_origin(3110) == "http://127.0.0.1:54321"
    assert dashboard(PHI_PUBLIC_PORT=" ").public_port == 3110
    for value in ("0", "65536", "03110", "31 10", "x", "-1", "\uff13\uff11\uff11\uff10"):
        with refused(trust.PUBLIC_PORT_INVALID):
            dashboard(PHI_PUBLIC_PORT=value)


def test_trusted_peers_override_the_gateway_with_single_addresses_in_the_subnet():
    rule = dashboard(PHI_TRUSTED_PEERS=" 172.29.31.3 , 172.29.31.4")
    assert rule.peers == {
        trust.ipaddress.IPv4Address("172.29.31.3"),
        trust.ipaddress.IPv4Address("172.29.31.4"),
    }
    assert not rule.allows("172.29.31.1")  # the override replaces the gateway
    assert dashboard(PHI_TRUSTED_PEERS="172.29.31.1").allows("172.29.31.1")
    for value in (
        "172.29.31.3/32",  # a CIDR
        "172.29.31.0/29",
        "dashboard",  # a name
        "host.docker.internal",
        "172.29.31.9",  # outside the subnet
        "192.168.65.254",
        "172.29.31.0",  # network address
        "172.29.31.7",  # broadcast address
        "172.29.031.3",  # leading zero
        "::ffff:172.29.31.3",
        "172.29.31.3,,172.29.31.4",
        "172.29.31.2,172.29.31.3,172.29.31.4,172.29.31.5,172.29.31.6",  # more than four
    ):
        with refused() as caught:
            dashboard(PHI_TRUSTED_PEERS=value)
        assert value not in str(caught.value)


def test_a_gateway_other_than_the_subnets_first_address_refuses_start():
    for read in (
        reader("172.29.31.2"),
        reader("192.168.65.1"),
        reader(),  # no default route
        reader("172.29.31.1", "172.29.30.1"),  # two default routes
    ):
        with refused():
            dashboard(read)
        # The override does not skip the gateway check (L6: either mismatch refuses).
        with refused():
            dashboard(read, PHI_TRUSTED_PEERS="172.29.31.3")
    assert dashboard(reader("172.29.31.1", "172.29.31.1")).allows("172.29.31.1")


def test_the_configured_subnet_must_be_a_private_network_with_room():
    for value in (None, "", "172.29.31.1/29", "172.29.31.0/30", "8.8.8.0/29", "fd00::/64", "x"):
        environ = container() if value is None else container(PHI_EDGE_DASHBOARD_SUBNET=value)
        with refused():
            trust.container_rule("dashboard", environ=environ, read_routes=reader("172.29.31.1"))
    rule = trust.container_rule(
        "dashboard",
        environ=container(PHI_EDGE_DASHBOARD_SUBNET="192.168.200.0/24"),
        read_routes=reader("192.168.200.1"),
    )
    assert rule.allows("192.168.200.1")


# --------------------------------------------------------------------------- receiver (3.2)


def test_behind_the_relay_the_receiver_trusts_the_relay_address_only():
    environ = container(PHI_RELAY_SUBNET=RELAY, PHI_TRUSTED_PEERS="172.29.31.18")
    rule = trust.container_rule("receiver", environ=environ, read_routes=never_read)
    assert (rule.kind, rule.public_port) == ("relay", None)
    assert rule.allows("172.29.31.18")
    for peer in ("172.29.31.17", "172.29.31.19", "172.29.31.9", "127.0.0.1", "192.168.1.20"):
        assert not rule.allows(peer), peer
    for peers in (None, "", "172.29.31.17", "172.29.31.10", "receiver-relay", "172.29.31.18/32"):
        values = {} if peers is None else {"PHI_TRUSTED_PEERS": peers}
        with refused():
            trust.container_rule(
                "receiver",
                environ=container(PHI_RELAY_SUBNET=RELAY, **values),
                read_routes=never_read,
            )


def test_without_the_relay_the_receiver_trusts_the_edge_receiver_gateway():
    environ = container(PHI_EDGE_RECEIVER_SUBNET=EDGE_RECEIVER)
    rule = trust.container_rule("receiver", environ=environ, read_routes=reader("172.29.31.9"))
    assert rule.kind == "edge" and rule.allows("172.29.31.9")
    assert not rule.allows("172.29.31.10")
    with refused():
        trust.container_rule("receiver", environ=environ, read_routes=reader("172.29.31.1"))
    with refused():  # neither subnet configured
        trust.container_rule("receiver", environ=container(), read_routes=reader("172.29.31.9"))


# --------------------------------------------------------------------------- serve address


def test_the_serve_address_is_a_free_host_address_of_the_subnet():
    rule = dashboard()
    assert trust.serve_address(rule, {"PHI_SERVE_ADDRESS": " 172.29.31.2 "}) == "172.29.31.2"
    for value in (
        None,
        "",
        "172.29.31.1",
        "172.29.31.0",
        "172.29.31.7",
        "172.29.31.9",
        "0.0.0.0",
        "127.0.0.1",
        "dashboard",
        "172.29.31.2/29",
    ):
        environ = {} if value is None else {"PHI_SERVE_ADDRESS": value}
        with refused(trust.SERVE_ADDRESS_INVALID):
            trust.serve_address(rule, environ)
    relay = trust.container_rule(
        "receiver",
        environ=container(PHI_RELAY_SUBNET=RELAY, PHI_TRUSTED_PEERS="172.29.31.18"),
        read_routes=never_read,
    )
    assert trust.serve_address(relay, {"PHI_SERVE_ADDRESS": "172.29.31.19"}) == "172.29.31.19"
    with refused(trust.SERVE_ADDRESS_INVALID):  # the relay's own address
        trust.serve_address(relay, {"PHI_SERVE_ADDRESS": "172.29.31.18"})
    with refused(trust.SERVE_ADDRESS_INVALID):  # host mode has no serve address
        trust.serve_address(trust.host_rule("dashboard"), {"PHI_SERVE_ADDRESS": "172.29.31.2"})


def test_peer_rule_dispatches_on_the_runtime():
    environ = container(PHI_EDGE_DASHBOARD_SUBNET=EDGE)
    rule = trust.peer_rule("dashboard", environ=environ, read_routes=reader("172.29.31.1"))
    assert rule.container and rule.allows("172.29.31.1")
    with refused():
        trust.peer_rule("dashboard", environ=container(), read_routes=reader("172.29.31.1"))
