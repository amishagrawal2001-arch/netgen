"""With 100 source addresses one of them was sent 1,000 times in the first second
and another one 3 times. Scapy needs a millisecond for a packet, and at the start,
and each time the number in the packets had one more digit, all were built again.
While there was no time, the last one went out again.

Now Scapy builds the first one, and the next address is put into its bytes."""
from collections import Counter

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import all_by_scapy, on_wire        # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from tests.test_ui_packets_in_turn import KINDS, SOURCES, data      # noqa: E402
from utils.frames_in_turn import FramesInTurn       # noqa: E402
from utils.generic import _apply_frame_size, build_generic_packet, get_packet_config        # noqa: E402

MARKS = [lambda n: gen._whole_mark(ONE, n), lambda n: gen._short_mark(ONE, n)]
V6 = {"ipv6_source": "2001:db8::fffe", "ipv6_destination": "2001:db8:1::1",
      "ipv6_source_mode": "Increment", "ipv6_source_increment_count": "4",
      "ipv6_source_increment_step": "1"}
ALL = dict(
    mac={"mac_source_address": "02:00:00:00:00:fe", "mac_destination_address": "02:00:00:00:01:00",
         "mac_source_mode": "Increment", "mac_source_count": "3", "mac_source_step": "1"},
    vlan={"vlan_id": "255", "vlan_priority": "5", "vlan_increment": True,
          "vlan_increment_value": "1", "vlan_increment_count": "3"},
    ipv4={"ipv4_source": "10.0.255.254", "ipv4_destination": "10.1.0.1", **SOURCES,
          "ipv4_source_increment_count": "4", "ipv4_destination_mode": "Increment",
          "ipv4_destination_increment_step": "3", "ipv4_destination_increment_count": "5"},
    ipv6=V6,
    udp={"udp_source_port": "255", "udp_increment_source_port": True, "udp_source_port_count": "3"},
    tcp={"tcp_source_port": "255", "tcp_destination_port": "9", "tcp_increment_source_port": True,
         "tcp_source_port_count": "3", "tcp_sequence_number": "65535", "tcp_sequence_count": "4",
         "tcp_sequence_step": "1"},
    rocev2={"rocev2_destination_qp": "255", "rocev2_qp_increment": True, "rocev2_qp_count": "3",
            "rocev2_source_gid": "0:0:0:0:0:ffff:192.0.2.1", "rocev2_gid_source_mode": "Increment",
            "rocev2_gid_source_count": "4"})
SPRAY = {"qp_start": 98, "qp_end": 101, "pasid_start": 9, "pasid_end": 11, "enable_spray": True}


class Turn:
    """FramesInTurn on a stream with 100 addresses, and a clock of its own."""

    def __init__(self, count=100, cost=0.001, most=2048, loss=True, sizes=None, own=True, **more):
        self.now, self.built, self.drawn = 0.0, [], []
        stream = {"frame_size": 128, "L3": "IPv4", "L4": "UDP", **data(
            ipv4={"ipv4_source": "10.0.0.1", **SOURCES, "ipv4_source_increment_count": str(count)}), **more}
        config = get_packet_config(stream)

        def build(n, size):
            self.now += cost
            self.built.append(n)
            return build_generic_packet(stream, config, **gen._the_nth(config, n), size=size)

        def number(pkt, n):
            self.now += cost
            return bytes(gen._append_sig_with_seq(pkt.copy(), ONE, n, True))

        def size():
            self.drawn.append(next(sizes) if sizes else 128)
            return self.drawn[-1]
        self.turn = FramesInTurn(
            build, count, size, bool(sizes), (lambda n: gen._the_nth(config, n)) if own else None,
            loss and number, MARKS, most, lambda: self.now)
        self.sent = 0

    def next(self, count, interval=.1):
        frames = self.turn.next(count, self.sent, interval)
        self.sent += count
        assert len(frames) == count
        return [int.from_bytes(one[28:30], "big") for one in frames], frames


def in_turn(sources, count):
    return all(b == a % count + 1 for a, b in zip(sources, sources[1:]))


# ------------------------------------------------------------ evenness

