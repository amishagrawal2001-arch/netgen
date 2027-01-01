"""DPDK streams that share a server: when the sender may start, who gets which
cores and cards, which values are refused, and what the user is told when a
card or a program does not work. Cards, tx_worker and the receiver as in
test_ui_dpdkpy2_server.py."""
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
from tests.test_ui_dpdkpy2_server import (      # noqa: E402,F401
    STREAM, api, gen, lab, manager, option, server, started_with, stream_of)
from utils import dpdk_orphans, dpdk_rx_worker, dpdk_tx_worker as dpdk      # noqa: E402
from utils import dpdk_bind_safety      # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402

VFIO = ("vfio-pci", "0x8086")
READY = "rx_worker[s1] launched 1 queue worker(s) on port 0"
# What rx_worker says on stderr, each with the seconds before it, then counts.
RECEIVER = """#!{python}
import json, signal, sys, time
run = [1]
signal.signal(signal.SIGTERM, lambda *a: run.clear())
for seconds, line in {says!r}:
    time.sleep(seconds); sys.stderr.write(line + chr(10)); sys.stderr.flush()
count = 0
while run:
    count += 100
    print(json.dumps(dict({{"ts": count / 100, "matched_pkts": count, "rx_pps": 5}}, **{more!r})), flush=True)
    time.sleep(0.05)
print(json.dumps(dict({{"matched_pkts": count, "final": True}}, **{more!r})), flush=True)
"""


@pytest.fixture
def receiver(api, tmp_path):        # noqa: F811
    """receiver((seconds, line), ..., counts=...): what rx_worker says"""
    def says(*lines, **more):
        path = tmp_path / "rx_worker"
        path.write_text(RECEIVER.format(python=sys.executable, says=lines, more=more))
        path.chmod(0o755)
    api.lab.card("ngt0", "0000:01:00.0")
    return says


def start(api, **more):     # noqa: F811
    """(seconds that Start took, the entry of the stream in its answer)"""
    began = time.monotonic()
    code, said = api.start(rx_pci_bdf="0000:02:00.0", **more)
    assert code == 200, said
    return time.monotonic() - began, said["started_streams"][0]


# ---- the receiver first, then the sender ----

@pytest.mark.parametrize("lines, seconds", [
    ([(1.2, f"{READY}, link=up")], 1.2),
    ([(0.2, f"{READY}, link=down"), (1.1, "rx_worker[s1] link=up")], 1.3),
    ([(1.2, READY)], 1.2),              # an older one says nothing about the link
], ids=["slow start", "link later", "older"])
def test_the_sender_waits_for_the_receiver(api, receiver, lines, seconds):      # noqa: F811
    """After 0.6 seconds it sent, and the first packets were counted as lost."""
    receiver(*lines)
    took, said = start(api)
    assert took >= seconds and said["rx_engine_actual"] == "dpdk"
    assert "last_error" not in api.until(lambda row: row["rx_count"])


def test_a_receiver_without_a_link_is_named(api, receiver, monkeypatch):        # noqa: F811
    wait = dpdk_rx_worker.RxHandle.wait_until_ready
    limits = []
    monkeypatch.setattr(dpdk_rx_worker.RxHandle, "wait_until_ready",
                        lambda self, link_within: limits.append(link_within) or wait(self, 0.3))
    receiver((0, f"{READY}, link=down"), link="down")
    start(api)
    assert limits == [5.0]
    row = api.until(lambda row: row.get("last_error"))
    assert "The RX port has no link" in row["last_error"]


def test_a_receiver_that_starts_late_is_named(api, receiver, monkeypatch):      # noqa: F811
    monkeypatch.setattr(dpdk_rx_worker, "READY_WITHIN_S", 0.4)
    receiver((1.5, READY))
    took, _said = start(api)
    assert took < 1.4
    row = api.until(lambda row: row.get("last_error") and row["rx_count"])
    assert "so the first packets can be missing" in row["last_error"]


