"""A stream that DPDK sends: with which card, rate, cores and frame tx_worker is
started, when it is not started at all, and what the user is told then. The
cards are a made-up /sys, tx_worker is a script that notes how it was called."""
import json
import os
import subprocess
import sys
import threading
import time
import types

import pytest

import multithreaded_traffic_gen as gen
from utils import dpdk_bind_safety, dpdk_rx_manager, dpdk_tx_worker as dpdk, systemd_scope

STREAM = {
    "stream_id": "s1", "name": "s1", "dpdk_enable": True, "frame_size": 128,
    "L3": "IPv4", "L4": "UDP", "VLAN": "Untagged",
    "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": "1000",
    "protocol_data": {
        "mac": {"mac_source_address": "02:00:00:00:00:01",
                "mac_destination_address": "02:00:00:00:00:02"},
        "ipv4": {"ipv4_source": "10.0.0.1", "ipv4_destination": "10.0.0.2"},
        "udp": {"udp_source_port": "1234", "udp_destination_port": "4791"}}}

# {says}: what it writes, {rc}: how it ends, or None to go on until Stop
PROGRAM = """#!{python}
import json, os, signal, sys, time
open({log!r}, "a").write(json.dumps(sys.argv[1:]) + chr(10))
run_dir = os.path.join({run_dir!r}, sys.argv[sys.argv.index("--file-prefix") + 1])
os.makedirs(run_dir); open(os.path.join(run_dir, "config"), "w").close()
stop = []
signal.signal(signal.SIGINT, lambda *a: stop.append(1))
print({says!r}, flush=True)
rc = {rc}
while rc is None and not stop:
    time.sleep(0.02)
sys.exit(rc or 0)
"""


class Lab:
    def __init__(self, tmp):
        self.tmp, self.ends = tmp, []
        self.net, self.pci = tmp / "net", tmp / "pci"
        for folder in (self.net, self.pci, tmp / "drivers", tmp / "run"):
            folder.mkdir()
        self.binary, self.log = tmp / "tx_worker", tmp / "log"
        self.program()

    def card(self, name, bdf, driver="mlx5_core", vendor="0x15b3", speed="100000"):
        """A card as Linux shows it; without its name when DPDK has it."""
        device = self.pci / bdf
        device.mkdir()
        (device / "vendor").write_text(vendor + "\n")
        (device / "class").write_text("0x020000\n")
        (device / "numa_node").write_text("0\n")
        (device / "reset").write_text("")
        (self.tmp / "drivers" / driver).mkdir(exist_ok=True)
        (device / "driver").symlink_to(self.tmp / "drivers" / driver)
        if driver not in dpdk_bind_safety.DPDK_DRIVERS:
            self.port(name, speed)
            (self.net / name / "device").symlink_to(device)
            (device / "net" / name).mkdir(parents=True)
        return device

    def port(self, name, speed="100000"):
        """A port of Linux that is no card, like a VLAN or a bond."""
        (self.net / name).mkdir()
        (self.net / name / "speed").write_text(speed + "\n")

    def noted(self, history=None, binds=None):
        """What the server has noted about the cards that it gave to DPDK."""
        for path, what in ((dpdk.BIND_HISTORIES[0], history),
                           (dpdk.BIND_REGISTRY, binds and {"version": 1, "binds": binds})):
            if what:
                with open(path, "w") as f:
                    json.dump(what, f)

    def program(self, says="tx_worker started", rc=None, more=""):
        self.binary.write_text(PROGRAM.format(
            python=sys.executable, log=str(self.log), says=says, rc=rc,
            run_dir=str(self.tmp / "run")) + more)
        self.binary.chmod(0o755)
        self.ends_itself = rc is not None

    def start(self, port, wait=True, **more):
        """The options that tx_worker was started with, or None."""
        stream = {**STREAM, **more}
        stop = threading.Event()
        gen.stream_tracker.add_stream({"stream_id": stream["stream_id"], "interface": port,
                                       "stop_event": stop})
        said = {}
        thread = threading.Thread(target=lambda: said.update(
            rc=dpdk.run_stream(stream, port, stop, gen.stream_tracker)))
        before = len(self.calls())
        thread.start()
        until = time.monotonic() + 30
        while thread.is_alive() and len(self.calls()) == before:
            assert time.monotonic() < until
            time.sleep(0.02)
        self.end = lambda: (stop.set(), thread.join(30))
        self.ends.append(self.end)
        if wait:
            thread.join(30) if self.ends_itself else self.end()
            self.rc = said["rc"]
        return self.calls()[-1] if len(self.calls()) > before else None

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] \
            if self.log.exists() else []

    def told(self, port, stream_id="s1"):
        return gen.stream_tracker.find_stream_by_id(port, stream_id).get("last_error")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    monkeypatch.setattr(dpdk_bind_safety, "SYS_NET", str(lab.net))
    monkeypatch.setattr(dpdk_bind_safety, "SYS_PCI", str(lab.pci))
    monkeypatch.setattr(dpdk, "BIND_HISTORIES", (str(tmp_path / "history.json"),))
    monkeypatch.setattr(dpdk, "BIND_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.setattr(dpdk, "DPDK_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(gen, "stream_tracker", gen.StreamTracker())
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "CPU NODE\n" + "".join(
        f"{cpu} {cpu % 2}\n" for cpu in range(32)))
    monkeypatch.setattr(systemd_scope, "build_systemd_run_prefix", lambda **kw: [])
    monkeypatch.setenv("TX_WORKER_BIN", str(lab.binary))
    dpdk_rx_manager.reset_registry_for_tests()
    dpdk._sender_cores.clear()
    yield lab
    for end in lab.ends:
        end()


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


