"""What a device changes on the server itself is given back when it goes, and
a network card that accepts only its own MAC address says so.

A device without a VLAN gives the card its MAC address and MTU. Both stayed
after Remove. And some cards refuse every address but their own: Linux sets
it without an error, the server answered "MAC configured", and the device
waited for ARP for ever.
"""
import json
import types

import pytest

from tests.test_same_vlan_on_two_cards import CARDS, D1, D2, Kernel, body, lab as _lab, post  # noqa: F401
from utils import card_mac, host_state

CARD = CARDS[D1]
OWN, ASKED = "02:00:5e:10:00:01", "02:aa:bb:cc:dd:01"


class Cards(Kernel):
    """Its cards have addresses and an MTU, and can refuse addresses."""

    def __init__(self):
        super().__init__()
        self.set = {name: {"address": f"02:00:5e:10:00:0{n}", "mtu": 9000}
                    for n, name in enumerate(("ens2f0", "ens3f0"), 1)}
        self.own = {name: one["address"] for name, one in self.set.items()}
        self.refuses, self.log, self.time = set(), [], 0
        self.log_of = "journalctl"      # the service has no right to run dmesg

    def one(self, name):
        below = self.links[name]["below"]
        return self.set.setdefault(name, dict(self.set[below], mtu=1500) if below else {
            "address": "02:00:00:00:00:99", "mtu": 1500})

    def _refuse(self, name, mac):
        card = self.links[name]["below"] or name
        if card in self.refuses and mac != self.own[card]:
            self.time += 1
            self.log.append(f"[{self.time}.5] ionic 0000:01:00.0 {card}: rx_filter add failed: ADDR {mac}")
            return True
        return False

    def run(self, cmd, *a, **kw):
        cmd = [str(c) for c in cmd]
        done = types.SimpleNamespace(args=cmd, returncode=0, stdout="", stderr="")
        if cmd[0] in ("journalctl", "dmesg"):
            if cmd[0] == self.log_of:
                done.stdout = "\n".join(self.log)
            else:
                done.returncode, done.stderr = 1, "read kernel buffer failed: Operation not permitted"
        elif cmd[:4] == ["ip", "-j", "link", "show"] and cmd[4] == "dev" and cmd[5] in self.links:
            name, one = cmd[5], self.one(cmd[5])
            shown = {"ifname": name, **one}
            if one["address"] != self.own.get(name, one["address"]):
                shown["permaddr"] = self.own[name]
            done.stdout = json.dumps([shown])
        elif cmd[:4] == ["ip", "-j", "link", "show"]:
            done.stdout = json.dumps([{"ifname": n, "link": link["below"], "mtu": self.one(n)["mtu"]}
                                      for n, link in self.links.items() if link["below"]])
        elif cmd[:3] == ["ip", "link", "set"] and cmd[4:5] in (["address"], ["mtu"]):
            self.commands.append(" ".join(cmd))
            name, what, value = cmd[3:6]
            below = self.links[name]["below"]
            if what == "mtu" and below and int(value) > self.one(below)["mtu"]:
                done.returncode, done.stderr = 2, "RTNETLINK answers: Numerical result out of range"
            else:
                self.one(name)[what] = int(value) if what == "mtu" else value
                if what == "address" and self._refuse(name, value) and not below:
                    done.returncode, done.stderr = 2, "RTNETLINK answers: Operation not permitted"
        else:
            return super().run(cmd, *a, **kw)
        return done


@pytest.fixture
def lab(_lab, monkeypatch):     # noqa: F811
    import subprocess
    links, _lab.kernel = _lab.kernel.links, Cards()
    _lab.kernel.links = links
    monkeypatch.setattr(subprocess, "run", _lab.kernel.run)
    monkeypatch.setattr(card_mac, "_known", set())
    monkeypatch.setattr(card_mac, "WAIT", 0)
    monkeypatch.setattr(card_mac, "driver_of", lambda _card: "ionic")
    return _lab


def apply(lab, device_id=D1, **more):
    return post(lab, "/api/device/apply", body(device_id, **{"mac": ASKED, "mtu": 1500, **more}))


def remove(lab, device_id=D1):
    return post(lab, "/api/device/remove", {"device_id": device_id})


def said(answer, code):
    return [w["message"] for w in answer.get("warnings") or [] if w["code"] == code]


# ───────── the card is as it was

