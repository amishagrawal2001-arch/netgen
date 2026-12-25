"""The receiver looks for what the stream sends. The window keeps the fields of
all protocols, and an address or a port can be another one in each packet: then
Linux threw the packets away, and the stream showed a loss of up to 100 %."""
import ctypes

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_exact_numbers import STREAM, numbers, sender     # noqa: E402,F401

UDP = {"udp_source_port": "1000", "udp_destination_port": "2000"}
TCP = {"tcp_source_port": "3000", "tcp_destination_port": "4000", "tcp_flags": "ACK"}
IPV6 = {"ipv6_source": "2001:db8::1", "ipv6_destination": "2001:db8::2"}


def counts(name, count="9"):
    return {f"{name}_mode": "Increment", f"{name}_increment_step": "1",
            f"{name}_increment_count": count}


def port_counts(name, side):
    return {f"{name}_increment_{side}_port": True, f"{name}_{side}_port_step": "1",
            f"{name}_{side}_port_count": "9"}


STREAMS = {
    "udp": ("UDP", {}, 1),
    "tcp, was udp before": ("TCP", {}, 1),
    "udp, was tcp before": ("UDP", {}, 1),
    "udp to many ports": ("UDP", {"udp": port_counts("udp", "destination")}, 9),
    "udp from many ports": ("UDP", {"udp": port_counts("udp", "source")}, 9),
    "tcp to many ports": ("TCP", {"tcp": port_counts("tcp", "destination")}, 9),
    "tcp both ports": ("TCP", {"tcp": {**port_counts("tcp", "source"),
                                       **port_counts("tcp", "destination")}}, 9),
    "both addresses": ("UDP", {"ipv4": {**counts("ipv4_source"),
                                        **counts("ipv4_destination")}}, 9),
    "both ipv6 addresses": ("UDP", {"ipv6": {**counts("ipv6_source"),
                                             **counts("ipv6_destination")}}, 9),
    "rocev2, was udp before": ("RoCEv2", {}, 1),
    "uec, was udp before": ("UEC", {}, 1),
    "icmp": ("ICMP", {}, 1),
}


def stream(l4, more, l3="IPv4"):
    data = {**STREAM["protocol_data"], "udp": UDP, "tcp": TCP, "ipv6": IPV6}
    return {"L3": l3, "L4": l4, "frame_size": 128, "protocol_selection": {
        "L2": "Ethernet II", "L3": l3, "L4": l4, "frame_size": "128"},
        "tx_rate": {"mode": "pps", "pps": 10}, "protocol_data": {
        **data, **{name: {**data.get(name, {}), **fields} for name, fields in more.items()}}}


def lets_through(expression, frame):
    """What libpcap says, as on the real port"""
    pcap = pytest.importorskip("scapy.libs.winpcapy")
    program = pcap.bpf_program()
    assert pcap.pcap_compile_nopcap(65535, 1, ctypes.byref(program),
                                    expression.encode(), 1, 0xffffffff) == 0
    check = pcap._lib.bpf_filter
    check.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint, ctypes.c_uint]
    check.restype = ctypes.c_uint
    return bool(check(ctypes.cast(program.bf_insns, ctypes.c_void_p),
                      frame, len(frame), len(frame)))


@pytest.mark.parametrize("name", STREAMS)
def test_the_receiver_gets_the_packets_of_its_stream(on_wire, name):    # noqa: F811
    from scapy.all import Ether
    l4, more, kinds = STREAMS[name]
    config = stream(l4, more, "IPv6" if "ipv6" in name else "IPv4")
    frames = on_wire(**config)
    assert len(frames) == 200
    # The frames are what the name says.
    seen = {(p.src, p.dst, getattr(p.payload, "sport", 0), getattr(p.payload, "dport", 0))
            for p in (Ether(f).payload for f in frames)}
    assert (len(seen) > 1) == (kinds > 1)
    expression = gen._build_bpf(gen._build_rx_selector_for_stream({**STREAM, **config}))
    assert all(lets_through(expression, frame) for frame in frames)


@pytest.mark.parametrize("name", [n for n in STREAMS if "ipv6" not in n])
def test_a_packet_without_a_mark_is_counted_too(on_wire, receiver, name):   # noqa: F811
    """A frame can be too short for it."""
    from scapy.all import Ether
    l4, more, _kinds = STREAMS[name]
    config = stream(l4, more)
    frames = on_wire(**config, flow_tracking_enabled=False)
    sniffer, count = receiver(ONE, **{
        key: value for key, value in gen._build_rx_selector_for_stream(
            {**STREAM, **config}).items() if key != "direction"})
    for frame in frames:
        sniffer.gets(Ether(frame))
    assert count() == 200


@pytest.mark.parametrize("l4", ["TCP", "ICMP"])
def test_a_stream_without_a_protocol_selection_is_sent_as_it_says(on_wire, l4):  # noqa: F811
    """As from the API. It went out as UDP."""
    from scapy.all import ICMP, IP, TCP as Tcp, Ether
    config = stream(l4, {})
    del config["protocol_selection"]
    assert {"TCP": Tcp, "ICMP": ICMP}[l4] in Ether(on_wire(**config)[0])[IP]


def test_the_filter_still_keeps_other_traffic_out():
    from scapy.all import IP, UDP as Udp, Ether
    config = stream("UDP", {})
    expression = gen._build_bpf(gen._build_rx_selector_for_stream({**STREAM, **config}))
    source = config["protocol_data"]["ipv4"]["ipv4_source"]

    def packet(ip, port):
        return bytes(Ether() / IP(src=ip, dst="203.0.113.9") / Udp(sport=1000, dport=port))
    assert lets_through(expression, packet(source, 2000))
    assert not lets_through(expression, packet(source, 2001))
    assert not lets_through(expression, packet("203.0.113.8", 2000))


def test_the_receiver_of_a_dpdk_stream_keeps_its_ports():
    config = {**STREAM, **stream("UDP", {})}
    config["protocol_data"] = {**config["protocol_data"], "udp": {}}
    selector = gen._build_rx_selector_for_stream(config, force_udp=True, dpdk_hint=True)
    assert (selector["sport"], selector["dport"]) == (1234, 4791)
