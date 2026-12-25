"""DPDK streams on the server: what Start and Restart say about the engine, the
filter and the card of the receiver, and what the statistics tell when one of
the two programs has a problem. Cards and tx_worker as in
test_ui_dpdkpy2_sender.py; the receiver is a script too."""
import json
import os
import sys
import tempfile
import time
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server            # noqa: E402
from tests import admin_console_host        # noqa: E402
from tests.test_rx_counts_its_own_stream import receiver        # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_dpdkpy2_sender import STREAM, lab, option        # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from utils import (     # noqa: E402
    dpdk_rx_manager as manager, dpdk_rx_worker, dpdk_tx_worker as dpdk)
from utils.dpdk_rx_worker import RxHandle   # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402
from utils.traffic_templates import get_stream_data, list_templates     # noqa: E402

RECEIVER = """#!{python}
import json, signal, sys, time
run = [1]
signal.signal(signal.SIGTERM, lambda *a: run.clear())
count = 0
while run and count < {ends_at}:
    count += 100
    print(json.dumps({{"ts": count / 100, "matched_pkts": count, "rx_pps": 20000}}), flush=True)
    time.sleep(0.05)
if run:
    sys.stderr.write({says!r} + chr(10)); sys.exit(1)
print(json.dumps({{"matched_pkts": count, "final": True}}), flush=True)
"""


# ---- one decision about the engine ----

def pcap(tmp_path):
    from scapy.all import IP, UDP, Ether, wrpcap
    path = str(tmp_path / "x.pcap")
    wrpcap(path, [Ether() / IP() / UDP()] * 3)
    return {"pcap_stream": {"pcap_enabled": True, "pcap_file_path": path}}


NOT_FOR_DPDK = {
    "tcp": ({"L4": "TCP"}, "TCP"),
    "ipv6": ({"L3": "IPv6"}, "IPv6"),
    "rocev2": ({"L4": "RoCEv2"}, "ROCEV2"),
    "uec": ({"L4": "UEC"}, "UEC"),
    "mpls": ({"L2": "MPLS"}, "MPLS"),
    "pcap": (pcap, "PCAP"),
    "too long": ({"frame_size": 9000}, "2,048 bytes"),
}


@pytest.mark.parametrize("kind", NOT_FOR_DPDK)
def test_scapy_sends_what_start_says(lab, on_wire, monkeypatch, tmp_path, kind):    # noqa: F811
    """tx_worker was started all the same, and sent UDP over IPv4."""
    lab.card("ngt0", "0000:01:00.0")
    lab.program(rc=0)
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", True)
    more, why = NOT_FOR_DPDK[kind]
    more = more(tmp_path) if callable(more) else more
    ipv6 = {"ipv6_source": "2001:db8::1", "ipv6_destination": "2001:db8::2"}
    stream = {**STREAM, "protocol_data": {**STREAM["protocol_data"], "ipv6": ipv6}, **more}

    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: {"ngt0": None})
    said = server._sending_engine(stream, "ngt0")
    assert said["actual_engine"] == "scapy" and why in said["fallback_reason"]
    del stream["stream_id"]
    frames = on_wire(**stream)
    assert frames
    assert lab.calls() == []


@pytest.fixture
def api(lab, monkeypatch, tmp_path):     # noqa: F811
    """The real Start, Restart, Stop and statistics. ngt0 sends."""
    tracker = gen.stream_tracker
    monkeypatch.setattr(server, "stream_db", StreamDatabase(str(tmp_path / "s.db")))
    monkeypatch.setattr(server, "stream_tracker", tracker)
    monkeypatch.setattr(tracker, "on_ended", server._keep_last_counts, raising=False)
    monkeypatch.setattr(server, "_end_notes", {})
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", True)
    for module in (gen, server):
        monkeypatch.setattr(module, "is_interface_up", lambda port: port != "ngt1")
    ports = {"ngt0": types.SimpleNamespace(isup=True)}
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: ports)
    receiver = tmp_path / "rx_worker"
    monkeypatch.setattr(dpdk_rx_worker, "_resolve_rx_worker_bin", lambda *a: str(receiver))

    class Api:
        def receiver(self, ends_at=10**9, says=""):
            receiver.write_text(RECEIVER.format(
                python=sys.executable, ends_at=ends_at, says=says))
            receiver.chmod(0o755)

        def ask(self, path, body=None):
            with server.app.test_client() as client:
                answer = client.post(path, json=body) if body else client.get(path)
            return answer.status_code, answer.get_json()

        def start(self, **more):
            return self.ask("/api/traffic/start", {"streams": {"ngt0": [stream_of(**more)]}})

        def stop(self):
            self.ask("/api/traffic/stop", {
                "streams": [{"interface": "ngt0", "stream_id": "s1"}]})

        def row(self):
            return self.ask("/api/streams/stats")[1]["active_streams"][0]

        def until(self, is_so):
            end = time.monotonic() + 30
            while not is_so(self.row()):
                assert time.monotonic() < end, self.row()
                time.sleep(0.05)
            return self.row()

    api = Api()
    api.receiver()
    api.ports, api.lab = ports, lab
    yield api
    for row in list(tracker.active_streams):
        row["stop_event"].set()
    end = time.monotonic() + 30
    while tracker.active_keys() and time.monotonic() < end:
        time.sleep(0.05)
    manager.reset_registry_for_tests()