def test_the_card_has_its_own_mac_and_mtu_again(lab):
    assert not apply(lab, vlan="0").get("warnings")
    assert lab.kernel.set[CARD] == {"address": ASKED, "mtu": 1500}
    apply(lab, vlan="0", mtu=2000)          # again: that is no reason to keep 1500
    assert "card_left" not in remove(lab)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": 9000}
    assert host_state._read()["cards"] == {}


@pytest.mark.parametrize("mtu", (1500, 4000))
def test_the_mtu_that_the_user_chose_meanwhile_stays(lab, mtu):
    """Also when it is that of the device: the card had 9000 again."""
    apply(lab, vlan="0")
    lab.kernel.set[CARD]["mtu"] = mtu
    host_state.user_chose_mtu(CARD, mtu)
    host_state.user_chose_mtu("ens3f0", mtu)        # no device is there
    remove(lab)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": mtu} and host_state._read()["cards"] == {}


def test_the_server_gets_its_addresses_on_the_card_back(lab):
    """The one in the network of the device was taken off for good. And one
    that a DHCP server gave the card is not ours to set."""
    network = body(D1)["ipv4"].rsplit(".", 1)[0]
    mine = [f"{network}.77/24", "203.0.113.5/29", "2001:db8:77::5/64"]
    card = lab.kernel.links[CARD]
    card["addresses"] = list(mine)
    answer = apply(lab, vlan="0")
    assert said(answer, "own_address_off") == [
        f"The server itself had {', '.join(mine)} on {CARD} and can't use that while the device is there. "
        "It comes back when the device leaves the card"]
    assert mine[0] not in card["addresses"]
    assert not said(apply(lab, vlan="0"), "own_address_off")        # once is enough
    card["addresses"] = [a for a in card["addresses"] if a != mine[2]]      # Linux does that for a VRF
    assert "card_left" not in remove(lab)
    assert sorted(card["addresses"]) == sorted(mine)


def test_an_address_that_can_not_be_set_again_is_named(lab, monkeypatch):
    lab.kernel.links[CARD]["addresses"] = ["203.0.113.5/29", "203.0.113.6/29"]
    apply(lab, vlan="0")
    lab.kernel.links[CARD]["addresses"].remove("203.0.113.6/29")
    run = lab.kernel.run
    monkeypatch.setattr("subprocess.run", lambda cmd, *a, **kw: types.SimpleNamespace(
        returncode=2, stdout="", stderr="No space") if "203.0.113.6/29" in map(str, cmd) else run(cmd, *a, **kw))
    assert remove(lab)["card_left"] == [f"{CARD} does not have the address 203.0.113.6/29 again: No space"]


@pytest.mark.parametrize("to", [{"vlan": "30"}, {"vlan": "0", "interface": "ens3f0"}])
def test_also_when_the_device_moves_away(lab, to):
    apply(lab, vlan="0")
    apply(lab, **to)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": 9000}


def test_a_device_on_a_vlan_does_not_touch_the_card(lab):
    apply(lab)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": 9000}
    assert lab.kernel.set["vlan30"]["address"] == ASKED
    before = [c for c in lab.kernel.commands if f"set {CARD} " in c and ("address" in c or "mtu" in c)]
    remove(lab)
    assert not before and not [
        c for c in lab.kernel.commands if f"set {CARD} " in c and ("address" in c or "mtu" in c)]


def test_what_somebody_changed_meanwhile_stays(lab):
    apply(lab, vlan="0")
    lab.kernel.set[CARD]["mtu"] = 4200
    remove(lab)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": 4200}


def test_a_vlan_on_the_card_keeps_its_mtu(lab):
    lab.kernel.set[CARD]["mtu"] = 1500
    apply(lab, vlan="0", mtu=9000)
    apply(lab, D2, interface=CARD, vlan="40", mtu=8000, mac="02:aa:bb:cc:dd:02")
    remove(lab)
    assert lab.kernel.set[CARD] == {"address": OWN, "mtu": 8000}


def test_a_card_that_does_not_take_its_mac_back_is_named(lab, monkeypatch):
    apply(lab, vlan="0")
    run = lab.kernel.run
    monkeypatch.setattr("subprocess.run", lambda cmd, *a, **kw: types.SimpleNamespace(
        returncode=2, stdout="", stderr="Device or resource busy") if OWN in map(str, cmd) else run(cmd, *a, **kw))
    assert remove(lab)["card_left"] == [f"{CARD} keeps the MAC address {ASKED}: Device or resource busy"]


