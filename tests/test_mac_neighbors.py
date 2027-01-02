"""A device says which MAC address it has, and the one of its gateway is not
kept for good: a switch with EVPN first gives that of a device that is gone."""
import json
from types import SimpleNamespace

import pytest
from scapy.all import ARP, Ether, IPv6
from scapy.layers.inet6 import ICMPv6ND_NA, ICMPv6NDOptDstLLAddr

from utils import mac_neighbors

announce = mac_neighbors.announce       # the real one, see conftest.announced
MAC = "02:00:00:00:00:31"


class Host:
    """`ip` and `ping` of a server, and what goes out of its card."""

    def __init__(self, entry="", found="", addresses=(), mac=MAC):
        self.entry, self.found, self.ran, self.sent = entry, found, [], []
        self.addresses, self.mac = list(addresses), mac

    def run(self, cmd, **_):
        self.ran.append(" ".join(cmd))
        out = ""
        if cmd[0] == "ping":
            self.entry = self.entry or self.found
        elif cmd[1:4] == ["-j", "addr", "show"]:
            out = json.dumps([{"address": self.mac, "addr_info": self.addresses}])
        elif cmd[2:4] == ["neigh", "del"]:
            self.entry = ""
        elif cmd[2:4] == ["neigh", "show"]:
            out = self.entry
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


@pytest.fixture
def host(monkeypatch):
    def make(**kw):
        h = Host(**kw)

        class Card:
            def __init__(self, *_): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def bind(self, to): h.card = to[0]
            def send(self, frame): h.sent.append(Ether(frame))

        monkeypatch.setattr(mac_neighbors, "subprocess", SimpleNamespace(run=h.run, CompletedProcess=object))
        monkeypatch.setattr(mac_neighbors, "socket", SimpleNamespace(
            socket=Card, AF_PACKET=17, SOCK_RAW=3))
        monkeypatch.setattr(mac_neighbors, "ANNOUNCE_AFTER", (0, 0))
        monkeypatch.setattr(mac_neighbors.time, "sleep", lambda s: None)
        return h
    return make


@pytest.mark.parametrize("gateway, family", [("192.0.2.1", "-4"), ("2001:db8::1", "-6")])
@pytest.mark.parametrize("before", ["", "lladdr 02:00:00:00:00:99 PERMANENT", "FAILED",
                                    "lladdr 02:00:00:00:00:99 STALE proto zebra"])
def test_the_gateway_is_asked_and_never_pinned(host, gateway, family, before):
    h = host(entry=before and f"{gateway} {before}", found=f"{gateway} lladdr {MAC} REACHABLE")
    assert mac_neighbors.find_gateway(gateway, "ens1") == MAC
    assert f"ping {family} -c 1 -W 1 {gateway}" in h.ran
    assert (f"ip {family} neigh del {gateway} dev ens1" in h.ran) == bool(before)
    assert not [c for c in h.ran if "permanent" in c or "replace" in c]


def test_a_good_entry_stays(host):
    h = host(entry=f"192.0.2.1 lladdr {MAC} REACHABLE")
    assert mac_neighbors.find_gateway("192.0.2.1", "ens1") == MAC
    assert not [c for c in h.ran if " del " in c]


def test_no_answer_and_no_ping_program(host, monkeypatch):
    h = host()
    assert mac_neighbors.find_gateway("192.0.2.1", "ens1") == ""
    monkeypatch.setattr(h, "run", None)
    monkeypatch.setattr(mac_neighbors.subprocess, "run", lambda *a, **k: 1 / 0)
    assert mac_neighbors.find_gateway("192.0.2.1", "ens1") == ""
    assert mac_neighbors.find_gateway("no address", "ens1") == ""


def test_a_device_announces_both_of_its_addresses_twice(host):
    h = host(addresses=[{"local": "192.0.2.14"}, {"local": "2001:db8::14"}, {"local": "fe80::1"}])
    announce("ens1", "192.0.2.14/24", "2001:DB8:0::14").join(5)
    assert h.card == "ens1" and len(h.sent) == 4
    arp, advertisement = h.sent[:2]
    assert (arp.src, arp.dst) == (MAC, "ff:ff:ff:ff:ff:ff") and len(arp) == 60
    assert (arp[ARP].op, arp[ARP].hwsrc, arp[ARP].psrc, arp[ARP].pdst) == (1, MAC, "192.0.2.14", "192.0.2.14")
    assert (advertisement.src, advertisement.dst) == (MAC, "33:33:00:00:00:01")
    assert (advertisement[IPv6].src, advertisement[IPv6].dst, advertisement[IPv6].hlim) == (
        "2001:db8::14", "ff02::1", 255)
    na = advertisement[ICMPv6ND_NA]
    assert (na.R, na.S, na.O, na.tgt) == (0, 0, 1, "2001:db8::14")
    assert advertisement[ICMPv6NDOptDstLLAddr].lladdr == MAC
    checksum = na.cksum
    del advertisement[ICMPv6ND_NA].cksum
    assert Ether(bytes(advertisement))[ICMPv6ND_NA].cksum == checksum


@pytest.mark.parametrize("has", [
    [], [{"local": "192.0.2.15"}],                                  # gone, or another device's
    [{"local": "2001:db8::14", "tentative": True}],                 # IPv6 still checks it
    [{"local": "2001:db8::14", "dadfailed": True}]])                # somebody else has it
def test_what_the_interface_does_not_have_is_not_announced(host, has):
    h = host(addresses=has)
    announce("ens1", "192.0.2.14", "2001:db8::14").join(5)
    assert h.sent == []


def test_without_an_address_or_a_card_nothing_happens(host, monkeypatch):
    h = host()
    assert not announce("ens1", "", None).is_alive()
    assert h.ran == []
    monkeypatch.setattr(mac_neighbors.subprocess, "run", lambda *a, **k: 1 / 0)
    announce("ens1", "192.0.2.14").join(5)            # only a line in the log
