"""The last packets of a stream that is started again at once. The statistics
only show the next run, which has the same id, so Stop and Apply answer with
the last counts of the run that they have ended."""
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("flask")
from tests.test_stream_last_counts import (     # noqa: E402,F401
    db, new_run, server, start, stop)


def in_statistics():
    with server.app.test_client() as client:
        return {s["stream_id"]: s for s in client.get(
            "/api/streams/stats").get_json()["active_streams"]}


def ended(entry):
    return {key: entry.get(key) for key in (
        "tx_count", "rx_count", "started_at", "rx_interface")}


def test_stop_says_the_last_counts(db):     # noqa: F811
    with ThreadPoolExecutor(4) as pool:
        start(db, pool, "a", late=20)
        start(db, pool, "b", late=5)
        started = {name: s["started_at"] for name, s in in_statistics().items()}
        said = {s["stream_id"]: ended(s) for s in stop("a", "b")["stopped"]}
    assert started["a"] and said == {name: {
        "tx_count": count, "rx_count": count, "started_at": started[name],
        "rx_interface": "ngt1"} for name, count in (("a", 120), ("b", 105))}
    assert {name: s["tx_count"] for name, s in in_statistics().items()} == {
        "a": 120, "b": 105}, "the same as the statistics say"


@pytest.mark.parametrize("starts", [True, False])
def test_restart_says_the_last_counts_of_the_run_before(db, monkeypatch, starts):   # noqa: F811
    def launch(data, interface, _together):
        if not starts:
            return {"interface": interface, "stream_id": data["stream_id"], "error": "x"}
        new_run(db, data["stream_id"])
        return {"interface": interface, "stream_id": data["stream_id"], "status": "started"}
    monkeypatch.setattr(server, "launch_single_stream", launch)
    monkeypatch.setattr(server, "_maybe_start_dpdk_rx_for_stream", lambda **kw: None)
    with ThreadPoolExecutor(4) as pool:
        start(db, pool, "a")
        before = in_statistics()["a"]["started_at"]
        with server.app.test_client() as client:
            said = client.post("/api/traffic/restart", json={
                "port": "TG 0 - Port: ngt0", "streams": [
                    {"stream_id": name, "name": name, "stream_pps_rate": 100} for name in "an"],
            }).get_json()["restarted_streams" if starts else "refused_streams"]
    assert ended(said[0]) == {"tx_count": 120, "rx_count": 120, "started_at": before,
                              "rx_interface": "ngt1"}
    assert "tx_count" not in said[1], "it did not run before"
    now = in_statistics()["a"]
    assert (now["tx_count"], now["started_at"] > before) == ((0, True) if starts else (120, False))


@pytest.fixture(scope="module")
def client():
    pytest.importorskip("PyQt5")
    from tests.test_ui_stats_ports import client
    return client


ANSWERS = """
def answers(action, *entries, **more):
    '''The client asks for Stop or Apply, and the server answers this.'''
    key = "stopped" if action == "stop" else "restarted_streams"
    SERVERS[1].answers["/api/traffic/" + action] = more or {key: list(entries)}
    w._post_traffic_async(SERVERS[1].url, action, {"streams": []})
def run_of(sid, run, tx, rx, to=B):
    return {"stream_id": sid, "interface": A, "rx_interface": to, "frame_size": 100,
            "started_at": f"2026-01-01T00:00:{run:02}", "tx_count": tx, "rx_count": rx}
"""