def test_a_server_that_was_restarted_still_knows(lab, tmp_path):
    apply(lab, vlan="0")
    assert json.loads((tmp_path / "host-state.json").read_text())["cards"] == {CARD: {"mtu": 9000, "addresses": []}}


# ───────── a card that takes only its own MAC address

@pytest.mark.parametrize("log_of", ["journalctl", "dmesg"])
@pytest.mark.parametrize("vlan,name", [("0", CARD), ("30", "vlan30")])
def test_the_device_gets_the_address_of_the_card(lab, vlan, name, log_of):
    lab.kernel.log_of = log_of
    lab.kernel.refuses.add(CARD)
    answer = apply(lab, vlan=vlan)
    assert said(answer, "mac_refused") == [
        f"The network card {CARD} does not accept other MAC addresses, so the device uses the card's own "
        f"address {OWN} instead of {ASKED}"]
    assert answer["details"]["mac_address"] == OWN and not said(answer, "mac_not_set")
    assert lab.kernel.set[name]["address"] == OWN
    assert lab.db.get_device(D1)["mac_address"] == OWN
    # The card is not asked again, neither for this device nor for the next one.
    lab.kernel.log.clear()
    assert not said(apply(lab, vlan=vlan, mac=OWN), "mac_refused")
    assert said(apply(lab, D2, interface=CARD, vlan="40"), "mac_refused")
    assert lab.kernel.set["vlan40"]["address"] == OWN and not lab.kernel.log


def test_a_refusal_of_before_does_not_count(lab):
    """It can have been set up since, and the lines of the log stay."""
    lab.kernel.log.append(f"[0.1] ionic 0000:01:00.0 {CARD}: rx_filter add failed: ADDR {ASKED}")
    answer = apply(lab)
    assert "mac_address" not in answer["details"] and lab.kernel.set["vlan30"]["address"] == ASKED


def test_other_cards_are_not_asked(lab, monkeypatch):
    monkeypatch.setattr(card_mac, "driver_of", lambda _card: "mlx5_core")
    seen, run = [], lab.kernel.run
    monkeypatch.setattr("subprocess.run", lambda cmd, *a, **kw: seen.append(list(cmd)) or run(cmd, *a, **kw))
    assert "mac_address" not in apply(lab)["details"]
    assert not [cmd for cmd in seen if cmd[0] in ("journalctl", "dmesg")]


# ───────── the MTU of a VLAN

def test_a_vlan_with_a_larger_mtu_than_its_card(lab):
    lab.kernel.set[CARD]["mtu"] = 1500
    assert said(apply(lab, mtu=9000), "mtu_not_set") == [
        f"The MTU 9000 could not be set: the card {CARD} has the MTU 1500, and a VLAN on it can't have more"]


# ───────── IPv6 forwarding

@pytest.mark.parametrize("before", ["0", "1"])
def test_ipv6_forwarding_is_as_it_was_after_the_last_device(lab, tmp_path, before):
    switches = [tmp_path / f"forwarding-{name}" for name in ("all", "default")]
    for one in switches:
        one.write_text(before)
    apply(lab)
    for one in switches:
        one.write_text("1")         # FRR does that
    apply(lab, D2, mac="02:aa:bb:cc:dd:02")
    remove(lab)
    assert [one.read_text() for one in switches] == ["1", "1"]
    remove(lab, D2)
    assert [one.read_text() for one in switches] == [before, before]


@pytest.mark.parametrize("driver,config,warned", [
    ("ionic", {"udp_port": 4789}, True), ("ionic", {"udp_port": 8472}, False), ("mlx5_core", {"udp_port": 4789}, False),
    ("ionic", {"tunnels": [{"udp_port": 8472}, {"udp_port": 4789}]}, True)])
def test_a_card_that_keeps_vxlan_for_itself(lab, monkeypatch, driver, config, warned):
    """The tunnel was up on both sides, and nothing came through."""
    monkeypatch.setattr(card_mac, "driver_of", lambda card: driver if card == "ens2f0" else "")
    warning = lab.srv._vxlan_not_received("ens2f0", config)
    assert bool(warning) == warned
    assert not warned or "8472" in warning["message"]