# ---- the card ----

def test_a_card_that_the_client_has_bound_is_the_one_that_sends(lab):
    """The bind of the client is noted in the registry only. Without its address
    tx_worker took the first card that it found."""
    lab.card("ens1f0", "0000:01:00.0", "vfio-pci", "0x8086")
    lab.card("ens3f0", "0000:5e:00.0", "vfio-pci", "0x8086")
    lab.noted(binds=[{"pci": "0000:01:00.0", "iface_name": "ens1f0"},
                     {"pci": "0000:5e:00.0", "iface_name": "ens3f0"}])
    for rate in ("Line Rate", "Packets Per Second (PPS)"):
        assert option(lab.start("ens3f0", stream_rate_type=rate), "-a") == "0000:5e:00.0"


def test_of_two_cards_with_this_name_the_one_that_dpdk_has_sends(lab):
    """A note stays when a card gets another name or place."""
    lab.card("ens9f0", "0000:01:00.0", "ice", "0x8086")
    lab.card("ens3f0", "0000:5e:00.0", "vfio-pci", "0x8086")
    lab.noted(history={"0000:01:00.0": {"name": "ens3f0"}, "0000:5e:00.0": {"name": "ens3f0"}})
    assert option(lab.start("ens3f0"), "-a") == "0000:5e:00.0"


@pytest.mark.parametrize("rate", ["Line Rate", "Packets Per Second (PPS)"])
def test_without_a_card_nothing_is_started(lab, rate):
    lab.card("ens1f0", "0000:01:00.0")      # tx_worker would take this one
    lab.port("bond0")
    assert lab.start("bond0", stream_rate_type=rate) is None and lab.rc
    assert lab.told("bond0") == "DPDK can't use bond0: it isn't a network card of its own"
    assert lab.start("ens9f9", stream_rate_type=rate) is None and lab.rc
    assert "doesn't know which card ens9f9 is" in lab.told("ens9f9")


def test_the_card_of_linux_is_not_reset(lab):
    """The link, the addresses and the BGP sessions of the port went down."""
    device = lab.card("ens2f0", "0000:01:00.0", "bnxt_en", "0x14e4")
    assert lab.start("ens2f0") is None
    dpdk._reset_card("0000:01:00.0")
    assert (device / "reset").read_text() == ""
    assert lab.told("ens2f0") == "DPDK can't use ens2f0 yet: bind it first with Setup DPDK"


def test_a_broadcom_card_that_dpdk_has_is_reset_before_the_start(lab):
    device = lab.card("ens2f0", "0000:01:00.0", "vfio-pci", "0x14e4")
    lab.noted(history={"0000:01:00.0": {"name": "ens2f0"}})
    assert lab.start("ens2f0")
    assert (device / "reset").read_text() == "1"


# ---- the rate ----

@pytest.mark.parametrize("pps, cores, uses", [
    ("1", 4, None), ("3", 8, "3"), ("8", 8, "8"), ("1000", 4, "4")])
def test_never_more_cores_than_packets_per_second(lab, pps, cores, uses):
    """A core that gets 0 of the rate sends as fast as it can."""
    lab.card("ens1f0", "0000:01:00.0")
    args = lab.start("ens1f0", stream_pps_rate=pps, dpdk_tx_cores=cores)
    assert (option(args, "--pps"), option(args, "--tx-cores")) == (pps, uses)
    assert len(option(args, "-l").split(",")) == int(uses or 1) + 1


def rate(kind, **fields):
    return dpdk._resolve_target_pps(
        {"frame_size": 105, "stream_rate_type": kind, **fields}, "ens1f0", 105)


@pytest.mark.parametrize("kind, field, value, pps", [
    ("Packets Per Second (PPS)", "stream_pps_rate", "0.5", 1),
    ("Packets Per Second (PPS)", "stream_pps_rate", 2500, 2500),
    ("Bit Rate", "stream_bit_rate", "1.9", 1900),
    ("Bit Rate", "stream_bit_rate", "0.5", 500),
    ("Bit Rate", "stream_bit_rate", "0.0001", 1),
    ("Load (%)", "stream_load_percentage", "0.5", 500000),
    ("Line Rate", "stream_pps_rate", "", 0)])
