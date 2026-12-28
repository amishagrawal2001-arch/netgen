"""tx_worker prints the count of all its packets as its last line, when it was
told to stop or when its duration is over. That count stays: without it, the
packets of the last second were missing in the statistics."""
import gc
import os
import subprocess
import sys
import threading
import time
import types

import pytest

import multithreaded_traffic_gen as gen
from utils import dpdk_tx_worker as dpdk

STREAM = {
    "stream_id": "sender-end", "name": "d", "L3": "IPv4", "L4": "UDP",
    "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": 1000,
    "dpdk_corelist": "1-2", "frame_size": 64,
    "protocol_data": {
        "mac": {"mac_source_address": "02:00:00:00:00:01",
                "mac_destination_address": "02:00:00:00:00:02"},
        "ipv4": {"ipv4_source": "10.0.0.1", "ipv4_destination": "10.0.0.2"},
        "udp": {"udp_source_port": "1", "udp_destination_port": "4791"}}}


@pytest.fixture(autouse=True)
def without_systemd(monkeypatch):
    """On Linux the sender is started by systemd, which a test can not ask."""
    monkeypatch.setattr("utils.systemd_scope.build_systemd_run_prefix", lambda **_kw: [])


# Prints as tx_worker.c does. {seconds}: its duration, {at_end}: more code.
WORKER = """#!{python}
import signal, subprocess, sys, time
run = [1]
signal.signal(signal.SIGINT, lambda *a: run.clear())
print("tx_worker started", flush=True)
print("STAT stream=x tx=100 drop=0 frame=64", flush=True)
end = time.time() + {seconds}
while run and time.time() < end:
    time.sleep(0.05)
{at_end}
print("STAT_FINAL stream=x tx=250 drop=0 tx_cores=1", flush=True)
"""
# A process that outlives tx_worker and keeps its output open
CHILD = """child = subprocess.Popen(["sleep", "30"], start_new_session=True)
open({pid!r}, "w").write(str(child.pid))"""
# More than fits into the pipe
LARGE = """for i in range(4000): print("queue", i, "x" * 80)"""


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(dpdk, "_iface_to_bdf", lambda port: "0000:01:00.0")
    # This computer can have another card there.
    monkeypatch.setattr(dpdk, "_pci_vendor", lambda bdf: "")
    monkeypatch.setattr(gen, "stream_tracker", gen.StreamTracker())
    pid = tmp_path / "pid"

    def run(seconds, at_end="", stop_after=None):
        """Returns the counts that were kept, the exit code and the time."""
        binary = tmp_path / "tx_worker"
        binary.write_text(WORKER.format(python=sys.executable, seconds=seconds,
                                        at_end=at_end.format(pid=str(pid))))
        binary.chmod(0o755)
        stop, kept = threading.Event(), []
        gen.stream_tracker.on_ended = lambda row: kept.append(row["tx_count"])
        gen.stream_tracker.add_stream({
            "stream_id": "sender-end", "interface": "ngt0", "stop_event": stop})
        if stop_after is not None:
            def stops():
                until = time.monotonic() + 10
                while (gen.stream_tracker.get_tx_count_by_id("ngt0", "sender-end") < 100
                       and time.monotonic() < until):
                    time.sleep(0.02)
                time.sleep(stop_after)
                stop.set()
            threading.Thread(target=stops, daemon=True).start()
        began = time.monotonic()
        rc = dpdk.run_stream(dict(STREAM), "ngt0", stop, gen.stream_tracker,
                             tx_worker_bin=str(binary))
        took = time.monotonic() - began
        gen.on_stream_stopped("ngt0", "sender-end")     # as generate_packets does
        return kept, rc, took
    yield run
    if pid.exists():
        # Not os.kill(): conftest.py can't tell that this one is ours. It has
        # a session of its own, and its parent has ended.
        subprocess.Popen(["/bin/kill", "-9", pid.read_text()]).wait()


@pytest.mark.parametrize("seconds, stop_after", [(30, 0.1), (0.3, None)],
                         ids=["stopped", "duration"])
@pytest.mark.parametrize("at_end", ["", CHILD, LARGE],
                         ids=["plain", "output-stays-open", "large-output"])
def test_the_last_count_of_tx_worker_is_kept(run, seconds, stop_after, at_end):
    kept, rc, took = run(seconds, at_end, stop_after)
    assert (kept, rc) == ([250], 0)
    assert took < 5


def test_the_rate_is_0_while_the_card_still_closes(run, monkeypatch):
    """An AMD card needs 5 seconds for that, after the last packet."""
    kept, keep = {}, gen.stream_tracker.set_stream_field
    monkeypatch.setattr(gen.stream_tracker, "set_stream_field", lambda port, sid, field, value: (
        kept.update({field: (value, time.monotonic())}), keep(port, sid, field, value)))
    closes = """print("STAT_FINAL stream=x tx=250 drop=0", flush=True); time.sleep(1.5); sys.exit(0)"""
    assert run(0.1, closes)[:2] == ([250], 0)
    assert kept["worker_rate"][0] == 0 and kept["all_sent"][0] is True
    assert time.monotonic() - kept["all_sent"][1] > 1


@pytest.mark.parametrize("sent_all, rc", [(True, 0), (False, -9)])
def test_a_card_that_closes_is_not_ended_in_the_middle_of_it(run, sent_all, rc):
    """The driver of AMD needs 6 s, and was killed after 3."""
    closes = ("""print("STAT_FINAL stream=x tx=250 drop=0", flush=True); """ if sent_all else "") + \
        """time.sleep(4); sys.exit(0)"""
    assert run(30, closes, stop_after=0.1)[1] == rc


def test_tx_worker_ends_while_an_earlier_line_is_handled(run, monkeypatch):
    counts = gen.stream_tracker.update_tx_by_id
    monkeypatch.setattr(gen.stream_tracker, "update_tx_by_id",
                        lambda *a, **kw: (time.sleep(0.5), counts(*a, **kw)))
    assert run(0.1)[0] == [250]


def test_with_more_than_1024_open_files(run):
    """The output of tx_worker has a number that select() does not take."""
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
        assert run(0.3, LARGE)[0] == [250]
    finally:
        for number in held:
            os.close(number)
        resource.setrlimit(resource.RLIMIT_NOFILE, limit)


def test_a_line_that_comes_in_two_parts_is_one_line(run):
    halves = """sys.stdout.write("STAT_FINAL stream=x tx=2"); sys.stdout.flush()
time.sleep(0.3)
print("60 drop=0", flush=True); sys.exit(0)"""
    assert run(30, halves, stop_after=0.1)[0] == [260]


def test_a_stream_that_was_stopped_is_not_sent_by_scapy_instead(run):
    """The code 100 asks for that, when a Broadcom card has failed."""
    failed = """print("bnxt: error, timeout", flush=True); sys.exit(1)"""
    assert run(0.1, failed)[1] == 100
    assert run(30, failed, stop_after=0.1)[1] == 1
