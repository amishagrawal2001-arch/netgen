"""The loss of a stream from one server to another.

A server counts only on its own ports, so nobody knew the loss of such a
stream. Now the server that sends asks the one that receives to count, with a
ticket that the client got there. Here one process is both servers: what it
counts for others is apart from its own streams.
"""
import os
import subprocess
import tempfile
import threading
import time
import types

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as srv               # noqa: E402
from utils import far_rx                    # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402

LOST = 7        # each so many packets one is lost
STREAM = {"stream_id": "s1", "name": "web", "enabled": True, "L3": "IPv4", "L4": "UDP",
          "frame_size": "128", "rx_port": "Same as TX Port", "flow_tracking_enabled": False,
          "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": "100",
          "protocol_selection": {"name": "web", "L3": "IPv4", "L4": "UDP", "enabled": True},
          "protocol_data": {
              "mac": {"mac_source_address": "02:00:00:00:00:01",
                      "mac_destination_address": "02:00:00:00:00:02"},
              "ipv4": {"ipv4_source": "192.0.2.1", "ipv4_destination": "192.0.2.2"},
              "udp": {"udp_source_port": "1000", "udp_destination_port": "2000"}}}


class Wire:
    """What is sent, and the receivers that Scapy would be"""
    def __init__(self):
        self.packets, self.selectors, self.sent_with = [], [], []

    def sends(self, stream, interface, stop):
        """generate_packets()"""
        self.sent_with.append(dict(stream))
        n, end = 0, stream.get("stream_duration_mode") == "Seconds" and stream["stream_duration_seconds"] * 50
        while not stop.wait(0.02) and (not end or n < end * 10):
            for _ in range(10):
                self.packets.append((stream["stream_id"], n))
                srv.stream_tracker.update_tx_by_id(interface, stream["stream_id"])
                n += 1
        self.packets.append((stream["stream_id"], n))       # sent while Stop was on its way
        srv.stream_tracker.update_tx_by_id(interface, stream["stream_id"])
        gen.on_stream_stopped(interface, stream["stream_id"])

    def counts(self, rx_interface, name, stream_id, tracker, stop, selector=None):
        """start_rx_counter()"""
        assert tracker.register_sniffer(rx_interface, stream_id), "the one before still counts"
        self.selectors.append((rx_interface, selector))
        numbers, read = gen.NumbersSeen(), len(self.packets)
        tracker.attach_numbers(stream_id, numbers)
        tracker.attach_rx_debug(stream_id, {"seen_total": 0})

        def run():
            nonlocal read
            while True:
                ended = stop.is_set()
                for sid, n in self.packets[read:]:
                    read += 1
                    if sid == stream_id and n % LOST:
                        with numbers.lock:
                            numbers.add(None, n)
                        tracker.update_rx(rx_interface, name, stream_id)
                if ended:
                    break
                time.sleep(0.01)
            tracker.unregister_sniffer(rx_interface, stream_id)
            tracker.signal_rx_drained(stream_id)
        threading.Thread(target=run, daemon=True).start()


@pytest.fixture
def wire(tmp_path, monkeypatch):
    wire = Wire()
    db = StreamDatabase(str(tmp_path / "s.db"))
    monkeypatch.setattr(srv, "stream_db", db)
    monkeypatch.setattr(srv.stream_tracker, "active_streams", [])
    monkeypatch.setattr(srv.stream_tracker, "_stream_keys", set())
    monkeypatch.setattr(srv.stream_tracker, "_rows", {})
    monkeypatch.setattr(srv.stream_tracker, "on_ended", srv._keep_last_counts)
    monkeypatch.setattr(srv, "far_receivers", srv._new_far_receivers())
    monkeypatch.setattr(srv, "generate_packets", wire.sends)
    monkeypatch.setattr(srv, "start_rx_counter", wire.counts)
    monkeypatch.setattr(srv, "is_interface_up", lambda name: name in ("eth0", "eth1"))
    monkeypatch.setattr(srv.psutil, "net_if_stats", lambda: dict.fromkeys(("eth0", "eth1", "down0")))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(far_rx, "ASK_SECS", 0.1)
    yield wire
    for row in list(srv.stream_tracker.active_streams):
        row["stop_event"].set()