def test_a_receiver_that_ends_at_once_is_not_waited_for(api, receiver, tmp_path):       # noqa: F811
    receiver()
    (tmp_path / "rx_worker").write_text(
        "#!/bin/sh\necho 'EAL: Cannot open /dev/vfio/14: Device or resource busy' >&2\n"
        "echo 'EAL: Bus (pci) probe failed.' >&2\necho 'No DPDK ports.' >&2\nexit 1\n")
    took, said = start(api)
    assert took < 5 and said["rx_engine_actual"] == "scapy"
    assert said["rx_engine_fallback_reason"].endswith("Another program uses this card.")


@pytest.mark.parametrize("more, name", [
    ({"L3": "IPv6"}, "IPv6"), ({"protocol_selection": {"L3": "ARP"}, "L3": None}, "ARP"),
    ({"L2": "MPLS"}, "MPLS")])
def test_the_kernel_counts_what_rx_worker_cannot_see(started_with, more, name):     # noqa: F811
    """It looks for IPv4 only: every packet looked lost."""
    said = started_with({**STREAM, **more})
    assert said["actual"] == "scapy" and f"this stream is {name}" in said["reason"]


@pytest.mark.parametrize("read_after", [0, 0.1], ids=["at once", "after its first count"])
def test_a_receiver_without_memory_for_long_frames_does_not_count(      # noqa: F811
        api, receiver, monkeypatch, read_after):
    """On a busy server its first count can be read before what it said earlier."""
    notice = dpdk_rx_worker._notice
    monkeypatch.setattr(dpdk_rx_worker, "_notice",
                        lambda *a: time.sleep(read_after) or notice(*a))
    receiver((0, "too few free huge pages for long frames"),
             (0, "frames above 1518 bytes are not counted"), (0, f"{READY}, link=up"))
    _took, said = start(api, frame_size=9000)
    assert said["rx_engine_actual"] == "scapy"
    assert "too few free huge pages" in said["rx_engine_fallback_reason"]
    assert manager.registry()._handles == {}
    api.stop()
    assert start(api, frame_size=1500)[1]["rx_engine_actual"] == "dpdk"


@pytest.mark.parametrize("more, size", [
    ({"frame_size": 9000}, "9000"),
    ({"dpdk_enable": False, "engine": "scapy", "protocol_selection": {
        "frame_type": "Random", "frame_max": "4000"}}, "4000")])
def test_the_receiver_knows_the_longest_frame(api, receiver, tmp_path, more, size):     # noqa: F811
    receiver((0, f"{READY}, link=up"))
    start(api, **more)
    assert "--frame-size" not in manager.registry()._handles["s1"].cmd, "an older one ends then"
    api.stop()
    with open(tmp_path / "rx_worker", "a") as f:
        f.write("# frame-size\n")
    start(api, **more)
    cmd = manager.registry()._handles["s1"].cmd
    assert option(cmd, "--frame-size") == size and "--huge-unlink" in cmd[:cmd.index("--")]


@pytest.mark.parametrize("more, rate", [
    ({"stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": "90000000"}, "90000000"),
    ({"stream_rate_type": "Line Rate"}, "148809523")])
def test_the_receiver_knows_how_fast_the_stream_is(api, receiver, tmp_path, monkeypatch, more, rate):   # noqa: F811
    """It takes the buffers for its packets differently then."""
    monkeypatch.setattr(dpdk, "_compute_line_pps", lambda _port, _size: 148_809_523)
    receiver((0, f"{READY}, link=up"))
    start(api, **more)
    assert "--rate-pps" not in manager.registry()._handles["s1"].cmd, "an older one ends then"
    api.stop()
    with open(tmp_path / "rx_worker", "a") as f:
        f.write("# rate-pps\n")
    start(api, **more)
    assert option(manager.registry()._handles["s1"].cmd, "--rate-pps") == rate


