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
    monkeypatch.setattr(server.stream_tracker, "_rows", {})
    # Another test file may have loaded the server a second time, which has
    # taken the tracker.
    assert server.stream_tracker.on_ended.__name__ == "_keep_last_counts"
    monkeypatch.setattr(server.stream_tracker, "on_ended", server._keep_last_counts)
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


def new_run(db, name="a"):
    """The stream is started again: a new row with the same id."""
    server.stream_tracker.add_stream({
        "stream_id": name, "interface": "ngt0", "stream_name": name,
        "stop_event": threading.Event()})
    db.register_stream(stream_id=name, stream_name=name, interface="ngt0")
    return server.stream_tracker.find_stream_by_id("ngt0", name)


def test_the_drain_of_an_old_run_leaves_the_new_run_alone(db):
    with ThreadPoolExecutor(2) as pool:
        old = start(db, pool, "a")
        old["stop_event"].set()
        time.sleep(0.5)     # on_stream_stopped() waits for the last packets
        new = new_run(db)
        old["rx_drained_event"].set()
    assert server.stream_tracker.find_stream_by_id("ngt0", "a") is new
    assert counts(db)["a"] == (100, 100, "Running")


@pytest.mark.parametrize("ends", [True, False], ids=["old-run-ends", "old-run-hangs"])
def test_stop_of_an_old_run_leaves_the_new_run_alone(db, monkeypatch, ends):
    """A script starts b again while Stop still waits for another stream."""
    asked = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw: (
        asked.append(cmd), types.SimpleNamespace(returncode=0, stdout="123", stderr=""))[1])
    said = {}
    with ThreadPoolExecutor(3) as pool:
        start(db, pool, "a")
        old = start(db, pool, "b", tracked=False)
        stops = threading.Thread(target=lambda: said.update(stop("a", "b")))
        stops.start()
        old["future"].result(timeout=5)
        if not ends:
            old["future"] = pool.submit(time.sleep, 3)
        new = new_run(db, "b")
        stops.join()
    assert [s["stream_id"] for s in said["stopped"]] == ["a", "b"]
    assert server.stream_tracker.find_stream_by_id("ngt0", "b") is new
    assert not new["stop_event"].is_set()
    assert not [cmd for cmd in asked if cmd[0] in ("pgrep", "pkill") and " b" in cmd[-1]]
    new["tx_count"] = 7
    server._save_stream_counts()
    assert counts(db)["b"] == (7, 0, "Running")


@pytest.mark.parametrize("listed", [0, 1])
def test_the_senders_that_are_left_are_looked_for_once(db, monkeypatch, listed):
    """Stop All looked for a tx_worker for each stream: 5 s for 100 of them, and
    more on a busy server. The client had given up by then."""
    asked = []

    def run(cmd, *a, **kw):
        asked.append(cmd)
        lines = "77 /opt/tx_worker --stream-id b --rate 5\n" if cmd[0] == "pgrep" else ""
        return types.SimpleNamespace(returncode=listed, stderr="", stdout="" if listed else lines)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    names = "abcdef"
    for name in names:
        new_run(db, name)
    assert [s["stream_id"] for s in stop(*names)["stopped"]] == list(names)
    looks, kills = ([c for c in asked if c[0] == p] for p in ("pgrep", "pkill"))
    assert len([c for c in looks if c[1] == "-af"]) == 1
    assert [c[-1].split()[-1] for c in looks if c[1] == "-f"] == ([] if listed else ["b"])
    assert [c[1] for c in kills] == ([] if listed else ["-TERM", "-KILL"])
    assert server.stream_tracker.active_keys() == set()


def test_a_stream_cannot_be_started_again_until_its_counts_are_kept(db, monkeypatch):
    seen = []
    monkeypatch.setattr(server.stream_tracker, "on_ended", lambda row: seen.append(
        server.launch_single_stream({"stream_id": "a", "name": "a"}, "ngt0")["error"]))
    row = new_run(db)
    server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
    assert seen == ["already-running"]
    assert server.stream_tracker.active_keys() == set()


