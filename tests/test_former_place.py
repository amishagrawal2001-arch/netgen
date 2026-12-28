"""A device that gets another card, VLAN or address leaves the former one.

Apply set up the new place and left the old one as it was: the VLAN with the
address on it in the table (VRF) of the device, the loopback, the routes. FRR
in the container had them too, and set them again at each start. A device that
moved then had two interfaces in one network, and lost its BGP over that.
"""
import subprocess
import types

import pytest

from tests.test_same_vlan_on_two_cards import CARDS, D1, D2, OWN, body, lab, post, server_of  # noqa: F401
from utils import former_place, vxlan
from utils.bgp import bgp_update_source

VRF = f"vrf-{D1}"
IP = OWN[D1]
NAME = f"ostg-frr-{D1}"


def apply(lab, device_id=D1, **more):
    return post(lab, "/api/device/apply", body(device_id, **more))


def left(answer):
    return [w["message"] for w in answer.get("warnings") or [] if w["code"] == "former_place_left"]


def at(lab, name):
    link = lab.kernel.links.get(name)
    return link and (link["master"], link["addresses"])


def container(lab, name=NAME):
    env = lab.docker[name].environment
    return [env.get(key, "") for key in ("INTERFACE", "IP_ADDRESS", "IP_MASK", "IPV6_ADDRESS", "LOOPBACK_IPV4")]


# ---- another interface ----

MOVES = {
    "another VLAN": ({}, "vlan30", {"vlan": "40"}, "vlan40"),
    "to the card": ({}, "vlan30", {"vlan": "0"}, "ens2f0"),
    "to a VLAN": ({"vlan": "0"}, "ens2f0", {"vlan": "30"}, "vlan30"),
    "another card": ({"vlan": "0"}, "ens2f0", {"vlan": "0", "interface": "ens3f0"}, "ens3f0"),
    "that VLAN of another card": ({}, "vlan30", {"interface": "ens3f0"}, "vlan30-ens3f0"),
}


@pytest.mark.parametrize("address", [IP, "203.0.113.1"])
@pytest.mark.parametrize("move", MOVES)
def test_the_former_interface_is_left(lab, move, address):
    before, former, after, new = MOVES[move]
    apply(lab, **before)
    assert at(lab, former) == (VRF, [f"{IP}/24"])
    answer = apply(lab, ipv4=address, **after)
    assert not left(answer)
    assert at(lab, former) == (None if "vlan" in former else ("", []))
    assert at(lab, new) == (VRF, [f"{address}/24"])
    assert container(lab) == [new, address, "24", "", address]
    # and nothing more happens after that
    made, lab.kernel.commands[:] = lab.docker[NAME], []
    assert not left(apply(lab, ipv4=address, **after))
    assert lab.docker[NAME] is made
    assert not [c for c in lab.kernel.commands if "link del" in c or "nomaster" in c or "route del" in c]


@pytest.mark.parametrize("move", MOVES)
def test_a_device_without_a_protocol_leaves_it_too(lab, move):
    before, former, after, new = MOVES[move]
    plain = {"protocols": [], "bgp_config": {}}
    apply(lab, **before, **plain)
    apply(lab, **after, **plain)
    assert at(lab, former) == (None if "vlan" in former else ("", []))
    assert at(lab, new) == ("", [f"{IP}/24"])
    assert not lab.docker


def test_it_leaves_what_only_its_container_still_has(lab):
    """An older version moved it, and wrote the new place into the row."""
    apply(lab)
    lab.db.update_device(D1, {"vlan": "40"})
    lab.kernel.run("ip link add link ens2f0 name vlan40 type vlan id 40".split())
    apply(lab, vlan="40")
    assert "vlan30" not in lab.kernel.links
    assert container(lab)[0] == "vlan40"


def test_the_vlans_on_the_former_card_stay_as_they_are(lab):
    """To take the card out of the table switches it off for a moment, and
    the VLANs of the other devices with it."""
    apply(lab, vlan="0")
    apply(lab, D2, interface="ens2f0")
    vlan, lab.kernel.commands[:] = at(lab, "vlan30"), []
    assert not left(apply(lab, vlan="0", interface="ens3f0"))
    assert at(lab, "ens2f0") == (VRF, [])
    assert at(lab, "vlan30") == vlan == (f"vrf-{D2}", [f"{OWN[D2]}/24"])
    assert not [c for c in lab.kernel.commands if "nomaster" in c]


def test_the_next_device_on_the_former_card_gets_it(lab, monkeypatch):
    third = "d3000000003"
    monkeypatch.setitem(CARDS, third, "ens2f0")
    monkeypatch.setitem(OWN, third, "203.0.113.1")
    apply(lab, vlan="0")
    apply(lab, D2, interface="ens2f0")
    apply(lab, vlan="0", interface="ens3f0")
    apply(lab, third, vlan="0")
    assert at(lab, "ens2f0") == (f"vrf-{third}", ["203.0.113.1/24"])
    assert at(lab, "ens3f0") == (VRF, [f"{IP}/24"])


def test_a_vlan_that_the_tunnel_of_another_device_goes_over_stays(lab):
    apply(lab)
    apply(lab, D2)
    lab.db.update_device(D2, {"vxlan_config": {
        "vni": 5000, "local_ip": OWN[D2], "remote_peers": ["10.9.9.9"], "underlay_interface": "vlan30"}})
    assert not left(apply(lab, vlan="40"))
    assert at(lab, "vlan30") == (VRF, [])