def test_a_receiver_that_was_too_slow_says_so(api, receiver):       # noqa: F811
    """Its misses looked like losses of the network."""
    receiver((0, f"{READY}, link=up"), hw_imissed=7)
    start(api)
    row = api.until(lambda row: row["rx_count"])
    assert (row["rx_too_slow"], row["rx_left_out"]) == (True, 7)
    api.stop()
    row = api.until(lambda row: row["status"] == "Stopped")
    assert (row["rx_too_slow"], row["rx_left_out"]) == (True, 7)
    receiver((0, f"{READY}, link=up"), hw_imissed=0)
    start(api)
    assert api.until(lambda row: row["rx_count"])["rx_too_slow"] is False


def test_the_vlan_of_an_old_stream_is_that_of_the_sender(started_with):     # noqa: F811
    stream = {key: value for key, value in STREAM.items() if key != "VLAN"}
    assert started_with({**stream, "vlan": 7})["vlan"] is None


def test_restart_says_who_counts(api, receiver):        # noqa: F811
    receiver((0, f"{READY}, link=up"))
    start(api)
    more = dict(rx_pci_bdf="0000:02:00.0", L3="IPv6", engine="scapy", dpdk_enable=False)
    more["protocol_data"] = {**STREAM["protocol_data"], "ipv6": {
        "ipv6_source": "2001:db8::1", "ipv6_destination": "2001:db8::2"}}
    code, said = api.ask("/api/traffic/restart", {
        "port": "TG 0 - Port: ngt0", "streams": [stream_of(**more)]})
    run, = said["restarted_streams"]
    assert (code, run["rx_engine_requested"], run["rx_engine_actual"]) == (200, "dpdk", "scapy")


# ---- the cores ----

@pytest.fixture
def cores(monkeypatch, tmp_path):
    """cores(near, all): the cores next to the card, and all of the server"""
    def are(near, online):
        monkeypatch.setattr(server, "_numa_cpulist_for_pci", lambda _bdf: list(near))
        (tmp_path / "online").write_text(online)
        monkeypatch.setattr(dpdk, "ONLINE_CORES", str(tmp_path / "online"))
    return are


def test_free_cores_of_the_other_processor_come_before_shared_ones(cores, lab):     # noqa: F811
    """Two programs were on one core while half of the server was idle."""
    cores(range(4), "0-7\n")
    assert server._pick_rx_lcores("x", 2, reserved={0, 1}) == "2,3,4"
    assert server._pick_rx_lcores("x", 2, reserved={0, 1, 2, 3, 4, 5}) == "6,7,0"
    cores([], "0-7\n")          # one processor: it was always 0, 1, 2
    assert server._pick_rx_lcores("x", 2, reserved={0, 1}) == "2,3,4"
    assert dpdk._pick_corelist_on_node(0, 3, set(range(0, 30, 2))) == "30,1,3"


def test_netgen_takes_fewer_cores_before_it_shares_one(lab):        # noqa: F811
    taken = set(range(28))
    assert dpdk._pick_corelist_on_node(0, 9, taken, may_be_fewer=True) == "28,30,29,31"
    assert dpdk._pick_corelist_on_node(0, 5, taken) == "28,30,29,31,0"
    assert len(dpdk.parse_cores(dpdk._pick_corelist_on_node(
        0, 9, set(range(32)), may_be_fewer=True))) == 2


@pytest.mark.parametrize("size, mbps, online, queues", [
    (1500, 10000, "0-31", 1), (64, 10000, "0-31", 2), (64, 100000, "0-63", 16),
    (64, 100000, "0-7", 1), (64, 100000, "0-3", 1)])
def test_line_rate_takes_the_queues_that_it_needs(cores, started_with, lab, size, mbps, online, queues):    # noqa: F811,E501
    """Each queue keeps a core busy: 8 to 16 for a link that one can read."""
    cores(range(int(online[2:]) + 1), online)
    (lab.net / "ngt0" / "speed").write_text(str(mbps))
    asked = started_with({**STREAM, "stream_rate_type": "Line Rate", "frame_size": size})
    assert asked["rx_queues"] == queues
    assert len(dpdk.parse_cores(asked["lcores"])) == queues + 1