def test_only_line_rate_is_without_a_limit(lab, kind, field, value, pps):
    lab.card("ens1f0", "0000:01:00.0")
    assert rate(kind, **{field: value}) == pps


@pytest.mark.parametrize("kind, field, value", [
    ("Packets Per Second (PPS)", "stream_pps_rate", ""),
    ("Packets Per Second (PPS)", "stream_pps_rate", "1,000"),
    ("Packets Per Second (PPS)", "stream_pps_rate", "0"),
    ("Bit Rate", "stream_bit_rate", None), ("Bit Rate", "stream_bit_rate", "-3"),
    ("Load (%)", "stream_load_percentage", "nan"), ("Gbps", "stream_bit_rate", "5")])
def test_a_rate_that_cannot_be_used_is_no_flood(lab, kind, field, value):
    lab.card("ens1f0", "0000:01:00.0")
    fields = {"stream_rate_type": kind, "stream_pps_rate": None, field: value}
    with pytest.raises(ValueError) as said:
        rate(kind, **{field: value})
    assert str(value or kind.split(" (")[0].replace("Packets Per Second", "PPS")) in str(said.value) \
        or kind in str(said.value)
    assert lab.start("ens1f0", **fields) is None
    assert lab.told("ens1f0") == str(said.value)


def test_load_goes_by_the_speed_that_the_card_had(lab):
    """Linux can't say it any more: 100 % was one million packets per second."""
    lab.card("ens1f0", "0000:01:00.0", "ice", "0x8086")
    lab.card("ens3f0", "0000:5e:00.0", "vfio-pci", "0x8086")
    lab.noted(history={"0000:5e:00.0": {"name": "ens3f0", "speed_mbps": 100000}})
    load = {"stream_rate_type": "Load (%)", "stream_load_percentage": "50"}
    with_linux = dpdk._resolve_target_pps({**STREAM, **load}, "ens1f0", 128)
    assert with_linux > 40_000_000
    assert option(lab.start("ens3f0", **load), "--pps") == str(with_linux)
    assert dpdk.resolve_actual_tx_cores({**STREAM, "stream_rate_type": "Line Rate"},
                                        "ens3f0") == (16, True)
    lab.noted(history={"0000:5e:00.0": {"name": "ens3f0"}})
    assert lab.start("ens3f0", **load) is None
    assert "doesn't know the speed" in lab.told("ens3f0")


# ---- the cores ----

def test_two_streams_have_their_own_cores(lab):
    lab.card("ens1f0", "0000:01:00.0")
    lab.card("ens2f0", "0000:02:00.0")
    receiver = types.SimpleNamespace(cmd=["rx_worker", "-l", "0,2-3"])
    dpdk_rx_manager.registry()._handles["other"] = receiver

    def cores(port, **more):
        return dpdk.parse_cores(option(lab.start(port, wait=False, **more), "-l"))
    first = cores("ens1f0", dpdk_tx_cores=4)
    ends_first = lab.end
    second = cores("ens2f0", stream_id="s2", dpdk_tx_cores=2)
    ends_second = lab.end
    assert (len(first), len(second)) == (5, 3)
    assert not first & second and not (first | second) & {0, 2, 3}
    assert dpdk.cores_of_senders() == first | second
    ends_first(), ends_second()
    assert dpdk.cores_of_senders() == set()
    assert cores("ens1f0", stream_id="s3", dpdk_tx_cores=4) == first    # free again
    lab.end()


def test_the_cores_that_the_user_names_are_used(lab):
    lab.card("ens1f0", "0000:01:00.0")
    assert option(lab.start("ens1f0", dpdk_corelist="5-7"), "-l") == "5-7"


# ---- how it ends ----

def test_the_user_is_told_why_the_sender_ended(lab):
    lab.card("ens1f0", "0000:01:00.0")
    lab.program("EAL: Detected CPU lcores: 16\nEAL: Error - exiting with code: 1\n"
                "  Cause: mbuf_pool", rc=1)
    lab.start("ens1f0")
    assert lab.rc == 1
    assert lab.told("ens1f0") == \
        "tx_worker ended: mbuf_pool. There are not enough free hugepages."


def test_a_port_without_a_link_is_named_until_it_has_one(lab):
    lab.card("ens1f0", "0000:01:00.0")
    lab.program("STAT stream=s1 tx=0 drop=0 frame=128 link=down")
    lab.start("ens1f0", wait=False)
    until = time.monotonic() + 30
    while not lab.told("ens1f0") and time.monotonic() < until:
        time.sleep(0.02)
    assert "ens1f0 has no link" in lab.told("ens1f0")
    lab.end()
    lab.program("STAT stream=s1 tx=0 drop=0 frame=128 link=down\n"
                "STAT stream=s1 tx=9 drop=0 frame=128")
    lab.start("ens1f0", stream_id="s2")
    assert gen.stream_tracker.find_stream_by_id("ens1f0", "s2")["last_error"] is None


