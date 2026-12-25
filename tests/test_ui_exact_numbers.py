"""The packets of a tracked stream are numbered, so the server can say how many
are missing while the stream runs, whatever the age of its two counts. These
tests use the real sender, receiver and endpoint; only the cable is a fake."""
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server            # noqa: E402
from tests.test_rx_counts_its_own_stream import (     # noqa: E402,F401
    ONE, TWO, dpdk_frame, packet, receiver)
from utils import dpdk_rx_manager as manager        # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402


@pytest.fixture
def numbers(receiver):      # noqa: F811
    """numbers(stream) -> (sniffer, count, what the server knows)"""
    def make(name, **more):
        sniffer, count = receiver(name, **more)

        def knows():
            row = next(s for s in receiver.tracker.get_stream_stats()
                       if s["stream_id"] == name)
            return row["seq_expected"], row["seq_missing"]
        return sniffer, count, knows
    make.tracker = receiver.tracker
    make.started = receiver.started
    return make


UNKNOWN = None, None


def test_what_is_missing_of_a_scapy_stream(numbers):
    one, count, knows = numbers(ONE)
    assert knows() == UNKNOWN, "nothing came yet"
    for n in range(1000):
        if n % 200 != 100:
            one.gets(packet(ONE, n))
            one.gets(packet(TWO, 5000 + n))
    assert knows() == (1000, 5) and count() == 995
    # The last ones that came say what is missing, not the ones still to come.
    for n in range(1000, 1100):
        one.gets(packet(ONE, n))
    assert knows() == (1100, 5)


def test_packets_in_another_order_and_twice(numbers):
    one, count, knows = numbers(ONE)
    order = list(range(400))
    order[100:200] = order[150:200] + order[100:150]
    seen = []
    for n in order:
        one.gets(packet(ONE, n))
        one.gets(packet(ONE, n))        # by the second sniffer
        seen.append(knows())
    assert seen[149] == (200, 50), "not here yet"
    assert seen[199] == (200, 0) and knows() == (400, 0) and count() == 400


def test_a_restart_begins_with_nothing(numbers):
    first, _count, knows = numbers(ONE)
    for n in (0, 1, 5):
        first.gets(packet(ONE, n))
    assert knows() == (6, 3)
    numbers.tracker.remove_stream_by_id("ngt0", ONE)
    numbers.tracker.unregister_sniffer("ngt1", ONE)
    second, count, knows = numbers(ONE)
    assert knows() == UNKNOWN
    second.gets(packet(ONE, 0))
    assert knows() == (1, 0) and count() == 1


@pytest.mark.parametrize("other", [
    lambda: packet(), lambda: dpdk_frame(ONE, 7, 64),
    lambda: dpdk_frame(ONE + "_inst1", 7, 128)],
    ids=["no-mark", "cut-mark", "several-processes"])
def test_not_known_when_a_packet_has_no_number(numbers, other):
    one, count, knows = numbers(ONE)
    one.gets(packet(ONE, 0))
    one.gets(other())
    assert knows() == UNKNOWN and count() == 2


def test_the_queues_of_the_dpdk_sender(numbers):
    """Each queue counts its packets from 0: packet 5 of queue 0 is not packet
    5 of queue 1. With a VLAN there are two sniffers, and both get it."""
    _one, count, knows = numbers(ONE, vlan_id=100)
    assert len(numbers.started) == 2
    for n in range(300):
        for queue in (0, 1):
            if (n, queue) not in ((7, 0), (9, 1), (10, 1)):
                for sniffer in numbers.started:
                    sniffer.gets(dpdk_frame(ONE, n, 128, vlan=True, queue=queue))
    assert count() == 597
    assert knows() == UNKNOWN, "did tx_worker send them all?"
    numbers.tracker.worker_dropped("ngt0", ONE, 0)
    assert knows() == (600, 3)
    # A packet that it could not send has used up a number too.
    for sniffer in numbers.started:
        sniffer.gets(dpdk_frame(ONE, 310, 128, queue=0))
    assert knows() == (600, 3), "of the moment when it said so"
    numbers.tracker.worker_dropped("ngt0", ONE, 10)
    assert knows() == UNKNOWN


