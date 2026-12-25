"""RoCEv2 packets go to the address of the IP settings, with their DSCP. A GID
changes the address only when the user has typed one."""
import pytest

pytest.importorskip("scapy")
from scapy.all import IP, IPv6  # noqa: E402

from tests.test_rx_counts_its_own_stream import receiver  # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender  # noqa: E402,F401
from utils.generic import get_packet_config  # noqa: E402
from utils.rocev2 import generate_rocev2_packet  # noqa: E402

# What the window sends when nobody touches the RoCEv2 fields.
SHOWN = {"rocev2_source_gid": "0:0:0:0:0:ffff:192.168.0.2", "rocev2_gid_source_mode": "Fixed",
         "rocev2_destination_gid": "0:0:0:0:0:ffff:192.168.0.3", "rocev2_gid_destination_mode": "Fixed",
         "rocev2_gid_destination_count": "3", "rocev2_gid_destination_step": "1"}
IPV4 = {"ipv4_source": "10.1.0.1", "ipv4_destination": "10.1.0.2"}


def sent(l3="IPv4", index=0, ipv4=None, **rocev2):
    stream = {"protocol_selection": {"L3": l3, "L4": "RoCEv2"}, "protocol_data": {
        "ipv4": {**IPV4, **(ipv4 or {})},
        "ipv6": {"ipv6_source": "2001:db8::1", "ipv6_destination": "2001:db8::2"},
        "rocev2": {**SHOWN, **rocev2}}}
    packet, = generate_rocev2_packet(stream, pkt_cfg=get_packet_config(stream), index=index)
    return packet[IP if l3 == "IPv4" else IPv6]


@pytest.mark.parametrize("l3, source, destination", [
    ("IPv4", "10.1.0.1", "10.1.0.2"), ("IPv6", "2001:db8::1", "2001:db8::2")])
@pytest.mark.parametrize("gid", [SHOWN["rocev2_destination_gid"], ""], ids=["shown", "empty"])
def test_the_address_of_the_ip_settings_is_used(l3, source, destination, gid):
    """It went to 192.168.0.3, which nobody had typed."""
    ip = sent(l3, rocev2_destination_gid=gid)
    assert (ip.src, ip.dst) == (source, destination)


@pytest.mark.parametrize("l3, gid, destination", [
    ("IPv4", "0:0:0:0:0:ffff:192.0.2.9", "192.0.2.9"), ("IPv4", "::ffff:192.0.2.9", "192.0.2.9"),
    ("IPv6", "2001:db8::9", "2001:db8::9"),
    # Not the kind of address that the packet has:
    ("IPv4", "2001:db8::9", "10.1.0.2"), ("IPv6", "::ffff:192.0.2.9", "2001:db8::2"),
    ("IPv4", "nonsense", "10.1.0.2")])
def test_a_typed_gid_is_the_destination(l3, gid, destination):
    assert sent(l3, rocev2_destination_gid=gid).dst == destination


@pytest.mark.parametrize("l3, gid, source", [
    ("IPv4", "0:0:0:0:0:ffff:192.0.2.8", "192.0.2.8"), ("IPv6", "2001:db8::8", "2001:db8::8"),
    ("IPv4", "2001:db8::8", "10.1.0.1"), ("IPv4", SHOWN["rocev2_source_gid"], "10.1.0.1"),
    ("IPv4", "", "10.1.0.1")])
def test_a_typed_gid_is_the_source(l3, gid, source):
    """It had no effect."""
    assert sent(l3, rocev2_source_gid=gid).src == source


def test_source_gids_that_count_up():
    assert [sent(index=i, rocev2_gid_source_mode="Increment", rocev2_gid_source_count="2").src
            for i in range(3)] == ["192.168.0.2", "192.168.0.3", "192.168.0.2"]


@pytest.mark.parametrize("size", [64, 128])
def test_the_receiver_counts_them_whatever_the_source_is(sender, size):     # noqa: F811
    cable, runs = sender
    _, row = runs(max_packets=300, L4="RoCEv2", L3="IPv4", frame_size=size, protocol_data={
        "ipv4": IPV4, "rocev2": {**SHOWN, "rocev2_source_gid": "::ffff:192.0.2.8"}})
    assert row["rx_count"] == cable.sent == 300


def test_gids_that_count_up():
    count = {"rocev2_gid_destination_mode": "Increment"}
    assert [sent(index=i, **count).dst for i in range(4)] == [
        "192.168.0.3", "192.168.0.4", "192.168.0.5", "192.168.0.3"]


@pytest.mark.parametrize("dscp, tos", [("ef", 46 << 2), ("af41", 34 << 2), ("cs3", 24 << 2), ("26", 26 << 2)])
def test_the_dscp_is_sent(dscp, tos):
    """The window sends its name, and the packet had 0."""
    assert sent(ipv4={"tos_dscp_mode": "DSCP", "ipv4_dscp": dscp}).tos == tos
    assert sent(ipv4={"tos_dscp_mode": "DSCP", "ipv4_dscp": dscp, "ipv4_ecn": "ECT(0)"}).tos == tos | 2
