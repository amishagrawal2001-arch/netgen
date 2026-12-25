"""Streams that perftest sends (engine RDMA), and the tests of the RDMA windows
in the statistics: they reach their peer, are shown while they run and after,
stop and start again, and are asked about before a card goes away."""
import time
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
from tests.fake_perftest import free_port, perftest, wait       # noqa: E402,F401
from tests.test_stream_dpdk_receiver_end import gen, lab, server    # noqa: E402,F401
from utils import rdma_perf, rdma_stream_engine     # noqa: E402


@pytest.fixture
def api(lab, perftest, monkeypatch):        # noqa: F811
    """api(path, body) -> (status, answer)"""
    scapy = []

    def sends(data, interface, stop):
        scapy.append(data["stream_id"])
        stop.wait(20)
        gen.on_stream_stopped(interface, data["stream_id"])
    monkeypatch.setattr(server, "generate_packets", sends)
    monkeypatch.setattr(rdma_stream_engine, "_POLL_SECS", 0.4)
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: dict.fromkeys(
        ("ngt0", "ngt1"), types.SimpleNamespace(isup=True)))

    def ask(path, body):
        with server.app.test_client() as client:
            answer = client.post(f"/api/{path}", json=body)
        return answer.status_code, answer.get_json()
    ask.scapy, ask.perftest = scapy, perftest
    return ask


def waits(**more):
    """The port of a server half that waits for its client."""
    said = rdma_perf.start_perftest("server", "send_bw", {"device": "mlx5_1", **more})
    assert said["status"] == "started", said
    return said["listen_port"]


def stream(sid="r", **rdma):
    return {"stream_id": sid, "name": sid, "enabled": True, "engine": "rdma",
            "rx_port": "TG 0 - Port: ngt1", "flow_tracking_enabled": True, "rx_engine": "dpdk",
            "protocol_selection": {"frame_size": 64},
            "rdma": {"peer_addr": "127.0.0.1", "device": "mlx5_0", "msg_size": 4096,
                     "duration": 20, **rdma}}


def start(api, *streams):
    return api("traffic/start", {"streams": {"TG 0 - Port: ngt0": list(streams)}})


def restart(api, one):
    return api("traffic/restart", {"port": "TG 0 - Port: ngt0", "streams": [one]})


def shown(sid):
    with server.app.test_client() as client:
        rows = client.get("/api/streams/stats").get_json()["active_streams"]
    return next((row for row in rows if row["stream_id"] == sid), None)


def clients(api):
    return [line for line in api.perftest.starts() if "127.0.0.1" in line or "::1" in line]


# ---- the peer

@pytest.mark.parametrize("where", ["behind", "listen_port", "peer_port", "v6"])
def test_a_stream_reaches_the_port_of_its_peer(api, where):
    """It dialled the next free number of its own server."""
    port = waits(ipv6=where == "v6")
    given = {"behind": {"peer_addr": f"127.0.0.1:{port}"},
             "v6": {"peer_addr": f"[::1]:{port}"}}.get(where) or {where: port}
    status, said = start(api, stream(**given))
    assert status == 200, said
    line, = clients(api)
    assert line[line.index("-p") + 1] == str(port)
    assert line[-1] == ("::1" if where == "v6" else "127.0.0.1")
    entry, = said["started_streams"]
    assert (entry["stream_id"], entry["actual_engine"], entry["status"]) == ("r", "rdma", "started")
    assert "latency_capture_ignored" not in entry and entry["rx_engine_requested"] == "scapy"


@pytest.mark.parametrize("rdma, why", [
    ({"peer_addr": ""}, "peer_addr"),
    ({"listen_port": 19000, "msg_size": "big"}, "msg_size must be a whole number"),
    ({"listen_port": 19000, "device": "mlx9_9"}, "no RDMA device mlx9_9")])
def test_a_stream_that_can_not_work_is_refused(api, rdma, why):
    status, said = start(api, stream(**rdma))
    assert status == 409 and why in said["refused_streams"][0]["error"]
    assert api.perftest.starts() == [] and api.scapy == []


def test_a_stream_without_a_port_takes_the_usual_one(api, monkeypatch):
    """That of an older window has none. perftest waits at 18515 when nobody
    says -p, and the window shows this port."""
    monkeypatch.setattr(rdma_stream_engine, "PERFTEST_PORT", str(waits()))
    status, said = start(api, stream())
    line, = clients(api)
    assert status == 200 and line[line.index("-p") + 1] == rdma_stream_engine.PERFTEST_PORT


def test_a_peer_that_does_not_wait_is_no_start(api, monkeypatch):
    """The user was told that the stream had started."""
    monkeypatch.setattr(rdma_stream_engine, "_START_SECS", 10)      # until it has ended
    port = free_port()
    status, said = start(api, stream(listen_port=port))
    assert status == 409 and said["started_streams"] == []
    assert f"Couldn't connect to 127.0.0.1:{port}" in said["error"]
    assert "Start one on the peer" in said["error"]
    assert server.stream_tracker.active_keys() == set() and shown("r") is None


@pytest.mark.parametrize("given, used", [(0, "0"), (None, "3"), (1, "1")])
def test_gid_0_stays_gid_0(api, given, used):
    start(api, stream(listen_port=waits(), gid_index=given))
    line, = clients(api)
    assert line[line.index("-x") + 1] == used


# ---- in the statistics