@pytest.fixture
def queues(numbers):
    """queues(second, names) -> what the server knows. In that second 10
    packets of each of these queues came, and then tx_worker says its counts:
    it has sent 10 on each of its 3 queues."""
    sniffer, _count, knows = numbers(ONE)

    def comes(second, names, dropped=0, tx_cores=3):
        for n in range(10 * second, 10 * second + 10):
            for queue in names:
                sniffer.gets(dpdk_frame(ONE, n, 128, queue=queue))
        numbers.tracker.worker_dropped("ngt0", ONE, dropped, tx_cores)
        return knows()
    return comes


def test_a_queue_of_which_nothing_comes_any_more(queues):
    """Its numbers do not say how many of its packets are missing."""
    assert [queues(t, (0, 1, 2)) for t in range(3)] == [(30, 0), (60, 0), (90, 0)]
    assert [queues(t, (0, 2)) for t in range(3, 8)][1:] == [UNKNOWN] * 4
    # Nothing comes at all: the lost ones of queue 1 are still not known.
    assert [queues(t, ()) for t in range(8, 12)] == [UNKNOWN] * 4
    # Queue 1 lost 9 seconds, and the others 4.
    assert queues(12, (0, 1, 2)) == (390, 170)


def test_a_queue_of_which_nothing_has_come(queues):
    assert [queues(t, (0, 2)) for t in range(6)][2:] == [UNKNOWN] * 4
    assert queues(6, (0, 1, 2)) == (210, 60)


def test_nothing_comes_for_a_while(queues):
    """Of no queue: that is known when the next ones come. And they do not all
    come between the same two counts of a slow sender."""
    queues(0, (0, 1, 2))
    assert [queues(t, ()) for t in range(1, 5)] == [(30, 0)] * 4
    assert queues(5, (0, 1, 2)) == (180, 120)
    seen = [queues(t, names) for t, names in enumerate(((0, 1), (2,), (0, 1), (2,)), 6)]
    assert UNKNOWN not in seen


def test_the_loss_of_a_stream_with_a_dead_queue(queues):
    """It was a certain 0.00 % while a third of the packets was lost."""
    pytest.importorskip("PyQt5")
    from traffic_client.statistics_section import StreamLoss
    loss, says, came, counts = StreamLoss("1"), [], 0, (0, 0)
    for t in range(30):
        names = (0, 2) if t >= 4 else (0, 1, 2)
        expected, missing = queues(t, names)
        came += 10 * len(names)
        if t % 2:
            counts = 30 * (t + 1), came
        says.append(loss.read({
            "started_at": "1", "status": "Running", "tx_rate": 30.0,
            "dpdk_enable": True, "_asked_at": t, "seq_expected": expected,
            "seq_missing": missing}, *counts)[:2])
    assert says[3] == (0, True)
    for t, (percent, sure) in enumerate(says[6:], 6):
        real = 100 * (t - 3) / (3 * t + 3)
        assert percent is None or percent > real / 2, t
    assert says[-1][0] == pytest.approx(28.9, abs=6)


STREAM = {
    "stream_id": ONE, "name": "s", "L3": "IPv4", "L4": "UDP", "rx_port": "ngt1",
    "flow_tracking_enabled": True, "frame_size": 128,
    "protocol_data": {
        "mac": {"mac_source_address": "02:00:00:00:00:01",
                "mac_destination_address": "02:00:00:00:00:02"},
        "ipv4": {"ipv4_source": "10.0.0.1", "ipv4_destination": "11.0.0.2"},
        "udp": {"udp_source_port": "4791", "udp_destination_port": "4791"}}}


class Cable:
    """In place of sendp(): takes the packets as Scapy does, one by one, and
    gives them to the sniffers."""
    def __init__(self, sniffers):
        self.sniffers = sniffers
        self.batches = self.sent = self.lost = 0
        self.fails = lambda batch, n: False         # sendp() ends with an error
        self.loses = lambda n: False
        self.after = lambda: None

    def __call__(self, packets, iface=None, verbose=None):
        from scapy.all import Ether
        from scapy.base_classes import Gen, SetGen
        self.batches += 1
        try:
            for n, p in enumerate(packets if isinstance(packets, Gen) else SetGen(packets)):
                if self.fails(self.batches, n):
                    raise OSError(105, "No buffer space available")
                self.sent += 1
                if self.loses(self.sent):
                    self.lost += 1
                    continue
                for sniffer in self.sniffers:
                    sniffer.gets(Ether(bytes(p)))
        finally:
            self.after()