def test_one_queue_is_enough_for_scapy(cores, started_with):        # noqa: F811
    cores(range(32), "0-31")
    asked = started_with({**STREAM, "stream_rate_type": "Line Rate", "dpdk_enable": False,
                          "engine": "scapy"})
    assert asked["rx_queues"] == 1


def test_two_that_start_together_get_different_cores(lab):      # noqa: F811
    """Each looked at the free ones before the other had noted its own."""
    def pick(taken):
        time.sleep(0.2)
        return dpdk._pick_corelist_on_node(0, 3, taken)
    got = []
    threads = [threading.Thread(target=lambda n=n: got.append(dpdk.take_cores(n, pick)))
               for n in ("a", "rx b", "c")]
    [thread.start() for thread in threads], [thread.join() for thread in threads]
    assert len(set().union(*(dpdk.parse_cores(names) for names, _shared in got))) == 9
    assert all(shared == set() for _names, shared in got)
    [dpdk.give_back_cores(n) for n in ("a", "rx b", "c")]
    assert dpdk.cores_of_senders() == set()


# ---- the cards ----

@pytest.fixture
def bound(api):     # noqa: F811
    """ens1f0 to ens3f0 belong to DPDK."""
    names = {f"0000:0{n}:00.0": {"name": f"ens{n}f0", "speed_mbps": 10000} for n in (1, 2, 3)}
    for card, note in names.items():
        api.lab.card(note["name"], card, *VFIO)
    api.lab.noted(history=names)

    def ask(path, port, *streams):
        body = {"port": f"TG 0 - Port: {port}", "streams": list(streams)} \
            if path == "restart" else {"streams": {port: list(streams)}}
        return api.ask(f"/api/traffic/{path}", body)
    return ask


def named(name, **more):
    return stream_of(**{"stream_id": name, "name": name, "stream_name": name,
                        "flow_tracking_enabled": False, **more})


def test_a_card_that_dpdk_holds_sends_one_stream(bound, api):       # noqa: F811
    """The second one was "started", and its program ended: resource busy."""
    code, said = bound("start", "ens1f0", named("one"), named("two"))
    assert code == 409 and [s["stream_id"] for s in said["started_streams"]] == ["one"]
    refused, = said["refused_streams"]
    assert refused["error"].startswith("ens1f0 is in use: it sends the stream 'one'.")
    assert bound("start", "ens2f0", named("two"))[0] == 200
    assert bound("restart", "ens1f0", named("one"))[0] == 200, "it has the card itself"


def test_a_card_of_nvidia_sends_several(api):       # noqa: F811
    api.lab.card("ngt0", "0000:01:00.0")
    code, _said = api.ask("/api/traffic/start", {"streams": {"ngt0": [named("one"), named("two")]}})
    assert code == 200
    api.until(lambda _row: len(api.lab.calls()) == 2)


def test_a_card_that_receives_does_nothing_else(bound, api):        # noqa: F811
    receives = dict(flow_tracking_enabled=True, rx_port="ens3f0", rx_engine="dpdk")
    assert bound("start", "ens1f0", named("one", **receives))[0] == 200
    code, said = bound("start", "ens3f0", named("back"))
    assert code == 409 and "ens3f0 is in use: it receives the stream 'one'" in said["error"]
    code, said = bound("start", "ens2f0", named("two", **receives))
    assert code == 409 and said["error"].endswith(
        "Stop that stream first, or do not measure the loss.")
    assert bound("start", "ens2f0", named("two"))[0] == 200


def test_a_receiver_that_has_died_has_no_card(bound, api):      # noqa: F811
    api.receiver(ends_at=100, says="ran out of memory")
    receives = dict(flow_tracking_enabled=True, rx_port="ens3f0", rx_engine="dpdk")
    bound("start", "ens1f0", named("one", **receives))
    handle = manager.registry()._handles["one"]
    handle.proc.wait(10)
    assert bound("start", "ens3f0", named("back"))[0] == 200


