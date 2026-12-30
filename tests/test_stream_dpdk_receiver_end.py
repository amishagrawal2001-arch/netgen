"""A stream whose packets are counted by the DPDK receiver (rx_worker). When
it ends, the receiver ends after the last packets, and its count stays in the
statistics: it fell to 0. Streams end side by side, also when the receive port
has no kernel receiver."""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server            # noqa: E402
from utils import dpdk_rx_manager as manager, dpdk_rx_worker, systemd_scope   # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402

# Prints as rx_worker.c does: 1000 packets while the stream runs, the last 500
# just after it. {summary}: whether it ends with a summary, {ends_in}: how many
# seconds it needs for that.
RECEIVER = """#!{python}
import json, signal, sys, time
run = [1]
signal.signal(signal.SIGTERM, lambda *a: run.clear())
def say(count, **more):
    print(json.dumps({{"rx_pkts": count + 5, "matched_pkts": count, "rx_pps": 10, **more}}), flush=True)
while run:
    say(1000)
    time.sleep(0.05)
time.sleep({ends_in})
if {summary}:
    say(1500, final=True)
"""


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """The real endpoints, tracker, registry and end of a stream. The sender
    is a stand-in for run_stream(), the receiver a script."""
    db = StreamDatabase(str(tmp_path / "s.db"))
    monkeypatch.setattr(server, "stream_db", db)
    monkeypatch.setattr(server.stream_tracker, "active_streams", [])
    monkeypatch.setattr(server.stream_tracker, "_stream_keys", set())
    monkeypatch.setattr(server.stream_tracker, "_rows", {})
    monkeypatch.setattr(server.stream_tracker, "on_ended", server._keep_last_counts)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(systemd_scope, "build_systemd_run_prefix", lambda **kw: [])
    binary = tmp_path / "rx_worker"
    monkeypatch.setattr(dpdk_rx_worker, "_resolve_rx_worker_bin", lambda *a: str(binary))
    manager.reset_registry_for_tests()

    # The receive port belongs to DPDK: the kernel does not see it.
    for module in (gen, server):
        monkeypatch.setattr(module, "is_interface_up", lambda port: port != "ngt1")

    def sends(data, interface, stop, tracker, **_kw):
        tracker.update_tx_by_id(interface, data["stream_id"], 1500)
        stop.wait(data["seconds"])
        return 0
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", True)
    monkeypatch.setattr(gen, "_dpdk_backend", types.SimpleNamespace(
        resolve_engine=lambda data, port: ("dpdk", None), run_stream=sends,
        _resolve_tx_worker_bin=lambda: sys.executable, resolve_dpdk_ld_library_path=str,
        _resolve_count_flags=lambda data: []))
    monkeypatch.setattr("utils.dpdk_tx_worker._resolve_target_pps", lambda data: 1000)
    monkeypatch.setattr("utils.dpdk_tx_worker.wrong_value", lambda data: None)   # no addresses

    class Lab:
        def ask(self, path, body=None):
            with server.app.test_client() as client:
                answer = client.post(path, json=body) if body else client.get(path)
            assert answer.status_code == 200
            return answer.get_json()

        def stream(self, name, seconds=30):
            return {"stream_id": name, "name": name, "enabled": True, "seconds": seconds,
                    "flow_tracking_enabled": True, "rx_port": "ngt1", "L4": "UDP",
                    "rx_engine": "dpdk", "rx_pci_bdf": "0000:01:00.0", "rx_queues": 1}

        def start(self, *names, summary=True, seconds=30, ends_in=0.5):
            binary.write_text(RECEIVER.format(
                python=sys.executable, summary=summary, ends_in=ends_in))
            binary.chmod(0o755)
            said = self.ask("/api/traffic/start", {"streams": {
                "ngt0": [self.stream(name, seconds) for name in names]}})
            assert {s["rx_engine_actual"] for s in said["started_streams"]} == {"dpdk"}
            self.wait(lambda: all(self.shown(n)[1] == 1000 for n in names))

        def stop(self, *names):
            began = time.monotonic()
            self.ask("/api/traffic/stop", {"streams": [
                {"interface": "ngt0", "stream_id": name} for name in names]})
            return time.monotonic() - began

        def shown(self, name):
            row = next(s for s in self.ask("/api/streams/stats")["active_streams"]
                       if s["stream_id"] == name)
            return row["tx_count"], row["rx_count"], row["rx_engine"], row["status"]

        def wait(self, is_so):
            until = time.monotonic() + 8
            while not is_so():
                assert time.monotonic() < until
                time.sleep(0.1)

    lab = Lab()
    yield lab
    for row in list(server.stream_tracker.active_streams):
        row["stop_event"].set()
    lab.wait(lambda: not server.stream_tracker.active_keys())
    manager.reset_registry_for_tests()


def test_the_count_of_the_receiver_stays_after_stop(lab):
    lab.start("a")
    server._save_stream_counts()
    seen, stopped = [], threading.Event()

    def looks():
        while not stopped.wait(0.05):
            seen.append(lab.shown("a")[1:3])
    looking = threading.Thread(target=looks)
    looking.start()
    lab.stop("a")
    stopped.set()
    looking.join()
    assert lab.shown("a") == (1500, 1500, "dpdk", "Stopped")
    assert seen.count((1000, "dpdk")) > 5
    assert {count for count, _engine in seen} <= {1000, 1500}, "it went back meanwhile"
    assert sum(engine != "dpdk" for _count, engine in seen) <= 1
    assert manager.registry().list() == []