@pytest.fixture
def sender(numbers, monkeypatch, tmp_path):
    """The real generate_packets() on a cable. Its clock does not wait."""
    from tests.test_v05428_seconds_mode_overshoot import _FakeClock
    cable = Cable(numbers.started)
    monkeypatch.setattr(gen, "time", _FakeClock())
    monkeypatch.setattr(gen, "sendp", cable)
    monkeypatch.setattr(gen, "tx_line", lambda _iface: None)
    monkeypatch.setattr("utils.pcap.sendp", cable)
    monkeypatch.setattr(gen, "stream_tracker", numbers.tracker)
    monkeypatch.setattr(gen, "is_interface_up", lambda _p: True)
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", False)
    monkeypatch.setattr(gen, "_diagnose_tx_vlan", lambda *a, **kw: None)
    monkeypatch.setattr(gen, "on_stream_stopped", lambda *a, **kw: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))

    def runs(**more):
        """What the server knew after each batch, and its last counts."""
        seen, stop = [], threading.Event()
        cable.after = lambda: seen.append((
            cable.sent, *[row[key] for row in numbers.tracker.get_stream_stats()
                          for key in ("seq_expected", "seq_missing")]))
        gen.generate_packets(json.loads(json.dumps(dict(
            {**STREAM, "tx_rate": {"mode": "pps", "pps": 1000}}, **more))), "ngt0", stop)
        stop.set()
        return seen, numbers.tracker.find_stream_by_id("ngt0", ONE)
    return cable, runs


@pytest.mark.parametrize("more", [
    {}, {"L4": "RoCEv2"}, {"L4": "UEC"}, {"L4": "None", "L3": "ARP"}],
    ids=["udp", "rocev2", "uec", "arp"])
def test_packets_that_were_not_sent_are_not_missing(sender, more):
    """The queue of the port is full: sendp() ends with an error, at once or
    after some packets. The end of the last batch is left out too."""
    cable, runs = sender
    cable.fails = lambda batch, n: (batch, n) in ((2, 0), (3, 150), (5, 199))
    seen, row = runs(max_packets=1500, **more)
    assert row["tx_count"] == row["rx_count"] == cable.sent == 1500
    assert seen[-1] == (1500, 1500, 0)
    assert all((expected, missing) == (sent, 0) for sent, expected, missing in seen)


def test_the_duration_cuts_the_last_batch(sender):
    cable, runs = sender
    cable.fails = lambda batch, n: (batch, n) == (2, 30)
    seen, row = runs(tx_duration={"mode": "Seconds", "seconds": 1},
                     tx_rate={"mode": "pps", "pps": 30})
    assert row["tx_count"] == row["rx_count"] == cable.sent == 30
    assert seen[-1] == (30, 30, 0)


def test_each_200th_packet_is_lost(sender):
    cable, runs = sender
    cable.loses = lambda n: n % 200 == 77
    seen, row = runs(max_packets=6000)
    assert cable.lost == 30 and row["tx_count"] - row["rx_count"] == 30
    for sent, expected, missing in seen:
        assert expected == sent and missing == (sent + 122) // 200
        assert 100 * missing / expected == pytest.approx(0.5, abs=100 / sent)


def test_a_recorded_stream_between_the_others(sender, tmp_path):
    """Its packets get numbers too. It is sent twice; one of its packets and
    the batch before another one fail."""
    from scapy.all import IP, TCP, UDP, Ether, wrpcap
    path = str(tmp_path / "r.pcap")
    head = Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02") / IP(
        src="10.0.0.1", dst="11.0.0.2")
    wrpcap(path, [head / UDP(sport=4791, dport=4791) / (b"x" * 40),
                  head / TCP(sport=1, dport=2) / (b"y" * 40),
                  head / UDP(sport=4791, dport=4791) / (b"z" * 40)])
    cable, runs = sender
    # 1, 3, 5, ...: a packet of the file
    cable.fails = lambda batch, n: batch == 3 or (batch, n) == (4, 50)
    seen, row = runs(max_packets=2000, pcap_stream={
        "pcap_enabled": True, "pcap_file_path": path, "pcap_loop_count": 2,
        "pcap_rate_mode": "Line Rate"})
    assert row["tx_count"] == row["rx_count"] == cable.sent
    assert seen[-1][1:] == (cable.sent, 0)