@pytest.mark.parametrize("unit", [None, "netgen-rx-one"])
def test_a_receiver_that_was_killed_later_has_no_card(bound, api, monkeypatch, unit):   # noqa: F811
    """After 3 seconds its last count kept it "running", and its card in use."""
    receives = dict(flow_tracking_enabled=True, rx_port="ens3f0", rx_engine="dpdk")
    bound("start", "ens1f0", named("one", **receives))
    handle = manager.registry()._handles["one"]
    until = time.monotonic() + 20
    while not handle.latest() and time.monotonic() < until:
        time.sleep(0.02)
    handle.started_at -= 60
    assert handle.latest() and handle.is_running()
    code, said = bound("start", "ens3f0", named("back"))
    assert code == 409 and "it receives the stream 'one'" in said["refused_streams"][0]["error"]

    handle.proc.kill()
    handle.proc.wait(10)
    if unit:        # systemd knows nothing of it any more, then its output tells
        monkeypatch.setattr(handle, "unit", unit)
        handle._reader.join(10)
    assert not handle.is_running()
    assert bound("start", "ens3f0", named("back"))[0] == 200


def test_a_receiver_that_only_closed_its_output_is_stopped(bound, api):     # noqa: F811
    """It lives and has its card, so Stop must end it."""
    bound("start", "ens1f0", named("one", flow_tracking_enabled=True, rx_port="ens3f0", rx_engine="dpdk"))
    handle = manager.registry()._handles["one"]
    handle.started_at -= 60
    handle._reader = threading.Thread(target=int)       # one that has ended
    handle._reader.start()
    handle._reader.join()
    assert handle.has_ended() and handle.is_running()
    assert bound("start", "ens3f0", named("back"))[0] == 409
    assert manager.registry().stop("one")["status"] == "stopped"
    assert handle.proc.poll() is not None and not handle.is_running()


def test_a_reset_does_not_hit_the_stream_of_another(lab):       # noqa: F811
    device = lab.card("ens1f0", "0000:01:00.0", "vfio-pci", "0x14e4")
    lab.noted(history={"0000:01:00.0": {"name": "ens1f0"}})
    gen.stream_tracker.add_stream({"stream_id": "one", "stream_name": "one", "interface": "ens1f0",
                                   "card": "0000:01:00.0", "stop_event": threading.Event()})
    assert lab.start("ens1f0") is None
    assert "it sends the stream 'one'" in lab.told("ens1f0")
    assert (device / "reset").read_text() == ""


@pytest.mark.parametrize("vendor, works", [
    ("0x15b3", True), ("0x1414", True), ("0x1af4", False), ("0x8086", False), ("0x14e4", False),
    ("0x1022", False)])
def test_only_these_cards_work_while_linux_has_them(lab, vendor, works):        # noqa: F811
    lab.card("eth1", "0000:01:00.0", "some_driver", vendor)
    why = dpdk.why_not_on_port("eth1")
    assert (why is None) is works, why
    assert works or "bind it first with Setup DPDK" in why


def test_the_receiver_needs_a_bound_card_too(started_with, lab):        # noqa: F811
    lab.card("ens5f0", "0000:05:00.0", "ice", "0x8086")
    said = started_with(STREAM, "ens5f0")
    assert said["actual"] == "scapy" and "bind it first with Setup DPDK" in said["reason"]


# ---- values that can't be sent ----

def with_part(part, **fields):
    data = STREAM["protocol_data"]
    return {"protocol_data": {**data, part: {**data.get(part, {}), **fields}}}


WRONG = [
    (with_part("udp", udp_destination_port="70000"), "The UDP destination port '70000' can't be used"),
    (with_part("udp", udp_source_port="-1"), "The UDP source port '-1' can't be used"),
    (with_part("udp", udp_source_port="http"), "The UDP source port 'http'"),
    ({"VLAN": "Tagged", **with_part("vlan", vlan_id="5000")}, "The VLAN ID '5000' can't be used"),
    ({"protocol_selection": {"VLAN": "Tagged"}, **with_part("vlan", vlan_id="x")}, "The VLAN ID 'x'"),
    (with_part("ipv4", ipv4_source="999.1.1.1"), "The source IPv4 address '999.1.1.1' is not valid"),
    (with_part("ipv4", ipv4_destination=""), "The stream has no destination IPv4 address"),
    (with_part("mac", mac_destination_address="zz:00:00:00:00:02"),
     "The destination MAC address 'zz:00:00:00:00:02' is not valid"),
    ({"dpdk_corelist": "40,41"}, "this server has no core 40, 41"),
    ({"dpdk_corelist": "3"}, "Enter two or more cores"),
    ({"dpdk_corelist": "all"}, "The core list 'all' can't be used"),
]


