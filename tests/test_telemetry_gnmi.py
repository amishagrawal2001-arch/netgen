"""What the collector asks a switch for, and the names that its values get.

The script that gives the names runs inside Telegraf in Starlark, which is
close enough to Python to run it here.
"""
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import telemetry_gnmi as gnmi  # noqa: E402

SWITCH = {"id": "s1", "name": "switch-a", "address": "192.0.2.1", "port": 32767, "user": "reader",
          "password": "x", "encryption": "none", "every": 10}


class Metric:
    def __init__(self, name):
        self.name, self.tags, self.fields, self.time = name, {}, {}, 0


@pytest.fixture
def named():
    """named("port", {tags}, {fields}) → {value name{labels}: value}"""
    kinds = {int: "int", float: "float", bool: "bool", str: "string"}
    clock = [1000]
    world = {"load": lambda *a: None, "Metric": Metric, "state": {},
             "type": lambda v: kinds.get(type(v), "other"),
             "time": SimpleNamespace(now=lambda: SimpleNamespace(unix=clock[0]))}
    exec(gnmi.NORMALIZE, world)

    def run(kind, tags, fields):
        metric = Metric(kind)
        metric.tags, metric.fields = {"switch": "switch-a", **tags}, fields
        out = world["apply"](metric)
        found = {}
        for one in out if isinstance(out, list) else [out]:
            labels = ",".join(f"{k}={v}" for k, v in sorted(one.tags.items()) if k != "switch")
            for key, value in one.fields.items():
                found[f"{one.name}_{key}{{{labels}}}"] = value
        found.pop("switch_seen_time_seconds{}", None)
        return found
    run.world = world
    return run


def test_the_counters_of_a_port(named):
    assert named("port", {"name": "p1"}, {
        "in_pkts": 5, "out_octets": "700", "in_errors": 0, "carrier_transitions": 3,
        "last_clear": "2026"}) == {
        "switch_port_in_packets_total{port=p1}": 5, "switch_port_out_bytes_total{port=p1}": 700,
        "switch_port_in_errors_total{port=p1}": 0}
    assert named("port", {"name": "p1"}, {"oper_status": "openconfig-interfaces:UP"}) == {
        "switch_port_up{port=p1}": 1}
    assert named("port", {"name": "p1"}, {"oper_status": "DOWN"}) == {"switch_port_up{port=p1}": 0}


def test_packets_that_come_in_three_kinds_only(named):
    assert named("port", {"name": "p1"}, {"in_unicast_pkts": 5, "in_multicast_pkts": 2}) == {
        "switch_port_in_packets_total{port=p1}": 7}
    assert named("port", {"name": "p1"}, {"in_broadcast_pkts": 1}) == {
        "switch_port_in_packets_total{port=p1}": 8}
    # A switch that has the sum as well: the parts would be another number.
    named("port", {"name": "p2"}, {"in_pkts": 10})
    assert named("port", {"name": "p2"}, {"in_unicast_pkts": 9}) == {}


@pytest.mark.parametrize("tags", [
    {"interface_id": "p1", "name": "3"}, {"interface_id": "p1", "queue_number": "3"}])
def test_the_drops_of_a_queue(named, tags):
    name = "switch_queue_dropped_packets_total{port=p1,queue=3}"
    assert named("queue", tags, {"dropped_pkts": 9, "tail_drop_pkts": 4})[name] == 9
    # Only by their cause, in two messages
    assert named("queue", {**tags, "interface_id": "p9"}, {"tail_drop_pkts": 4}) == {
        name.replace("p1", "p9"): 4}
    assert named("queue", {**tags, "interface_id": "p9"}, {"red_drop_pkts": 3}) == {
        name.replace("p1", "p9"): 7}


def test_neighbours_that_come_in_parts(named):
    tags = {"name": "p1", "id": "7"}
    assert named("neighbor", tags, {"port_id": "531"}) == {}
    assert named("neighbor", tags, {"system_name": "switch-b"}) == {
        "switch_neighbor_info{neighbor=switch-b,neighbor_port=531,port=p1}": 1}
    assert named("neighbor", tags, {"management_address": "192.0.2.7",
                                    "system_description": "Maker\n1.0"}) == {
        "switch_neighbor_info{neighbor=switch-b,neighbor_about=Maker,"
        "neighbor_address=192.0.2.7,neighbor_port=531,port=p1}": 1}