def test_the_dpdk_sender_says_what_it_dropped(monkeypatch, tmp_path):
    """tx_worker says it once a second, next to its count and its queues."""
    from tests import test_stream_dpdk_sender_end as end
    said = []
    monkeypatch.setattr(gen.StreamTracker, "worker_dropped", lambda _s, *a: said.append(a))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr("utils.systemd_scope.build_systemd_run_prefix", lambda **_kw: [])
    monkeypatch.setattr(end.dpdk, "_iface_to_bdf", lambda port: "0000:01:00.0")
    binary = tmp_path / "tx_worker"
    binary.write_text(end.WORKER.format(
        python=sys.executable, seconds=0.2, at_end="").replace(
            "tx=250 drop=0 tx_cores=1", "tx=250 drop=9 frame=64 tx_cores=4"))
    binary.chmod(0o755)
    end.dpdk.run_stream(dict(end.STREAM), "ngt0", threading.Event(), gen.StreamTracker(),
                        tx_worker_bin=str(binary))
    assert said == [("ngt0", "sender-end", 0, 0), ("ngt0", "sender-end", 9, 4)]


# ---- what the server says ----

@pytest.fixture
def stats(numbers, monkeypatch, tmp_path):
    db = StreamDatabase(str(tmp_path / "s.db"))
    monkeypatch.setattr(server, "stream_db", db)
    monkeypatch.setattr(server, "stream_tracker", numbers.tracker)
    manager.reset_registry_for_tests()
    db.register_stream(stream_id=ONE, stream_name="s", interface="ngt0")

    def ask():
        with server.app.test_client() as client:
            answer = client.get("/api/streams/stats")
        assert answer.status_code == 200
        return answer.get_json()["active_streams"][0]
    yield ask, db
    manager.reset_registry_for_tests()


def test_the_statistics_say_what_is_missing(stats, numbers, monkeypatch):
    ask, db = stats
    one, _count, _knows = numbers(ONE)
    assert ask().get("seq_expected") is None
    db.update_stream_statistics(ONE, 100, 40)       # up to 2 s old
    for n in range(1000):
        if n != 500:
            one.gets(packet(ONE, n))
    row = ask()
    assert (row["status"], row["tx_count"], row["rx_count"]) == ("Running", 100, 40)
    assert (row["seq_expected"], row["seq_missing"]) == (1000, 1)
    # The next run has begun while the answer about the last one is made: that
    # one has its final counts.
    db.set_last_counts(ONE, 1000, 999, None)
    monkeypatch.setattr(numbers.tracker, "active_keys", set)
    row = ask()
    assert row["status"] == "Stopped" and row.get("seq_expected") is None


def test_not_known_when_a_dpdk_receiver_counts(stats, numbers, monkeypatch):
    """The kernel sees a part of the packets, or none."""
    ask, _db = stats
    one, _count, _knows = numbers(ONE)
    one.gets(packet(ONE, 10))
    assert ask()["seq_missing"] == 10
    said, died = [None], [False]
    monkeypatch.setitem(manager.registry()._handles, ONE, types.SimpleNamespace(
        latest=lambda: said[0], has_died=lambda: died[0], is_running=lambda: not died[0],
        final=lambda: None, spec=None, rate=lambda: None, trouble=lambda: None))
    assert ask().get("seq_missing") is None, "it has not said a count yet"
    died[0] = True
    assert ask()["seq_missing"] == 10, "it is gone, and the kernel counts"


def test_a_stream_on_two_ports_is_not_known(numbers):
    one, _count, knows = numbers(ONE)
    one.gets(packet(ONE, 0))
    numbers.tracker.add_stream({"stream_id": ONE, "interface": "ngt5", "stream_name": "s"})
    assert knows() == UNKNOWN


def test_many_packets_by_two_threads(numbers):
    """Both sniffers of a VLAN stream, each in its own thread."""
    _one, count, knows = numbers(ONE, vlan_id=100)
    packets = [packet(ONE, n) for n in range(3000) if n % 100]
    other = packets[:]
    random.Random(1).shuffle(other)
    threads = [threading.Thread(target=lambda s=s, p=p: [s.gets(x) for x in p])
               for s, p in zip(numbers.started, (packets, other))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert count() == 2970 and knows() == (3000, 30)