@pytest.mark.parametrize("more, text", WRONG, ids=[text for _more, text in WRONG])
def test_a_wrong_value_is_refused_at_the_start(api, cores, more, text):     # noqa: F811
    """Some were replaced (port 70000 became 4791), others ended the program."""
    cores(range(12), "0-11")
    api.lab.card("ngt0", "0000:01:00.0")
    code, said = api.start(**{**named("s1"), **more})
    assert code == 409 and text in said["error"], said
    assert api.lab.calls() == []


def test_a_frame_that_no_program_can_send_is_refused():
    assert "The frame size 20,000 is too long" in dpdk.wrong_value({**STREAM, "frame_size": 20000})


def test_scapy_ends_the_stream_of_a_port_that_is_gone(api):     # noqa: F811
    """It was Running for ever, with no packet and no reason."""
    code, _said = api.ask("/api/traffic/start", {"streams": {"ngt0": [
        named("s1", dpdk_enable=False, engine="scapy")]}})
    assert code == 200
    row = api.until(lambda row: row["status"] == "Stopped")
    assert "ngt0 is not a port of this server any more" in row["last_error"]


@pytest.mark.parametrize("more", [
    with_part("udp", udp_destination_port="", udp_source_port="0"),
    {"VLAN": "Untagged", **with_part("vlan", vlan_id="5000")},
    {"VLAN": "Tagged", **with_part("vlan", vlan_id="0")},
    with_part("mac", mac_source_address="2:0:0:0:0:1"), {"frame_size": 16004},
    {"dpdk_corelist": " 2-4, 7 "}, {"dpdk_corelist": None}])
def test_what_has_worked_still_does(cores, more):
    cores(range(12), "0-11")
    assert dpdk.wrong_value({**STREAM, **more}) is None


@pytest.mark.parametrize("more, size", [
    ({"frame_size": 64}, "60"), ({"frame_size": 1518}, "1514"), ({"frame_size": 60}, "60"),
    ({"frame_size": 64, "enable_timestamps": True}, "60"),
    ({"frame_size": 64, "protocol_selection": {"enable_timestamps": True, "VLAN": "Tagged"},
      **with_part("vlan", vlan_id="7")}, "62")])
def test_the_card_adds_the_last_four_bytes(lab, more, size):        # noqa: F811
    """Each frame was 4 bytes longer than with Scapy, and the link got more
    than the rate that was asked for."""
    lab.card("ens1f0", "0000:01:00.0")
    assert option(lab.start("ens1f0", **more), "--size") == size


# ---- what the user is told ----

def stats(*counts, more=""):
    return "\n".join(f"STAT stream=s1 tx={n} drop=0 frame=128 pps_target=1000 tx_cores=1{more}"
                     for n in counts)


def told_after(lab, says, **more):      # noqa: F811
    """What the statistics show after these lines."""
    lab.program(says + "\nall was said")
    lab.start("ens1f0", wait=False, **more)
    until = time.monotonic() + 10
    while gen.stream_tracker.get_tx_count_by_id("ens1f0", "s1") < int(
            says.rsplit("tx=", 1)[1].split()[0]) and time.monotonic() < until:
        time.sleep(0.02)
    time.sleep(0.2)
    told = lab.told("ens1f0")
    lab.end()
    return told