def test_a_vlan_with_something_on_top_stays(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(former_place.dpdk_bind_safety, "SYS_NET", str(tmp_path))
    for above in (VRF, "br0"):
        (tmp_path / "vlan30" / f"upper_{above}").mkdir(parents=True)
    apply(lab)
    apply(lab, vlan="40")
    assert at(lab, "vlan30") == (VRF, [])


def test_its_own_table_and_tunnel_on_top_keep_nothing(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(former_place.dpdk_bind_safety, "SYS_NET", str(tmp_path))
    for above in (VRF, "vx5000"):       # Linux shows the table of an interface so as well
        (tmp_path / "vlan30" / f"upper_{above}").mkdir(parents=True)
    monkeypatch.setattr(vxlan, "is_tunnel_of", lambda device_id, name: (device_id, name) == (D1, "vx5000"))
    apply(lab)
    apply(lab, vlan="40")
    assert "vlan30" not in lab.kernel.links


def test_the_new_vlan_on_the_former_card_does_not_keep_it(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(former_place.dpdk_bind_safety, "SYS_NET", str(tmp_path))
    for above in (VRF, "vlan30"):
        (tmp_path / "ens2f0" / f"upper_{above}").mkdir(parents=True)
    apply(lab, vlan="0")
    apply(lab)
    assert at(lab, "ens2f0") == ("", []) and at(lab, "vlan30") == (VRF, [f"{IP}/24"])


def test_a_vlan_that_the_row_of_another_device_names_stays(lab):
    """That one can be stopped, or be about to start."""
    apply(lab)
    lab.db.add_device({"device_id": D2, "device_name": D2, "interface": "ens2f0", "vlan": "30"})
    assert not left(apply(lab, vlan="40"))
    assert at(lab, "vlan30") == (VRF, [])


def test_a_vlan_of_another_card_with_the_name_of_the_former_one_stays(lab):
    """The row is of before a restart of the server; the VLAN is somebody else's."""
    lab.db.add_device({"device_id": D1, "device_name": D1, "interface": "ens2f0", "vlan": "30",
                       "ipv4_address": IP, "ipv4_mask": "24"})
    lab.kernel.run("ip link add link ens3f0 name vlan30 type vlan id 30".split())
    assert not left(apply(lab, vlan="40"))
    assert at(lab, "vlan30") == ("", [])


def test_the_interface_of_another_device_is_left_alone(lab):
    """The row still names it, but it is in the table of another one."""
    apply(lab)
    lab.kernel.links["vlan30"]["master"] = "vrf-other"
    apply(lab, vlan="40")
    assert at(lab, "vlan30") == ("vrf-other", [f"{IP}/24"])


def test_a_vlan_outside_of_the_table_with_another_address_stays(lab):
    plain = {"protocols": [], "bgp_config": {}}
    apply(lab, **plain)
    lab.kernel.links["vlan30"]["addresses"].append("10.7.7.7/24")
    apply(lab, vlan="40", **plain)
    assert at(lab, "vlan30") == ("", ["10.7.7.7/24"])


@pytest.mark.parametrize("vlan", ["30", "40"])
def test_nothing_goes_from_an_interface_that_the_server_needs(lab, monkeypatch, vlan):
    apply(lab)
    monkeypatch.setattr(lab.srv, "_server_needs", lambda names: set(names) & {"vlan30"})
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *_a: None)
    told = left(apply(lab, vlan=vlan, ipv4="203.0.113.1"))
    assert told == [f"Not all that the device had before could be removed: {IP}/24 stays on vlan30: "
                    "the server itself is reached over vlan30."]
    assert f"{IP}/24" in at(lab, "vlan30")[1]


def test_the_address_of_this_connection_stays(lab, monkeypatch):
    apply(lab)
    monkeypatch.setattr(lab.srv, "_this_connection", lambda: ("10.1.1.1", IP))
    monkeypatch.setattr(lab.srv, "_server_needs", lambda names: set())
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *_a: None)
    assert "the server is reached at it" in left(apply(lab, vlan="40", ipv4="203.0.113.1"))[0]
    assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])


def test_an_address_that_moves_with_the_device_is_never_kept(lab, monkeypatch):
    apply(lab)
    monkeypatch.setattr(lab.srv, "_this_connection", lambda: ("10.1.1.1", IP))
    monkeypatch.setattr(lab.srv, "_server_needs", lambda names: set())
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *_a: None)
    assert not left(apply(lab, vlan="40"))
    assert "vlan30" not in lab.kernel.links


# ---- another address ----

@pytest.mark.parametrize("new,mask", [("192.0.2.77", "24"), ("203.0.113.1", "24"), (IP, "30"), (IP, "16")])
def test_the_former_address_is_left(lab, new, mask):
    apply(lab, ipv4_gateway="192.0.2.254")
    lab.kernel.commands.clear()
    assert not left(apply(lab, ipv4=new, ipv4_mask=mask))
    assert at(lab, "vlan30") == (VRF, [f"{new}/{mask}"])
    assert container(lab) == ["vlan30", new, mask, "", new]
    gone = [c.replace("-4 ", "") for c in lab.kernel.commands if " del " in c]
    for wanted in (f"ip route del local {IP}/32 dev vlan30 vrf {VRF}",
                   f"ip route del default via 192.0.2.254 dev vlan30 vrf {VRF}",
                   "ip route del 192.0.2.254/32 dev vlan30", "ip neigh del 192.0.2.254 dev vlan30"):
        assert wanted in gone
    # the network of the new address stays
    assert (f"ip route del 192.0.2.0/24 dev vlan30 vrf {VRF}" in gone) is ((new, mask) != ("192.0.2.77", "24"))


def test_the_former_address_goes_with_any_mask(lab):
    """Linux can have it with another one than the row."""
    apply(lab)
    lab.kernel.links["vlan30"]["addresses"][:] = [f"{IP}/16"]
    apply(lab, ipv4="203.0.113.1")
    assert at(lab, "vlan30") == (VRF, ["203.0.113.1/24"])


@pytest.mark.parametrize("after,where,there", [
    ({"ipv4": "169.254.10.5"}, "ens2f0", (VRF, ["169.254.10.5/30"])),
    ({"ipv4": "169.254.10.1", "interface": "ens3f0"}, "ens2f0", ("", []))])
def test_a_former_address_in_169_254_goes_too(lab, after, where, there):
    """People use those between two routers. fe80:: is Linux's own."""
    apply(lab, vlan="0", ipv4="169.254.10.1", ipv4_mask="30")
    lab.kernel.links["ens2f0"]["addresses"].append("fe80::1/64")
    assert not left(apply(lab, vlan="0", ipv4_mask="30", **after))
    master, addresses = at(lab, where)
    assert (master, sorted(addresses)) == (there[0], sorted([*there[1], "fe80::1/64"]))


