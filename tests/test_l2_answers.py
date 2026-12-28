"""BFD and LACP answer the device on the cable. They sent the same frame for
ever, and no switch brought such a session or LAG up."""
import time

import pytest

from utils import l2_peers as P
from utils import l2_protocols as L
from utils.l2_answers import BfdAnswer, LacpAnswer

NAMES = ("AdminDown", "Down", "Init", "Up")


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def said(answer, mine, **more):
    """What the other side hears from `answer`."""
    state, _, yours, final = answer.now()
    return {"info": dict({"state": NAMES[state], "discriminator": mine, "your_discriminator": yours,
                          "detect_mult": 3, "tx_us": 1_000_000, "poll": False}, **more)}, final


def test_two_bfd_ends_come_up_and_notice_a_silence():
    clock = Clock()
    a, b = BfdAnswer(1, 1_000_000, clock), BfdAnswer(2, 1_000_000, clock)
    assert a.text() == b.text() == "Down"
    for _ in range(3):
        b.heard(said(a, 1)[0])
        a.heard(said(b, 2)[0])
    assert (a.text(), b.text()) == ("Up", "Up") and a.now()[2] == 2
    clock.now += 2.9
    assert a.now()[0] == 3
    clock.now += .2                     # three frames missing
    assert a.now()[:3] == (1, 1, 0)     # down, "control detection time expired"


def test_bfd_follows_the_peer_down_and_answers_a_poll():
    a = BfdAnswer(1, 1_000_000)
    hear = lambda state, yours, poll=False: a.heard({"info": {      # noqa: E731
        "state": state, "discriminator": 9, "your_discriminator": yours, "detect_mult": 3, "tx_us": 1, "poll": poll}})
    assert not hear("Up", 0) and not hear("Init", 5) and a.text() == "Down"      # not for us
    assert hear("Down", 0) and a.text() == "Init"
    assert hear("Up", 1) and a.text() == "Up" and not hear("Up", 1)
    assert hear("Up", 1, poll=True) and a.now() == (3, 0, 9, True) and a.now()[3] is False
    assert hear("Down", 1) and a.now()[:2] == (1, 3)                # "neighbor signaled session down"
    assert hear("Down", 1) and hear("Init", 1) and a.text() == "Up"
    assert hear("AdminDown", 1) and a.text() == "Down"


def lacp(system, port, state, partner=("00:00:00:00:00:00", 0)):
    return {"info": {"actor": {"system_priority": 127, "system": system, "key": 2, "port_priority": 127,
                               "port": port, "state": state},
                     "partner": {"system": partner[0], "port": partner[1]}}}


def test_a_lacp_port_joins_the_lag_of_its_partner():
    clock, us, sw = Clock(), "02:00:00:00:00:01", "02:00:00:00:00:99"
    a = LacpAnswer(us, 1, 0x07, clock=clock)
    assert a.now()[1] == 0x07 and a.now()[0]["system"] == "00:00:00:00:00:00"
    assert a.heard(lacp(sw, 4, 0x07)) and a.now()[1] == 0x0F and a.text() == "In sync"
    assert a.now()[0]["system"] == sw and a.now()[0]["port"] == 4
    assert a.heard(lacp(sw, 4, 0x0F)) and a.now()[1] == 0x0F        # in sync, but with somebody else
    assert a.heard(lacp(sw, 4, 0x3F, (us, 1))) and a.now()[1] == 0x3F and a.text() == "Up"
    assert not a.heard(lacp(sw, 4, 0x3F, (us, 1)))
    clock.now += 4                                                  # it stopped
    assert a.now()[1] == 0x07 and a.now()[0]["system"] == "00:00:00:00:00:00"


@pytest.mark.parametrize("state, join, want", [(0x05, False, 0x05), (0x3D, False, 0x3D), (0x01, True, 0x01)])
def test_lacp_flags_that_were_chosen_stay(state, join, want):
    a = LacpAnswer("02:00:00:00:00:01", 1, state, join)
    a.heard(lacp("02:00:00:00:00:99", 4, 0x3F, ("02:00:00:00:00:01", 1)))
    assert a.now()[1] == want and a.now()[0]["port"] == 4


@pytest.fixture
def wire(monkeypatch):
    """What is sent on "eth9", as the listener of the other side reads it."""
    sent = []
    monkeypatch.setattr("scapy.all.sendp", lambda frame, **k: sent.append(P.parse_frame(bytes(frame))))
    monkeypatch.setattr(L, "_renew_port", lambda iface: None)
    monkeypatch.setattr(P.FINDER, "table", P.PeerTable())
    monkeypatch.setattr(L, "_iface_mac", lambda iface: "02:00:00:00:00:01")
    yield sent
    L.stop_all_sessions()


def until(cond):
    end = time.monotonic() + 3
    while not cond() and time.monotonic() < end:
        time.sleep(.01)
    return cond()