@pytest.fixture
def there(wire):
    """The other server, as the client names it to the one that sends"""
    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", 0, srv.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"url": f"http://127.0.0.1:{server.server_port}", "ticket": ticket(),
           "interface": "eth1", "name": "TG 1"}
    server.shutdown()


def call(method, path, **how):
    with srv.app.test_client() as client:
        answer = getattr(client, method)(path, **how)
        return answer.status_code, answer.get_json()


def ticket():
    return call("post", "/api/receive/ticket", json={})[1]["ticket"]


def start(there, **more):
    status, said = call("post", "/api/traffic/start", json={"streams": {
        "TG 0 - Port: eth0": [{**STREAM, **more, "rx_elsewhere": there}]}})
    return status, (said.get("started_streams") or [None])[0], said


def row(stream_id="s1"):
    srv._save_stream_counts()       # the poll thread does it, every 2 seconds
    return next(one for one in call("get", "/api/streams/stats")[1]["active_streams"]
                if one["stream_id"] == stream_id)


def until(true, secs=6):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if true():
            return True
        time.sleep(0.05)
    return False


def stop(stream_id="s1"):
    return call("post", "/api/traffic/stop", json={"streams": [
        {"interface": "TG 0 - Port: eth0", "stream_id": stream_id}]})[1]


def lost_of(sent):
    return (sent + LOST - 1) // LOST


def test_the_loss_is_that_of_the_way_between_them(there, wire):
    status, entry, _ = start(there)
    assert status == 200 and entry["status"] == "started" and "loss_not_measured" not in entry
    assert until(lambda: wire.sent_with)        # it is sent after the answer
    assert wire.sent_with[0]["flow_tracking_enabled"], "else its packets carry no number"
    (port, selector), = wire.selectors
    assert port == "eth1" and selector["dst_ip"] == "192.0.2.2" and selector["dport"] == 2000
    assert until(lambda: (row().get("seq_expected") or 0) > 200)
    now = row()
    assert now["flow_tracking_enabled"] and now["rx_interface"] == "eth1 on TG 1"
    # Up to the last one that came. A lost one after it is not known yet.
    assert now["seq_missing"] == lost_of(now["seq_expected"])
    assert now["rx_left_out"] == 0 and not now["rx_too_slow"] and not now.get("last_error")

    (ended,) = stop()["stopped"]
    sent = len(wire.packets)
    assert ended["tx_count"] == sent and ended["rx_count"] == sent - lost_of(sent)
    last = row()
    assert (last["status"], last["tx_count"], last["rx_count"], last["rx_engine"]) == (
        "Stopped", sent, sent - lost_of(sent), "scapy")
    assert not srv.far_receivers.ids() and not srv.far_receivers.tracker.active_streams


def test_what_it_counts_for_others_is_not_a_stream_of_its_own(there):
    start(there)
    rows = call("get", "/api/streams/stats")[1]["active_streams"]
    assert [one["interface"] for one in rows] == ["eth0"]
    # But its card is in use, and its counting program is no orphan.
    assert srv._streams_on_card(["eth1"])[0] == {"s1"}
    assert srv.far_receivers.ids() == {"s1"}


def test_apply_counts_from_zero_again(there, wire):
    start(there)
    assert until(lambda: row()["rx_count"] > 50)
    status, said = call("post", "/api/traffic/restart", json={
        "port": "TG 0 - Port: eth0", "streams": [
            {**STREAM, "rx_elsewhere": {**there, "ticket": ticket()}}]})
    assert status == 200, said
    (entry,) = said["restarted_streams"]
    assert entry["rx_count"] == entry["tx_count"] - lost_of(entry["tx_count"]), "of the run before"
    assert len(wire.selectors) == 2 and srv.far_receivers.ids() == {"s1"}
    assert until(lambda: 0 < row()["rx_count"])
    assert row()["seq_missing"] == lost_of(row()["seq_expected"])


