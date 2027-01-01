"""How fast a switch reports that a BGP neighbour went down."""
import json
import subprocess
import sys
import threading
import time

import pytest

from tests.test_telemetry import PASSWORD, SWITCH, server  # noqa: F401
from utils import telemetry, telemetry_check, telemetry_gnmi as gnmi, telemetry_speed as speed
from utils.telemetry_gnmi import Wrong

PEER = "192.0.2.20"
# A switch: up, down after half a second, and up again.
SAYS = """
import time
def say(up, neighbor="%s"):
    print(f"> switch_session,switch=watch,protocol=BGP,neighbor={neighbor} up={up}i 1", flush=True)
""" % PEER


@pytest.fixture
def switch(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(gnmi, "reach", lambda *a: None)
    monkeypatch.setattr(speed, "FIRST", 4.0)     # a busy computer starts it slowly
    monkeypatch.setattr(speed, "_WATCHES", {})
    made = telemetry.save_switch(SWITCH)
    yield telemetry.switch_of(made["id"])
    for one in speed._WATCHES.values():
        one.stop()


def until(one, *states, seconds=25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        said = one.said()
        if said["state"] in states:
            return said
        time.sleep(0.02)
    raise AssertionError(one.said())


def watch(switch, neighbor=PEER):
    return speed.watched(speed.watch(telemetry, switch, neighbor)["watch"])


def test_a_switch_that_reports_changes(server, switch):  # noqa: F811
    server.telegraf(SAYS + """
assert 'subscription_mode = "on_change"' in conf and "sample_interval" not in conf
say(1, "192.0.2.77"); say(1); time.sleep(0.5); say(0, "192.0.2.77"); say(0); say(0); time.sleep(0.3); say(1)
time.sleep(20)
""")
    one = watch(switch)
    until(one, "ready")
    with pytest.raises(Wrong, match="being tested already"):
        speed.watch(telemetry, switch, PEER)
    time.sleep(1.2)
    said = one.said()
    assert [e["up"] for e in said["events"]] == [True, False, True] and said["every"] == 0
    assert 0.4 < said["events"][1]["at"] - said["events"][0]["at"] < 0.9
    assert PASSWORD not in json.dumps(said)
    one.stop()
    until(one, "ended")
    assert not list((server.root / "etc/netgen-telemetry").glob(".try-*"))
    watch(switch).stop()        # and it can begin again


@pytest.mark.parametrize("refuses", [
    "print('E! [inputs.gnmi::watch] Error in plugin: code = InvalidArgument desc = on_change is not "
    "supported', flush=True)", "time.sleep(20)"])
def test_a_switch_that_does_not(server, switch, refuses):  # noqa: F811
    server.telegraf(SAYS + f"""
if "on_change" in conf:
    {refuses}
else:
    assert 'sample_interval = "1s"' in conf
    say(1); time.sleep(20)
""")
    said = until(watch(switch), "ready")
    assert said["every"] == 1 and said["events"][0]["up"]


def test_many_sessions_are_asked_less_often(switch):
    assert speed.Watch(telemetry, switch, PEER, 1).often == 1
    assert speed.Watch(telemetry, switch, PEER, 90).often == 5


def test_a_switch_that_does_not_know_the_neighbor(server, switch):  # noqa: F811
    server.telegraf(SAYS + "say(1, '192.0.2.77'); time.sleep(20)")
    said = until(watch(switch), "failed")
    assert said["text"] == f"switch-a says nothing of the BGP neighbour {PEER}."


def test_a_wrong_login_is_not_tried_again(server, switch):  # noqa: F811
    tries = server.root / "tries"
    server.telegraf(f"open({str(tries)!r}, 'a').write('x')\n"
                    "print('E! [inputs.gnmi::watch] Error in plugin: rpc error: code = "
                    "Unauthenticated desc = x', flush=True)")
    one = watch(switch)
    assert "refused the user name or the password" in until(one, "failed")["text"]
    while one.ended_at is None:
        time.sleep(0.01)
    assert tries.read_text() == "x"


def test_a_switch_that_is_off(switch, monkeypatch):
    monkeypatch.setattr(gnmi, "reach", lambda a, p: gnmi.explain("i/o timeout", a, p))
    assert SWITCH["address"] in until(watch(switch), "failed")["text"]


@pytest.mark.parametrize("neighbor", ["", None, "switch-b", 5.5])
def test_no_address(switch, neighbor):
    with pytest.raises(Wrong, match="address of the BGP neighbour"):
        speed.watch(telemetry, switch, neighbor)


# ------------------------------------------------------------------ the result

def watched(switch, *events, every=0):
    one = speed.Watch(telemetry, switch, PEER)
    one.every = every
    one.events = [{"at": at, "up": up} for at, up in events]
    return one


def judged(one, **more):
    return speed.judged(one, {"from": 1000.0, "to": 1000.1, "limit": 1, "device": "d1", **more}, 1010)


def test_in_time(switch):
    said = judged(watched(switch, (990, True), (1000.45, False), (1004, True)),
                  about="version 7.1", load="stream storage ran")
    assert said["row"] == {
        "key": "fast", "name": "Fast enough", "expected": "BGP neighbour taken down, limit 1 s",
        "reported": "Reported after 0.40 s (± 0.05 s)", "result": "In time", "level": "ok",
        "note": "With the device d1. Meanwhile stream storage ran."}
    assert said["software"] == "7.1" and round(said["seconds"], 2) == 0.4


def test_too_late(switch):
    said = judged(watched(switch, (990, True), (1004.05, False), every=1), exact=0.02)
    assert (said["row"]["result"], said["row"]["level"]) == ("Too late", "bad")
    assert said["row"]["reported"] == "Reported after 4.0 s (± 0.07 s)"
    assert "asked every 1 s" in said["row"]["note"]


def test_never(switch):
    for events in ([(990, True)], [(990, True), (995, False), (997, True)]):     # one before it
        said = judged(watched(switch, *events))
        assert (said["row"]["result"], said["row"]["level"]) == ("Not reported", "bad")
        assert said["row"]["reported"] == "Nothing in 10 s" and said["seconds"] is None


@pytest.mark.parametrize("body", [{}, {"from": "x", "to": 1}, {"from": 2, "to": 1},
                                  {"from": 1, "to": 1, "limit": 0.01}, {"from": 1, "to": 1, "limit": 999},
                                  {"from": 1, "to": float("nan")}])
def test_a_wrong_result(switch, body):
    with pytest.raises(Wrong):
        speed.judged(watched(switch, (990, True)), body)


# ------------------------------------------------------- on the device's server

def test_the_sessions_of_the_devices():
    device = {
        "device_id": "1", "device_name": "d1", "status": "Running", "ipv4_address": "192.0.2.20/24",
        "ipv6_address": "2001:db8::20", "loopback_ipv4": "10.0.0.1", "loopback_ipv6": None,
        "bgp_config": json.dumps({"bgp_update_source_ipv4": "10.0.0.1"}),
        "bgp_neighbors": json.dumps([{"neighbor_ip": "192.0.2.1", "state": "Established"},
                                     {"neighbor_ip": "2001:db8::1", "state": "Active"}, None])}
    off = {**device, "status": "Stopped"}
    none = {**device, "bgp_config": None, "bgp_neighbors": ""}
    broken = {**device, "bgp_config": "{", "bgp_neighbors": "x"}
    assert speed.sessions_of([broken, device, off, none]) == [
        {"device": "d1", "device_id": "1", "neighbor": "192.0.2.1", "up": True,
         "own": ["192.0.2.20", "10.0.0.1"]},
        {"device": "d1", "device_id": "1", "neighbor": "2001:db8::1", "up": False,
         "own": ["2001:db8::20"]}]


class Container:
    """Runs what it is given on this computer, with a vtysh that only notes"""

    def __init__(self, tmp_path, says="", config=""):
        self.log = tmp_path / "log"
        vtysh = tmp_path / "vtysh"
        vtysh.write_text(f"""#!{sys.executable}
import sys, time
if "show running-config" in sys.argv:
    print({config!r})
    sys.exit()
with open({str(self.log)!r}, "a") as f:
    f.write(f"{{time.time()}} {{' | '.join(a for a in sys.argv[1:] if a != '-c')}}\\n")
print({says!r})
""")
        vtysh.chmod(0o755)
        self.path = f"{tmp_path}:/usr/bin:/bin"

    def exec_run(self, cmd, stream=False):
        assert stream
        run = subprocess.Popen(cmd, stdout=subprocess.PIPE, env={"PATH": self.path})

        class Said:
            output = run.stdout
        return Said

    def lines(self):
        return [line.split(" ", 1) for line in self.log.read_text().splitlines()]


@pytest.fixture
def frr(monkeypatch):
    def has(neighbors):
        monkeypatch.setattr("utils.bgp.bgp_instance_in_frr", lambda container, vrf: {
            "clause": f"router bgp 65001 vrf {vrf}", "neighbors": neighbors} if neighbors else None)
    has({"192.0.2.1": False})
    return has


@pytest.mark.parametrize("config", [
    "", "Exiting: failed to connect to any daemons.",
    "Current configuration:\nrouter bgp 65001 vrf vrf1\n neighbor 192.0.2.1 remote-as 65100"])
def test_down_and_up(frr, tmp_path, config):
    box = Container(tmp_path, config=config)
    said = speed.break_session("1", box, "vrf1", "192.0.2.1", 1)
    (down, one), (up, two) = box.lines()
    assert one == "configure terminal | router bgp 65001 vrf vrf1 | neighbor 192.0.2.1 shutdown"
    assert two == "configure terminal | router bgp 65001 vrf vrf1 | no neighbor 192.0.2.1 shutdown"
    assert said["from"] <= float(down) <= said["to"] <= float(up) <= said["back"] <= said["now"]
    assert float(up) - float(down) >= 1


def test_it_comes_back_when_netgen_ends_in_the_middle(frr, tmp_path):
    """The container goes on with its script alone."""
    box = Container(tmp_path)
    whole = speed._SCRIPT
    run = subprocess.Popen(["bash", "-c", whole, "netgen", "router bgp 1", "192.0.2.1", "1"],
                           stdout=subprocess.PIPE, env={"PATH": box.path})
    for line in run.stdout:
        if b"netgen-down" in line:
            break
    run.stdout.close()
    run.wait(timeout=10)
    assert [what.split(" | ")[-1] for _at, what in box.lines()] == [
        "neighbor 192.0.2.1 shutdown", "no neighbor 192.0.2.1 shutdown"]


def test_a_neighbor_that_is_removed_meanwhile(frr, tmp_path):
    """"router bgp" alone would make an empty BGP again."""
    box = Container(tmp_path, config="Current configuration:\n neighbor 192.0.2.10 remote-as 65100")
    speed.break_session("1", box, "", "192.0.2.1", 1)
    assert [what.split(" | ")[-1] for _at, what in box.lines()] == ["neighbor 192.0.2.1 shutdown"]


def test_frr_that_refuses(frr, tmp_path):
    with pytest.raises(RuntimeError, match="did not take the BGP neighbour down: % Unknown command"):
        speed.break_session("1", Container(tmp_path, "% Unknown command: x"), "", "192.0.2.1", 1)
    assert not speed._BREAKS


@pytest.mark.parametrize("has, neighbor, seconds, word", [
    ({"192.0.2.1": True}, "192.0.2.1", 1, "is stopped on this device"),
    ({"192.0.2.9": False}, "192.0.2.1", 1, "not a BGP neighbour of this device any more"),
    ({}, "192.0.2.1", 1, "not a BGP neighbour"),
    ({"192.0.2.1": False}, "x; reboot", 1, "Give the address"),
    ({"192.0.2.1": False}, "192.0.2.1", 0, "1 to 60 seconds"),
    ({"192.0.2.1": False}, "192.0.2.1", "nan", "1 to 60 seconds"),
    ({"192.0.2.1": False}, "192.0.2.1", 61, "1 to 60 seconds")])
def test_what_is_not_done(frr, tmp_path, has, neighbor, seconds, word):
    frr(has)
    box = Container(tmp_path)
    with pytest.raises(Wrong, match=word):
        speed.break_session("1", box, "", neighbor, seconds)
    assert not box.log.exists()


def test_two_at_a_time(frr, tmp_path):
    box = Container(tmp_path)
    first = threading.Thread(target=speed.break_session, args=("1", box, "", "192.0.2.1", 1))
    first.start()
    end = time.monotonic() + 5
    while "1" not in speed._BREAKS and time.monotonic() < end:
        time.sleep(0.01)
    with pytest.raises(Wrong, match="down for a test already"):
        speed.break_session("1", box, "", "192.0.2.1", 1)
    speed.wait_until_over("2")
    assert first.is_alive()
    speed.wait_until_over("1")      # a Stop of the user waits, and is the last word
    assert len(box.lines()) == 2
    first.join()
    speed.wait_until_over("1")


def test_an_address_written_in_another_way(frr, tmp_path):
    frr({"2001:db8::1": False})
    speed.break_session("1", Container(tmp_path), "", "2001:0db8:0:0::1", 1)


def test_the_result_is_kept(switch):
    telemetry_check.keep_speed(telemetry, switch["id"], judged(
        watched(switch, (990, True), (1000.2, False))))
    assert telemetry_check.kept(telemetry, switch)["speeds"][0]["row"]["result"] == "In time"
    (path,) = telemetry._path(telemetry.DATA, "checks.json"),
    assert PASSWORD not in open(path).read()
