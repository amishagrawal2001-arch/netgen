"""The receiver has room for the packets that come while it cannot run, and what
Linux leaves out all the same is not called lost for certain."""
import ctypes
import gc
import logging
import os
import socket
import struct
import sys
import threading
import time
import types

import pytest

import multithreaded_traffic_gen as gen
from tests.test_rx_counts_its_own_stream import packet
from utils import rx_socket


class Socket(socket.socket):
    """As a packet socket of Linux"""
    limit = None        # the kernel refuses more than this to a normal user

    def __init__(self):
        super().__init__(socket.AF_INET, socket.SOCK_DGRAM)
        self.bind(("127.0.0.1", 0))
        self.asked, self.left_out = [], 0

    def setsockopt(self, level, option, value):
        self.asked.append((option, value))
        if option == rx_socket._SO_RCVBUFFORCE and self.limit:
            raise PermissionError(1, "not permitted")

    def getsockopt(self, level, option, size=0):
        assert (level, option) == (rx_socket._SOL_PACKET, rx_socket._PACKET_STATISTICS)
        if self.fileno() == -1:
            raise OSError(9, "Bad file descriptor")
        left_out, self.left_out = self.left_out, 0
        return struct.pack("II", 100 + left_out, left_out)


class Listen:
    """As the class of Scapy for a plain socket"""
    closed = False

    def __init__(self, iface=None, **_kw):
        self.ins = Socket()

    def fileno(self):
        return self.ins.fileno()

    def recv_raw(self, size=65535):
        from scapy.all import Ether
        return Ether, self.ins.recv(size), None

    def close(self):
        self.closed = True
        self.ins.close()


