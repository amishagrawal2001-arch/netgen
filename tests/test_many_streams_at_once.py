"""Many Scapy streams at once. Each packet took the one lock of all streams and,
without a whole mark, Scapy took it apart: 30 streams sent 40 % of their rate."""
import os
import threading

import pytest

import multithreaded_traffic_gen as gen

scapy = pytest.importorskip("scapy.all")
Ether, Dot1Q, IP, IPv6, UDP, TCP, ICMP, GRE = (
    getattr(scapy, n) for n in ("Ether", "Dot1Q", "IP", "IPv6", "UDP", "TCP", "ICMP", "GRE"))


def row(sid, interface="a"):
    return {"stream_id": sid, "interface": interface, "stream_name": sid}


def test_counting_does_not_wait_for_the_other_streams():
    tracker = gen.StreamTracker()
    for n in range(3):
        tracker.add_stream(row(f"s{n}"))

    def count():
        tracker.update_tx_by_id("a", "s1", count=5)
        for _ in range(4):
            tracker.update_rx("b", "s1", "s1")
        tracker.update_rx("b", "gone", "gone")
        tracker.update_tx_by_id("other", "s1")
    with tracker.lock:
        thread = threading.Thread(target=count, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
    counts = {s["stream_id"]: (s["tx_count"], s["rx_count"]) for s in tracker.get_stream_stats()}
    assert counts == {"s0": (0, 0), "s1": (5, 4), "s2": (0, 0)}


def test_two_receivers_of_one_stream_lose_no_packet():
    tracker = gen.StreamTracker()
    tracker.add_stream(row("s"))
    threads = [threading.Thread(target=lambda: [tracker.update_rx("b", "s", "s") for _ in range(20000)])
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert tracker.get_stream_stats("s")[0]["rx_count"] == 80000


def test_a_stream_is_found_as_long_as_it_has_a_row():
    tracker = gen.StreamTracker()
    tracker.add_stream(row("s"))
    tracker.add_stream(row("s", "b"))
    first = tracker.find_stream_by_id("a", "s")
    assert first["interface"] == "a" and tracker.find_stream_by_id("b", "s")["interface"] == "b"

    tracker.add_stream(row("s"))                    # started again
    again = tracker.find_stream_by_id("a", "s")
    assert again is not first
    tracker.remove_stream_by_id("a", "s", only=first)       # the end of the old run
    assert tracker.find_stream_by_id("a", "s") is again

    tracker.remove_stream_by_id("a", "s")
    assert tracker.find_stream_by_id("a", "s") is None
    assert tracker.find_stream_by_id("b", "s") is not None
    tracker.remove_stream_by_id("b", "s")
    assert tracker.find_stream_by_id("b", "s") is None and not tracker._rows
    assert tracker.find_or_add_stream(row("s"))[1]
    assert tracker.find_stream_by_id("a", "s") is not None


V4, V6 = IP(src="192.0.2.1", dst="192.0.2.2"), IPv6(src="2001:db8::1", dst="2001:db8::2")
HEAD = Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")


@pytest.mark.parametrize("load", [0, 1, 10, 22, 200])
@pytest.mark.parametrize("l4", [UDP(sport=1, dport=4791), UDP(sport=1, dport=4789), TCP(sport=1, dport=2),
                                TCP(sport=1, dport=2, options=[("NOP", None)] * 4)])
@pytest.mark.parametrize("l3", [V4, V6])
@pytest.mark.parametrize("tags", [0, 1, 2])
def test_a_plain_frame_is_read_as_scapy_does(tags, l3, l4, load):
    packet = HEAD
    for n in range(tags):
        packet = packet / Dot1Q(vlan=n + 5)
    data = os.urandom(load)
    frame = bytes(packet / l3 / l4 / data)
    flow, payload = gen._plain(frame + bytes(7))        # as the wire fills it up
    assert payload == data
    other = bytes(packet / l3 / type(l4)(sport=1, dport=3) / data)
    assert gen._plain(other)[0] != flow


@pytest.mark.parametrize("packet", [
    HEAD / V4 / ICMP() / b"data", HEAD / V4 / GRE() / V4 / UDP(), HEAD / V4 / V4 / UDP() / b"data",
    HEAD / IP(dst="192.0.2.2", flags="MF") / UDP() / bytes(40),
    HEAD / IP(dst="192.0.2.2", frag=5) / UDP() / bytes(40), HEAD / scapy.ARP()])
def test_other_frames_are_left_to_scapy(packet):
    assert gen._plain(bytes(packet)) is None


@pytest.mark.parametrize("l4", [UDP(sport=1, dport=2), TCP(sport=1, dport=2)])
@pytest.mark.parametrize("l3", [V4, V6])
def test_a_frame_that_is_cut_off_does_no_harm(l3, l4):
    frame = bytes(HEAD / l3 / l4 / b"0123456789")
    for end in range(len(frame)):
        assert gen._plain(frame[:end]) is None


def test_scapy_looks_at_the_cards_only_once(monkeypatch):
    from scapy.config import conf
    asked = []
    monkeypatch.setattr(type(conf.ifaces), "reload", lambda self: asked.append(1))
    monkeypatch.setattr(gen, "_build_bpf", lambda *a: (_ for _ in ()).throw(RuntimeError("far enough")))
    for n in range(3):
        with pytest.raises(RuntimeError, match="far enough"):
            gen.start_rx_counter("lo0", "s", f"s{n}", gen.StreamTracker(), threading.Event(), selector={})
    assert len(asked) <= 1


@pytest.mark.parametrize("rate, wanted", [
    ({"stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": "3000"}, 3000),
    ({"stream_rate_type": "Line Rate"}, None)])
def test_a_stream_says_which_rate_it_should_have(monkeypatch, rate, wanted):
    import run_tgen_server as server
    sent, stop = [], threading.Event()
    monkeypatch.setattr(gen, "tx_line", lambda iface: None)

    def sendp(frames, **_kw):
        list(frames)
        sent.append(dict(gen.stream_tracker.find_stream_by_id("lo0", "w1")))
        stop.set()
    monkeypatch.setattr(gen, "sendp", sendp)
    gen.stream_tracker.add_stream({**row("w1", "lo0"), "stop_event": stop})
    gen.generate_packets({"stream_id": "w1", "name": "w1", "L3": "IPv4", "L4": "UDP", "frame_size": 128,
                          "stream_rate_control": rate, "engine": "scapy"}, "lo0", stop)
    notes = server._notes_of({"last_error": None, **sent[0]})
    assert notes.get("rate_wanted") == (pytest.approx(wanted) if wanted else None)
    assert "held_back" not in notes
    assert server._notes_of({**sent[0], "held_back": gen.time.monotonic()})["held_back"]