def stream_of(**more):
    return {**STREAM, "enabled": True, "rx_port": "ngt1", "flow_tracking_enabled": True,
            "rx_engine": "dpdk", "rx_queues": 1, **more}


def test_start_says_what_can_not_be_sent_at_all(api):
    """DPDK can't send it, and Scapy has no port to send it from."""
    api.lab.noted(history={"0000:01:00.0": {"name": "ngt0"}})
    api.lab.card("ngt0", "0000:01:00.0", "vfio-pci", "0x8086")
    plain = {"flow_tracking_enabled": False}
    code, said = api.start(L4="TCP", **plain)
    assert code == 409 and not said["started_streams"]
    assert "uses TCP" in said["error"] and "Give it back to Linux first" in said["error"]
    code, said = api.start(stream_pps_rate="", **plain)
    assert code == 409 and "has no PPS" in said["error"]
    api.lab.noted(history={"0000:01:00.0": {"name": "another"}})
    del api.ports["ngt0"]
    code, said = api.start(**plain)
    assert code == 409 and "doesn't know which card ngt0 is" in said["error"]
    assert api.lab.calls() == []


def test_restart_says_the_same_and_the_stream_goes_on(api):
    api.lab.card("ngt0", "0000:01:00.0")
    code, said = api.start(flow_tracking_enabled=False, frame_type="IMIX")
    first, = said["started_streams"]
    assert (code, first["actual_engine"]) == (200, "dpdk")
    assert first["dpdk_leaves_out"] == ["IMIX frame sizes (each frame has 128 bytes)"]
    api.until(lambda _row: len(api.lab.calls()) == 1)

    def restart(**more):
        return api.ask("/api/traffic/restart", {"port": "TG 0 - Port: ngt0", "streams": [
            stream_of(flow_tracking_enabled=False, **more)]})
    code, said = restart(stream_pps_rate="0")
    assert code == 409 and "'0' can't be used" in said["error"]
    assert api.row()["status"] == "Running" and len(api.lab.calls()) == 1
    code, said = restart()
    assert code == 200, said
    assert said["restarted_streams"][0]["actual_engine"] == "dpdk"
    api.until(lambda _row: len(api.lab.calls()) == 2)


def test_a_stream_that_can_not_start_again_has_ended(api, monkeypatch):
    """The answer was that it had been restarted."""
    api.lab.card("ngt0", "0000:01:00.0")
    plain = {"flow_tracking_enabled": False}

    def restart():
        return api.ask("/api/traffic/restart", {
            "port": "TG 0 - Port: ngt0", "streams": [stream_of(**plain)]})
    assert api.start(**plain)[0] == 200
    api.until(lambda row: row["status"] == "Running")
    real = server.launch_single_stream
    failed = {"interface": "ngt0", "stream_id": "s1", "stream_name": "s1"}
    monkeypatch.setattr(server, "launch_single_stream", lambda *_a: {**failed, "error": "too many"})
    code, said = restart()
    row, = said["refused_streams"]
    assert (code, row["error"], row["ended"], said["restarted_streams"]) == (409, "too many", True, [])
    assert "tx_count" in row, "the client counts the run that ended"
    assert api.row()["status"] == "Stopped"
    # It didn't end in time.
    monkeypatch.setattr(server, "launch_single_stream", real)
    assert api.start(**plain)[0] == 200
    api.until(lambda row: row["status"] == "Running")
    monkeypatch.setattr(server, "_wait_for_end_of_stream", lambda *_a: None)
    monkeypatch.setattr(server, "_tell_to_end", lambda *_a: None)
    code, said = restart()
    row, = said["refused_streams"]
    assert (code, row["ended"]) == (409, False) and "Press Apply again" in row["error"]
    assert api.row()["status"] == "Running"


# ---- what the statistics tell ----

def test_the_reason_of_the_sender_stays_with_the_stream(api):
    api.lab.card("ngt0", "0000:01:00.0")
    api.lab.program("EAL: Error - exiting with code: 1\n  Cause: mbuf_pool", rc=1)
    assert api.start(flow_tracking_enabled=False)[0] == 200
    row = api.until(lambda row: row["status"] == "Stopped")
    assert "mbuf_pool" in row["last_error"] and "free hugepages" in row["last_error"]
    api.lab.program()       # and is gone with the next start
    api.start(flow_tracking_enabled=False)
    assert "last_error" not in api.until(lambda row: row["status"] == "Running")