def test_a_stream_is_shown_while_it_runs_and_when_it_has_ended(api):
    assert start(api, stream(listen_port=waits(), duration=1))[0] == 200
    row = shown("r")
    assert (row["status"], row["tx_count"], row["tx_rate"]) == ("Running", 0, None)
    assert (row["engine"], row["rdma"]["msg_size"], row["flow_tracking_enabled"]) == (
        "rdma", 4096, False)
    assert wait(lambda: shown("r")["status"] == "Stopped")
    row = shown("r")
    # Messages, not bytes: their size is frame_size.
    assert (row["tx_count"], row["frame_size"]) == (5000, 4096)
    assert row["rdma_result"]["bw_avg_gbps"] == 95.4 and "last_error" not in row
    assert server._running_work()["streams"] == 0
    # It ran for ever inside the server, and Start did nothing any more.
    status, said = start(api, stream(listen_port=waits()))
    assert status == 200 and len(said["started_streams"]) == 1 and len(clients(api)) == 2
    assert shown("r")["status"] == "Running" and "rdma_result" not in shown("r")


def test_a_stream_that_fails_later_says_why(api):
    api.perftest.breaks("mlx5_0", "Failed to modify QP 153 to RTR", only_client=True, after=0.8)
    assert start(api, stream(listen_port=waits()))[0] == 200
    assert wait(lambda: shown("r")["status"] == "Stopped")
    assert "Failed to modify QP" in shown("r")["last_error"]


def test_a_test_of_the_rdma_windows_is_in_the_statistics(api):
    status, said = api("rdma/perftest/start", {
        "role": "client", "test": "send_bw", "device": "mlx5_0", "peer_addr": "127.0.0.1",
        "listen_port": waits(), "duration": 1, "msg_size": 8192, "note": "blast 1"})
    assert status == 200
    row = shown(said["job_id"])
    assert (row["status"], row["stream_name"], row["interface"]) == ("Running", "blast 1", "mlx5_0")
    assert wait(lambda: shown(said["job_id"])["status"] == "Stopped")
    row = shown(said["job_id"])
    assert (row["tx_count"], row["frame_size"]) == (5000, 8192)
    assert row["rdma_result"]["bw_avg_gbps"] == 95.4
    assert server._running_work()["streams"] == 0


# ---- stop and restart

def test_stop_ends_perftest_before_it_answers(api, monkeypatch):
    end = rdma_perf.stop_perftest
    monkeypatch.setattr(rdma_perf, "stop_perftest", lambda job_id: (time.sleep(0.7), end(job_id)))
    start(api, stream(listen_port=waits()))
    began = time.monotonic()
    status, said = api("traffic/stop", {"streams": [{"interface": "ngt0", "stream_id": "r"}]})
    assert status == 200 and [s["stream_id"] for s in said["stopped"]] == ["r"]
    assert time.monotonic() - began < 4
    assert not any(j["role"] == "client" for j in rdma_perf.running_jobs())
    assert shown("r")["status"] == "Stopped" and "last_error" not in shown("r")


def test_restart_starts_perftest_again(api):
    """It went on as a stream of Scapy."""
    start(api, stream(listen_port=waits()))
    status, said = restart(api, stream(listen_port=waits(), msg_size=512))
    assert status == 200, said
    first, second = clients(api)
    assert second[second.index("-s") + 1] == "512" and api.scapy == []
    assert [s["actual_engine"] for s in said["restarted_streams"]] == ["rdma"]
    running, = [j for j in rdma_perf.running_jobs() if j["role"] == "client"]
    assert running["stream_id"] == "r" and shown("r")["status"] == "Running"


def test_restart_with_settings_that_can_not_work_leaves_the_stream_alone(api):
    start(api, stream(listen_port=waits()))
    status, said = restart(api, stream(msg_size="big"))
    assert status == 409 and "msg_size" in said["refused_streams"][0]["error"]
    assert shown("r")["status"] == "Running" and len(clients(api)) == 1


def test_restart_without_a_peer_that_waits_says_so(api):
    port = waits()
    start(api, stream(listen_port=port))
    status, said = restart(api, stream(listen_port=port))
    assert status == 409 and said["restarted_streams"] == []
    assert "Start one on the peer" in said["refused_streams"][0]["error"]
    assert api.scapy == [] and shown("r")["status"] == "Stopped"


# ---- before a card or the server goes away

def test_a_card_that_a_test_uses_is_not_taken_away_unasked(api):
    """Both halves passed the question: one has the name of the RDMA device in
    the list of streams, and the other is not in it."""
    assert server._card_streams_refusal(["ens1f1np1"]) is None
    port = waits(note="blast 1", duration=20)
    said = server._card_streams_refusal(["ens1f1np1"])
    assert said["error"] == ("1 stream is running on ens1f1np1 (RDMA test: blast 1). "
                             "Stop it first.")
    assert server._card_streams_refusal(["ens1f0np0"]) is None
    start(api, stream(listen_port=port))
    said = server._card_streams_refusal(["ens1f0np0"])
    assert said["streams"] == 1 and "(RDMA test: stream r)" in said["error"]

    work = server._running_work()
    assert work["streams"] == 2 and work["rdma_tests"] == ["blast 1", "stream r"]
    assert "This stops 2 running streams (RDMA tests: blast 1, stream r)." in (
        server._running_work_refusal(work, "")["error"])

    for job in rdma_perf.running_jobs():
        rdma_perf.stop_perftest(job["job_id"])
    assert wait(lambda: server._running_work()["streams"] == 0)
    assert "rdma_tests" not in server._running_work()
    assert server._card_streams_refusal(["ens1f0np0", "ens1f1np1"]) is None
