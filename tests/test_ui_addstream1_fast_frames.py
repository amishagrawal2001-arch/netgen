"""Scapy builds only a few packets of a stream, in the others the number and
the checksum are put into the bytes. They must be what Scapy would have built:
several streams at once were slow, not wrong."""
import random

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import (     # noqa: E402,F401
    IPV6, TAGGED, TCP, all_by_scapy, on_wire)
from tests.test_ui_exact_numbers import STREAM, numbers, sender     # noqa: E402,F401
from utils.numbered_frames import numbered_frames       # noqa: E402

KINDS = {"udp": {}, "tcp": TCP, "ipv6": IPV6, "tagged": TAGGED, "icmp": {"L4": "ICMP"},
         "rocev2": {"L4": "RoCEv2"}, "uec": {"L4": "UEC"}, "arp": {"L3": "ARP", "L4": "None"},
         "payload of odd length": {"protocol_data": {
             **STREAM["protocol_data"], "payload_data": {"payload_data": "abcdef"}}}}


@pytest.mark.parametrize("size", [64, 85, 128, 1500])
@pytest.mark.parametrize("kind", KINDS)
def test_the_frames_are_those_of_scapy(on_wire, monkeypatch, kind, size):   # noqa: F811
    fast = on_wire(frame_size=size, **KINDS[kind])
    all_by_scapy(monkeypatch)
    assert fast == on_wire(frame_size=size, **KINDS[kind])
    assert len(fast) == 200


@pytest.mark.parametrize("kind", ["udp", "tcp", "ipv6", "icmp", "tagged", "rocev2", "uec"])
def test_they_are_not_built_by_scapy(on_wire, monkeypatch, kind):    # noqa: F811
    built, real = [], gen._append_sig_with_seq
    monkeypatch.setattr(gen, "_append_sig_with_seq", lambda *a: built.append(1) or real(*a))
    on_wire(frame_size=128, **KINDS[kind])
    assert 0 < len(built) <= 12         # 200 numbers with 1, 2 and 3 digits


def packets(l4, size, port):
    from scapy.all import IP, Raw, TCP as Tcp, UDP, Ether
    head = Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02") / IP(src="10.0.0.1", dst="10.0.0.2")
    head = head / (UDP(sport=port, dport=2) if l4 == "udp" else Tcp(sport=port, dport=2))
    return head / Raw(bytes(size - len(head)))


@pytest.mark.parametrize("l4, size", [
    ("udp", 60), ("udp", 61), ("udp", 124), ("udp", 125), ("tcp", 124), ("tcp", 125)])
def test_the_checksum_that_would_be_0(l4, size):
    """UDP sends it as 65535, because 0 means that there is none."""
    def build(number, port):
        return bytes(gen._append_sig_with_seq(packets(l4, size, port), ONE, number, True))
    marks = [lambda n: gen._whole_mark(ONE, n), lambda n: gen._short_mark(ONE, n)]
    place = 40 if l4 == "udp" else 50
    for number in random.Random(1).sample(range(10 ** 5, 10 ** 6), 20):
        # The port takes what is left over.
        port = 1 + int.from_bytes(build(number, 1)[place:place + 2], "big")
        make = numbered_frames(lambda n: build(n, port), marks, 10 ** 5, l4 == "udp")
        assert make(number) == build(number, port)
        assert make(number)[place:place + 2] == (b"\xff\xff" if l4 == "udp" else b"\0\0")
        assert make.__name__ == "make"


@pytest.mark.parametrize("size", range(60, 130))
def test_where_the_checksum_is(size):
    """With one digit only its second byte changes. What was found out is used for
    packets with other addresses, whose first byte changes."""
    ways, marks = {}, [lambda n: gen._whole_mark(ONE, n), lambda n: gen._short_mark(ONE, n)]
    for l4, place in (("udp", 40), ("tcp", 50)):
        for first in (0, 10, 100):
            numbered_frames(lambda n: bytes(gen._append_sig_with_seq(
                packets(l4, size, 7), ONE, n, True)), marks, first, l4 == "udp", ways)
        assert {check for _mark, _crc, check in ways.values()} <= {
            None, (place, 65535 if l4 == "udp" else 0)}
        ways.clear()


def test_what_can_not_be_done_in_bytes_is_left_to_scapy():
    import hashlib

    def build(n):
        frame = b"head" + b"<%d>" % n + b"tail"
        return frame + hashlib.sha1(frame).digest()
    assert numbered_frames(build, [lambda n: b"<%d>" % n], 10, False) is build


def test_a_cut_number_is_left_to_scapy():
    """A short id in a short frame: the mark ends in the middle of the number."""
    def build(n):
        return b"head" + (b"[ab#%d]" % n)[:7] + b"\0"
    make = numbered_frames(build, [lambda n: b"[ab#%d]" % n], 1000, False)
    assert [make(n) for n in range(1000, 1200)] == [build(n) for n in range(1000, 1200)]


def test_a_stream_without_loss_measurement_sends_one_frame(on_wire):    # noqa: F811
    frames = on_wire(frame_size=128, flow_tracking_enabled=False)
    assert len(frames) == 200 and len(set(frames)) == 1