def test_the_receiver_ends_with_a_stream_that_ends_by_itself(lab):
    lab.start("a", seconds=0.5)
    lab.wait(lambda: lab.shown("a")[3] == "Stopped")
    assert lab.shown("a") == (1500, 1500, "dpdk", "Stopped")
    assert manager.registry().list() == []


def test_a_receiver_that_dies_keeps_its_last_count(lab):
    lab.start("a", summary=False)
    os.kill(manager.registry().list()[0]["pid"], signal.SIGKILL)
    lab.stop("a")
    assert lab.shown("a") == (1500, 1000, "dpdk", "Stopped")


def test_the_kernel_goes_on_counting_when_the_receiver_dies(lab):
    """The count of the dead receiver looked like packets that were lost."""
    lab.start("a", summary=False)
    row = server.stream_tracker.find_stream_by_id("ngt0", "a")
    row["rx_count"] = 1400
    server._save_stream_counts()
    assert lab.shown("a")[1:3] == (1000, "dpdk"), "it counts, so its count is shown"
    os.kill(manager.registry().list()[0]["pid"], signal.SIGKILL)
    lab.wait(lambda: manager.registry().has_died("a"))
    server._save_stream_counts()
    assert lab.shown("a") == (1500, 1400, "scapy", "Running")
    row["rx_count"] = 1450
    lab.stop("a")
    assert lab.shown("a") == (1500, 1450, "scapy", "Stopped")


def test_two_threads_that_end_a_stream_keep_its_count(lab):
    """Its own, and one that has waited for it long enough. The second did not
    find the receiver any more, and wrote the 0 of the kernel."""
    lab.start("a", ends_in=1)
    row = server.stream_tracker.find_stream_by_id("ngt0", "a")
    left = []

    def ends():
        server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
        left.append(server.stream_tracker.active_keys())
    threads = [threading.Thread(target=ends) for _ in range(2)]
    threads[0].start()
    time.sleep(1.2)     # the receiver has 0.3 s left
    threads[1].start()
    for thread in threads:
        thread.join()
    assert left == [set(), set()]
    assert lab.shown("a") == (1500, 1500, "dpdk", "Stopped")


def test_streams_without_a_kernel_receiver_end_side_by_side(lab):
    names = "a", "b", "c", "d"
    lab.start(*names)
    assert lab.stop(*names) < 4
    assert {lab.shown(name) for name in names} == {(1500, 1500, "dpdk", "Stopped")}


def test_the_periodic_update_keeps_the_count_of_the_receiver(lab):
    """Also for a server that ends before the stream does."""
    lab.start("a")
    server._save_stream_counts()
    row, = server.stream_db.get_all_streams()
    assert (row["tx_count"], row["rx_count"]) == (1500, 1000)


def test_a_restarted_stream_has_a_receiver_and_counts_from_0(lab):
    lab.start("a")
    first = manager.registry().list()[0]["pid"]
    lab.ask("/api/traffic/restart", {"port": "TG 0 - Port: ngt0",
                                     "streams": [lab.stream("a")]})
    assert server.stream_db.get_all_streams(status="Running"), "its counts are not kept"
    server._save_stream_counts()
    lab.wait(lambda: lab.shown("a") == (1500, 1000, "dpdk", "Running"))
    assert [w["pid"] for w in manager.registry().list()] != [first]
    lab.stop("a")
    assert lab.shown("a") == (1500, 1500, "dpdk", "Stopped")


def test_restarted_streams_end_side_by_side(lab):
    """After Apply in the client, which waited 8 s for the answer."""
    names = "a", "b", "c"
    lab.start(*names, ends_in=1)
    first = {w["pid"] for w in manager.registry().list()}
    began = time.monotonic()
    said = lab.ask("/api/traffic/restart", {
        "port": "TG 0 - Port: ngt0", "streams": [lab.stream(n) for n in names]})
    assert time.monotonic() - began < 6
    assert [(s["stream_id"], s["status"]) for s in said["restarted_streams"]] == [
        (n, "started") for n in names]
    assert not first & {w["pid"] for w in manager.registry().list()}
    lab.wait(lambda: {lab.shown(n) for n in names} == {(0, 1000, "dpdk", "Running")})


def test_a_restart_ends_the_stream_that_had_this_name(lab):
    """The stream has a new id since it was started."""
    lab.start("a")
    lab.ask("/api/traffic/restart", {"port": "TG 0 - Port: ngt0", "streams": [
        {**lab.stream("a"), "stream_id": "new"}]})
    assert server.stream_tracker.active_keys() == {("ngt0", "new")}
    assert lab.shown("a") == (1500, 1500, "dpdk", "Stopped")


def test_a_stream_that_is_started_again_has_no_old_receiver_count(lab):
    lab.start("a")
    lab.stop("a")
    row = {**lab.stream("a"), "rx_engine": "scapy"}
    lab.ask("/api/traffic/start", {"streams": {"ngt0": [row]}})

    def counted():      # it is sent after the answer
        server._save_stream_counts()
        return lab.shown("a")[0]
    lab.wait(counted)
    assert lab.shown("a") == (1500, 0, "scapy", "Running")


def test_a_database_of_an_older_version(tmp_path):
    path = str(tmp_path / "old.db")
    StreamDatabase(path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE streams DROP COLUMN rx_engine")
        conn.execute("INSERT INTO streams (stream_id, stream_name, interface, tx_count, stream_config)"
                     " VALUES ('a', 'a', 'ngt0', 5, ?)", (json.dumps({}),))
    db = StreamDatabase(path)
    db.set_last_counts("a", 7, 6, "dpdk")
    row, = db.get_all_streams()
    assert (row["tx_count"], row["rx_count"], row["rx_engine"]) == (7, 6, "dpdk")