def test_an_address_that_linux_took_along_is_no_failure(lab):
    """An older version left both in one network, and Linux removes the second with the first."""
    apply(lab)
    apply(lab, D2)
    lab.docker[NAME].attrs["Config"]["Env"] += ["IP_ADDRESS=192.0.2.7"]
    lab.docker[NAME].attrs["Config"]["Env"].remove(f"IP_ADDRESS={IP}")
    lab.kernel.links["vlan30"]["addresses"][:] = ["192.0.2.7/24", f"{IP}/24"]
    assert not left(apply(lab, ipv4="192.0.2.9"))
    assert at(lab, "vlan30") == (VRF, ["192.0.2.9/24"])


def test_an_address_that_linux_does_not_remove_is_named(lab, monkeypatch):
    apply(lab)
    run = lab.kernel.run
    monkeypatch.setattr(former_place.subprocess, "run", lambda cmd, *a, **k: run(
        ["ip", "link", "show", "none"] if "del" in cmd and f"{IP}/24" in map(str, cmd) else cmd, *a, **k))
    told, = left(apply(lab, ipv4="203.0.113.1"))
    assert f"{IP}/24 could not be removed from vlan30: " in told


def test_an_address_that_is_switched_off_goes(lab):
    apply(lab, ipv6="2001:db8::1", ipv6_mask="64")
    assert at(lab, "vlan30")[1] == [f"{IP}/24", "2001:db8::1/64"]
    apply(lab)
    assert at(lab, "vlan30")[1] == [f"{IP}/24"] and container(lab)[3] == ""


def test_other_addresses_come_back(lab):
    """With the first address of a network Linux takes the others in it."""
    apply(lab)
    lab.kernel.links["vlan30"]["addresses"] += ["192.0.2.200/24", "10.7.7.7/24"]
    apply(lab, ipv4="203.0.113.1")
    assert sorted(at(lab, "vlan30")[1]) == ["10.7.7.7/24", "192.0.2.200/24", "203.0.113.1/24"]


def test_a_new_gateway_needs_no_new_container(lab):
    apply(lab, ipv4_gateway="192.0.2.254")
    made = lab.docker[NAME]
    lab.kernel.commands.clear()
    apply(lab, ipv4_gateway="192.0.2.253")
    assert lab.docker[NAME] is made
    assert "ip -4 route del 192.0.2.254/32 dev vlan30" in lab.kernel.commands
    assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])


@pytest.mark.parametrize("gateway,then", [("192.0.2.253", [f"ip route 0.0.0.0/0 192.0.2.253 vrf {VRF}"]), ("", [])])
def test_the_default_route_of_frr_goes_over_the_new_gateway_only(lab, gateway, then):
    """BGP sets it there. With both, half of the packets took the former one."""
    apply(lab, ipv4_gateway="192.0.2.254")
    frr = lab.docker[NAME]
    ran, config = [], f"vrf {VRF}\n ip route 0.0.0.0/0 192.0.2.254\n ip route 10.0.0.0/8 192.0.2.254\nexit-vrf\n"
    frr.exec_run = lambda cmd, *_a, **_k: ran.append(cmd) or types.SimpleNamespace(
        exit_code=0, output=config.encode())
    apply(lab, ipv4_gateway=gateway)
    told = [cmd[4::2] for cmd in ran if "configure terminal" in cmd and "0.0.0.0/0" in str(cmd)]
    assert told == [[f"no ip route 0.0.0.0/0 192.0.2.254 vrf {VRF}", *then]] and lab.docker[NAME] is frr
    # and none is made where BGP had set none
    ran.clear()
    config = "!"
    apply(lab, ipv4_gateway="192.0.2.252")
    assert not [cmd for cmd in ran if "0.0.0.0/0" in str(cmd)]


def tunnel(local_ip):
    return {"vni": 5000, "local_ip": local_ip, "remote_peers": ["10.9.9.9"]}


def test_an_address_that_a_tunnel_starts_at_stays(lab):
    apply(lab)
    apply(lab, D2)
    lab.db.update_device(D2, {"vxlan_config": tunnel(IP)})
    told = left(apply(lab, vlan="40", ipv4="203.0.113.1"))
    assert told and f"{IP}/24 stays on vlan30: the tunnel with VNI 5000 starts at it" in told[0]
    assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])


@pytest.mark.parametrize("new", ["192.0.2.77", "203.0.113.1"])
@pytest.mark.parametrize("who", ["its own tunnel", "another tunnel", "this connection", "the server"])
def test_an_address_that_is_needed_stays_in_any_network(lab, monkeypatch, who, new):
    """Apply also removes what else is in the network of the new address. It
    did so right after telling that this one stays."""
    monkeypatch.setattr(lab.srv.vxlan_utils, "ensure_vxlan_interface",
                        lambda *_a, **_k: {"success": True, "config": tunnel(IP), "interface": "vx5000"})
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *_a, **_k: None)
    monkeypatch.setattr(lab.srv, "_server_needs", lambda names: set(names) if who == "the server" else set())
    if who == "this connection":
        monkeypatch.setattr(lab.srv, "_this_connection", lambda: ("10.9.9.9", IP))
    own = {"vxlan_config": tunnel(IP)} if who == "its own tunnel" else {}
    apply(lab, **own)
    apply(lab, D2)
    if who == "another tunnel":
        lab.db.update_device(D2, {"vxlan_config": tunnel(IP)})
    assert f"{IP}/24 stays on vlan30: " in left(apply(lab, ipv4=new, **own))[0]
    assert sorted(at(lab, "vlan30")[1]) == sorted([f"{IP}/24", f"{new}/24"])
    apply(lab, ipv4=new, **own)         # the row does not have it any more
    assert sorted(at(lab, "vlan30")[1]) == sorted([f"{IP}/24", f"{new}/24"])


