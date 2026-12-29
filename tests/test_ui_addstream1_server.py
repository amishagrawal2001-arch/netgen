"""Start, Stop and Restart on the server, for streams that were added on
several ports at once, moved to another port, or received nowhere."""
import subprocess
import time
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
from tests.test_stream_dpdk_receiver_end import gen, lab, server    # noqa: E402,F401


@pytest.fixture
def api(lab, monkeypatch):      # noqa: F811
    """api(path, body) -> (status, answer). The streams send until Stop, and
    need ask.slow seconds on their card before."""
    sending, slow = [], {}

    def sends(data, interface, stop):
        sid = data["stream_id"]
        together = server.stream_tracker.find_stream_by_id(interface, sid)["together"]
        time.sleep(slow.get(sid, 0))
        together.is_ready((interface, sid))
        together.wait(stop)
        sending.append((sid, interface))
        stop.wait(20)
        gen.on_stream_stopped(interface, data["stream_id"])
    monkeypatch.setattr(server, "generate_packets", sends)
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: dict.fromkeys(
        ("ngt0", "ngt1", "ngt5"), types.SimpleNamespace(isup=True)))

    def ask(path, body):
        with server.app.test_client() as client:
            answer = client.post(f"/api/traffic/{path}", json=body)
        return answer.status_code, answer.get_json()
    ask.sending, ask.slow = sending, slow
    return ask


def stream(sid, **more):
    return {"stream_id": sid, "name": sid, "enabled": True, "seconds": 20, "L4": "UDP",
            "rx_port": "TG 0 - Port: ngt1", "flow_tracking_enabled": False, **more}


def row_of(name):
    return server.stream_db.get_stream_by_id(name)


def running():
    return server.stream_tracker.active_keys()


def test_more_than_ten_streams_send(api, lab):     # noqa: F811
    names = [f"s{n}" for n in range(12)]
    status, said = api("start", {"streams": {"ngt0": [stream(n) for n in names]}})
    assert status == 200 and len(said["started_streams"]) == 12
    lab.wait(lambda: len(api.sending) == 12)


def test_all_receivers_are_ready_before_anything_is_sent(api, lab, monkeypatch):     # noqa: F811
    """What starts on an NVIDIA card takes some packets from the others there:
    the streams of one click lost some because of each other."""
    ready = []

    def receiver(data, *_):
        ready.append((data["stream_id"], len(api.sending)))
        time.sleep(0.15)
        return {"requested": True, "actual": "dpdk", "reason": None, "pid": 1}
    monkeypatch.setattr(server, "_start_receiver", receiver)
    status, said = api("start", {"streams": {"ngt0": [stream(n) for n in "abc"], "ngt5": [stream("d")]}})
    assert status == 200 and len(said["started_streams"]) == 4
    assert ready == [("a", 0), ("b", 0), ("c", 0), ("d", 0)]
    lab.wait(lambda: len(api.sending) == 4)


@pytest.mark.parametrize("hold", [{}, {"hold": "one"}])
def test_all_senders_are_on_their_cards_before_one_sends(api, lab, monkeypatch, hold):     # noqa: F811
    """At 400G each of them cost the streams that came in there 15 ms."""
    api.slow.update(b=0.5)
    began = time.monotonic()
    assert api("start", {**hold, "streams": {"ngt0": [stream(n) for n in "abc"]}})[0] == 200
    # An older client gives up after 10 seconds, so it gets its answer at once.
    assert (time.monotonic() - began >= 0.5) == bool(hold)
    if hold:
        assert api.sending == [] and api("go", hold)[0] == 200
    lab.wait(lambda: api.sending)
    assert time.monotonic() - began >= 0.5
    lab.wait(lambda: len(api.sending) == 3)


def test_a_sender_that_does_not_come_does_not_hold_up_the_others(api, lab, monkeypatch):     # noqa: F811
    sends = server.generate_packets
    monkeypatch.setattr(server, "generate_packets", lambda data, port, stop: (
        gen.on_stream_stopped(port, "a") if data["stream_id"] == "a" else sends(data, port, stop)))
    assert api("start", {"streams": {"ngt0": [stream("a"), stream("b")]}})[0] == 200
    lab.wait(lambda: api.sending == [("b", "ngt0")])
    # and one that hangs there, not for long
    monkeypatch.setattr("utils.start_together.SENDERS_AT_MOST_S", 0.3)
    api.slow.update(c=3)
    assert api("start", {"streams": {"ngt0": [stream("c"), stream("d")]}})[0] == 200
    lab.wait(lambda: ("d", "ngt0") in api.sending)
    assert ("c", "ngt0") not in api.sending