def test_a_card_that_takes_no_more_packets_is_named(lab):       # noqa: F811
    """The stream was Running with the rate of before, and no reason."""
    lab.card("ens1f0", "0000:01:00.0")
    told = told_after(lab, stats(1000, 2000, 2000, 2000, 2000, more=" due=5000"))
    assert told.startswith("The card of ens1f0 takes no more packets: 3,000 are missing.")
    assert told_after(lab, stats(1000, 2000, 2000, 2000, 2000)).startswith(
        "The card of ens1f0 takes no more packets. ")
    assert told_after(lab, stats(1000, 2000, 2000, 2000, 2000, 3000)) is None
    assert told_after(lab, stats(1000, 2000, 2000, 3000)) is None
    assert "has no link" in told_after(
        lab, stats(1000, 1000, 1000, 1000) + "\n" + stats(1000, more=" due=9 link=down"))


def test_a_shared_core_is_named_when_the_rate_is_too_low(lab):      # noqa: F811
    lab.card("ens1f0", "0000:01:00.0")
    lab.card("ens2f0", "0000:02:00.0")
    lab.start("ens2f0", wait=False, stream_id="s2", dpdk_corelist="2,3")
    ends_other = lab.end
    slow, fast = stats(*range(500, 4000, 500)), stats(*range(1000, 8000, 1000))
    assert "cores (3) with another DPDK stream" in told_after(lab, slow, dpdk_corelist="3,4")
    assert told_after(lab, fast, dpdk_corelist="3,4") is None
    assert told_after(lab, slow, dpdk_corelist="4,5") is None
    ends_other()


def test_a_busy_card_is_not_sent_to_the_setup(lab):     # noqa: F811
    """It is set up. Another program has it."""
    lab.card("ens1f0", "0000:01:00.0")
    lab.program("EAL: Cannot open /dev/vfio/14: Device or resource busy\n"
                "EAL: Bus (pci) probe failed.\nNo DPDK ports.", rc=1)
    lab.start("ens1f0")
    assert lab.told("ens1f0").endswith("Another program uses this card.")


def test_both_programs_leave_no_huge_pages_behind(lab):     # noqa: F811
    lab.card("ens1f0", "0000:01:00.0")
    args = lab.start("ens1f0")
    assert "--huge-unlink" in args[:args.index("--")]


@pytest.mark.parametrize("rc, text", [
    (-signal.SIGILL, "It was built for another processor, or the card is only emulated"),
    (-signal.SIGSEGV, "SIGSEGV ended it.")])
def test_a_crash_has_a_name(rc, text):
    assert text in dpdk.why_it_ended("tx_worker", [], rc)
    assert text not in dpdk.why_it_ended("tx_worker", [], 1)


def test_a_rate_ends_when_nothing_comes_any_more(tmp_path, monkeypatch):
    """It stood still for as long as the stream was Running."""
    db = StreamDatabase(str(tmp_path / "s.db"))
    db.register_stream("s1", "one", "ngt0")

    def look(tx, rx, later=2.0):
        """The server looks every 2 seconds."""
        now[0] += later
        with sqlite3.connect(db.db_path) as conn:
            conn.execute("UPDATE streams SET last_update = "
                         "strftime('%Y-%m-%d %H:%M:%f', 'now', '-2 seconds') || '+00:00'")
        db.update_stream_statistics("s1", tx, rx)
        row = db.get_stream_by_id("s1")
        return round(row["tx_rate"], -1), round(row["rx_rate"], -1)
    now = [100.0]
    monkeypatch.setattr("utils.stream_database.time", types.SimpleNamespace(
        monotonic=lambda: now[0]), raising=False)
    sending = look(2000, 1000)
    assert sending[0] >= 700 and sending[1] >= 300
    assert look(4000, 1000)[1] > 0, "a slow stream may have none in one look"
    assert look(6000, 1000)[1] == 0
    assert look(6000, 2000)[0] > 0
    tx, rx = look(6000, 4000)
    assert tx == 0 and rx > 0