def test_a_receiver_that_ended_has_no_rate_but_a_reason(api):
    """The rate stood still, and the switch was blamed for the loss."""
    api.lab.card("ngt0", "0000:01:00.0")
    api.lab.program("tx_worker started" + "".join(
        f"\nSTAT stream=s1 tx={n * 5000} drop=0 frame=128" for n in range(1, 9)))
    api.receiver(ends_at=2500, says="rx_worker: the card ran out of queues")
    code, said = api.start(rx_pci_bdf="0000:02:00.0")
    assert code == 200 and said["started_streams"][0]["rx_engine_actual"] == "dpdk"
    row = api.until(lambda row: row["rx_rate"] and "last_error" not in row)
    assert row["rx_rate"] == 100, "rx_pps counts what others send too"
    row = api.until(lambda row: row.get("last_error"))
    assert row["last_error"] == \
        "The DPDK receiver ended: rx_worker: the card ran out of queues."
    assert not row["rx_rate"]
    # The hint about the switch needs a stream that sends.
    server.stream_db.update_stream_statistics("s1", 40000, 0, tx_rate=5000, rx_rate=0)
    row = api.row()
    assert row["tx_rate"] == 5000 and "wire_delivery_warning" not in row


class Process:
    pid, returncode = 1, None

    def poll(self):
        return self.returncode


def test_the_rate_is_that_of_the_stream():
    handle = RxHandle(stream_id="s", proc=Process(), cmd=[], started_at=0)
    handle._reader = types.SimpleNamespace(is_alive=lambda: handle.proc.returncode is None)
    assert handle.rate() is None and handle.trouble() is None, "it has just begun"
    handle._previous = {"ts": 10, "matched_pkts": 5000, "rx_pps": 20000}
    handle._latest = {"ts": 12, "matched_pkts": 7000, "rx_pps": 20000}
    handle._latest_at = time.monotonic()
    assert handle.rate() == 1000
    handle._latest_at -= 7
    assert handle.rate() is None
    assert "has not reported for 7 seconds" in handle.trouble()
    handle._latest_at = time.monotonic()
    handle.proc.returncode = 1
    assert handle.rate() is None and "ended: exit code 1" in handle.trouble()


# ---- the receiver ----

@pytest.fixture
def started_with(lab, monkeypatch):      # noqa: F811
    """started_with(stream) -> the options that rx_worker would get"""
    lab.card("ngt0", "0000:01:00.0")
    lab.card("ngt1", "0000:02:00.0")
    asked = []
    monkeypatch.setattr(manager, "registry", lambda: types.SimpleNamespace(
        start=lambda **kw: asked.append(kw) or {"pid": 7}, _handles={},
        cores_in_use=set, trouble_for=lambda _sid: None, on_card=lambda _bdf: []))

    def ask(stream, port="ngt1"):
        asked.clear()
        said = server._maybe_start_dpdk_rx_for_stream(
            stream_id="s1", rx_interface=port,
            stream_data={"interface": "ngt0", "rx_engine": "dpdk", **stream})
        return asked[0] if asked else said
    return ask


FIELDS = ("src_ip", "dst_ip", "src_port", "dst_port")
SWEPT = {"ipv4_src_sweep_256": ("src_ip",), "ipv4_dst_sweep_256": ("dst_ip",),
         "udp_src_port_sweep_1k": ("src_port",), "udp_dst_port_sweep_1k": ("dst_port",),
         "five_tuple_sweep_rss": FIELDS, "lag_hash_test": FIELDS[:3]}


@pytest.mark.parametrize("key", [t["key"] for t in list_templates()
                                 if (get_stream_data(t["key"]) or {}).get("dpdk_enable")
                                 and "ipv6" not in t["key"]])
def test_the_receiver_looks_for_what_changes_in_no_packet(started_with, key):
    """With the first address of 256 it threw 255 of 256 packets away."""
    stream = get_stream_data(key)
    asked = started_with(stream)
    fields = dpdk._resolve_l2_l3_l4(stream)
    want = dict(zip(FIELDS, (fields["src_ip"], fields["dst_ip"],
                             fields["udp_sport"], fields["udp_dport"])))
    want.update(dict.fromkeys(SWEPT.get(key, ())))
    assert {name: asked[name] for name in FIELDS} == want


def test_a_sweep_by_the_short_names_counts_too(started_with):
    asked = started_with({**STREAM, "dst_port_count": 64, "src_ip_count": "8"})
    assert (asked["src_ip"], asked["dst_port"]) == (None, None)
    assert (asked["dst_ip"], asked["src_port"]) == ("10.0.0.2", 1234)