def test_the_same_for_ipv6(lab):
    v6 = {"ipv6": "2001:db8::1", "ipv6_mask": "64"}
    apply(lab, **v6)
    apply(lab, D2)
    lab.db.update_device(D2, {"vxlan_config": tunnel(v6["ipv6"])})
    for _again in range(2):
        apply(lab, ipv6="2001:db8::77", ipv6_mask="64")
        assert sorted(at(lab, "vlan30")[1]) == [f"{IP}/24", "2001:db8::1/64", "2001:db8::77/64"]
    lab.db.update_device(D2, {"vxlan_config": {}})
    apply(lab, ipv6="2001:db8::77", ipv6_mask="64")
    assert sorted(at(lab, "vlan30")[1]) == [f"{IP}/24", "2001:db8::77/64"]


@pytest.mark.parametrize("column", ["ipv4_address", "loopback_ipv4"])
def test_the_tunnel_of_a_device_with_that_address_itself_starts_there(lab, column):
    apply(lab)
    apply(lab, D2)
    lab.db.update_device(D2, {column: IP, "vxlan_config": tunnel(IP)})
    assert not left(apply(lab, vlan="40", ipv4="203.0.113.1"))
    assert "vlan30" not in lab.kernel.links


def test_a_device_without_ipv4_does_not_get_a_new_container_each_time(lab):
    """Its loopback is made from its id."""
    only_v6 = {"ipv4": "", "ipv6": "2001:db8::1", "ipv6_mask": "64"}
    apply(lab, **only_v6)
    made = lab.docker[NAME]
    assert made.environment["LOOPBACK_IPV4"]
    assert not left(apply(lab, **only_v6)) and lab.docker[NAME] is made


# ---- the loopback ----

@pytest.mark.parametrize("before,after,gone", [
    ({}, {"ipv4": "203.0.113.1"}, f"{IP}/32"),
    ({"loopback_ipv4": "10.255.0.1"}, {"loopback_ipv4": "10.255.0.2"}, "10.255.0.1/32"),
    ({"loopback_ipv4": "10.255.0.1"}, {}, "10.255.0.1/32"),
    ({"loopback_ipv6": "2001:db8:f::1"}, {}, "2001:db8:f::1/128")])
def test_the_former_loopback_goes(lab, before, after, gone):
    lab.kernel.links["lo"]["addresses"][:] = ["127.0.0.1/8", "::1/128", "10.0.0.9/32", gone]
    apply(lab, **before)
    assert not left(apply(lab, **after))
    assert lab.kernel.links["lo"]["addresses"] == ["127.0.0.1/8", "::1/128", "10.0.0.9/32"]
    env = lab.docker[NAME].environment
    assert env["LOOPBACK_IPV4"] == env["ROUTER_ID"] == (after.get("loopback_ipv4") or after.get("ipv4") or IP)
    assert "LOOPBACK_IPV6" not in env


@pytest.mark.parametrize("who", ["device", "tunnel"])
def test_a_loopback_that_something_else_needs_stays(lab, who):
    lab.kernel.links["lo"]["addresses"][:] = ["10.255.0.1/32"]
    apply(lab, loopback_ipv4="10.255.0.1")
    apply(lab, D2)
    lab.db.update_device(D2, {"loopback_ipv4": "10.255.0.1"} if who == "device" else {
        "vxlan_config": {"vni": 5000, "local_ip": "10.255.0.1", "remote_peers": ["10.9.9.9"]}})
    assert bool(left(apply(lab, loopback_ipv4="10.255.0.2"))) is (who == "tunnel")
    assert lab.kernel.links["lo"]["addresses"] == ["10.255.0.1/32"]


@pytest.mark.parametrize("own", ["10.255.0.1", "::ffff:10.255.0.1"])      # listening on 0.0.0.0, on ::
def test_the_loopback_this_connection_uses_stays(lab, monkeypatch, own):
    lab.kernel.links["lo"]["addresses"][:] = ["10.255.0.1/32"]
    apply(lab, loopback_ipv4="10.255.0.1")
    monkeypatch.setattr(lab.srv, "_this_connection", lambda: ("10.9.9.9", own))
    monkeypatch.setattr(lab.srv, "_server_needs", lambda names: set())
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *_a, **_k: None)
    assert "10.255.0.1/32 stays on lo: the server is reached at it" in left(apply(lab, loopback_ipv4="10.255.0.2"))[0]
    assert lab.kernel.links["lo"]["addresses"] == ["10.255.0.1/32"]


# ---- the container ----

def test_linux_is_left_alone_while_frr_still_has_it(lab):
    """FRR would set the address again."""
    apply(lab)
    old = lab.docker[NAME]
    remove = old.remove
    old.remove = lambda **_k: (_ for _ in ()).throw(RuntimeError("device or resource busy"))
    assert "its container could not be removed: device or resource busy" in left(apply(lab, vlan="40"))[0]
    assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])
    old.remove = remove
    assert not left(apply(lab, vlan="40"))
    assert "vlan30" not in lab.kernel.links and container(lab)[0] == "vlan40"


KINDS = {"BGP": {}, "plain": {"protocols": [], "bgp_config": {}}, **{mode: {
    "dhcp_config": server_of(mode), "dhcp_mode": mode, "protocols": ["DHCP"], "bgp_config": {}}
    for mode in ("client", "server")}}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("after,reason", [
    ({"vlan": "40"},
     "VLAN 40 could not be created on ens2f0: Error: 8021q: VLAN device already exists. The device stays on vlan30."),
    ({"vlan": "41"}, "VLAN interface vlan41 exists but is linked to a different parent interface."),
    ({"vlan": "42", "interface": "ens9f9"}, "The server has no interface ens9f9. The device stays on vlan30."),
    ({"interface": "ens9f9"}, "The server has no interface ens9f9. The device stays on vlan30."),
    ({"vlan": "0", "interface": "ens9f9"}, "The server has no interface ens9f9. The device stays on vlan30.")])