@pytest.mark.parametrize("loss", [True, False], ids=["loss", "no loss"])
@pytest.mark.parametrize("batch, interval", [(1, .01), (100, .1), (2000, .1), (64, .00001)])
def test_every_address_as_often_as_the_others(batch, interval, loss):
    """From the first packet on, and also where the number gets one more digit."""
    turn, sources = Turn(loss=loss), []
    while len(sources) < 12000:
        sources += turn.next(batch, interval)[0]
    assert in_turn(sources, 100) and sources[0] == 1
    assert max(Counter(sources).values()) - min(Counter(sources).values()) <= 1
    assert len(turn.built) <= 5 * (5 if loss else 1), "for each length of the number"


def test_the_whole_way_through_the_sender(on_wire, monkeypatch):       # noqa: F811
    from scapy.all import IP, Ether
    more = data(ipv4={**SOURCES, "ipv4_source_increment_count": "40"})
    sources = [int(Ether(one)[IP].src.split(".")[3]) for one in on_wire(frame_size=128, **more)]
    assert set(Counter(sources).values()) == {5} and in_turn(sources, 40)


def test_each_size_has_the_next_address():
    from itertools import cycle
    turn, sources = Turn(sizes=cycle([64, 576, 64, 1518, 576, 64, 64])), []
    for _ in range(120):
        now, frames = turn.next(100)
        sources += now
        assert [len(one) + 4 for one in frames] == turn.drawn[-100:]
    assert in_turn(sources, 100)


def test_a_size_that_is_not_ready_does_not_take_the_turn():
    """Each length of the frame needs its first packet, and that takes time."""
    import random
    some = random.Random(1)
    turn, sources, sizes = Turn(sizes=iter(lambda: some.randint(100, 1500), None)), [], set()
    for _ in range(60):
        began = turn.now
        now, frames = turn.next(100)
        sources += now
        sizes |= {len(one) for one in frames}
        assert turn.now - began < .07, "the rest of the time is for the other streams"
    assert in_turn(sources, 100) and len(sizes) > 200


def test_an_address_keeps_its_turn_when_scapy_takes_long():
    """Seen on a server: 67 ms for one packet, and the next 100 had no time."""
    import random
    some = random.Random(1)
    turn, sources = Turn(sizes=iter(lambda: some.randint(100, 1500), None), most=300), []
    for n in range(150):
        turn.now += .1
        real, turn.turn.build = turn.turn.build, lambda *a: setattr(
            turn, "now", turn.now + (.2 if n % 10 == 5 else 0)) or real(*a)
        sources += turn.next(20)[0]
        turn.turn.build = real
    assert in_turn(sources, 100) and len(turn.turn.kept) == 300


def test_a_stream_that_is_behind_builds_less():
    """Four streams with frames of any size sent half of their packets."""
    import random

    def built(slower):
        some = random.Random(1)
        turn = Turn(sizes=iter(lambda: some.randint(100, 1500), None), most=300)
        for _ in range(100):
            began = turn.now
            turn.next(20)
            turn.now = max(turn.now, began + .1) + slower
        return len(turn.built) / turn.now
    assert built(slower=.1) < built(slower=0) / 2


def test_more_addresses_than_are_kept():
    """At a rate that leaves the time for it each is sent in its turn."""
    turn, sources = Turn(count=3000, most=300), []
    for _ in range(90):
        sources += turn.next(100)[0]
    assert in_turn(sources, 3000) and set(Counter(sources).values()) == {3}
    assert len(turn.turn.kept) == len(turn.turn.keys) == 300


def test_at_line_rate_those_that_are_kept_go_out_in_turn():
    """Making a packet takes time too, when they never end."""
    turn, sources = Turn(count=3000, most=300, loss=False), []
    turn.turn.clock = lambda: setattr(turn, "now", turn.now + .00002) or turn.now
    for _ in range(2000):
        sources += turn.next(64, .0001)[0]
    assert len(set(sources)) > 2500
    assert not any(a == b for a, b in zip(sources, sources[1:])), "never the same one again"
    assert max(Counter(sources).values()) < 4 * len(sources) / len(set(sources))


