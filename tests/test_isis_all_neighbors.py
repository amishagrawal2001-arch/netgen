"""FRR's JSON names one IS-IS neighbor of each interface, the last one. A second
router on the network was not there for netgen, nor was level 1 of a neighbor."""
import json
from types import SimpleNamespace

import pytest

from utils import isis


def one(system, level, state="Up", ip="192.0.2.3", interface="eth0"):
    """As FRR 8.5.2 writes it."""
    return f""" {system}      
    Interface: {interface}, Level: {level}, State: {state}, Expires in 28s
    Adjacency flaps: 1, Last: 15s ago
    Circuit type: L1L2, Speaks: IPv4, IPv6
    SNPA: 0200.5e00.5301, LAN id: 0000.0000.0001.02
    LAN Priority: 70, is not DIS, DIS flaps: 1, Last: 8s ago
    Area Address(es):
      49.0001
      49.0002
    IPv4 Address(es):
      {ip}
    IPv6 Address(es):
      fe80::3
    Global IPv6 Address(es):
      2001:db8:77::3

"""


LAST = {"areas": [{"area": "CORE", "circuits": [{
    "adj": "r3", "level": 2, "interface": {"name": "eth0", "state": "Up"}}]}]}


@pytest.fixture
def status(monkeypatch):
    """What netgen makes of the text; "" for an FRR that says only JSON."""
    def read(text):
        def run(cmd, **_how):
            said = {"system-id": "0000.0000.0001"} if "summary" in cmd[-1] else LAST
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(said, indent=2) + "\n" + (
                "" if "summary" in cmd[-1] else text))
        monkeypatch.setattr(isis.subprocess, "run", run)
        return isis.get_isis_status("d1", "r1", "c1")
    return read


def test_every_neighbor_is_there(status):
    got = status("Area CORE:\n" + one("r2", 1) + one("r3", 1, "Initializing", "192.0.2.4")
                 + one("r2", 2) + one("r3", 2, ip="192.0.2.4"))
    assert [(n["system_id"], n["level"], n["state"]) for n in got["neighbors"]] == [
        ("r2", "Level-1-2", "Up"), ("r3", "Level-1", "Down"), ("r3", "Level-2", "Up")]
    assert got["isis_established"] is True
    first = got["neighbors"][0]
    assert first == {
        "state": "Up", "type": "ISIS", "interface": "eth0", "area": "CORE", "level": "Level-1-2",
        "net": "49.0001", "system_id": "r2", "priority": "70", "uptime": "15s",
        "circuit_type": "L1L2", "speaks": "IPv4, IPv6", "snpa": "0200.5e00.5301",
        "ipv4_address": "192.0.2.3", "ipv6_link_local": "fe80::3", "ipv6_global": "2001:db8:77::3"}


def test_a_neighbor_on_two_cards_is_two(status):
    got = status("Area CORE:\n" + one("r2", 2) + one("r2", 2, interface="eth1"))
    assert [n["interface"] for n in got["neighbors"]] == ["eth0", "eth1"]


@pytest.mark.parametrize("text", ["", "Area CORE:\n", "% Unknown command\n"])
def test_without_the_text_the_json_counts(status, text):
    got = status(text)
    assert [(n["system_id"], n["state"], n["level"]) for n in got["neighbors"]] == [
        ("r3", "Up", "Level-2")]