def test_nothing_changes_when_there_is_no_such_place(lab, monkeypatch, kind, after, reason):
    """The device was taken off its former place all the same, and ran nowhere."""
    forgotten = []
    monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", lambda *a: forgotten.append(a[2]))
    apply(lab, **KINDS[kind])
    lab.kernel.run("ip link add link ens3f0 name vlan41 type vlan id 41".split())
    lab.db.add_device({"device_id": D2, "device_name": D2, "interface": "ens3f0", "vlan": "41"})
    for vlan in ("40", "41"):       # under another name: Linux makes no second one
        lab.kernel.run(f"ip link add link ens2f0 name mine{vlan} type vlan id {vlan}".split())
    before = lab.db.get_device(D1), dict(lab.docker), at(lab, "vlan30")
    lab.dhcp.clear()
    if kind == "BGP":       # one goes to another network with the device
        after = {**after, "bgp_config": {**body(D1)["bgp_config"], "bgp_neighbor_ipv4": "203.0.113.2"}}
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(D1, **{**KINDS[kind], **after}))
    assert answer.status_code == 400 and reason in answer.get_json()["error"]
    after = lab.db.get_device(D1), dict(lab.docker), at(lab, "vlan30")
    assert [k for k in after[0] if after[0][k] != before[0][k]] in ([], ["updated_at"])
    assert after[1:] == before[1:] and not lab.dhcp and not forgotten


def test_the_former_neighbor_goes_with_a_move_that_works(lab, monkeypatch):
    forgotten = []
    monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", lambda *a: forgotten.append(a[2]))
    apply(lab)
    apply(lab, vlan="40", bgp_config={**body(D1)["bgp_config"], "bgp_neighbor_ipv4": "203.0.113.2"})
    assert forgotten == [["192.0.2.2"]]


@pytest.mark.parametrize("already", ["", "there", "in use"])
@pytest.mark.parametrize("card,name", [("ens2f0", "vlan40"), ("ens3f0", "vlan40"), ("ens2f0", "vlan40-ens2f0")])
def test_a_refused_move_leaves_no_new_vlan(lab, monkeypatch, card, name, already):
    """The former neighbor could not be removed, so the device stays."""
    apply(lab)
    if name != "vlan40":        # another device has the usual name, on the other card
        apply(lab, D2, vlan="40")
    if already == "there":
        lab.kernel.run(f"ip link add link {card} name {name} type vlan id 40".split())
        monkeypatch.setattr(lab.srv, "_server_needs", set)

    def refuse(*_a):
        if already == "in use":
            lab.kernel.links[name]["addresses"].append("203.0.113.9/24")
        assert name in lab.kernel.links
        return {"error": "FRR refused"}, 500
    monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", refuse)
    before = lab.db.get_device(D1)
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(
        D1, interface=card, vlan="40", bgp_config={**body(D1)["bgp_config"], "bgp_neighbor_ipv4": "203.0.113.2"}))
    assert (answer.status_code, answer.get_json()) == (500, {"error": "FRR refused"})
    assert (name in lab.kernel.links) is bool(already)
    assert lab.db.get_device(D1)["vlan"] == before["vlan"] and at(lab, "vlan30") == (VRF, [f"{IP}/24"])


@pytest.mark.parametrize("card", ["ens2f0", "ens3f0"])
@pytest.mark.parametrize("kind", ["client", "plain"])
def test_a_refused_move_leaves_the_vlan_that_another_device_took(lab, monkeypatch, kind, card):
    """FRR hangs for 8 seconds, and a device without an address comes to the
    same VLAN meanwhile, or to that of its own card."""
    apply(lab)
    name = {"ens2f0": "vlan40"}.get(card, f"vlan40-{card}")
    def refuse(*_a):
        monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", lambda *_a: None)
        apply(lab, D2, **{**KINDS[kind], "interface": card, "vlan": "40", "ipv4": ""})
        assert lab.kernel.links[name]["below"] == card
        assert lab.kernel.links["vlan40"]["below"] == "ens2f0"      # still that of the first one
        return {"error": "FRR did not answer"}, 500
    monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", refuse)
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(
        D1, vlan="40", bgp_config={**body(D1)["bgp_config"], "bgp_neighbor_ipv4": "203.0.113.2"}))
    assert (answer.status_code, answer.get_json()) == (500, {"error": "FRR did not answer"})
    assert lab.kernel.links[name]["below"] == card and str(lab.db.get_device(D2)["vlan"]) == "40"
    assert name == "vlan40" or "vlan40" not in lab.kernel.links


def test_a_new_vlan_stays_when_the_devices_are_unknown(lab):
    apply(lab)
    lab.kernel.run("ip link add link ens2f0 name vlan40 type vlan id 40".split())
    def broken():
        raise RuntimeError("database is locked")
    former_place.take_back("vlan40", D1, "ens2f0", broken)
    assert "vlan40" in lab.kernel.links
    former_place.take_back("vlan40", D1, "ens2f0", list)
    assert "vlan40" not in lab.kernel.links


def test_force_apply_removes_nobody_for_a_place_that_is_not_there(lab):
    apply(lab)
    lab.db.add_device({"device_id": D2, "device_name": D2, "interface": "ens9f9", "vlan": "40"})
    for force in (False, True):
        answer = lab.srv.app.test_client().post(
            "/api/device/apply", json=body(D1, interface="ens9f9", vlan="40", force=force))
        assert (answer.status_code, answer.get_json()) == (
            400, {"error": "The server has no interface ens9f9. The device stays on vlan30."})
    assert lab.db.get_device(D2) and at(lab, "vlan30") == (VRF, [f"{IP}/24"])


@pytest.mark.parametrize("slow,stays", [("link show ens2f0", False), ("link show vlan40", False), ("link add", True)])
def test_a_linux_that_does_not_answer(lab, monkeypatch, slow, stays):
    """In plain words, and only when there is no new place."""
    apply(lab)
    run = lab.kernel.run
    def slowly(cmd, *a, **k):
        if f" {slow}" in " ".join(map(str, cmd)) and not (slow == "link show vlan40" and "vlan40" not in lab.kernel.links):
            raise subprocess.TimeoutExpired(cmd, 5)
        return run(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", slowly)
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(D1, vlan="40"))
    monkeypatch.setattr(subprocess, "run", run)
    if stays:
        assert (answer.status_code, answer.get_json()["error"]) == (
            400, "VLAN 40 could not be created on ens2f0: the server did not answer in time. The device stays on vlan30.")
        assert at(lab, "vlan30") == (VRF, [f"{IP}/24"]) and "vlan40" not in lab.kernel.links
    else:
        assert answer.status_code == 200 and "vlan40" in lab.kernel.links