@pytest.mark.parametrize("vlan, more, gets", [
    ("Tagged", {}, 100), ("Untagged", {}, None), ("Untagged", {"VLAN": "Tagged"}, None),
    (None, {"VLAN": "Tagged"}, 100)])
def test_the_receiver_looks_for_the_vlan_that_is_sent(started_with, vlan, more, gets):
    """Edit keeps the VLAN mode under protocol_selection only."""
    stream = {key: value for key, value in STREAM.items() if key != "VLAN"}
    stream["protocol_data"] = {**stream["protocol_data"], "vlan": {"vlan_id": "100"}}
    if vlan:
        stream["protocol_selection"] = {"VLAN": vlan}
    stream.update(more)
    assert started_with(stream)["vlan"] == gets
    assert dpdk._resolve_l2_l3_l4(stream)["vlan_id"] == gets


def test_the_receiver_uses_the_card_that_the_client_has_bound(lab, started_with):    # noqa: F811
    lab.card("ens3f0", "0000:5e:00.0", "vfio-pci", "0x8086")
    lab.noted(binds=[{"pci": "0000:5e:00.0", "iface_name": "ens3f0"}])
    assert started_with(STREAM, "ens3f0")["pci_bdf"] == "0000:5e:00.0"
    said = started_with(STREAM, "ens9f9")
    assert said["actual"] == "scapy"
    assert said["reason"] == ("netgen doesn't know which card ens9f9 is; bind it with "
                              "Setup DPDK, or give it back to Linux")


def test_the_receiver_leaves_the_cores_of_the_sender_alone(
        lab, started_with, monkeypatch):    # noqa: F811
    monkeypatch.setattr(server, "_numa_cpulist_for_pci", lambda _bdf: list(range(32)))
    sends = dpdk.parse_cores(option(lab.start("ngt0", wait=False, dpdk_tx_cores=2), "-l"))
    receives = dpdk.parse_cores(started_with({**STREAM, "rx_queues": 2})["lcores"])
    lab.end()
    assert len(sends) == len(receives) == 3 and not sends & receives


def test_the_folder_of_the_receiver_goes_with_it(api, tmp_path):
    api.lab.card("ngt0", "0000:01:00.0")
    api.start(rx_pci_bdf="0000:02:00.0")
    prefix = manager.registry()._handles["s1"].file_prefix
    folder = tmp_path / "run" / prefix
    folder.mkdir()
    api.until(lambda row: row["rx_count"])
    assert folder.exists()
    api.stop()
    api.until(lambda _row: not folder.exists())


# ---- binding a card ----

server_with_cards = admin_console_host.server


def test_the_speed_is_noted_when_dpdk_takes_a_card(server_with_cards):
    """Linux can't say it any more then, and "Load (%)" goes by it."""
    host, srv = server_with_cards.host, server_with_cards.srv
    (host.net / "ens2f0" / "speed").write_text("100000\n")

    def ask(path, body):
        answer = server_with_cards.client.post(
            path, json=body, environ_base={"REMOTE_ADDR": "10.9.9.9"})
        assert answer.status_code == 200, answer.get_json()
    ask("/api/dpdk/bind", {"interface": "ens2f0"})
    assert srv._load_bind_history()["0000:2b:00.0"]["speed_mbps"] == 100000
    # The admin page notes the bind as well.
    ask("/api/admin/bind_history", {"pci": "0000:2b:00.0", "name": "ens2f0",
                                    "kernel_driver": "ice"})
    note = srv._load_bind_history()["0000:2b:00.0"]
    assert (note["speed_mbps"], note["kernel_driver"]) == (100000, "ice")
    os.rename(host.net / "ens2f0", host.net / "gone")
    assert dpdk._read_link_speed_mbps("ens2f0") == 100000


def test_the_speed_of_a_port_that_is_down_is_noted_too(server_with_cards):
    """/sys has none then, and "Load (%)" was refused for ever after."""
    host, srv = server_with_cards.host, server_with_cards.srv
    (host.net / "ens2f0" / "speed").write_text("-1\n")
    host.answers.append((lambda cmd: list(cmd)[:2] == ["ethtool", "ens2f0"], 0,
                         "Settings for ens2f0:\n\tSpeed: 25000Mb/s\n\tLink detected: no\n"))
    srv._ETHTOOL_CACHE.clear()
    answer = server_with_cards.client.post(
        "/api/dpdk/bind", json={"interface": "ens2f0"},
        environ_base={"REMOTE_ADDR": "10.9.9.9"})
    assert answer.status_code == 200, answer.get_json()
    assert srv._load_bind_history()["0000:2b:00.0"]["speed_mbps"] == 25000