@pytest.mark.parametrize("path, tags, value, said", [
    ("/x/protocol/bgp/neighbors", {"neighbor_address": "192.0.2.9"}, "ESTABLISHED",
     "switch_session_up{neighbor=192.0.2.9,protocol=BGP}"),
    ("/x/protocol/isis/interfaces", {"system_id": "0001", "level_number": "2"}, "ns:UP",
     "switch_session_up{level=2,neighbor=0001,protocol=IS-IS}"),
    ("/x/protocol/ospfv2/areas", {"router_id": "1.1.1.1"}, "FULL",
     "switch_session_up{neighbor=1.1.1.1,protocol=OSPF}"),
])
def test_sessions(named, path, tags, value, said):
    key = "session_state" if "bgp" in path else "adjacency_state"
    assert named("session", {"path": path, **tags}, {key: value}) == {said: 1}
    assert named("session", {"path": path, **tags}, {key: "IDLE"}) == {said: 0}


def test_the_rest(named):
    assert named("optic", {"name": "p1", "index": "0"}, {"input_power/instant": -2.5}) == {
        "switch_optic_in_power_dbm{channel=0,component=p1}": -2.5}
    assert named("pfc", {"interface_id": "p1", "index": "3"}, {"in_pfc_frames": 4}) == {
        "switch_pfc_in_frames_total{port=p1,priority=3}": 4}
    assert named("cpu", {"index": "0"}, {"total/instant": 12}) == {"switch_cpu_percent{cpu=0}": 12}
    assert named("memory", {}, {"used": 5, "free": 6}) == {
        "switch_memory_used_bytes{}": 5, "switch_memory_free_bytes{}": 6}
    assert named("memory", {"component": "optic"}, {"used": 0, "free": 0}) == {}     # it has none
    assert named("memory", {}, {"used": 0, "free": 6})["switch_memory_used_bytes{}"] == 0
    assert named("host", {}, {"hostname": "sw-1"}) == {"switch_host_info{hostname=sw-1}": 1}
    assert named("other", {}, {"x": 1}) == {"other_x{}": 1}       # not ours


def test_a_path_of_the_user_also_fills_the_usual_values(named):
    """Telegraf gives a value to the longest path only."""
    found = named("own", {"name": "p1", "path": "/interfaces/interface/state/counters/in-pkts"},
                  {"in_pkts": 5})
    assert found == {"switch_own_in_pkts{name=p1}": 5, "switch_port_in_packets_total{port=p1}": 5}


# ─── settings for Telegraf ───────────────────────────────────────────────────

def test_the_settings_can_be_read_whatever_the_password_is():
    password = 'a"b\\c$HOME ${X} é\t}'
    switch = {**SWITCH, "password": password, "encryption": "tls-unchecked",
              "address": "2001:db8::1"}
    text = gnmi.input_for(switch, gnmi.paths_for(["ports"], ["native:/a[b=c]/d"]))
    assert "$" not in text          # Telegraf would look for a variable
    (said,) = tomllib.loads(text + gnmi.normalizer())["inputs"]["gnmi"]
    assert said["password"] == password and said["addresses"] == ["[2001:db8::1]:32767"]
    assert said["tls_enable"] and said["insecure_skip_verify"]
    own = said["subscription"][-1]
    assert (own["name"], own["origin"], own["path"]) == ("own", "native", "/a[b=c]/d")
    assert {s["sample_interval"] for s in said["subscription"]} == {"10s"}


def test_every_kind_has_paths_and_a_name():
    assert set(gnmi.PATHS) - {""} == set(gnmi.KIND_NAMES)
    assert set(gnmi.DEFAULT_KINDS) <= set(gnmi.KIND_NAMES)
    everything = gnmi.paths_for(gnmi.KIND_NAMES)
    assert len(everything) == len(set(everything))
    kinds = tomllib.loads(gnmi.normalizer())["processors"]["starlark"][0]["namepass"]
    assert {what for what, _path in everything} | {"own", "", "*/*"} == set(kinds)


@pytest.mark.parametrize("name, before", [
    ("", "interfaces/interface/state/"),        # so it comes from Telegraf 1.41
    ("interfaces/interface/state", ""), ("/interfaces/interface/state", "")])
def test_what_a_switch_sends_under_a_shorter_path(named, name, before):
    """A real one answers so to .../state/counters. It has no name then."""
    assert named(name, {"name": "p1", "path": "/interfaces/interface/state"}, {
        before + "high_speed": 400000, before + "init_time": 0}) == {
        "switch_port_speed_bits_per_second{port=p1}": 400000000000}
    assert named("a/b", {"path": "/a/b"}, {"c": 5}) == {"switch_own_c{}": 5}, "never lost"
    assert named("", {"path": "/a/b"}, {"a/b/c": 5}) == {"switch_own_a_b_c{}": 5}