@pytest.mark.parametrize("hangs", [True, False])
def test_a_device_without_a_protocol_does_not_wait_for_docker(lab, monkeypatch, hangs):
    plain, asked = {"protocols": [], "bgp_config": {}}, []
    apply(lab, **plain)
    def slow(**kw):
        asked.append(kw)
        raise TimeoutError("read timed out")
    if hangs:
        monkeypatch.setattr("docker.from_env", slow)
    assert not left(apply(lab, vlan="40", **plain))
    assert "vlan30" not in lab.kernel.links and at(lab, "vlan40") == ("", [f"{IP}/24"])
    assert asked == [{"timeout": 5}] * hangs


@pytest.mark.parametrize("fails", [False, True])
def test_the_container_of_a_protocol_that_was_unticked_goes_with_the_usual_patience(lab, monkeypatch, fails):
    """Docker needs more than the 5 seconds to stop a container that runs."""
    import docker
    apply(lab)
    lab.db.update_device(D1, {"protocols": [], "bgp_config": {}})
    client, plain = docker.from_env(), {"protocols": [], "bgp_config": {}}

    def short(**kw):
        def get(name):
            there = client.containers.get(name)
            def too_slow(**_kw):
                raise TimeoutError("Read timed out")
            return types.SimpleNamespace(**{**vars(there), "remove": too_slow})
        return types.SimpleNamespace(containers=types.SimpleNamespace(get=get)) if kw.get("timeout") else client

    def refused(**_kw):
        raise RuntimeError("removal is already in progress")
    monkeypatch.setattr("docker.from_env", short)
    if fails:
        monkeypatch.setattr(lab.docker[NAME], "remove", refused)
    told = left(apply(lab, vlan="40", **plain))
    if fails:
        assert "its container could not be removed: removal is already in progress" in told[0]
        assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])
    else:
        assert not told and "vlan30" not in lab.kernel.links
        assert NAME not in lab.docker or container(lab)[0] == "vlan40"


def test_one_with_a_protocol_is_not_cleaned_up_without_docker(lab, monkeypatch):
    apply(lab)
    def broken(_self):
        raise RuntimeError("docker is broken")
    monkeypatch.setattr("utils.frr_docker.FRRDockerManager.__init__", broken)
    assert "its container could not be removed: docker is broken" in left(apply(lab, vlan="40"))[0]
    assert at(lab, "vlan30") == (VRF, [f"{IP}/24"])


@pytest.fixture
def configured(lab, monkeypatch):
    seen, restored = [], []
    monkeypatch.setattr(lab.srv, "_configure_routing_protocols", lambda **kw: seen.append(kw) or {
        label: {"success": True} for label in ("bgp", "ospf", "isis")})
    monkeypatch.setattr(lab.srv, "_restore_ospf_route_pools", lambda *a: restored.append("ospf"))
    monkeypatch.setattr(lab.srv, "_restore_lost_bgp_route_pools", lambda *a: restored.append("bgp"))
    lab.restored = restored
    return seen


OSPF = {"area_id": "0.0.0.0", "ipv4_enabled": True, "interface": "ens2f0"}
ISIS = {"area_id": "49.0001.0000.0000.0001.00", "level": "Level-2", "interface": "ens2f0"}


def test_the_new_container_gets_the_protocols_that_the_request_does_not_name(lab, configured):
    apply(lab, vlan="0", protocols=["BGP", "OSPF", "IS-IS"], ospf_config=OSPF, isis_config=ISIS)
    configured.clear()
    lab.restored.clear()
    row = lab.db.get_device(D1)
    post(lab, "/api/device/apply", {"device_id": D1, "device_name": D1, "interface": "ens3f0",
                                    "vlan": "0", "ipv4": IP, "ipv4_mask": "24"})
    assert at(lab, "ens3f0") == (VRF, [f"{IP}/24"]) and container(lab)[0] == "ens3f0"
    sent, = configured
    assert sent["bgp_config"] == row["bgp_config"] and sent["isis_restore"]
    # On the card the device is on now, and that is stored as well.
    after = lab.db.get_device(D1)
    for key in ("ospf_config", "isis_config"):
        assert sent[key] == {**row[key], "interface": "ens3f0"} == after[key]
    assert after["protocols"] and after["bgp_config"] == row["bgp_config"]
    assert lab.restored == ["bgp", "ospf"]


@pytest.mark.parametrize("mentioned", [True, False])
def test_isis_leaves_the_vlan_with_the_device(lab, monkeypatch, mentioned):
    """Its settings name the VLAN; Bulk Edit changes only that of the device."""
    from utils.isis import resolve_isis_interface
    isis = {**ISIS, "interface": "vlan30"}
    apply(lab, protocols=["BGP", "IS-IS"], isis_config=isis)
    ran_on = []
    monkeypatch.setattr(lab.srv, "_configure_routing_protocols", lambda **kw: ran_on.append(
        resolve_isis_interface(kw["isis_config"], lab.db.get_device(D1))) or {})
    sent = body(D1, vlan="0", protocols=["BGP", "IS-IS"], isis_config=isis)
    post(lab, "/api/device/apply", sent if mentioned else {
        key: sent[key] for key in sent if key not in ("protocols", "bgp_config", "isis_config")})
    assert ran_on == ["ens2f0"] and "vlan30" not in lab.kernel.links


@pytest.mark.parametrize("gateway", ["192.0.2.254", ""])
def test_the_new_container_gets_the_default_route_as_well(lab, configured, gateway):
    """Only a BGP Apply sets it, and a script can do without one."""
    apply(lab, ipv4_gateway=gateway)
    post(lab, "/api/device/apply", {"device_id": D1, "device_name": D1, "interface": "ens2f0", "vlan": "40",
                                    "ipv4": IP, "ipv4_mask": "24", "ipv4_gateway": gateway})
    assert bool([c for c in lab.docker[NAME].ran if f"ip route 0.0.0.0/0 {gateway or ''}" in c]) is bool(gateway)