def test_a_bfd_session_comes_up_with_a_switch(wire, monkeypatch):
    asked = []
    monkeypatch.setattr(L, "_resolve_dst_mac", lambda *a, **k: asked.append(k))
    sid = L.start_bfd("eth9", src_ip="192.0.2.14", dst_ip="192.0.2.1", my_discriminator=7, vlan_id=100, interval_s=30)
    assert until(lambda: wire) and wire[0]["info"]["state"] == "Down"
    assert asked == [{"vlan_id": 100, "outer_vlan_id": None, "src_ip": "192.0.2.14"}]
    switch = lambda state, yours, **more: P.FINDER.table.heard("eth9", dict({       # noqa: E731
        "protocol": "bfd", "key": "x", "name": "192.0.2.1", "address": "192.0.2.1", "to": "192.0.2.14",
        "vlan": 100, "outer_vlan": None, "mac": "02:00:00:00:00:99", "life_s": 4, "info": {
            "state": state, "discriminator": 9, "your_discriminator": yours, "detect_mult": 3,
            "tx_us": 1_000_000, "rx_us": 1, "poll": False}}, **more))
    switch("Down", 0, to="192.0.2.15")                  # for another session
    switch("Down", 0)
    assert until(lambda: len(wire) == 2) and wire[1]["info"]["state"] == "Init"      # at once, not in 30 s
    assert wire[1]["info"]["your_discriminator"] == 9 and wire[1]["to"] == "192.0.2.1"
    switch("Init", 7)
    assert until(lambda: len(wire) == 3) and wire[2]["info"]["state"] == "Up"
    got = L.get_session(sid)
    assert got["state"] == "Up" and got["counters"]["last_error"] is None
    assert got["config"]["dst_mac"] == "02:00:00:00:00:99"      # nobody answered ARP
    began = time.monotonic()
    L.stop_session(sid)
    assert time.monotonic() - began < 1 and not P.FINDER.table._followers


@pytest.mark.parametrize("chosen", [dict(state=1), dict(state=0), dict(state=3, your_discriminator=5)])
def test_a_chosen_bfd_state_is_sent_as_it_is(wire, chosen):
    sid = L.start_bfd("eth9", src_ip="192.0.2.14", dst_ip="192.0.2.1", dst_mac="02:00:00:00:00:99", **chosen)
    assert until(lambda: wire) and L.get_session(sid)["state"] is None
    info = wire[0]["info"]
    assert (NAMES.index(info["state"]), info["your_discriminator"]) == (chosen["state"], chosen.get("your_discriminator", 0))


def test_a_lacp_session_names_the_switch(wire):
    L.start_lacp("eth9", fast=False)
    assert until(lambda: wire) and wire[0]["info"]["partner"]["system"] == "00:00:00:00:00:00"
    P.FINDER.table.heard("eth9", dict(lacp("02:00:00:00:00:99", 4, 0x3D, ("02:00:00:00:00:01", 1)),
                                      protocol="lacp", key="x", name="sw", life_s=95))
    assert until(lambda: len(wire) == 2)
    info = wire[1]["info"]
    assert info["partner"] == {"system_priority": 127, "system": "02:00:00:00:00:99", "key": 2,
                               "port_priority": 127, "port": 4, "state": 0x3D}
    assert info["actor"]["state"] == 0x3D


def test_the_address_of_a_neighbor_in_a_vlan_is_looked_up_there(monkeypatch):
    import subprocess
    asked = []

    def run(cmd, **k):
        asked.append(cmd)
        text = '[{"ifname": "vlan100", "link": "eth9", "linkinfo": {"info_data": {"id": 100}}}]' if "-j" in cmd else (
            "192.0.2.1 dev vlan100 lladdr 02:00:00:00:00:99 REACHABLE" if "vlan100" in cmd else "")
        return subprocess.CompletedProcess(cmd, 0, text, "")
    monkeypatch.setattr(subprocess, "run", run)
    assert L._resolve_dst_mac("eth9", "192.0.2.1", vlan_id=100) == "02:00:00:00:00:99"
    assert asked[-1] == ["ip", "neigh", "get", "192.0.2.1", "dev", "vlan100"]


def test_vrrp_says_that_the_versions_differ():
    session = {"session_id": "s", "protocol": "vrrp", "iface": "eth9", "running": True,
               "config": {"vrid": 10, "version": 3, "vlan_id": None}}
    peer = {"id": "p", "protocol": "vrrp", "iface": "eth9", "vlan": None, "outer_vlan": None, "lost": False, "left": False,
            "name": "192.0.2.1", "address": "192.0.2.1", "mac": "x", "info": {"version": 2, "vrid": 10, "priority": 100}}
    note = lambda: P.describe([session], [dict(peer)])["sessions"]["s"]["note"]      # noqa: E731
    assert note() == "speaks version 2, this session version 3: they ignore each other"
    session["config"]["version"] = 2
    assert note() == ""


def test_the_partner_says_how_often_lacp_is_sent(wire):
    """A switch with "periodic fast" gives up after three seconds. The LAG went
    down and up again all the time with a frame each 30 seconds."""
    a = LacpAnswer("02:00:00:00:00:01", 1, 0x05)
    assert a.every(30.0) == 30.0
    a.heard(lacp("02:00:00:00:00:99", 4, 0x07))
    assert (a.every(30.0), a.every(1.0)) == (1.0, 1.0)
    a.heard(lacp("02:00:00:00:00:99", 4, 0x05))
    assert a.every(30.0) == 30.0

    L.start_lacp("eth9", fast=False)
    assert until(lambda: wire)
    P.FINDER.table.heard("eth9", dict(lacp("02:00:00:00:00:99", 4, 0x3F, ("02:00:00:00:00:01", 1)),
                                      protocol="lacp", key="x", name="sw", life_s=95))
    assert until(lambda: len(wire) == 2)        # the answer, and the next one after a second
    began = time.monotonic()
    assert until(lambda: len(wire) == 3) and .5 < time.monotonic() - began < 2


def test_bfd_is_sent_as_often_as_both_declared():
    a = BfdAnswer(1, 300_000, desired_min_tx_us=300_000)
    assert a.every(1.0) == 1.0                  # nobody there yet
    a.heard({"info": {"state": "Down", "discriminator": 9, "your_discriminator": 0, "detect_mult": 3,
                      "tx_us": 300_000, "rx_us": 100_000, "poll": False}})
    assert a.every(1.0) == .3 and a.every(.1) == .1