@pytest.mark.parametrize("change,why", [
    ({"ticket": "wrong"}, ") is another server when the sending one calls it so. The file /etc/hosts"),
    ({"interface": "eth7"}, "There is no port eth7"),
    ({"interface": "down0"}, "down0 is down there"),
    ({"url": "http://127.0.0.1:9"}, "TG 1 (http://127.0.0.1:9) can't be reached from the sending"),
    ({"url": "file:///etc/passwd"}, "was not named correctly"),
    ({"url": "http://[::1"}, "was not named correctly"),
    ({"not_counted": "TG 1 runs an older netgen"}, "TG 1 runs an older netgen"),
])
def test_it_is_sent_when_nobody_counts_and_says_why(there, wire, change, why):
    """Not as a loss of 100 %."""
    status, entry, _ = start({**there, **change})
    assert status == 200 and entry["status"] == "started"
    assert why in entry["loss_not_measured"]
    assert until(lambda: row()["tx_count"] > 20)
    now = row()
    assert not now["flow_tracking_enabled"] and why in now["loss_not_measured"]
    assert until(lambda: wire.sent_with)
    assert not wire.sent_with[0]["flow_tracking_enabled"] and not srv.far_receivers.ids()
    stop()
    assert why in row()["loss_not_measured"], "also when it has ended"
    # The next start can do better.
    start(there)
    assert "loss_not_measured" not in row() and row()["flow_tracking_enabled"]


def test_a_receiver_that_is_gone_is_told_and_not_taken_for_a_loss(there):
    start(there)
    assert until(lambda: row()["rx_count"] > 50)
    # As after a restart of netgen there
    srv.far_receivers._tickets.clear()
    assert until(lambda: row().get("last_error"))
    now = row()
    assert "Its loss is not known: netgen was restarted" in now["last_error"]
    assert now["loss_not_known"].startswith("netgen was restarted")
    assert now["seq_missing"] is None and now["rx_too_slow"] and now["rx_left_out"] is None
    stop()
    last = row()
    assert last["rx_too_slow"] and last["rx_left_out"] is None and "restarted" in last["last_error"]


def test_the_receiver_ends_when_nobody_asks_any_more(wire, monkeypatch):
    monkeypatch.setattr(far_rx, "SILENT_SECS", 0.5)
    mine = ticket()
    srv.far_receivers.start(mine, dict(STREAM), "eth1", "scapy")
    assert srv.far_receivers.counts(mine, "s1")["rx_count"] == 0
    assert until(lambda: not srv.far_receivers.ids(), 5)
    assert srv.far_receivers.counts(mine, "s1") is None


def test_it_is_reached_by_the_address_and_not_only_by_its_name(there, monkeypatch):
    """The file /etc/hosts of the sending server gave the name of the other one
    to itself. That happens when a server was installed from a copy."""
    asked, real = [], far_rx.requests.Session.request

    def request(self, method, url, **how):
        asked.append(url.split("/")[2])
        if "192.0.2." in url:
            url = there["url"] + url[url.index("/api"):]
            if asked[-1].startswith("192.0.2.9"):
                how["headers"] = {far_rx.TICKET: "x"}       # another netgen
        return real(self, method, url, **how)
    monkeypatch.setattr(far_rx.requests.Session, "request", request)
    _, entry, _ = start({**there, "url": "http://192.0.2.9:5050", "at": "192.0.2.2:5050"})
    assert "loss_not_measured" not in entry and set(asked) == {"192.0.2.2:5050"}
    assert until(lambda: row()["rx_count"] > 50)
    stop()
    asked.clear()
    # Behind a tunnel only the name is good.
    for at in ("127.0.0.1:1", "192.0.2.9:5050", None):
        _, entry, _ = start({**there, "at": at})
        assert "loss_not_measured" not in entry, at
        assert asked[-1] == there["url"].split("/")[2]
        stop()


def test_the_ticket_comes_with_the_address_that_the_client_reached(there):
    from urllib.request import Request, urlopen
    import json
    said = json.load(urlopen(Request(there["url"] + "/api/receive/ticket", b"{}", {
        "Content-Type": "application/json"})))
    assert said["at"] == there["url"].split("/")[2] and said["ticket"]


