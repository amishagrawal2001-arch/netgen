"""Measuring the loss does not change the size of the frames: the mark that the
receiver looks for stands in the padding, as tx_worker writes it."""
import random

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import (     # noqa: E402,F401
    ONE, TWO, dpdk_frame, receiver)
from tests.test_ui_exact_numbers import (     # noqa: E402,F401
    STREAM, UNKNOWN, numbers, sender)

IPV6 = {"L3": "IPv6", "protocol_data": {**STREAM["protocol_data"], "ipv6": {
    "ipv6_source": "2001:db8::1", "ipv6_destination": "2001:db8::2"}}}
TAGGED = {"VLAN": "Tagged", "protocol_data": {
    **STREAM["protocol_data"], "vlan": {"vlan_id": "100"}}}
TCP = {"L4": "TCP", "protocol_data": {**STREAM["protocol_data"], "tcp": {
    "tcp_source_port": "1234", "tcp_destination_port": "80", "tcp_flags": "ACK"}}}
SEL = {"l4": "tcp", "sport": 1234, "dport": 80}


@pytest.fixture
def on_wire(sender, numbers, monkeypatch):      # noqa: F811
    """on_wire(stream) -> the frames that it sends"""
    _cable, runs = sender
    frames = []
    monkeypatch.setattr(gen, "sendp", lambda packets, **_kw: frames.extend(
        bytes(p) for p in packets))

    def send(**more):
        frames.clear()
        random.seed(5)
        runs(max_packets=200, **more)
        name = more.get("stream_id", ONE)
        numbers.tracker.remove_stream_by_id("ngt0", name)
        numbers.tracker.unregister_sniffer("ngt1", name)
        return list(frames)
    return send


def all_by_scapy(monkeypatch):
    """From now on each packet, and each number, is built by Scapy."""
    from utils import frames_in_turn
    monkeypatch.setattr(frames_in_turn, "numbered_frames", lambda build, *_a: build)

    def no(*_a):
        raise ValueError("by Scapy")
    monkeypatch.setattr(frames_in_turn, "_FromTheFirst", no)


@pytest.mark.parametrize("size", [
    {"frame_size": 64}, {"frame_size": 100}, {"frame_size": 1518}, {"frame_type": "IMIX"}],
    ids=["64", "100", "1518", "imix"])
@pytest.mark.parametrize("more", [
    {}, TCP, IPV6, TAGGED, {"L4": "ICMP"}, {"L4": "RoCEv2"}, {"L4": "UEC"},
    {"L4": "None", "L3": "ARP"}],
    ids=["udp", "tcp", "ipv6", "tagged", "icmp", "rocev2", "uec", "arp"])
def test_the_size_is_the_same_with_and_without_the_loss(on_wire, more, size):
    def sizes(loss):
        return [len(f) for f in on_wire(flow_tracking_enabled=loss, **size, **more)]
    with_loss = sizes(True)
    assert with_loss == sizes(False) and len(with_loss) == 200
    if "frame_type" not in size and more is not IPV6:   # its headers need 66
        assert set(with_loss) == {size["frame_size"] - 4}


@pytest.mark.parametrize("more", [{}, TCP, IPV6, {"L4": "RoCEv2"}],
                         ids=["udp", "tcp", "ipv6", "rocev2"])
@pytest.mark.parametrize("size", [100, 128])
def test_the_checksums_are_those_of_the_new_payload(on_wire, more, size):
    from scapy.all import IP, TCP as Tcp, UDP, Ether
    for frame in on_wire(frame_size=size, **more)[:3]:
        assert b"[" + ONE.encode() + b"#" in frame or gen._short_name(ONE) in frame
        again = Ether(frame)
        for layer in (IP, UDP, Tcp):
            if layer in again:
                sent = again[layer].chksum
                del again[layer].chksum
                assert Ether(bytes(again))[layer].chksum == sent


def test_the_payload_of_the_user_stays(on_wire):
    more = {**STREAM["protocol_data"], "payload_data": {"payload_data": "deadbeef" * 5}}
    frame = on_wire(frame_size=128, protocol_data=more)[0]
    assert frame[42:62] == bytes.fromhex("deadbeef" * 5)
    assert frame[62:].startswith(b"[" + ONE.encode() + b"#0]")


@pytest.mark.parametrize("more, selector", [
    ({}, {}), (TCP, SEL), ({"L4": "RoCEv2"}, {})], ids=["udp", "tcp", "rocev2"])
@pytest.mark.parametrize("size", [100, 128])
def test_two_streams_with_the_same_addresses(on_wire, receiver, more, selector, size):  # noqa: F811
    """A cut mark still tells whose packet it is."""
    from scapy.all import Ether
    import scapy.contrib.roce       # noqa: F401  as the Scapy sender does
    frames = {name: on_wire(stream_id=name, frame_size=size, **more)[:9]
              for name in (ONE, TWO)}
    (one, count_one), (two, count_two) = receiver(ONE, **selector), receiver(TWO, **selector)
    for frame in frames[ONE] + frames[TWO][:4]:
        one.gets(Ether(frame))
        two.gets(Ether(frame))
    assert (count_one(), count_two()) == (9, 4)