@pytest.fixture
def running(monkeypatch):
    """The real receiver of a stream with such a socket"""
    from scapy import all as scapy
    from scapy.config import conf
    made = []

    class Sniffer:
        def __init__(self, prn=None, lfilter=None, L2socket=None, iface=None, **_kw):
            self.prn, self.lfilter = prn, lfilter
            self.scapy = L2socket(iface=iface)
            self.socket = self.scapy.ins
            made.append(self)

        def start(self):
            pass

        def stop(self):
            self.scapy.close()

        def gets(self, one):
            if self.lfilter(one):
                self.prn(one)

    monkeypatch.setattr(socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(conf, "L2listen", conf.L2listen)

    def roomy(opened):          # start_rx_counter() chooses libpcap
        conf.L2listen = Listen
        return rx_socket.roomy_socket(opened)
    monkeypatch.setattr(gen, "roomy_socket", roomy)
    monkeypatch.setattr(scapy, "AsyncSniffer", Sniffer)
    monkeypatch.setattr(scapy, "get_if_hwaddr", lambda _iface: "02:00:00:00:00:02")
    tracker, stop = gen.StreamTracker(), threading.Event()
    tracker.add_stream({"stream_id": "one", "interface": "ngt0", "stream_name": "one"})

    def start():
        gen.start_rx_counter("ngt1", "one", "one", tracker, stop, selector={
            "l4": "udp", "src_ip": "10.0.0.1", "dst_ip": "11.0.0.2",
            "sport": 4791, "dport": 4791})
        return made[-1]
    start.tracker, start.stop = tracker, stop
    start.count = lambda: tracker.find_stream_by_id("ngt0", "one")["rx_count"]
    start.numbers = lambda: [(row["seq_expected"], row["seq_missing"])
                             for row in tracker.get_stream_stats()][0]
    yield start
    stop.set()


@pytest.mark.parametrize("limit", [None, 212992])
def test_there_is_room_for_the_packets_of_seconds(running, monkeypatch, limit):
    monkeypatch.setattr(Socket, "limit", limit)
    asked = running().socket.asked
    assert asked.pop(0) == (rx_socket._PACKET_IGNORE_OUTGOING, 1)
    assert asked == ([(rx_socket._SO_RCVBUFFORCE, 8 << 20)]
                     + [(socket.SO_RCVBUF, 8 << 20)] * bool(limit))


def test_libpcap_gets_room_before_it_opens_and_only_for_the_receiver(monkeypatch):
    done = []
    pcap = types.ModuleType("scapy.libs.winpcapy")
    pcap.pcap_set_buffer_size = lambda handle, size: done.append((handle, size))
    pcap.pcap_activate = lambda handle: done.append(handle) or 0
    pcap.pcap_stat = type("CStat", (ctypes.Structure,), {"_fields_": [("ps_drop", ctypes.c_uint)]})
    pcap.pcap_stats = lambda _handle, _seen: 0
    monkeypatch.setitem(sys.modules, "scapy.libs.winpcapy", pcap)
    import scapy.libs
    monkeypatch.setattr(scapy.libs, "winpcapy", pcap, raising=False)
    from scapy.config import conf

    class Pcap:
        closed = False

        def __init__(self, handle):
            from scapy.libs.winpcapy import pcap_activate
            self.pcap_fd = types.SimpleNamespace(pcap=handle)
            pcap_activate(handle)

        def close(self):
            self.closed = True

    monkeypatch.setattr(socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(conf, "L2listen", Pcap)
    opened = []
    roomy = rx_socket.roomy_socket(opened)
    rx_socket.roomy_socket([])          # the next stream: not packed in twice
    one = roomy("mine")
    Pcap("of the packet capture")
    assert done == [("mine", 8 << 20), "mine", "of the packet capture"]
    assert opened == [one]


def test_libpcap_leaves_out_what_the_server_sends(monkeypatch):
    """The resets of a device were counted as packets of the TCP stream. With
    "inbound" in the filter the first 100 packets of each stream were missing."""
    asked = []

    def set_direction(handle, way):
        asked.append((handle.value, way))
        return 0
    pcap = types.ModuleType("scapy.libs.winpcapy")
    monkeypatch.setitem(sys.modules, "scapy.libs.winpcapy", pcap)
    import scapy.libs
    monkeypatch.setattr(scapy.libs, "winpcapy", pcap, raising=False)
    handle = ctypes.pointer(ctypes.c_int())
    assert not rx_socket._only_what_comes_in(handle)        # an old libpcap
    pcap._lib = types.SimpleNamespace(pcap_setdirection=set_direction)
    assert rx_socket._only_what_comes_in(handle)
    assert asked == [(ctypes.addressof(handle.contents), 1)]


def test_hundreds_of_receivers_do_not_take_all_memory(running, monkeypatch):
    """Up to 500 streams can send, and one with a VLAN has two sockets."""
    monkeypatch.setattr(rx_socket, "_open", set())
    running()                       # chooses the plain socket
    roomy = rx_socket.roomy_socket([])
    many = [roomy() for _ in range(130)]
    rooms = [one.ins.asked[-1][1] >> 10 for one in many]
    # The first one is that of running().
    assert rooms == [8192] * 31 + [2048] * 96 + [512] * 3
    assert sum(rooms) + 870 * 512 < 1 << 20         # KB: under 1 GB with 1000
    for one in many:
        one.close()
        one.close()
    assert roomy().ins.asked[-1][1] == 8 << 20      # there is room again


def test_what_libpcap_left_out_is_known_after_the_end(monkeypatch):
    left_out = [40]                     # before the filter was set

    def stats(_handle, seen):
        seen._obj.ps_drop = left_out[0]     # libpcap adds them up itself
        return 0

    class CStat(ctypes.Structure):
        _fields_ = [("ps_drop", ctypes.c_uint)]
    pcap = types.ModuleType("scapy.libs.winpcapy")
    pcap.pcap_activate, pcap.pcap_stat, pcap.pcap_stats = (lambda _h: 0), CStat, stats
    monkeypatch.setitem(sys.modules, "scapy.libs.winpcapy", pcap)
    import scapy.libs
    monkeypatch.setattr(scapy.libs, "winpcapy", pcap, raising=False)
    from scapy.config import conf

    class Pcap:
        closed = False

        def __init__(self):
            self.pcap_fd = types.SimpleNamespace(pcap=1)

        def close(self):
            self.closed, self.pcap_fd = True, None
    monkeypatch.setattr(socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(conf, "L2listen", Pcap)
    one = rx_socket.roomy_socket([])()
    assert one.left_out() == 0          # the stream had not sent anything
    left_out[0] += 7
    assert (one.left_out(), one.left_out()) == (7, 7)
    one.close()
    one.close()
    assert one.left_out() == 7 and not one.waits()


def test_the_loss_is_not_certain_when_linux_has_left_packets_out(running):
    sniffer = running()
    for number in (0, 1, 2, 4):
        sniffer.gets(packet("one", number))
    assert running.numbers() == (5, 1)
    assert running.tracker.get_stream_stats()[0]["rx_left_out"] == 0
    sniffer.socket.left_out = 3
    assert running.numbers() == (None, None)
    assert running.tracker.get_stream_stats()[0]["rx_left_out"] == 3
    sniffer.gets(packet("one", 5))
    assert running.numbers() == (None, None)        # for the rest of this run


def test_when_nothing_is_missing_it_does_not_matter_what_linux_left_out(running):
    """Several streams can have the same addresses: it was one of another."""
    sniffer = running()
    for number in range(5):
        sniffer.gets(packet("one", number))
    sniffer.socket.left_out = 3
    assert running.numbers() == (5, 0)
    assert running.tracker.get_stream_stats()[0]["rx_too_slow"] is True
    sniffer.gets(packet("one", 6))
    assert running.numbers() == (None, None)


def test_the_statistics_do_not_hold_up_the_packets(running, monkeypatch):
    """Linux is asked without the lock that each packet needs."""
    running()
    free = []
    monkeypatch.setattr(gen.NumbersSeen, "left_out", lambda _self: free.append(
        not running.tracker.lock.locked()) or 0)
    running.tracker.get_stream_stats()
    assert free and all(free)


def test_a_stream_on_two_ports_has_no_exact_loss(running):
    sniffer = running()
    sniffer.gets(packet("one", 0))
    assert running.numbers() == (1, 0)
    running.tracker.add_stream({"stream_id": "one", "interface": "ngt5", "stream_name": "one"})
    assert running.numbers() == (None, None)


def test_a_socket_that_is_closed_changes_nothing(running):
    sniffer = running()
    sniffer.gets(packet("one", 0))
    sniffer.stop()
    assert running.numbers() == (1, 0)


def test_what_waits_at_the_end_is_still_counted(running, monkeypatch, caplog):
    sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda seconds: sleep(min(seconds, .05)))
    sniffer = running()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.sendto(b"a packet", sniffer.socket.getsockname())
    sniffer.socket.left_out = 7
    with caplog.at_level(logging.WARNING):
        running.stop.set()
        sleep(.4)
        assert sniffer.socket.fileno() != -1        # one waits: not closed yet
        sniffer.socket.recv(100)
        for _ in range(100):
            if sniffer.socket.fileno() == -1:
                break
            sleep(.02)
    assert sniffer.socket.fileno() == -1
    assert "too slow for 7 packets that came" in caplog.text


def test_what_is_not_read_at_the_end_may_not_be_lost(running, monkeypatch, caplog):
    sleep, clock = time.sleep, time.monotonic
    monkeypatch.setattr(time, "sleep", lambda seconds: sleep(min(seconds, .05)))
    monkeypatch.setattr(time, "monotonic", lambda: clock() * 20)    # 2 s are soon over
    sniffer = running()
    for number in (0, 2):
        sniffer.gets(packet("one", number))
    assert running.numbers() == (3, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.sendto(b"a packet", sniffer.socket.getsockname())
    with caplog.at_level(logging.WARNING):
        running.stop.set()
        for _ in range(200):
            if sniffer.socket.fileno() == -1:
                break
            sleep(.02)
    assert "too slow for the last packets that came" in caplog.text
    assert running.numbers() == (None, None)
    row = running.tracker.get_stream_stats()[0]
    assert row["rx_too_slow"] is True and row["rx_left_out"] is None, "nobody knows how many"


def through_the_socket(sniffer, data):
    """What Scapy gives to the receiver when ``data`` comes on the line"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.sendto(bytes(data), sniffer.socket.getsockname())
    frame = sniffer.scapy.recv()
    sniffer.gets(frame)
    return frame


def test_only_a_packet_without_a_mark_is_taken_apart(running):
    sniffer = running()
    assert through_the_socket(sniffer, packet("one", 0))._packet is None
    assert running.count() == 1
    assert through_the_socket(sniffer, packet())._packet is not None
    assert running.count() == 2             # by its addresses and ports
    through_the_socket(sniffer, packet("two", 0))
    assert running.count() == 2             # that of another stream


def test_a_broken_packet_does_not_end_the_receiver(running, monkeypatch):
    from scapy.all import Ether

    def broken(_data):
        raise ValueError("broken")
    sniffer = running()
    frame = rx_socket.Frame(broken, b"not a packet at all")
    assert bytes(frame.packet()) == b"not a packet at all"
    sniffer.gets(frame)
    sniffer.gets(rx_socket.Frame(Ether, bytes(packet("one", 0))))
    assert running.count() == 1


def test_the_receiver_is_open_before_the_stream_sends(running, monkeypatch):
    from scapy import all as scapy
    plain = scapy.AsyncSniffer
    opened = threading.Event()

    class Slow(plain):
        def __init__(self, started_callback=None, **kw):
            super().__init__(**kw)
            self.started = started_callback

        def start(self):
            def go():
                time.sleep(.15)
                opened.set()
                self.started()
                running.stop.wait(5)
            self.thread = threading.Thread(target=go, daemon=True)
            self.thread.start()
    monkeypatch.setattr(scapy, "AsyncSniffer", Slow)
    running()
    assert opened.is_set()


def test_a_receiver_that_cannot_open_does_not_hold_up_the_stream():
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    before = time.monotonic()
    assert not rx_socket.wait_until_open(types.SimpleNamespace(thread=thread), threading.Event())
    assert time.monotonic() - before < 1


def test_it_is_known_how_far_the_receiver_is_behind(running, monkeypatch):
    came_at = [time.time() - 4]
    monkeypatch.setattr(Listen, "recv_raw", lambda self, size=65535: (
        type(packet()), self.ins.recv(size), came_at[0]))
    sniffer = running()
    one = sniffer.scapy
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        for _ in range(2):
            other.sendto(bytes(packet("one", 0)), sniffer.socket.getsockname())
        assert one.behind() == 0            # nothing was read yet
        one.recv()
        assert 4 <= one.behind() < 5        # another one waits
        one.recv()
        assert one.behind() == 0


class Receiver:
    """Of a stream: it is behind for so many looks"""
    def __init__(self, looks):
        self.looks, self.asked = looks, 0

    def behind(self):
        self.asked += 1
        return 1.0 if self.asked <= self.looks else 0

    def left_out(self):
        return 0


@pytest.fixture
def sending(monkeypatch):
    """Sends a stream with the real sender, and has such a receiver"""
    from scapy import all as scapy

    def run(receiver, seconds=1, pps=100, stop_after=None):
        sent, stop = [], threading.Event()
        tracker = gen.StreamTracker()
        monkeypatch.setattr(gen, "stream_tracker", tracker)
        monkeypatch.setattr(gen, "sendp", lambda pkts, **_kw: sent.append(
            (time.perf_counter(), len(list(pkts)))), raising=False)
        monkeypatch.setattr(gen, "tx_line", lambda _iface: None)
        # Linux asks whether the port is there.
        monkeypatch.setattr("subprocess.run", lambda *_a, **_kw: types.SimpleNamespace(
            returncode=0, stdout="", stderr=""))
        monkeypatch.setattr(gen, "on_stream_stopped", lambda *_a, **_kw: None)
        monkeypatch.setattr(scapy, "get_if_hwaddr", lambda _iface: "02:00:00:00:00:02")
        tracker.add_stream({"stream_id": "one", "interface": "ngt0", "stream_name": "one"})
        numbers = gen.NumbersSeen()
        numbers.sockets.append(receiver)
        tracker.attach_numbers("one", numbers)
        if stop_after:
            threading.Timer(stop_after, stop.set).start()
        gen.generate_packets({
            "stream_id": "one", "name": "one", "L2": "Ethernet II", "L3": "IPv4", "L4": "UDP",
            "mac_source_address": "02:00:00:00:00:01",
            "mac_destination_address": "02:00:00:00:00:02",
            "ipv4_source": "10.0.0.1", "ipv4_destination": "11.0.0.2",
            "udp_source_port": 4791, "udp_destination_port": 4791,
            "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": pps,
            "stream_duration_mode": "Seconds", "stream_duration_seconds": seconds,
            "flow_tracking_enabled": False}, "ngt0", stop)
        return sent
    return run


def test_a_stream_waits_for_its_receiver(sending):
    slow = Receiver(looks=20)
    sent = sending(slow)
    assert slow.asked > 20
    assert sum(count for _when, count in sent) <= 100


def test_a_stream_does_not_wait_for_ever(sending, monkeypatch, caplog):
    monkeypatch.setattr(gen, "_WAIT_FOR_RECEIVER_S", .2)
    busy = Receiver(looks=10 ** 9)
    with caplog.at_level(logging.WARNING):
        sent = sending(busy)
    assert sum(count for _when, count in sent) >= 75    # it goes on without it
    assert caplog.text.count("does not keep up") == 1


def test_stop_ends_a_stream_that_waits(sending):
    before = time.monotonic()
    assert sending(Receiver(looks=10 ** 9), seconds=30, stop_after=.3) == []
    assert time.monotonic() - before < 2


def test_stop_ends_a_batch():
    """At a high rate a batch has 20,000 packets, and needs many seconds. What is
    sent after the receiver has ended would look lost."""
    stop = threading.Event()
    batch = gen._Batch([packet("one", number) for number in range(50)], stop)
    for number, _packet in enumerate(batch):
        if number == 9:
            stop.set()
    assert (batch.sent, batch.stopped) == (10, True)


def test_all_that_waits_is_read_at_once(tmp_path, monkeypatch):
    """With the real libpcap, from a file: it cannot open a port here."""
    pcap = pytest.importorskip("scapy.libs.winpcapy")
    from scapy.all import Ether, Raw, wrpcap
    sent = [Ether() / Raw(b"%d" % number * 40) for number in range(5)]
    for number, one in enumerate(sent):
        one.time = 1000.5 + number
    wrpcap(str(tmp_path / "f.pcap"), sent)
    handle = pcap.pcap_open_offline(str(tmp_path / "f.pcap").encode(),
                                    ctypes.create_string_buffer(256))
    assert handle
    monkeypatch.setattr(pcap, "pcap_setnonblock", lambda *_a: 0)    # not for a file
    read = rx_socket._reader(handle)
    came = [read() for _ in range(6)]
    assert came == [(1000.5 + number, bytes(one)) for number, one in enumerate(sent)] + [None]
    monkeypatch.setattr(pcap, "pcap_setnonblock", lambda *_a: -1)
    assert rx_socket._reader(handle) is None        # then one by one, as before
    pcap.pcap_close(handle)


def test_the_receiver_takes_all_that_waits_and_then_looks_for_stop(monkeypatch):
    waiting = list(range(1, 2501))
    sock = types.SimpleNamespace(
        next_one=True, recv=lambda: waiting.pop(0) if waiting else None)
    session = rx_socket.AllThatWaits()
    assert [len(list(session.recv(sock))) for _ in range(4)] == [1000, 1000, 500, 0]
    waiting[:] = [1, 2, 3]
    sock.next_one = None                            # its recv() waits for a packet
    assert list(session.recv(sock)) == [1]


def test_another_system_uses_the_socket_of_scapy(monkeypatch):
    monkeypatch.delattr(socket, "AF_PACKET", raising=False)
    assert rx_socket.roomy_socket([]) is None


def test_a_packet_that_waits_is_seen_with_more_than_1024_open_files(running):
    """select() does not take such a number: the last packets were not counted."""
    resource = pytest.importorskip("resource")
    gc.collect()    # tests before this one can have left thousands of files open
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    held = []
    try:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (4096, limit[1]))
        except (ValueError, OSError):
            pytest.skip("not that many files allowed")
        while not held or held[-1] < 1100:
            held.append(os.open(os.devnull, os.O_RDONLY))
        one = running().scapy
        assert one.fileno() > 1024 and not one.waits()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.sendto(b"a packet", one.ins.getsockname())
        until = time.monotonic() + 2
        while not one.waits() and time.monotonic() < until:
            time.sleep(.01)
        assert one.waits()
        one.close()
        assert not one.waits()
    finally:
        for number in held:
            os.close(number)
        resource.setrlimit(resource.RLIMIT_NOFILE, limit)