def test_a_device_with_a_tunnel_gets_no_default_route(lab, configured, monkeypatch):
    monkeypatch.setattr(lab.srv.vxlan_utils, "ensure_vxlan_interface",
                        lambda *_a, **_k: {"success": True, "config": tunnel(IP), "interface": "vx5000"})
    apply(lab)
    apply(lab, vlan="40", ipv4_gateway="192.0.2.254", vxlan_config=tunnel(IP))
    assert not [c for c in lab.docker[NAME].ran if "ip route 0.0.0.0/0" in c]


@pytest.mark.parametrize("row,asked,then", [
    ("192.0.2.253", "192.0.2.254", "192.0.2.253"),      # Bulk Edit changed only one of the two that the client sends
    ("", "192.0.2.254", "192.0.2.254")])                # a script can name it only there
def test_bgp_sets_the_gateway_that_the_device_has_now(lab, row, asked, then):
    apply(lab, ipv4_gateway=row)
    lab.docker[NAME].ran.clear()
    lab.srv._add_default_route(D1, D1, asked)
    assert [then in c for c in lab.docker[NAME].ran if "ip route 0.0.0.0/0" in c] == [True]


@pytest.mark.parametrize("path", ["configure_bgp_for_device", "/api/device/bgp/configure"])
def test_bgp_does_not_start_at_the_former_address(lab, monkeypatch, path):
    """The client sends it until BGP is edited."""
    from utils import bgp, frr_docker
    here = {"ipv4": "203.0.113.1", "ipv6": "2001:db8:2::1"}
    apply(lab, ipv6="2001:db8::1")
    apply(lab, vlan="40", **here)
    config = {**body(D1)["bgp_config"], "ipv6_enabled": True, "bgp_neighbor_ipv6": "2001:db8:2::2",
              "bgp_neighbor_ipv4": "203.0.113.2",
              "bgp_update_source_ipv4": IP, "bgp_update_source_ipv6": "2001:db8::1"}
    lab.docker[NAME].ran.clear()
    neighbors = []
    monkeypatch.setattr(lab.srv, "_bgp_drop_neighbors", lambda *_a, **_k: None)
    monkeypatch.setattr(frr_docker, "configure_bgp_neighbor", lambda _id, one, *_a: neighbors.append(one) or True)
    if path[0] == "/":
        post(lab, path, {"device_id": D1, "device_name": D1, "interface": "ens2f0", "vlan": "40", **here,
                         "bgp_config": config})
        assert {one["protocol"]: one["update_source"] for one in neighbors} == here
    else:
        assert bgp.configure_bgp_for_device(D1, config, "203.0.113.1/24", "2001:db8:2::1/64", D1)
    sent = "\n".join(lab.docker[NAME].ran)
    for own, neighbor in ((here["ipv4"], "203.0.113.2"), (here["ipv6"], "2001:db8:2::2")):
        assert f"neighbor {neighbor} update-source {own}" in sent
    assert f"update-source {IP}" not in sent and "update-source 2001:db8::1" not in sent


@pytest.mark.parametrize("vlan,runs_on", [(None, "vlan30"), ("0", "ens2f0"), (0, "ens2f0"), ("40", "vlan40")])
def test_isis_of_a_device_that_has_no_row_yet(lab, monkeypatch, vlan, runs_on):
    """Without a VLAN in the request nothing is known about it."""
    from utils import isis
    ran_on = []
    monkeypatch.setattr(isis, "configure_isis_neighbor", lambda _id, config, *_a, **_k: ran_on.append(
        config["interface"]) or True)
    monkeypatch.setattr(isis, "wait_for_isisd", lambda *_a, **_k: True)
    lab.srv.app.test_client().post("/api/device/isis/configure", json={
        "device_id": D1, "device_name": D1, "interface": "ens2f0", "isis_config": {**ISIS, "interface": "vlan30"},
        **({} if vlan is None else {"vlan": vlan})})
    assert ran_on == [runs_on]


def test_a_request_with_the_former_card_in_ospf_and_isis(lab, configured):
    apply(lab, vlan="0")
    apply(lab, vlan="0", interface="ens3f0", ospf_config=dict(OSPF), isis_config=dict(ISIS))
    row = lab.db.get_device(D1)
    for key in ("ospf_config", "isis_config"):
        assert configured[-1][key]["interface"] == row[key]["interface"] == "ens3f0"


def test_no_protocol_comes_back_without_a_new_container(lab, configured):
    apply(lab)
    configured.clear()
    post(lab, "/api/device/apply", {"device_id": D1, "device_name": D1, "interface": "ens2f0",
                                    "vlan": "30", "ipv4": IP, "ipv4_mask": "24"})
    assert not any(call["bgp_config"] for call in configured) and not lab.restored[1:]


def test_a_stopped_device_does_not_run_after_that(lab, configured):
    apply(lab)
    lab.docker[NAME].status = "exited"
    configured.clear()
    post(lab, "/api/device/apply", {"device_id": D1, "device_name": D1, "interface": "ens2f0",
                                    "vlan": "40", "ipv4": IP, "ipv4_mask": "24"})
    assert not lab.docker and not configured and "vlan30" not in lab.kernel.links


# ---- DHCP ----

@pytest.mark.parametrize("mode", ["client", "server"])
def test_dhcp_is_stopped_where_it_was(lab, mode):
    dhcp = {"dhcp_config": server_of(mode), "dhcp_mode": mode, "protocols": ["DHCP"], "bgp_config": {}}
    apply(lab, **dhcp)
    lab.dhcp.clear()
    assert not left(apply(lab, vlan="40", **dhcp))
    assert lab.dhcp == [("stop", "vlan30"), ("ensure", "vlan40")]
    assert "vlan30" not in lab.kernel.links
    assert container(lab, NAME if mode == "server" else f"dhcp-frr-{D1}")[0] == "vlan40"
    row = lab.db.get_device(D1)
    assert row["dhcp_mode"] == mode and not lab.srv._dhcp_left(row)
    lab.dhcp.clear()
    apply(lab, vlan="40", **dhcp)
    assert lab.dhcp == [("ensure", "vlan40")]