@pytest.mark.parametrize("size", [64, 100])
def test_changing_addresses(on_wire, receiver, size):  # noqa: F811
    """A cut mark counts as well as a whole one: the addresses do not tell it."""
    from scapy.all import Ether
    ip = {**STREAM["protocol_data"]["ipv4"], "ipv4_destination_mode": "Increment",
          "ipv4_destination_increment_count": "50"}
    frames = on_wire(frame_size=size, protocol_data={**STREAM["protocol_data"], "ipv4": ip},
                     tx_rate={"mode": "pps", "pps": 10})
    assert len({f[30:34] for f in frames}) > 5
    sniffer, count = receiver(ONE)
    for frame in frames:
        sniffer.gets(Ether(frame))
    assert count() == 200


def test_a_short_rocev2_frame_goes_to_the_gid(on_wire):
    """It has no room for a mark, and its address is not that of the IPv4 tab."""
    from scapy.all import IP, Ether
    more = {"L4": "RoCEv2", "frame_size": 64}
    selector = gen._build_rx_selector_for_stream({**STREAM, **more})
    sent = Ether(on_wire(**more)[0])[IP]
    assert selector["src_ip"] == sent.src and selector["dst_ip"] in (None, sent.dst)


@pytest.mark.parametrize("more", [{}, TAGGED, {"L4": "ICMP"}], ids=["udp", "tagged", "icmp"])
def test_the_loss_of_the_smallest_frames_is_exact(on_wire, numbers, more):    # noqa: F811
    """64 bytes is what the window proposes. A healthy stream showed "≤ 10 %"
    while it ran, because the packets had no number."""
    from scapy.all import Ether
    vlan = {"vlan_id": 100} if more is TAGGED else {}
    frames = {name: on_wire(stream_id=name, frame_size=64, **more) for name in (ONE, TWO)}
    assert {len(f) for f in frames[ONE] + frames[TWO]} == {60}
    (one, count_one, knows_one), (two, count_two, knows_two) = numbers(ONE, **vlan), numbers(TWO, **vlan)
    came = [f for n, f in enumerate(frames[ONE]) if n not in (7, 50, 51)]
    for frame in came + frames[TWO]:
        for sniffer in (one, two):
            sniffer.gets(Ether(frame))
    assert (count_one(), knows_one()) == (197, (200, 3))
    assert (count_two(), knows_two()) == (200, (200, 0))


def test_whole_and_short_marks_in_one_stream(on_wire, numbers):    # noqa: F811
    from scapy.all import Ether
    small, large = on_wire(frame_size=64), on_wire(frame_size=128)
    sniffer, count, knows = numbers(ONE)
    for frame in small[:90] + large[95:]:
        sniffer.gets(Ether(frame))
    assert count() == 195 and knows() == (200, 5)


def test_padding_after_a_short_mark(on_wire, numbers):    # noqa: F811
    """A switch that takes the tag off fills the frame up again."""
    from scapy.all import Dot1Q, Ether
    frames = on_wire(frame_size=64, **TAGGED)
    sniffer, count, knows = numbers(ONE)
    other, count_other, _knows = numbers(TWO)
    for frame in frames:
        frame = frame[:12] + frame[16:] + bytes(4)
        assert len(frame) == 60 and Dot1Q not in Ether(frame)
        sniffer.gets(Ether(frame))
        other.gets(Ether(frame))
    assert count() == 200 and knows() == (200, 0) and count_other() == 0


def test_a_cut_mark_has_no_number(on_wire, numbers):    # noqa: F811
    """Not known is right, a number without its end would be wrong."""
    from scapy.all import Ether
    frames = on_wire(frame_size=70, **TCP)
    assert all(b"[" + ONE[:10].encode() + b"\0" in f for f in frames)
    sniffer, count, knows = numbers(ONE, **SEL)
    for frame in frames:
        sniffer.gets(Ether(frame))
    assert count() == 200 and knows() == UNKNOWN


@pytest.mark.parametrize("cards_see", ["both", "rescue"])
def test_a_tagged_short_packet_counts_once(receiver, cards_see):    # noqa: F811
    """With a VLAN there are two sniffers. Both get a tagged packet, and only
    the second one a packet that lost its tag. A cut mark has no number."""
    _last, count = receiver(ONE, vlan_id=100)
    first, second = receiver.started
    for seq in range(50):
        for sniffer in (first, second) if cards_see == "both" else (second,):
            sniffer.gets(dpdk_frame(ONE, seq, 64, vlan=True))
    assert count() == 50


def test_a_port_that_is_its_own_receiver_writes_no_mark(on_wire):
    assert not any(b"[" + ONE[:4].encode() in f for f in on_wire(rx_port="Same as TX Port"))
    assert all(b"[" + ONE[:4].encode() in f for f in on_wire(rx_port="TG 0 - Port: ngt1"))