def test_a_ticket_opens_nothing_else(there, monkeypatch):
    """The other server never gets the token of the client."""
    monkeypatch.setattr(srv, "_login_needed", lambda: True)
    monkeypatch.setattr(srv, "_role_for_request", lambda: None)
    mine = {far_rx.TICKET: there["ticket"]}
    assert call("post", "/api/receive/ticket", json={}, headers=mine)[0] == 401
    assert call("get", "/api/streams/stats", headers=mine)[0] == 401
    for headers in ({}, {far_rx.TICKET: "x"}):
        assert call("get", "/api/receive/by-ticket/counts?stream_id=s1", headers=headers)[0] == 403
        for what in ("start", "stop"):
            assert call("post", f"/api/receive/by-ticket/{what}", json={}, headers=headers)[0] == 403
    assert call("post", "/api/receive/by-ticket/start", headers=mine, json={
        "stream": STREAM, "interface": "eth1"})[0] == 200
    # Only what the same ticket has started
    monkeypatch.setattr(srv, "_role_for_request", lambda: "operator")
    other = {far_rx.TICKET: ticket()}
    assert call("get", "/api/receive/by-ticket/counts?stream_id=s1", headers=other)[0] == 404
    assert call("post", "/api/receive/by-ticket/stop", json={"stream_id": "s1"}, headers=other)[0] == 404
    assert srv.far_receivers.ids() == {"s1"}


@pytest.mark.parametrize("body", [None, {}, {"stream": "x"}, {"stream": {}, "interface": "eth1"},
                                  {"stream": {"stream_id": 5}, "interface": "eth1"}])
def test_a_wrong_request_is_answered(there, body):
    status, said = call("post", "/api/receive/by-ticket/start", json=body,
                        headers={far_rx.TICKET: there["ticket"]})
    assert status == 409 and "did not say which stream" in said["error"]
    assert not srv.far_receivers.ids()


@pytest.mark.parametrize("body, why", [([], "JSON object"), (
    {"stream": STREAM, "interface": ["eth1"]}, "interface must be text")])
def test_a_request_of_another_kind_is_answered(there, body, why):
    status, said = call("post", "/api/receive/by-ticket/start", json=body,
                        headers={far_rx.TICKET: there["ticket"]})
    assert status == 400 and why in said["error"] and not srv.far_receivers.ids()


def test_tickets_end(monkeypatch):
    receivers = srv._new_far_receivers()
    old = receivers.ticket()
    assert receivers.knows(old) and not receivers.knows(None) and not receivers.knows(["x"])
    receivers._tickets[old] -= far_rx.TICKET_SECS + 1
    assert not receivers.knows(old)
    receivers.ticket()
    assert old not in receivers._tickets
    monkeypatch.setattr(far_rx, "MOST_TICKETS", 3)
    many = [receivers.ticket() for _ in range(5)]
    assert [receivers.knows(one) for one in many] == [False, False, True, True, True]


def test_the_ticket_is_not_in_the_log(there, caplog):
    with caplog.at_level("INFO"):
        start(there)
        stop()
    assert there["ticket"] not in caplog.text and "'ticket': '...'" in caplog.text


def test_a_stream_that_cannot_start_leaves_no_receiver(there, monkeypatch):
    monkeypatch.setattr(srv, "MAX_STREAMS", 0)
    status, _entry, said = start(there)
    assert status == 409 and "not possible" in said["error"]
    assert until(lambda: not srv.far_receivers.ids()) and not srv._far_receivers


class Registry:
    """The DPDK receivers of the other server"""
    def __init__(self, latest, died=False):
        self.latest, self.died = latest, died

    latest_for = lambda self, _id: self.latest      # noqa: E731
    has_died = lambda self, _id: self.died          # noqa: E731
    counts_for = lambda self, _id: not self.died    # noqa: E731
    trouble_for = lambda self, _id: "rx_worker ended" if self.died else None     # noqa: E731
    rate_for = lambda self, _id: 450.0              # noqa: E731
    came_when = lambda self, _id: [(7.5, 450), (8.5, 900)]      # noqa: E731


