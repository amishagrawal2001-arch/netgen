"""On Linux a stream sends its frames with one call for many. Scapy made one for
each packet, and several streams at once sent a fifth of what was asked for."""
import os
import re
import socket
import threading
import time

import pytest

pytest.importorskip("scapy")
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import receiver     # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from utils.rx_socket import _SO_RCVBUFFORCE     # noqa: E402
from utils.tx_line import AT_ONCE, tx_line      # noqa: E402


class Port:
    """Takes only some frames of each call, as a full queue does"""
    def __init__(self, room=30, fails=()):
        self.room, self.fails, self.calls, self.frames = room, list(fails), 0, []

    def send(self, frames):
        assert 0 < len(frames) <= AT_ONCE
        self.calls += 1
        if self.calls in self.fails:
            raise OSError(105, "No buffer space available")
        self.frames += frames[:self.room]
        return len(frames[:self.room])


FRAMES = [b"frame %d" % n for n in range(250)]


def test_each_frame_goes_out_once():
    port, batch = Port(), gen._Batch(FRAMES, threading.Event())
    batch.send(port)
    assert port.frames == FRAMES and batch.sent == 250


def test_an_error_in_the_middle_counts_what_went_out():
    port, batch = Port(fails=[4]), gen._Batch(FRAMES, threading.Event())
    with pytest.raises(OSError):
        batch.send(port)
    assert batch.sent == len(port.frames) == 90


def test_stop_ends_a_batch():
    port, stop = Port(room=100), threading.Event()
    batch, send = gen._Batch(FRAMES, stop), port.send
    port.send = lambda frames: stop.set() or send(frames)
    batch.send(port)
    assert batch.sent == len(port.frames) == 100


def test_after_an_error_the_stream_opens_the_port_again(sender, monkeypatch):  # noqa: F811
    """The port can be another one when it is back. No number is left out: it
    would count as lost."""
    _cable, run = sender
    ports = [Port(room=100, fails=[2]), Port(room=100)]
    opened = []
    monkeypatch.setattr(gen, "tx_line", lambda _iface: opened.append(1) or ports[len(opened) - 1])
    run(max_packets=200, frame_size=128)
    assert len(opened) == 2
    marks = [int(re.search(rb"#(\d+)\]", f)[1]) for p in ports for f in p.frames]
    assert marks == list(range(200))


def test_a_mac_has_no_such_call(monkeypatch):
    monkeypatch.delattr(socket, "AF_PACKET", raising=False)
    assert tx_line("lo") is None


@pytest.mark.skipif(not hasattr(socket, "AF_PACKET") or os.geteuid() != 0,
                    reason="needs Linux and root")
class TestLinux:
    @pytest.fixture
    def cable(self):
        """What goes out at lo, in order"""
        from scapy.all import ETH_P_ALL
        ear = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        ear.setsockopt(socket.SOL_SOCKET, _SO_RCVBUFFORCE, 16 << 20)
        ear.bind(("lo", ETH_P_ALL))
        ear.settimeout(0.5)

        def frames():
            got = []
            while True:
                try:
                    data, address = ear.recvfrom(70000)
                except socket.timeout:
                    return got
                if address[2] == socket.PACKET_OUTGOING and data[:4] == b"\2ngt":
                    got.append(data)
        yield frames
        ear.close()

    @pytest.mark.parametrize("count", [1, 99, 100, 101, 1000])
    def test_the_frames_go_out_as_they_are(self, cable, count):
        want = [b"\2ngt\0\1" * 2 + b"\x88\xb5" + b"%06d" % n + bytes(40 + n % 1400)
                for n in range(count)]
        gen._Batch(want, threading.Event()).send(tx_line("lo"))
        assert cable() == want

    def test_a_frame_that_is_too_long_is_an_error(self):
        batch = gen._Batch([bytes(60), bytes(60), bytes(100_000)], threading.Event())
        with pytest.raises(OSError):
            batch.send(tx_line("lo"))
        assert batch.sent == 2

    def test_a_port_that_is_not_there_is_an_error(self):
        with pytest.raises(OSError):
            tx_line("ngtnone0")

    def test_it_keeps_the_processor_for_a_batch(self):
        """Other streams want it, too."""
        stop, frames = threading.Event(), [b"\2ngt\0\1" * 2 + b"\x88\xb5" + bytes(50)] * 1000
        busy = [threading.Thread(target=lambda: [None for _ in iter(stop.is_set, True)])
                for _ in range(4)]
        for thread in busy:
            thread.start()
        try:
            line, begin = tx_line("lo"), time.perf_counter()
            gen._Batch(frames, threading.Event()).send(line)
            took = time.perf_counter() - begin
        finally:
            stop.set()
        assert took < 2     # one call for each frame: 1000 times up to 20 ms