def test_streams_wait_for_the_other_servers(api, lab, monkeypatch):     # noqa: F811
    monkeypatch.setattr(server, "HOLD_AT_MOST_S", 1.5)
    assert api("start", {"hold": "one", "streams": {"ngt0": [stream("a"), stream("b")]}})[0] == 200
    assert api("start", {"hold": "two", "streams": {"ngt0": [stream("c")]}})[0] == 200
    time.sleep(0.4)
    assert api.sending == [] and len(running()) == 3
    # Stop ends one that waits, and nothing is sent.
    assert [s["stream_id"] for s in api("stop", {"streams": [
        {"interface": "ngt0", "stream_id": "b"}]})[1]["stopped"]] == ["b"]
    sent_after_stop = len(api.sending)
    assert api("go", {"hold": "one"})[0] == 200
    lab.wait(lambda: ("a", "ngt0") in api.sending)
    assert ("c", "ngt0") not in api.sending and sent_after_stop <= 1
    for body in ({"hold": "one"}, {}, None):       # only once
        assert api("go", body)[0] == 404
    assert api("go", ["one"])[0] == 400
    # Nobody says go to the second one: the client has gone.
    lab.wait(lambda: ("c", "ngt0") in api.sending)
    assert api("go", {"hold": "two"})[0] == 404 and server._held_starts == {}


def test_the_answer_says_what_could_not_start(api, monkeypatch):
    monkeypatch.setattr(server, "MAX_STREAMS", 2)
    status, said = api("start", {"streams": {"ngt0": [stream(n) for n in "abc"]}})
    assert status == 409
    assert [s["stream_id"] for s in said["started_streams"]] == ["a", "b"]
    assert [s["stream_id"] for s in said["refused_streams"]] == ["c"]
    assert "c: 2 streams send already" in said["error"]


@pytest.mark.parametrize("works", [True, False])
def test_an_rdma_stream_between_others(api, monkeypatch, works):
    """The streams after it were never started."""
    monkeypatch.setattr("utils.rdma_stream_engine.start_rdma_stream", lambda data, *a, **kw: (
        {"status": "started", "stream_id": data["stream_id"], "engine": "rdma"} if works
        else {"status": "error", "error": "no RDMA card", "engine": "rdma"}))
    status, said = api("start", {"streams": {
        "ngt0": [stream("a"), stream(
            "r", engine="rdma", rdma={"peer_addr": "192.0.2.2:19000"}), stream("b")], "ngt5": [stream("c")]}})
    started = {s["stream_id"]: s["actual_engine"] for s in said["started_streams"]}
    assert started.pop("r", None) == ("rdma" if works else None)
    assert set(started) == {"a", "b", "c"}
    assert status == (200 if works else 409)
    if not works:
        assert said["error"] == "r: no RDMA card"
        assert said["refused_streams"][0]["stream_id"] == "r"


@pytest.mark.parametrize("rx_port", ["Same as TX Port", "TG 0 - Port: ngt0", "ngt0", None])
def test_no_loss_is_measured_on_the_sending_port(api, rx_port):
    """It counted nothing there, and the stream seemed to lose all."""
    api("start", {"streams": {"ngt0": [stream(
        "a", rx_port=rx_port, flow_tracking_enabled=True, rx_engine="dpdk")]}})
    assert not row_of("a")["flow_tracking_enabled"]
    assert not server.stream_tracker.find_stream_by_id("ngt0", "a")["flow_tracking_enabled"]


@pytest.mark.parametrize("more, asks", [
    ({}, False), ({"flow_tracking_enabled": True, "rx_port": "Same as TX Port"}, False),
    ({"flow_tracking_enabled": True}, True)],
    ids=["no-loss", "same-port", "loss"])
