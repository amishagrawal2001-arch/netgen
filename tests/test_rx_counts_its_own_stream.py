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
            self.filter = _kw.get("filter")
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
    # With a VLAN. It was there before, so it is not deleted at the end.
    monkeypatch.setattr(gen, "_ensure_vlan_rx_visible", lambda *a: (
        gen._VLAN_SUBIF_EXISTING.add("ngt1.100"), "ngt1.100")[1])
    tracker, stop = gen.StreamTracker(), threading.Event()

    def make(name, **selector):
        tracker.add_stream({"stream_id": name, "interface": "ngt0", "stream_name": name})
        gen.start_rx_counter("ngt1", name, name, tracker, stop, selector={
            "l4": "udp", "src_ip": "10.0.0.1", "dst_ip": "11.0.0.2",
            "sport": 4791, "dport": 4791, **selector})
        return started[-1], lambda: tracker.find_stream_by_id("ngt0", name)["rx_count"]
    make.tracker, make.started = tracker, started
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


def dpdk_frame(name, seq, size, times=False, vlan=False, queue=0, port=4791):
    """Byte for byte as tx_loop() in tx_worker.c builds it: snprintf() writes
    the mark into what is left of the frame, which ends it with a 0."""
    from scapy.all import IP, UDP, Dot1Q, Ether
    head = Ether(dst="02:00:00:00:00:02", src="02:00:00:00:00:01")
    if vlan:
        head = head / Dot1Q(vlan=100)
    head = head / IP(src="10.0.0.1", dst="11.0.0.2") / UDP(sport=4791, dport=port)
    room = max(size, 60) - len(head)
    stamp = b""
    if times and room >= 16:
        stamp = b"NLAT" + bytes(4) + (12345678 + seq).to_bytes(8, "big")
        room -= 16
    mark = f"[{name[:63]}/q{queue}#{seq}]".encode()     # char stream_id[64]
    text = mark[:room - 1] if room else b""
    return Ether(bytes(head / (stamp + text.ljust(room, b"\0"))))


ONE, TWO = "3ede73ca-79a1-4d1e-adac-e1aa85662fed", "e0102865-df92-43d4-ba80-1439fbf07974"


@pytest.mark.parametrize("size, options", [
    (64, {}), (64, {"times": True}), (64, {"vlan": True}), (84, {}), (85, {}),
    (86, {}), (90, {}), (90, {"times": True}), (128, {}), (128, {"times": True})])
def test_short_frames_of_the_dpdk_sender(receiver, size, options):
    """A frame of 64 bytes, which the stream window proposes, has room for 21
    characters of the mark."""
    (one, count_one), (two, count_two) = receiver(ONE), receiver(TWO)
    for name, packets in ((ONE, 12), (TWO, 7)):
        for seq in range(packets):
            for sniffer in (one, two):
                sniffer.gets(dpdk_frame(name, seq, size, **options))
    assert (count_one(), count_two()) == (12, 7)


@pytest.mark.parametrize("port", [4791, 5001], ids=["roce-port", "other-port"])
@pytest.mark.parametrize("queues", [1, 2, 4])
def test_each_queue_of_the_dpdk_sender_counts(receiver, queues, port):
    """Each of them numbers its packets from 0. With a VLAN there are two
    sniffers, and a packet that both get counts once."""
    import scapy.contrib.roce       # noqa: F401  as the Scapy sender does
    _last, count = receiver(ONE, vlan_id=100)
    assert len(receiver.started) == 2
    for seq in range(50):
        for queue in range(queues):
            for sniffer in receiver.started:
                sniffer.gets(dpdk_frame(ONE, seq, 128, vlan=True, queue=queue, port=port))
    assert count() == 50 * queues


@pytest.mark.parametrize("size", [64, 90, 128, 256])
@pytest.mark.parametrize("name, sent_as", [
    ("a" * 80, "a" * 80),               # longer than tx_worker takes
    (ONE, ONE + "_inst1"),              # several processes send one stream
    ("lab [1] #2", "lab [1] #2"),
    ("ab", "ab"), ("one", "one")])
def test_no_packet_of_the_own_stream_is_refused(receiver, name, sent_as, size):
    sniffer, count = receiver(name)
    for seq in range(12):
        sniffer.gets(dpdk_frame(sent_as, seq, size))
    assert count() == 12


def test_a_mark_that_is_cut_before_the_names_differ_counts_as_before(receiver):
    names = "the-very-same-start-one", "the-very-same-start-two"
    (one, count_one), (two, count_two) = receiver(names[0]), receiver(names[1])
    for sniffer in (one, two):
        sniffer.gets(dpdk_frame(names[0], 0, 64))       # "[the-very-same-start-"
    assert (count_one(), count_two()) == (1, 1)


def test_a_payload_that_only_looks_like_a_mark_counts_as_before(receiver):
    from scapy.all import IP, UDP, Ether
    sniffer, count = receiver(ONE)
    for payload in (b"[x", b"[some text]", b"[", b"[\0\0", b"NLAT", b"[a\0b\0"):
        sniffer.gets(Ether(bytes(Ether() / IP(src="10.0.0.1", dst="11.0.0.2")
                                 / UDP(sport=4791, dport=4791) / payload)))
    assert count() == 6


@pytest.mark.parametrize("answer", ["RA", "SA"])
def test_the_answers_of_a_device_are_no_packets_of_the_stream(receiver, answer):
    """A device with the address answers each TCP packet. 5,000 were sent, and
    10,000 "received", so half of them could be lost and nobody saw it."""
    from scapy.all import IPv6, TCP, Ether
    sniffer, count = receiver("one", l4="tcp", src_ip6="2001:db8::1", dst_ip6="2001:db8::2",
                              sport=40005, dport=50005, direction="either")
    sniffer.gets(Ether() / IPv6(src="2001:db8::1", dst="2001:db8::2") / TCP(sport=40005, dport=50005))
    sniffer.gets(Ether() / IPv6(src="2001:db8::2", dst="2001:db8::1") / TCP(sport=50005, dport=40005, flags=answer))
    assert count() == 1


@pytest.mark.parametrize("system, begins", [("linux", "inbound and ("), ("darwin", "((")])
def test_what_the_server_sends_itself_is_left_out(receiver, monkeypatch, system, begins):
    """libpcap knows "inbound" on Linux only."""
    monkeypatch.setattr(gen.sys, "platform", system)
    sniffer, _count = receiver("one", l4="udp", src_ip="192.0.2.1", dst_ip="192.0.2.2", sport=1, dport=2)
    assert sniffer.filter.startswith(begins)
