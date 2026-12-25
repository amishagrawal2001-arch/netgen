"""When a stream ends, its last packets count. The counts that were kept were
those of the periodic update, up to 2 seconds older: with flow tracking that
showed lost packets on a cable that loses none."""
import os
import subprocess
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server            # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    db = StreamDatabase(str(tmp_path / "s.db"))
    monkeypatch.setattr(server, "stream_db", db)
    monkeypatch.setattr(server.stream_tracker, "active_streams", [])
    monkeypatch.setattr(server.stream_tracker, "_stream_keys", set())
    monkeypatch.setattr(server, "_maybe_stop_dpdk_rx_for_stream", lambda **kw: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    return db


def start(db, pool, name, tracked=True, late=20):
    """A stream that sends until it is stopped. Its receiver counts the last
    ``late`` packets after that, for 2 seconds."""
    stop = threading.Event()
    db.register_stream(stream_id=name, stream_name=name, interface="ngt0")
    row, _new = server.stream_tracker.find_or_add_stream({
        "stream_id": name, "interface": "ngt0", "stream_name": name,
        "stop_event": stop, "rx_interface": "ngt1",
        "flow_tracking_enabled": tracked})
    row["tx_count"], row["rx_count"] = 100, 100
    db.update_stream_statistics(name, 100, 100)

    def sends():
        stop.wait(20)
        server.stream_tracker.update_tx_by_id("ngt0", name, late)
        gen.on_stream_stopped("ngt0", name)

    def receives():
        stop.wait(20)
        time.sleep(2.1)
        for _ in range(late):
            server.stream_tracker.update_rx("ngt1", name, name)
        server.stream_tracker.signal_rx_drained(name)

    if tracked:
        threading.Thread(target=receives, daemon=True).start()
    row["future"] = pool.submit(sends)
    return row


def stop(*names):
    with server.app.test_client() as client:
        return client.post("/api/traffic/stop", json={"streams": [
            {"interface": "TG 0 - Port: ngt0", "stream_id": n} for n in names]}).get_json()


def counts(db):
    return {s["stream_id"]: (s["tx_count"], s["rx_count"], s["status"])
            for s in db.get_all_streams()}


def test_stop_waits_for_the_last_packets_of_all_streams_together(db):
    names = [f"s{i}" for i in range(6)]
    with ThreadPoolExecutor(8) as pool:
        for name in names:
            start(db, pool, name)
        start(db, pool, "plain", tracked=False)
        began = time.monotonic()
        said = stop(*names, "plain")
        took = time.monotonic() - began
    assert sorted(s["stream_id"] for s in said["stopped"]) == sorted([*names, "plain"])
    assert not said.get("not_found")
    assert took < 6, "one after another"
    assert counts(db) == {**{n: (120, 120, "Stopped") for n in names},
                          "plain": (120, 100, "Stopped")}


def test_a_stream_that_ends_by_itself_keeps_its_last_counts(db):
    with ThreadPoolExecutor(2) as pool:
        start(db, pool, "timed")["stop_event"].set()
    assert counts(db)["timed"][:2] == (120, 120)


def test_the_end_of_an_old_run_does_not_remove_the_new_one(db):
    old = {"stream_id": "a", "interface": "ngt0", "stream_name": "a",
           "stop_event": threading.Event()}
    row, _ = server.stream_tracker.find_or_add_stream(old)
    server.stream_tracker.add_stream(old)       # started again
    server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
    assert server.stream_tracker.find_stream_by_id("ngt0", "a") is not None
    server.stream_tracker.remove_stream_by_id("ngt0", "a")
    assert server.stream_tracker.find_stream_by_id("ngt0", "a") is None