@pytest.mark.parametrize("latest,died,last,said", [
    # It counts, and Linux sees none of the packets.
    ({"matched_pkts": 900, "hw_imissed": 3}, False, None,
     {"rx_count": 900, "rx_engine": "dpdk", "rx_left_out": 3, "rx_rate": 450.0,
      "came_when": [(7.5, 450), (8.5, 900)]}),
    # It has not counted yet. What Scapy knows about gaps is not its own.
    (None, False, None, {"rx_count": 40, "rx_engine": "scapy"}),
    # It has ended: these are its last counts.
    (None, False, {"matched_pkts": 1000, "final": True},
     {"rx_count": 1000, "rx_engine": "dpdk", "rx_left_out": 0}),
    # It died, and Linux counted on.
    ({"matched_pkts": 10}, True, None, {"rx_count": 40, "rx_engine": "scapy", "seq_missing": 2}),
])
def test_the_count_of_a_dpdk_receiver(monkeypatch, latest, died, last, said):
    import utils.dpdk_rx_manager as manager
    monkeypatch.setattr(manager, "registry", lambda: Registry(latest, died))
    tracker = types.SimpleNamespace(get_stream_stats=lambda only: [
        {"stream_id": only, "rx_count": 40, "seq_expected": 42, "seq_missing": 2, "rx_left_out": 0}])
    row = {"stream_id": "s1", **({"last": last} if last else {})}
    got = srv._counts_for_other_server(row, tracker)
    assert {key: got.get(key) for key in said} == said
    assert ("seq_missing" in got) == ("seq_missing" in said)


def test_dpdk_there_counts_for_the_sender(there, wire, monkeypatch):
    """What DPDK counts has no gaps to look at, only two counts."""
    began, count = [], {"matched_pkts": 500, "hw_imissed": 0}
    monkeypatch.setattr(srv, "_maybe_start_dpdk_rx_for_stream", lambda **how: (
        began.append(how), {"requested": True, "actual": "dpdk", "reason": None, "pid": 77})[1])
    monkeypatch.setattr(srv, "_counts_for_other_server", lambda _row, _tracker: None)
    monkeypatch.setattr(srv, "far_receivers", srv._new_far_receivers())
    monkeypatch.setattr(srv.far_receivers, "_read", lambda *_: {
        "rx_count": count["matched_pkts"], "rx_engine": "dpdk", "rx_left_out": count["hw_imissed"]})
    mine = {**there, "ticket": ticket()}
    _, entry, _ = start(mine, rx_engine="dpdk", rx_pci_bdf="0000:01:00.0")
    (how,) = began
    assert how["sent_by"] == "scapy" and how["rx_interface"] == how["stream_data"]["interface"] == "eth1"
    assert "rx_pci_bdf" not in how["stream_data"], "a card of the sender"
    assert (entry["rx_engine_requested"], entry["rx_engine_actual"]) == ("dpdk", "dpdk")
    assert until(lambda: row()["rx_count"] == 500)
    assert row()["rx_engine"] == "dpdk" and row()["seq_missing"] is None and not row()["rx_too_slow"]
    count.update(matched_pkts=600, hw_imissed=9)
    stop()
    last = row()
    assert (last["rx_count"], last["rx_engine"], last["rx_left_out"]) == (600, "dpdk", 9)