def test_without_time_scapy_sends_those_that_are_kept_in_turn():
    turn, sources = Turn(own=False, loss=False), []
    for _ in range(20):
        sources += turn.next(100, .02)[0]
    assert len(turn.built) == 101 and in_turn(sources[-1000:], 100)
    assert max(Counter(sources[:100]).values()) <= 100 // 9 + 1, "not the last one again and again"


# ------------------------------------------------------------ the bytes

@pytest.mark.parametrize("loss", [True, False], ids=["loss", "no loss"])
@pytest.mark.parametrize("size", [64, 101, 128, 1500])
@pytest.mark.parametrize("kind", [*KINDS, "mpls", "tcp6", "rocev2 over ipv6", "pattern"])
def test_the_frames_are_those_of_scapy(on_wire, monkeypatch, kind, size, loss):     # noqa: F811
    """All that can be another one in turn, at once."""
    v6, more = {"L3": "IPv6"}, dict(ALL)
    kinds = {**KINDS, "mpls": {"L2": "MPLS"}, "tcp6": {**v6, "L4": "TCP"},
             "rocev2 over ipv6": {**v6, "L4": "RoCEv2"}, "pattern": {"Payload": "Pattern"}}[kind]
    if kind == "mpls":
        more["mpls"] = {"mpls_label": "16", "mpls_ttl": "64"}
    if kind == "pattern":
        more["payload"] = {"payload_data": "abc123"}
    stream = dict(kinds, frame_size=size, VLAN="Tagged", flow_tracking_enabled=loss,
                  uec={**SPRAY, "enable_rocev2": size == 128}, **data(**more))
    fast = on_wire(**stream)
    all_by_scapy(monkeypatch)
    assert fast == on_wire(**stream)
    assert len(fast) == 200 and (kind == "arp" or len({one[:42] for one in fast}) >= 12)


def test_a_payload_of_another_length(on_wire, monkeypatch):     # noqa: F811
    """QP=99 and QP=100: what follows is one byte further back."""
    built, real = [], gen.generate_uec_rocev2_packet
    monkeypatch.setattr(gen, "generate_uec_rocev2_packet", lambda *a, **kw: built.append(1) or real(*a, **kw))
    frames = on_wire(L4="UEC", frame_size=128, uec=SPRAY)
    said = [one[42:].split(b"[")[0].rstrip(b"\0").decode() for one in frames]
    assert said == [f"UEC QP={98 + n % 4} PASID={9 + n % 3}" for n in range(200)]
    assert len(built) < 30


@pytest.mark.parametrize("which, port", [(70, 65535), (3, 65530)])
def test_what_does_not_fit_is_said_as_before(sender, which, port):      # noqa: F811
    """65536 is no port. Scapy says so."""
    cable, runs = sender
    _, row = runs(max_packets=1000, **data(udp={
        "udp_source_port": str(port), "udp_increment_source_port": True, "udp_source_port_count": "100"}))
    assert row["last_error"].startswith("The packets can't be built: ")


def test_a_packet_that_is_another_one_is_left_to_scapy(monkeypatch):
    """What is put into the bytes is compared with some packets of Scapy."""
    turn = Turn(count=8, loss=False)
    real = turn.turn.build

    def build(n, size):
        pkt = real(n, size)
        pkt.lastlayer().load = bytes([n]) * 20      # nobody has said that it is another one
        return _apply_frame_size(pkt, {}, 128)
    turn.turn.build = build
    frames = turn.next(16)[1]
    assert [one[42:62] for one in frames] == [bytes([n % 8]) * 20 for n in range(16)]
    assert turn.turn.first == {(128, 0): None}


def test_an_address_that_is_not_where_it_should_be_is_left_to_scapy():
    turn = Turn(count=8, loss=False)
    real = turn.turn.values
    turn.turn.values = lambda n: {**real(n), "src_ip": f"192.0.2.{n + 1}"}      # Scapy sends 10.0.0.x
    assert turn.next(16)[0] == [n % 8 + 1 for n in range(16)]
    assert turn.turn.first == {(128, 0): None}