@pytest.mark.parametrize("hangs", [False, True])
def test_two_threads_that_end_a_stream_keep_its_counts_once(db, monkeypatch, hangs):
    begins, free, kept = threading.Event(), threading.Event(), []
    monkeypatch.setattr(server.stream_tracker, "on_ended", lambda row: (
        kept.append(row), begins.set(), free.wait(10)))
    monkeypatch.setattr(gen, "_LAST_COUNTS_TIMEOUT_S", 0.3 if hangs else 10)
    row = new_run(db)

    def ends():
        server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
        return server.stream_tracker.active_keys()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(ends)
        begins.wait(5)
        second = pool.submit(ends)
        if not hangs:
            time.sleep(0.3)
            assert not second.done() and server.stream_tracker.active_keys()
            free.set()
        assert second.result(5) == set()
        free.set()
        assert first.result(5) == set()
    assert kept == [row]


def test_a_stream_that_hangs_is_removed_and_the_others_do_not_wait_longer(db, monkeypatch):
    asked = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw: (
        asked.append(cmd[0]), types.SimpleNamespace(returncode=0, stderr="", stdout="".join(
            f"123 tx_worker --stream-id {name}\n" for name in "ab")))[1])
    free = threading.Event()
    with ThreadPoolExecutor(3) as pool:
        for name in "ab":
            new_run(db, name)["future"] = pool.submit(free.wait, 30)
        began = time.monotonic()
        said = stop("a", "b")
        took = time.monotonic() - began
        free.set()
    assert len(said["stopped"]) == 2 and took < 12, "the client waits 15 s"
    assert asked.count("pkill") == 4
    assert server.stream_tracker.active_keys() == set()
    assert {status for *_n, status in counts(db).values()} == {"Stopped"}


def test_a_stream_that_waits_for_a_free_thread_does_not_begin_after_stop(db):
    sent = []
    with ThreadPoolExecutor(1) as pool:
        start(db, pool, "a")
        new_run(db, "b")["future"] = pool.submit(sent.append, "b")
        stop("a", "b")
    assert not sent
    assert server.stream_tracker.active_keys() == set()


def test_stop_by_name(db):
    """The id is not known any more, for example after a restart of the server."""
    with ThreadPoolExecutor(3) as pool:
        start(db, pool, "a")
        with server.app.test_client() as client:
            said = client.post("/api/traffic/stop", json={"streams": [
                {"interface": "ngt0", "stream_id": "gone", "stream_name": "a"},
                {"interface": "ngt0", "stream_id": "x", "stream_name": "other"}]}).get_json()
    assert said["not_found"] == ["x"]
    assert [(s["interface"], s["stream_id"]) for s in said["stopped"]] == [("ngt0", "a")]
    assert counts(db)["a"] == (120, 120, "Stopped")


def test_the_periodic_update_does_not_replace_the_last_counts(db, monkeypatch):
    row = new_run(db)
    row["tx_count"] = row["rx_count"] = 100
    counted = server.stream_tracker.get_stream_stats

    def ends_right_after():
        older = counted()
        row["tx_count"] = row["rx_count"] = 120
        server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
        return older
    monkeypatch.setattr(server.stream_tracker, "get_stream_stats", ends_right_after)
    server._save_stream_counts()
    assert counts(db)["a"] == (120, 120, "Stopped")


def test_the_periodic_update_and_a_stream_that_starts_meanwhile(db, monkeypatch):
    db.register_stream(stream_id="old", stream_name="old", interface="ngt0")
    counted = server.stream_tracker.get_stream_stats
    monkeypatch.setattr(server.stream_tracker, "get_stream_stats",
                        lambda: (counted(), new_run(db))[0])
    server._save_stream_counts()
    assert {name: row[2] for name, row in counts(db).items()} == {
        "a": "Running", "old": "Stopped"}


def test_a_stream_on_two_ports_ends_with_the_second(db):
    row = new_run(db)
    server.stream_tracker.add_stream({
        "stream_id": "a", "interface": "ngt5", "stream_name": "a", "stop_event": None})
    server.stream_tracker.remove_stream_by_id("ngt0", "a", only=row)
    assert counts(db)["a"][2] == "Running"
    server.stream_tracker.remove_stream_by_id("ngt5", "a")
    assert counts(db)["a"][2] == "Stopped"