def test_the_first_answer_after_the_end_has_the_last_count(api, monkeypatch):       # noqa: F811
    """The rows are read before the list of what runs. A stream that ended
    between the two had the count of up to 2 seconds before."""
    api.lab.card("ngt0", "0000:01:00.0")
    assert api.start(rx_pci_bdf="0000:02:00.0")[0] == 200
    api.until(lambda row: row["status"] == "Running" and row["rx_count"])
    server.stream_db.update_stream_statistics("s1", 500, 0)
    active = server.stream_tracker.active_keys

    def ends_now():
        monkeypatch.setattr(server.stream_tracker, "active_keys", active)
        server.stream_tracker.update_tx_by_id("ngt0", "s1", count=1234)
        api.stop()
        return active()
    monkeypatch.setattr(server.stream_tracker, "active_keys", ends_now)
    row = api.row()
    assert (row["status"], row["tx_count"], row["rx_engine"]) == ("Stopped", 1234, "dpdk")


def test_a_restart_of_netgen_is_named(api, tmp_path, monkeypatch):      # noqa: F811
    server.stream_db.register_stream("old", "old", "ngt0")
    server.stream_db.update_stream_statistics("old", 2000, 1834)
    for name in ("txw_gone", "rxw_gone", "txw_runs", "other"):
        (tmp_path / "run" / name).mkdir()

    def workers():
        (tmp_path / "run" / "rxw_starts_now").mkdir()
        return [types.SimpleNamespace(file_prefix="txw_runs")]
    monkeypatch.setattr(dpdk_orphans, "find_dpdk_workers", workers)
    server._end_what_ran_before()
    row = api.row()
    assert row["status"] == "Stopped" and "netgen was restarted" in row["last_error"]
    assert sorted(os.listdir(tmp_path / "run")) == ["other", "rxw_starts_now", "txw_runs"]


def test_old_programs_are_named(api, tmp_path, monkeypatch):        # noqa: F811
    """An upgrade of netgen leaves them, and with them their faults."""
    api.lab.card("ngt0", "0000:01:00.0")
    rx_worker = tmp_path / "rx_worker"
    assert dpdk.old_programs() == ["tx_worker", "rx_worker"]
    entry, = api.start(flow_tracking_enabled=False)[1]["started_streams"]
    assert entry["dpdk_old_programs"] == ["tx_worker", "rx_worker"]
    api.stop()
    for path, text in ((api.lab.binary, " due="), (rx_worker, "] link=up")):
        with open(path, "a") as f:
            f.write(f"# {text}\n")
    assert dpdk.old_programs() == []
    assert "dpdk_old_programs" not in api.start(flow_tracking_enabled=False)[1]["started_streams"][0]
    monkeypatch.setattr(dpdk_rx_worker, "_resolve_rx_worker_bin", lambda *a: None)
    assert dpdk.old_programs() == [], "a program that is not there is told elsewhere"


def test_the_texts_are_in_the_real_programs():
    """old_programs() and the options look for them there."""
    folder = os.path.join(os.path.dirname(server.__file__), "resources", "dpdk")
    for name, texts in (("tx_worker", [dpdk._NEW_IN_TX_WORKER]),
                        ("rx_worker", ["frame-size", dpdk._NEW_IN_RX_WORKER])):
        with open(os.path.join(folder, name, f"{name}.c")) as f:
            source = f.read()
        assert all(text in source for text in texts), name


def test_the_admin_console_says_that_the_programs_are_old():
    from utils import admin_status
    health = {"dpdk": {"installed": True, "version": "24.11", "target_version": "24.11"}}
    before = list(admin_status._dpdk_problems(health))
    health["dpdk"]["old_programs"] = ["tx_worker"]
    (kind, text), = [p for p in admin_status._dpdk_problems(health) if p not in before]
    assert kind == "warn" and text.endswith("Rebuild DPDK.")


def test_the_query_tool_lists_a_stream_without_a_rate(monkeypatch, capsys):
    """It ended with a TypeError."""
    import query_device_database as query
    monkeypatch.setattr(query, "get_stream_stats", lambda *a: [
        {"stream_id": "s1", "stream_name": "one", "tx_rate": 12.5, "rx_rate": None}])
    query.show_stream_stats()
    said = capsys.readouterr().out
    assert "TX Rate: 12.50 pps" in said and "RX Rate: -" in said