def test_the_lease_of_a_client_is_no_former_address(lab):
    dhcp = KINDS["client"]
    lease = {"ipv4_address": "192.0.2.50", "ipv4_mask": "24", "ipv4_gateway": "192.0.2.254", "ipv6_gateway": "fe80::1"}
    apply(lab, **dhcp)
    lab.db.update_device(D1, lease)
    lab.kernel.links["vlan30"]["addresses"].append("192.0.2.50/24")
    made = lab.docker[f"dhcp-frr-{D1}"]
    lab.kernel.commands.clear()
    apply(lab, **dhcp)
    assert lab.docker[f"dhcp-frr-{D1}"] is made and at(lab, "vlan30")[1] == ["192.0.2.50/24"]
    # The router says only now and then where the default route goes.
    assert not [c for c in lab.kernel.commands if "route del" in c]
    lab.db.update_device(D1, lease)
    apply(lab)                          # no client any more
    assert f"ip -6 route del default via fe80::1 dev vlan30 vrf {VRF}" in lab.kernel.commands


@pytest.mark.parametrize("path", ["apply", "stop"])
def test_dhcp_that_could_not_be_stopped_there_is_tried_again(lab, monkeypatch, path):
    dhcp = {"dhcp_config": server_of("server"), "dhcp_mode": "server", "protocols": ["DHCP"], "bgp_config": {}}
    apply(lab, **dhcp)
    stop = lab.srv.stop_dhcp_services
    monkeypatch.setattr(lab.srv, "stop_dhcp_services", lambda *_a, **_k: 1 / 0)
    assert "dhcp_not_stopped" in [w["code"] for w in apply(lab, vlan="40", **dhcp)["warnings"]]
    monkeypatch.setattr(lab.srv, "stop_dhcp_services", stop)
    lab.dhcp.clear()
    post(lab, f"/api/device/{path}", body(D1, vlan="40", **dhcp))
    assert ("stop", "vlan30") in lab.dhcp
    assert not lab.srv._dhcp_left(lab.db.get_device(D1))


def test_dhcp_is_not_stopped_on_a_vlan_that_another_device_has_by_now(lab, monkeypatch):
    lab.srv.device_db.add_device({"device_id": D1, "device_name": D1, "interface": "ens2f0", "vlan": "40"})
    apply(lab, D2, interface="ens2f0", vlan="30")
    assert lab.srv._stop_former_dhcp(D1, {"client": {"interface": "vlan30", "config": {}}}) == {}
    assert not lab.dhcp
    assert lab.srv._stop_former_dhcp(D1, {"client": {"interface": "vlan31", "config": {}}}) == {}
    assert lab.dhcp == [("stop", "vlan31")]


# ---- the address that BGP starts at, and Device Start ----

def test_bgp_starts_at_the_address_the_device_has_now(lab):
    apply(lab)
    apply(lab, ipv4="203.0.113.1")
    def source(of, own="203.0.113.1/24", loopback="10.255.0.1"):
        return bgp_update_source({"bgp_update_source_ipv4": of}, "ipv4", D1, own, loopback)
    assert source(IP) == "203.0.113.1"                      # the client still sends the former one
    assert source("203.0.113.1") == "203.0.113.1"
    assert source("10.255.0.1") == "10.255.0.1"             # FRR may not have set it yet
    assert source("") == "" and source(IP, own=None) == IP
    lab.kernel.links["lo"]["addresses"].append("10.255.0.9/32")
    assert source("10.255.0.9") == "10.255.0.9"             # one of the server
    lab.kernel.links["vlan30"]["addresses"].append("203.0.113.9/24")
    assert source("203.0.113.9") == "203.0.113.9"
    apply(lab, D2)
    assert source(OWN[D2]) == "203.0.113.1"                 # nobody gets there from this VRF


def test_bgp_keeps_its_source_when_linux_does_not_tell(monkeypatch):
    def broken(*_a, **_k):
        raise FileNotFoundError("ip")
    monkeypatch.setattr(former_place.subprocess, "run", broken)
    assert bgp_update_source({"bgp_update_source_ipv4": IP}, "ipv4", D1, "203.0.113.1", "") == IP


def test_start_gives_the_address_the_mask_of_the_device(lab):
    apply(lab, vlan="0", ipv4_mask="30", ipv6="2001:db8::1", ipv6_mask="126")
    post(lab, "/api/device/start", {"device_id": D1, "device_name": D1, "interface": "ens2f0",
                                    "vlan": "0", "ipv4": IP, "ipv6": "2001:db8::1"})
    assert sorted(at(lab, "ens2f0")[1]) == [f"{IP}/30", "2001:db8::1/126"]


# ---- what it had ----

def test_find_is_empty_for_a_device_that_stayed(lab):
    row = {"interface": "TG 0 - Port: ens2f0", "vlan": 30, "ipv4_address": IP, "ipv4_mask": 24,
           "loopback_ipv4": "10.255.0.1", "ipv4_gateway": "192.0.2.254"}
    now = former_place.place("vlan30", "ens2f0", "30", [(IP, "255.255.255.0"), ("", "")],
                             ["10.255.0.1", None], ["192.0.2.254", ""])
    assert former_place.find(row, [], now) == []
    old = types.SimpleNamespace(attrs={"Config": {"Env": ["INTERFACE=vlan30-ens2f0", f"IP_ADDRESS={IP}"]}})
    assert former_place.find(row, [old], now) == []         # only another name, see remove_former_container()
    # Linux had not told which of its two names the VLAN has
    second = former_place.place("vlan30-ens3f0", "ens3f0", "30", [(IP, "24")], [])
    assert former_place.find({"interface": "ens3f0", "vlan": 30, "ipv4_address": IP, "ipv4_mask": 24}, [], second) == []