def test_a_dpdk_receiver_only_where_there_is_something_to_count(api, monkeypatch, more, asks):
    """Each Start said 'DPDK RX fallback' for a receiver that nobody needs."""
    monkeypatch.setattr("utils.nic_counters.iface_to_pci_bdf", lambda _port: None)
    _status, said = api("start", {"streams": {"ngt0": [stream("a", rx_engine="dpdk", **more)]}})
    entry, = said["started_streams"]
    assert entry["rx_engine_requested"] == ("dpdk" if asks else "scapy")


def test_an_rx_port_that_is_not_on_this_server(api):
    """Its packets were counted nowhere, which looked like 100 % loss."""
    lost = stream("a", rx_port="TG 1 - Port: ngt7", flow_tracking_enabled=True)
    status, said = api("start", {"streams": {"ngt0": [lost, stream("b")]}})
    assert status == 409 and said["error"].startswith("a: RX port ngt7 is not on this server")
    assert running() == {("ngt0", "b")}
    # Without the loss it does not matter.
    status, _said = api("start", {"streams": {"ngt0": [{**lost, "flow_tracking_enabled": False}]}})
    assert status == 200 and running() == {("ngt0", "a"), ("ngt0", "b")}
    # A running one goes on when it cannot be restarted like that.
    status, said = api("restart", {"port": "TG 0 - Port: ngt0", "streams": [lost]})
    assert status == 409 and "ngt7" in said["error"]
    assert running() == {("ngt0", "a"), ("ngt0", "b")}


def test_two_streams_of_one_name(api):
    """The second one ended the first. The id tells which one it is."""
    api("start", {"streams": {"ngt0": [stream("a", name="web")]}})
    api("start", {"streams": {"ngt0": [stream("b", name="web")]}})
    assert running() == {("ngt0", "a"), ("ngt0", "b")}


def test_a_request_without_an_id_replaces_by_name(api):
    """As scripts do it, which do not know the id."""
    for _ in range(2):
        body = stream("x", name="web")
        del body["stream_id"]
        api("start", {"streams": {"ngt0": [body]}})
    assert len(running()) == 1


def test_a_restart_on_another_port(api, lab):       # noqa: F811
    """The run on the old port went on, and nothing could stop it."""
    api("start", {"streams": {"ngt0": [stream("a")]}})
    lab.wait(lambda: api.sending)
    api.sending.clear()
    api.slow.update(a=0.4)
    status, said = api("restart", {"port": "TG 0 - Port: ngt5", "streams": [
        stream("a", rx_port="TG 0 - Port: ngt1", flow_tracking_enabled=True)]})
    assert status == 200 and said["restarted_streams"][0]["status"] == "started"
    assert running() == {("ngt5", "a")}
    row = row_of("a")
    assert (row["interface"], row["rx_interface"], bool(row["flow_tracking_enabled"])) == (
        "ngt5", "ngt1", True)


@pytest.mark.parametrize("hold", [{}, {"hold": "one"}])
def test_restarted_streams_wait_for_each_other(api, lab, hold):       # noqa: F811
    api("start", {"streams": {"ngt0": [stream("a"), stream("b")]}})
    lab.wait(lambda: len(api.sending) == 2)
    api.sending.clear()
    api.slow.update(b=0.6)
    began = time.monotonic()
    assert api("restart", {**hold, "port": "ngt0", "streams": [stream("a"), stream("b")]})[0] == 200
    if hold:
        assert time.monotonic() - began >= 0.6
        assert api.sending == [] and api("go", hold)[0] == 200
    lab.wait(lambda: api.sending)
    assert time.monotonic() - began >= 0.6
    lab.wait(lambda: len(api.sending) == 2)


def test_stop_finds_a_stream_on_another_port(api):
    api("start", {"streams": {"ngt0": [stream("a"), stream("b")]}})
    _status, said = api("stop", {"streams": [
        {"interface": "TG 0 - Port: ngt5", "stream_id": "a", "stream_name": "a"}]})
    assert [(s["interface"], s["stream_id"]) for s in said["stopped"]] == [("ngt0", "a")]
    assert said["not_found"] == [] and running() == {("ngt0", "b")}


def test_the_same_id_on_two_ports(api):
    """The port decides where it runs."""
    api("start", {"streams": {"ngt0": [stream("a")], "ngt5": [stream("a")]}})
    api("stop", {"streams": [{"interface": "ngt5", "stream_id": "a"}]})
    assert running() == {("ngt0", "a")}