def test_the_ports_count_the_last_packets_once(client):
    """Whatever comes first: the answer or a look at the next run."""
    out = client(ANSWERS + """
look()
stream_is("b1", "Running", 1000, 950, run=2); say(first=look()[:2])
answers("restart", run_of("b1", 2, 1500, 1450)); stream_is("b1", "Running", 0, run=4)
say(answer_first=look()[:2])
stream_is("b1", "Running", 300, run=4); look()
stream_is("b1", "Running", 50, run=6); look()       # the next run is seen first
answers("stop", run_of("b1", 4, 700, 700)); say(look_first=look()[:2])
answers("stop", run_of("b1", 4, 700, 700)); say(twice=look()[:2])
# The statistics list it too, before and after the answer.
stream_is("b1", "Stopped", 80, run=6); look()
answers("stop", run_of("b1", 6, 80, 80)); say(both=[look()[:2], look()[:2]])
stream_is("b1", "Running", 10, run=8); say(next=look()[:2])
# A run that began and ended between two looks
stream_is("b1", "Running", 5, run=12); answers("stop", run_of("b1", 10, 40, 40))
say(between=look()[:2])
""")
    assert out["first"] == ["1,000", "950"]
    assert out["answer_first"] == ["1,500", "1,450"]
    assert out["look_first"] == out["twice"] == ["2,250", "2,200"]
    assert out["both"] == [["2,280", "2,230"]] * 2
    assert out["next"] == ["2,290", "2,240"]
    assert out["between"] == ["2,335", "2,285"]


def test_answers_that_change_nothing(client):
    out = client(ANSWERS + """
look(); stream_is("b1", "Running", 1000, run=5)
# Before the first look: this may have run for days.
w._forget_counts(1); answers("stop", run_of("b1", 2, 10**9, 10**9)); say(first=look()[:2])
answers("stop", {"interface": A, "stream_id": "b1"})        # an older server
answers("restart", status="restarted"); answers("restart", restarted_streams="odd")
answers("stop", 5, None); answers("stop", {"stream_id": "b1", "started_at": "x", "tx_count": "?"})
SERVERS[1].answers["/api/traffic/stop"] = (500, {"stopped": [run_of("b1", 5, 9999, 9999)]})
w._post_traffic_async(SERVERS[1].url, "stop", {"streams": []}); say(same=look()[:2])
# The other server has a port and a stream of the same name.
w._post_traffic_async(SERVERS[0].url, "stop", {"streams": []}); say(other=look()[:2])
# After Clear Stats only what came since then counts.
w.clear_cached_statistics(); answers("stop", run_of("b1", 5, 1200, 1100))
stream_is("b1", "Running", 0, run=9); say(cleared=look()[:2])
""", """
SERVERS[0].answers["/api/traffic/stop"] = {"stopped": [{
    "stream_id": "b1", "interface": A, "rx_interface": B, "frame_size": 100,
    "started_at": "2026-01-01T00:00:05", "tx_count": 7777, "rx_count": 7777}]}
""")
    assert out["first"] == out["same"] == out["other"] == ["1,000"] * 2
    assert out["cleared"] == ["200", "100"]


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_a_look_from_before_the_answer_counts_nothing_again(client, action):
    """The looks at all servers wait for the slowest one. So the server has
    said that the stream runs, and then it answers Stop or Apply first."""
    out = client(ANSWERS + """
tick(2); pump(.3); go.set(); look()
stream_is("b1", "Running", 1000, 950, run=2); say(first=look()[:2])
stream_is("b1", "Running", 3000, 2900, run=2)
wait(lambda: not (w._stats_worker and w._stats_worker.isRunning())); pump(.1)
go.clear(); asked.clear(); seen = len(looks)
w.fetch_and_update_statistics(); wait(asked.is_set)
answers("%s", run_of("b1", 2, 3500, 3400)); say(waits=len(looks) == seen)
go.set(); wait(lambda: len(looks) > seen); say(older=shown()[:2])
stream_is("b1", "Stopped", 3500, 3400, run=2); say(ended=look()[:2])
stream_is("b1", "Running", 200, 100, run=4); say(next=look()[:2])
""" % action, """
go, asked = threading.Event(), threading.Event()
def slow(_request):
    asked.set(); go.wait(10)
    return {"active_streams": []}
SERVERS.append(Server()); SERVERS[2].answers["/api/streams/stats"] = slow
write_session()
""")
    assert out["first"] == ["1,000", "950"] and out["waits"]
    assert out["older"] == out["ended"] == ["3,500", "3,400"]
    assert out["next"] == ["3,700", "3,500"]