def test_the_two_counts_of_dpdk_are_those_of_one_moment(there, wire, monkeypatch):
    """At 400 Gbit/s a second between them is 8% of what a stream sends in 12.
    The clock of the other server is an hour ahead, and one of 10 is lost."""
    began, now, pps = time.time(), time.time, 1000
    monkeypatch.setattr(srv, "_maybe_start_dpdk_rx_for_stream", lambda **_how: {
        "requested": True, "actual": "dpdk", "reason": None, "pid": 77})
    monkeypatch.setattr(srv, "_counts_for_other_server", lambda _row, _tracker: None)
    monkeypatch.setattr(srv, "far_receivers", srv._new_far_receivers())

    def read(*_):
        at = began + int((now() - began) * 4) / 4
        return {"rx_count": int((at - began) * pps * .9), "rx_engine": "dpdk", "rx_left_out": 0, "rx_rate": 900.0,
                "came_when": [(at + 3600, int((at - began) * pps * .9))], "now": now() + 3600}
    monkeypatch.setattr(srv.far_receivers, "_read", read)
    start({**there, "ticket": ticket()}, rx_engine="dpdk", rx_pci_bdf="0000:01:00.0")
    kept = srv.stream_tracker.find_stream_by_id("eth0", "s1")

    def look():
        kept["sent_when"] = [(began + n / 4, n * pps // 4) for n in range(int((now() - began) * 4) + 1)]
        return row()
    assert until(lambda: look().get("at_once") and look()["at_once"][0] > 1500)
    said = look()
    sent, came, unsure = said["at_once"]
    assert sent - came == pytest.approx(sent / 10, abs=unsure + 1) and unsure < sent / 20
    assert said["rx_rate"] == 900
    # What the console asks. That answer failed and came back without a status.
    runs = call("get", "/api/streams/stats?status=Running")[1]["active_streams"]
    assert [(one["status"], bool(one["at_once"])) for one in runs] == [("Running", True)]
    stop()
    assert not row().get("at_once")


def test_the_sender_can_ask_it_all_that_it_asks_its_own_receiver():
    """The sending thread did not know: each batch failed, nothing was sent."""
    own = {name for name in dir(gen.NumbersSeen) if not name.startswith("_")}
    far = far_rx.FarReceiver("s1", {"url": "http://192.0.2.2", "ticket": "t", "interface": "eth1"})
    assert own - {"add", "left_out"} <= set(dir(far)), "these two are for the receiver itself"
    assert far.behind() == 0 and far.read() is None and far.not_seen() is None and far.too_slow()


def test_the_sender_ends_before_the_receiver(there, wire, monkeypatch):
    """After Stop a DPDK sender needs a moment. What it sends then would be
    lost if the receiver had ended first."""
    def slow(stream, interface, stop):
        stop.wait(20)
        time.sleep(0.8)
        wire.packets.append(("s1", 1))
        srv.stream_tracker.update_tx_by_id(interface, "s1")
        gen.on_stream_stopped(interface, "s1")
    monkeypatch.setattr(srv, "generate_packets", slow)
    start(there)
    stop()
    assert (row()["tx_count"], row()["rx_count"]) == (1, 1)


def test_the_web_server_does_not_write_a_line_for_each_look(there, caplog):
    with caplog.at_level("INFO", logger="werkzeug"):
        start(there)
        assert until(lambda: row()["rx_count"] > 50)
        stop()
        call("get", "/api/receive/by-ticket/counts?stream_id=s1")
    assert "by-ticket/start" in caplog.text and "by-ticket/stop" in caplog.text
    assert "by-ticket/counts" not in caplog.text


def test_the_two_names_of_a_port():
    assert far_rx.elsewhere("eth1 on TG 12")
    for own in ("eth1", "TG 1 - eth1", "", None, "eth1 on", "a b on TG 1"):
        assert not far_rx.elsewhere(own)


def test_an_upgrade_says_that_another_server_sends_the_stream(there):
    """It said that this stops a stream, and that one ran on."""
    start(there)
    ask = lambda work: srv._running_work_refusal({"devices": 0, **work}, "")["error"]      # noqa: E731
    both = srv._running_work()          # here one process is both servers
    assert both["streams"] == 1 and "received" not in both
    monkey = srv.stream_tracker.active_streams
    srv.stream_tracker.active_streams = []
    try:
        work = srv._running_work()
    finally:
        srv.stream_tracker.active_streams = monkey
    assert (work["streams"], work["received"]) == (1, 1)
    assert ask(work) == ("1 stream that another server sends is counted here. It runs on, but "
                         "nobody counts what comes any more.")
    assert ask({"streams": 3, "received": 2}) == (
        "This stops 1 running stream. It does not start again by itself. 2 streams that another "
        "server sends are counted here. They run on, but nobody counts what comes any more.")