def test_the_folder_of_dpdk_goes_with_the_program(lab):
    lab.card("ens1f0", "0000:01:00.0")
    args = lab.start("ens1f0", wait=False)
    prefix = option(args, "--file-prefix")
    until = time.monotonic() + 30
    while not (lab.tmp / "run" / prefix / "config").exists():
        assert time.monotonic() < until
        time.sleep(0.02)
    (lab.tmp / "run" / "of_somebody_else").mkdir()
    lab.end()
    assert os.listdir(lab.tmp / "run") == ["of_somebody_else"]


# ---- what DPDK can't send, and what it leaves out ----

def test_long_frames_need_a_program_that_can_send_them(lab):
    lab.card("ens1f0", "0000:01:00.0")
    long = {**STREAM, "frame_size": 9000}
    engine, why = dpdk.resolve_engine(long, "ens1f0")
    assert engine == "scapy" and "above 2,048 bytes; this stream has 9,000" in why
    assert dpdk.resolve_engine({**long, "frame_size": 2048}, "ens1f0") == ("dpdk", None)
    # The window asks for the program of the server.
    assert dpdk.dpdk_compatibility_check(long, long_frames=True) is None
    lab.program(more="# calls rte_eth_dev_set_mtu")
    assert dpdk.resolve_engine(long, "ens1f0") == ("dpdk", None)
    assert option(lab.start("ens1f0", frame_size=9000), "--size") == "9000"
    assert dpdk.dpdk_compatibility_check(long, long_frames=False)


def window_stream(**parts):
    """A stream as Add Stream saves it: with the fields of all protocols."""
    data = {**STREAM["protocol_data"],
            "ipv4": {**STREAM["protocol_data"]["ipv4"], "ipv4_ttl": "64",
                     "ipv4_source_mode": "Fixed", "ipv4_destination_mode": "Fixed",
                     "tos_dscp_mode": "TOS", "ipv4_tos": "Routine", "ipv4_ecn": "Not-ECT",
                     "ipv4_df": False, "ipv4_mf": False, "ipv4_identification": "0000",
                     "ipv4_fragment_offset": "0"},
            "vlan": {"vlan_id": "1", "vlan_priority": "0", "vlan_cfi_dei": "0",
                     "vlan_tpid": "81 00"},
            "mpls": {"mpls_label": "16", "mpls_ttl": "64"},
            "payload_data": {"payload_data": ""}}
    data = {name: {**data.get(name, {}), **parts.pop(name, {})} for name in data}
    return {**STREAM, "L2": "Ethernet II", "frame_type": "Fixed", "protocol_data": data, **parts}


@pytest.mark.parametrize("change, left_out", [
    ({}, []),
    ({"frame_type": "IMIX"}, ["IMIX frame sizes (each frame has 128 bytes)"]),
    ({"frame_type": "Random"}, ["Random frame sizes (each frame has 128 bytes)"]),
    ({"ipv4": {"ipv4_ttl": "5"}}, ["TTL"]),
    ({"ipv4": {"tos_dscp_mode": "DSCP", "ipv4_dscp": "ef"}}, ["DSCP/ToS"]),
    ({"ipv4": {"tos_dscp_mode": "DSCP", "ipv4_dscp": "cs0"}}, []),
    ({"ipv4": {"ipv4_df": True}}, ["Don't Fragment"]),
    ({"VLAN": "Tagged", "vlan": {"vlan_priority": "5"}}, ["VLAN priority"]),
    ({"vlan": {"vlan_priority": "5"}}, []),
    ({"VLAN": "Tagged", "vlan": {"vlan_increment": True, "vlan_increment_count": "4"}},
     ["VLAN increment"]),
    ({"mac": {"mac_source_mode": "Increment"}}, ["MAC address increment"]),
    ({"ipv4": {"ipv4_source_mode": "Increment", "ipv4_source_increment_count": "9",
               "ipv4_source_increment_step": "2"}}, ["IP address step (it is 1)"]),
    ({"ipv4": {"ipv4_source_mode": "Increment", "ipv4_source_increment_count": "9",
               "ipv4_source_increment_step": "1"}}, []),
    ({"payload_data": {"payload_data": "abcd"}}, ["payload"]),
])
def test_what_dpdk_leaves_out(change, left_out):
    stream = window_stream(**change)
    assert dpdk.dpdk_compatibility_check(stream) is None, "it is sent all the same"
    assert dpdk.dpdk_leaves_out(stream) == left_out
