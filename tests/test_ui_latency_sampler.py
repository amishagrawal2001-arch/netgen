"""Latency of the streams that DPDK sends. It showed 74,000 µs for packets that
needed 26: the time when the program read them, not when they came. The client
asked about the port that sends, where they never come in. And once asked, the
server read every packet of the port until it ended."""
import errno
import os
import socket
import struct
import sys
import time

import pytest

pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scapy.all import ICMP, IP, TCP, UDP, Dot1Q, Ether, IPOption, IPv6  # noqa: E402

from utils import latency_sampler as lat    # noqa: E402

US = 1000


def nlat(before_us=0, sid="one", now=None):
    sent = (time.monotonic_ns() if now is None else now) - before_us * US
    return struct.pack(">IIQ", lat.NLAT_MAGIC, 0, sent) + f"[{sid}/q0#7]".encode()


def frame(load=None, port=5003, ip=None):
    return bytes(Ether() / (ip or IP()) / UDP(sport=1234, dport=port) / (load or nlat()))


def accepted(program, data):
    """What Linux does with the filter: 0, or how many bytes it gives"""
    code = [struct.unpack_from("HBBI", program, 8 * n) for n in range(len(program) // 8)]
    a = x = at = 0
    while True:
        op, yes, no, k = code[at]
        at += 1
        try:
            if op == 0x28:
                a = struct.unpack_from(">H", data, k)[0]
            elif op == 0x30:
                a = data[k]
            elif op == 0x48:
                a = struct.unpack_from(">H", data, x + k)[0]
            elif op == 0xb1:
                x = 4 * (data[k] & 15)
            elif op == 0x06:
                return k
            else:
                at += yes if {0x15: a == k, 0x35: a >= k, 0x45: a & k}[op] else no
        except (struct.error, IndexError):
            return 0        # too short


@pytest.mark.parametrize("name, data, port, passes", [
    ("IPv4", frame(), 5003, True),
    ("options", frame(ip=IP(options=[IPOption(b"\x94\x04\x00\x00")])), 5003, True),
    ("IPv6", frame(ip=IPv6()), 5003, True),
    ("any port", frame(), None, True),
    ("IPv6, any port", frame(ip=IPv6()), None, True),
    ("another port", frame(port=5004), 5003, False),
    ("IPv6, another port", frame(port=5004, ip=IPv6()), 5003, False),
    ("a later fragment", frame(ip=IP(frag=100)), 5003, False),
    ("TCP", bytes(Ether() / IP() / TCP(dport=5003)), 5003, False),
    ("TCP, any port", bytes(Ether() / IP() / TCP(dport=5003)), None, False),
    ("ICMP over IPv6", bytes(Ether() / IPv6(nh=58) / (b"x" * 40)), None, False),
    ("ping", bytes(Ether() / IP() / ICMP()), None, False),
    ("ARP", bytes(Ether(type=0x0806)) + bytes(46), None, False),
    ("cut off", frame()[:30], 5003, False),
])
def test_linux_gives_only_the_packets_of_the_stream(name, data, port, passes):
    assert accepted(lat._udp_filter(port), data) == (lat.FRAME_BYTES if passes else 0), name


@pytest.mark.parametrize("ip", [IP(), IPv6(), Dot1Q(vlan=5) / IP()])
def test_a_frame_is_read_without_scapy(ip):
    s = lat.LatencySampler("ens1", udp_port=5003)
    now = time.monotonic_ns()
    s._on_frame(frame(nlat(26, now=now), ip=ip), now)
    s._on_frame(frame(nlat(40, "two", now=now), ip=ip), now)
    s._on_frame(frame(nlat(99, now=now), port=5004, ip=ip), now)     # not this port
    s._on_frame(frame(b"no time in it"), now)
    said = s.stats()
    assert (said["min_us"], said["max_us"]) == (26, 40)
    assert (said["samples_seen"], said["samples_decoded"], said["samples_skipped"]) == (4, 2, 2)
    assert {sid: one["p50_us"] for sid, one in s.stats_by_stream().items()} == {"one": 26, "two": 40}


def test_the_time_is_that_of_linux():
    """The packet waited 70 ms for the program."""
    wall = time.time_ns() - 70_000 * US
    came = lat._arrival([(1, 99, b"x"), (socket.SOL_SOCKET, 35, struct.pack(
        "qq", wall // 10**9, wall % 10**9))])
    assert (time.monotonic_ns() - came) / US == pytest.approx(70_000, abs=5000)
    assert (time.monotonic_ns() - lat._arrival([])) / US == pytest.approx(0, abs=5000)


class Card:
    """A socket that gives these: a frame, an error, or how it was sent"""

    def __init__(self, *what):
        self.what, self.read, self.closed = list(what), 0, False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def recvmsg(self, _size, _about):
        one = self.what.pop(0) if self.what else socket.timeout()
        if isinstance(one, Exception):
            time.sleep(.01)
            raise one
        self.read += 1
        kind = 4 if one == "sent" else 0
        return frame(), [], 0, ("ens1", 0x800, kind, 1, b"")


@pytest.fixture
def card(monkeypatch):
    monkeypatch.setattr(lat, "_list_local_interfaces", lambda: ["ens1"])
    monkeypatch.setattr(socket, "PACKET_OUTGOING", 4, raising=False)
    made = []

    def start(*what, **more):
        one = Card(*what)
        monkeypatch.setattr(lat, "_socket_for", lambda *_a: one)
        s = lat.LatencySampler("ens1", udp_port=5003, **more)
        made.append(s)
        s.start()
        return s, one
    yield start
    for s in made:
        s.stop()


def until(what, seconds=5):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(.01)
    return what()


def test_it_ends_when_nobody_asks_any_more(card):
    s, one = card("in", idle_s=.3)
    assert until(lambda: s.status == "running")
    for _ in range(6):
        time.sleep(.1)
        assert s.stats()["samples_decoded"] == 1 and not s.is_over()
    assert until(s.is_over) and s.status == "stopped" and one.closed


def test_it_reads_only_a_part_of_a_fast_stream(card):
    s, one = card(*["in"] * 5000)
    time.sleep(.5)
    s.stop()
    assert 100 <= one.read <= 1200, "2,000 packets a second"


def test_what_the_port_sends_does_not_count(card):
    s, one = card("sent", "in", "sent")
    assert until(lambda: one.read == 3)
    assert s.stats()["samples_seen"] == 1


def test_a_link_that_goes_down_does_not_end_it(card, monkeypatch):
    s, one = card("in", OSError(errno.ENETDOWN, "Network is down"), "in")
    assert until(lambda: one.read == 2) and s.status == "running"
    monkeypatch.setattr(lat, "_list_local_interfaces", lambda: [])
    one.what.append(OSError(errno.ENETDOWN, "Network is down"))
    assert until(lambda: s.status.startswith("crashed:"))
    assert not s.is_over(), "it says why for a while"
    monkeypatch.setattr(lat, "RETRY_S", 0)
    assert until(s.is_over)


def test_a_card_that_is_not_there(monkeypatch):
    monkeypatch.setattr(lat, "_list_local_interfaces", lambda: ["ens1"])
    s = lat.LatencySampler("ens9")
    s.start()
    assert until(lambda: s.status == "iface_not_found") and not s.is_over()


def test_forgetting(card):
    s, _one = card("in", "in")
    assert until(lambda: s.stats_obj.samples_decoded == 2) and s.stats_by_stream()
    s.reset()
    assert s.stats()["samples_decoded"] == 0 and s.stats_by_stream() == {}


# ------------------------------------------------------------- the server

@pytest.fixture
def server(monkeypatch):
    import run_tgen_server as srv
    monkeypatch.setattr(srv, "_LATENCY_SAMPLERS", {})
    monkeypatch.setattr(lat, "_list_local_interfaces", lambda: ["ens1", "ens2"])
    made = []

    class Sampler:
        def __init__(self, iface, udp_port, window_size):
            self.what, self.over, self.kept, self.count = (iface, udp_port), False, 0, 0
            made.append(self)

        def start(self):
            pass

        def stop(self):
            self.over = True

        def is_over(self):
            return self.over

        def keep(self):
            self.kept += 1

        def reset(self):
            self.count = 0

        def stats(self):
            return {"p50_us": self.count}

        def stats_by_stream(self):
            return {}
    monkeypatch.setattr(lat, "LatencySampler", Sampler)
    srv.made = made
    yield srv
    del srv.made


def test_one_that_has_ended_is_started_again(server):
    client = server.app.test_client()

    def ask(port="ens1"):
        return client.get(f"/api/latency/stats?iface={port}").status_code
    assert ask() == ask() == 200 and len(server.made) == 1
    server.made[0].over = True
    assert ask() == 200 and len(server.made) == 2


def test_those_that_have_ended_do_not_count(server, monkeypatch):
    monkeypatch.setattr(server, "_LATENCY_SAMPLERS_MAX", 1)
    client = server.app.test_client()
    assert client.get("/api/latency/stats?iface=ens1").status_code == 200
    assert client.get("/api/latency/stats?iface=ens2").status_code == 503
    server.made[0].over = True
    assert client.get("/api/latency/stats?iface=ens2").status_code == 200
    assert [key[0] for key in server._LATENCY_SAMPLERS] == ["ens2"]


@pytest.mark.parametrize("best", [1000, 700, 0])
def test_rfc_2544_says_the_latency_at_the_rate_that_it_found(server, monkeypatch, best):
    """It was measured from the end of the first frame size on, and mixed with
    the trials that were too fast."""
    state = {}

    class Answer:
        ok = True

        def __init__(self, value=None):
            self.json = lambda: value

    class Calls:
        def post(self, url, json, **_):
            if url.endswith("/start"):
                state.update(json["streams"]["Port:ens1"][0])
                assert state["enable_timestamps"] and server.made[0].count == 0, "each for itself"
                server.made[0].count = state["stream_pps_rate"]
            return Answer()

        def get(self, *_a, **_k):
            rate = state["stream_pps_rate"]
            return Answer({"active_streams": [{
                "stream_id": state["stream_id"], "tx_count": rate * 100,
                "rx_count": min(rate, best) * 100}]})
    clock = [0.0]
    monkeypatch.setattr(server, "own_calls", Calls())
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    server._RFC2544_STATE.update(running=True, stop_requested=False, progress=[], error=None)
    server._rfc2544_thread(dict(
        frame_sizes=[1230], tx_iface="ens1", rx_iface="ens2", link_speed_mbps=10,
        duration_per_step=60, resolution_pps=100, mac_src="02:00:00:00:00:01",
        mac_dst="02:00:00:00:00:02", ip_src="192.0.2.1", ip_dst="192.0.2.2",
        capture_latency=True))
    done = server._RFC2544_STATE["progress"]
    assert server._RFC2544_STATE["error"] is None and len(done) == 1
    assert [one.what[0] for one in server.made] == ["ens2"] and server.made[0].kept > 100
    row = done[0]
    passed = [one["pps"] for one in row["attempts"] if not one["loss_pct"]]
    assert bool(passed) == bool(best) and len(row["attempts"]) > (best < 1000)
    assert (row["latency"] or {}).get("p50_us") == max(passed, default=None), row


# ------------------------------------------------------------- the client

def test_the_client_asks_where_the_packets_come_in():
    pytest.importorskip("PyQt5")
    from tests.test_ui_streams_statistics import LATENCY, run
    out = run(LATENCY + """
from urllib.parse import parse_qs, urlparse
asked = set()
def latency(request):
    port = request.query["iface"][0]; asked.add(port)
    if port == "ens9": return 404, {"ok": False, "error": "This server has no network card named ens9."}
    if port == "ens7": return {"ok": True, "status": "crashed:Operation not permitted"}
    if port == "ens6": return {"ok": True, "status": "running", "samples_impossible_latency": 4}
    if port == "ens5": return {"ok": True, "status": "running", "samples_impossible_latency": 0}
    return dict(VALUES, ok=True)
SERVERS[1].answers["/api/latency/stats"] = latency
one = lambda sid, rx, **more: stream(sid, "ens3f0", dpdk_enable=True, rx_interface=rx, **more)
streams(one("a", "ens4"), one("label", "TG 1 - Port: ens4"), one("gone", "ens9"), one("no", "ens7"),
        one("far", "ens6"), one("none", "ens5"), one("dpdk", "ens8", rx_engine="dpdk"),
        stream("same", "ens2f0np0", dpdk_enable=True))
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: S.rowCount() == 8 and "ens9" in asked); rounds(3)
say(asked=sorted(asked), cells={S.item(r, 0).text(): [S.item(r, 9).text(), S.item(r, 9).toolTip()] for r in range(8)})
""")
    cells = out["cells"]
    assert out["asked"] == ["ens2f0np0", "ens4", "ens5", "ens6", "ens7", "ens9"]
    assert cells["a"][0] == cells["label"][0] == cells["same"][0] == "12.3"
    assert cells["gone"] == ["—", "This server has no network card named ens9."]
    assert cells["no"] == ["—", "The latency can't be measured: Operation not permitted"]
    assert "come from another server" in cells["far"][1]
    assert cells["none"][1] == "No packet with a time has come to ens5 yet."
    assert "Choose Scapy as the receiver" in cells["dpdk"][1]


def test_add_stream_says_that_the_dpdk_receiver_does_not_measure_it():
    pytest.importorskip("PyQt5")
    from tests.test_ui_addstream3_engine import WINDOW
    from tests.ui_stream_ports import run
    out = run(WINDOW + """
def look(d):
    d.tabs.setCurrentIndex(d._engine_tab); hint = lambda: not d._latency_hint.isHidden()
    pick = lambda combo, what: combo.setCurrentIndex(combo.findData(what))
    pick(d.engine_combo, "dpdk"); d.rx_port_dropdown.setCurrentIndex(2)
    if not d.flow_tracking_checkbox.isChecked(): d.flow_tracking_checkbox.click()
    seen = [hint()]
    d.enable_timestamps_checkbox.setChecked(True); pick(d.rx_engine_combo, "dpdk"); seen.append(hint())
    d.flow_tracking_checkbox.click(); seen.append(hint())
    d.flow_tracking_checkbox.click(); seen.append(hint())
    pick(d.rx_engine_combo, "scapy"); seen.append(hint()); return seen, d._latency_hint.text()
say(got=new(look))
""")
    seen, text = out["got"][:2]
    assert seen == [False, True, False, True, False], seen
    assert "Count with Scapy" in text
