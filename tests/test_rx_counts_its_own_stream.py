"""Two streams with the same addresses and ports, which the stream window
proposes for each new stream: a receiver counts the packets of its own."""
import threading

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402


@pytest.fixture
def receiver(monkeypatch):
    import scapy.all as scapy
    started = []

    class Sniffer:
        def __init__(self, prn=None, lfilter=None, **_kw):
            self.prn, self.lfilter = prn, lfilter
            started.append(self)

        def start(self):
            pass

        def stop(self):
            pass

        def gets(self, packet):
            if self.lfilter(packet):
                self.prn(packet)

    monkeypatch.setattr(scapy, "AsyncSniffer", Sniffer)
    monkeypatch.setattr(scapy, "get_if_hwaddr", lambda _i: "02:00:00:00:00:02")
    tracker, stop = gen.StreamTracker(), threading.Event()

    def make(name):
        tracker.add_stream({"stream_id": name, "interface": "ngt0", "stream_name": name})
        gen.start_rx_counter("ngt1", name, name, tracker, stop, selector={
            "l4": "udp", "src_ip": "10.0.0.1", "dst_ip": "11.0.0.2",
            "sport": 4791, "dport": 4791})
        return started[-1], lambda: tracker.find_stream_by_id("ngt0", name)["rx_count"]
    yield make
    stop.set()


def packet(mark=None, seq=0):
    from scapy.all import IP, UDP, Ether
    p = Ether() / IP(src="10.0.0.1", dst="11.0.0.2") / UDP(sport=4791, dport=4791)
    p = gen._append_sig_with_seq(p, mark, seq) if mark else p / (b"x" * 20)
    return Ether(bytes(p))


def test_each_stream_counts_its_own_packets(receiver):
    (one, count_one), (two, count_two) = receiver("one"), receiver("two")
    for seq in range(5):
        for sniffer in (one, two):
            sniffer.gets(packet("one", seq))
    for seq in range(3):
        for sniffer in (one, two):
            sniffer.gets(packet("two", seq))
    assert (count_one(), count_two()) == (5, 3)


def test_packets_of_the_dpdk_sender_and_packets_without_a_mark(receiver):
    (one, count_one), (two, count_two) = receiver("one"), receiver("two")
    for sniffer in (one, two):
        sniffer.gets(packet("one/q3", 0))   # as tx_worker writes it
    assert (count_one(), count_two()) == (1, 0)
    one.gets(packet())      # no mark: addresses and ports decide, as before
    assert count_one() == 2