BGP = ("session", gnmi.PATHS["sessions"][0][1])
PORTS = gnmi.PATHS["ports"][0]


@pytest.mark.parametrize("missing, paths, text", [
    ([], [PORTS, BGP], ""),
    (["queues"], [PORTS, BGP], "The switch doesn't have: Queues, PFC and ECN."),
    (["queues", "sessions"], [PORTS, BGP], "The switch doesn't have: Queues, PFC and ECN. "
     "It reports no BGP, OSPF or IS-IS neighbour."),
    (["sessions"], [PORTS], "The switch doesn't have: BGP, OSPF, IS-IS neighbours."),
    (["sessions"], [PORTS, BGP], "The switch reports no BGP, OSPF or IS-IS neighbour."),
    (["drops"], [PORTS], "The switch sends nothing of: Drops."),        # it can be per port too
    (["queues"], [], "The switch sends nothing of: Queues, PFC and ECN."),      # saved without a test
])
def test_why_a_kind_does_not_come(missing, paths, text):
    assert gnmi.lost_text("The switch", missing, [list(p) for p in paths]) == text


@pytest.mark.parametrize("said, yes", [
    ("Unsupported subscription path, /qos/interfaces/interface/output/queues/queue/state", True),
    ("Unsupported subscription path, /interfaces/interface/state/counters", False),
    ('invalid path "/qos/interfaces": no such module', True),
    ("path /qos/interfaces/interface[name=*]/output/queues/queue/state/transmit-pkts not found", True),
    ("/qo is unknown", False), ("the switch says and/or nothing", False), ("", False)])
def test_the_path_that_an_error_names(said, yes):
    assert gnmi.is_named("/qos/interfaces/interface/output/queues/queue/state", said) is yes
    assert gnmi.is_named("openconfig:/qos/interfaces/interface/output/queues/queue/state", said) is yes


def test_what_telegraf_prints():
    out = ("2026-12-30T04:00:00Z I! Starting Telegraf\n"
           "> switch_port,port=et-0/0/1\\ x,switch=a\\,b in_packets_total=5i,up=1 17000\n"
           '> switch_host,hostname=h info=1i,text="a b,c=d" 17000\n> broken\n'
           "2026-12-30T04:00:01Z E! [inputs.gnmi::s1] Error in plugin: rpc error: x\n"
           "2026-12-30T04:00:02Z E! [inputs.gnmi::s1] Error in plugin: rpc error: y\n")
    assert gnmi.values_of(out) == [
        ("switch_port_in_packets_total", {"port": "et-0/0/1 x", "switch": "a,b"}, 5.0),
        ("switch_port_up", {"port": "et-0/0/1 x", "switch": "a,b"}, 1.0),
        ("switch_host_info", {"hostname": "h"}, 1.0)]
    errors = gnmi.errors_of(out)["s1"]
    assert len(errors) == 2 and errors[-1].endswith("rpc error: y")
    assert gnmi.kinds_in({"switch_port_in_packets_total", "switch_session_up"}) == [
        "ports", "sessions"]


@pytest.mark.parametrize("said, port", [
    ("Arista Networks EOS version 4.3", 6030), ("Cisco NX-OS(tm) n9000", 50051),
    ("Cisco IOS XR Software", 57400), ("SONiC Software Version", 8080), ("", 32767)])
def test_the_usual_port(said, port):
    assert gnmi.guess_port(said) == port


def test_a_port_that_answers_and_one_that_does_not():
    import socket
    with socket.create_server(("127.0.0.1", 0)) as listening:
        port = listening.getsockname()[1]
        assert gnmi.reach("127.0.0.1", port, 1.0) is None
    assert gnmi.reach("127.0.0.1", port, 1.0)["code"] == "refused"


def test_a_stored_password_goes_nowhere_else():
    before = gnmi.checked_switch(SWITCH) if "gnmi" in globals() else None
    assert before["password"] == "x"
    same = gnmi.checked_switch({"name": "other", "every": 30}, before)
    assert same["password"] == "x"
    assert gnmi.checked_switch({"encryption": "tls"}, before)["password"] == "x"
    for change in ({"address": "198.51.100.99"}, {"port": 1234}):
        with pytest.raises(gnmi.Wrong, match="Type the password again"):
            gnmi.checked_switch(change, before)
        assert gnmi.checked_switch({**change, "password": "y"}, before)["password"] == "y"
    safe = gnmi.checked_switch({**SWITCH, "encryption": "tls"})
    for less in ("none", "tls-unchecked"):
        with pytest.raises(gnmi.Wrong, match="Type the password again"):
            gnmi.checked_switch({"encryption": less}, safe)
