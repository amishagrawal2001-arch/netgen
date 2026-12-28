"""VXLAN with BGP EVPN, as a lab with FRR 8.5 and a second router showed it:
which addresses, VLANs and BGP instances a tunnel may touch."""
import json
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401
from tests.test_admin_console_devices import OPERATOR, changes, lab  # noqa: F401
from tests.test_server_stays_reachable import (  # noqa: F401
    TUNNEL, make, running, touched)
from tests.test_v05428_apply_tells_the_truth import DEVICE_ID, _apply, _start, rig  # noqa: F401
from utils import bgp, vxlan

PLAIN = {**TUNNEL, "vlan_id": None}
VRF = "vrf-d1"
OURS = ["metric", str(240 << 24)]


class Ways:
    """The addresses of the cards and the routes, as `ip` handles them."""
    def __init__(self):
        self.addresses, self.routes = {}, []

    def __call__(self, cmd):
        if cmd[:4] == ["ip", "-o", "addr", "show"]:
            return "".join(f"4: {cmd[-1]}    inet{'6' * (':' in a)} {a} scope global {cmd[-1]}\\  valid_lft forever\n"
                           for a in self.addresses.get(cmd[-1], ()))
        family = cmd[1][1:] if cmd[1:2] in (["-4"], ["-6"]) else ""
        cmd = ["ip", *cmd[2:]] if family else cmd
        if cmd[:2] != ["ip", "route"]:
            return None
        words = cmd[3:]
        if words[:1] == ["vrf"]:
            words = words[2:]
        said = {k: v for k, v in zip(words[1::2], words[2::2])}
        boot = said.pop("proto", "") == "boot"
        mine = [r for r in self.routes if r[0] == words[0] and (not boot or "proto" not in r[1])
                and said.items() <= r[1].items()]
        if cmd[2] == "show":
            if ":" in words[0] and family != "6":
                return ""       # iproute2 has IPv4 in mind, whatever the address is
            return "".join(r[0].split("/")[0] + "".join(f" {k} {v}" for k, v in r[1].items()) + "\n" for r in mine)
        if cmd[2] == "del":
            assert mine, cmd        # without a metric Linux takes the lowest
            self.routes.remove(min(mine, key=lambda r: int(r[1].get("metric", 0))))
        else:
            self.routes[:] = [r for r in self.routes if r[0] != words[0] or r[1].get("metric") != said.get("metric")]
            self.routes.append((words[0], said))
        return ""


@pytest.fixture
def host(running, monkeypatch):  # noqa: F811
    running.vtysh = []
    monkeypatch.setattr(vxlan, "_run_vtysh",
                        lambda _m, _c, lines: running.vtysh.append(list(lines)))
    running.where = {"container_name": "c", "frr_manager": running.frr}
    running.ways, run = Ways(), running.container.exec_run

    def exec_run(cmd, **kw):
        said = running.ways([str(word) for word in cmd])
        if said is None:
            return run(cmd, **kw)
        running.host.commands.append(list(cmd))
        return SimpleNamespace(exit_code=0, output=said.encode())
    running.container.exec_run = exec_run
    monkeypatch.setattr(vxlan, "_made", {})
    return running


def ran(host):
    return [" ".join(c) for c in host.host.commands]


# ---- addresses ----

@pytest.mark.parametrize("config", [PLAIN, TUNNEL], ids=["plain", "vlan"])
def test_only_the_svi_gets_an_address(host, config):
    """A second address in the network of local_ip, on a pair of interfaces
    that leads nowhere, would take the server's own route to that network."""
    assert make(host, config, **host.where)["success"]
    svi = "svi5000" if config["vlan_id"] else "br5000"
    assert [c for c in changes(host) if c.startswith("ip addr add")] == [
        f"ip addr add 10.0.19.136/24 dev {svi}"]


# ---- the VLAN of the tunnel ----

def test_the_bridge_sends_to_its_vlan_interface_with_the_tag(host):
    """`untagged` took the tag off, and svi5000 never got a frame. `pvid` is
    for a stream on br5000, whose frames have no tag."""
    make(host, TUNNEL, **host.where)
    assert [c for c in ran(host) if "bridge vlan add" in c and "self" in c] == [
        "bridge vlan add vid 100 dev br5000 self pvid"]
    for port in ("veth5000", "vx5000-d1"):
        assert f"bridge vlan add vid 100 dev {port} pvid untagged" in ran(host)


def test_a_bridge_that_is_the_svi_itself_gets_frames_without_the_tag(host):
    host.host.answer("ip", "link", "add", "svi5000", code=2, err="no")
    make(host, TUNNEL, **host.where)
    self_port = [c for c in ran(host) if "bridge vlan add" in c and "self" in c]
    assert self_port[-1] == "bridge vlan add vid 100 dev br5000 self pvid untagged"
    assert "ip addr add 10.0.19.136/24 dev br5000" in ran(host)


def test_the_vlan_of_a_card_with_the_same_number_is_left_alone(host):
    """vlan100 of the device, or of another one, became the SVI: it lost its
    address, and was deleted with the tunnel."""
    host.vlans["vlan100"] = "ens2f0"
    make(host, TUNNEL, **host.where)
    host.vlans["br5000"] = "x"
    vxlan.tear_down_vxlan_interface("d1", TUNNEL, **host.where)
    assert touched(host, "vlan100") == []
    assert touched(host, "svi5000") and "ip link del br5000" in changes(host)


def test_frr_forgets_the_interfaces_of_a_removed_tunnel(host):
    """It kept their address and set it again on the next one of that name."""
    vxlan.tear_down_vxlan_interface("d1", TUNNEL, **host.where)
    said = [line for lines in host.vtysh for line in lines]
    for name in ("svi5000", "br5000", "vx5000-d1"):
        assert f"no interface {name}" in said


# ---- the way out ----

@pytest.mark.parametrize("vlans, config, card", [
    ({}, {}, "ens2f0"),
    ({}, {"underlay_route_interface": "ens2f0"}, "ens2f0"),
    ({"vlan30": "ens2f0"}, {"underlay_route_interface": "vlan30@ens2f0"}, "vlan30"),
    ({"vlan30": "ens9", "vlan30-ens2f0": "ens2f0"},
     {"underlay_route_interface": "vlan30@ens2f0"}, "vlan30-ens2f0"),
    # chosen in the request
    ({"vlan30": "ens9", "vlan30-ens2f0": "ens2f0"},
     {"underlay_interface": "vlan30-ens2f0",
      "underlay_route_interface": "vlan30@ens2f0"}, "vlan30-ens2f0"),
    ({"vlan30": "ens2f0"}, {"underlay_interface": "ens9",
                            "underlay_route_interface": "vlan30@ens2f0"}, "ens9"),
    ({"vlan30": "ens2f0"}, {"underlay_interface": "vlan30",
                            "underlay_route_interface": "vlan30"}, "vlan30"),
])
def test_the_tunnel_goes_out_where_the_device_has_its_address(
        host, vlans, config, card):
    """Over the card itself the packets of a device on a VLAN had no tag."""
    host.vlans.update(vlans)
    made = make(host, {**PLAIN, **config}, **host.where)
    assert made["success"], made
    add = next(c for c in changes(host) if "type vxlan" in c)
    assert f" dev {card} " in add
    # the client shows the card
    assert made["config"]["underlay_interface"] == {**PLAIN, **config}["underlay_interface"]
    assert [c for c in changes(host) if c.startswith("ip route replace")] == [
        f"ip route replace 192.0.2.2/32 dev {card} metric {240 << 24}"]


NEAR = {"vlan10": ["10.1.0.2/24", "2001:db8:1::2/64"]}
VIA = {"device_gateway": "10.1.0.1"}


@pytest.mark.parametrize("config, peer, way", [
    # on the link: Linux knows the network
    (VIA, "10.1.0.9", None), ({}, "2001:db8:1::9", None),
    # a router that gives no ARP answer for its loopback in that network
    ({**VIA, "underlay_gateway": "10.1.0.3"}, "10.1.0.9", ["via", "10.1.0.3"]),
    ({"underlay_gateway": "10.1.0.9"}, "10.1.0.9", []),
    # both ends are loopbacks of one /24, which is not the network of the card
    (VIA, "192.0.2.2", ["via", "10.1.0.1"]), ({**VIA, "underlay_gateway": "10.1.0.3"}, "192.0.2.2", ["via", "10.1.0.3"]),
    ({"device_gateway": "2001:db8:1::1"}, "2001:db8:2::2", ["via", "2001:db8:1::1"]),
    ({**VIA, "local_prefix_len": "24"}, "192.0.2.2", []),
    ({"underlay_gateway": "10.1.0.3", "local_prefix_len": "24"}, "192.0.2.2", ["via", "10.1.0.3"]),
    # no gateway
    ({}, "192.0.2.2", []), ({"device_learns_routes": True}, "192.0.2.2", None),
    ({**VIA, "device_learns_routes": True}, "192.0.2.2", ["via", "10.1.0.1"])])
@pytest.mark.parametrize("vrf", [[], ["vrf", VRF]])
def test_the_way_to_a_peer(host, monkeypatch, config, peer, way, vrf):
    """In the VRF of the device, which has no default route. An on-link route
    to a peer behind a router, or one over that of OSPF, led nowhere."""
    monkeypatch.setattr(vxlan, "_device_vrf_args", lambda _c: vrf)
    host.vlans["vlan10"] = "ens2f0"
    host.ways.addresses = NEAR
    sent = {**PLAIN, "underlay_interface": "vlan10", "local_ip": "2001:db8::1" if ":" in peer else "192.0.2.1",
            "remote_peers": [peer], **config}
    host_route = f"{peer}/{128 if ':' in peer else 32}"
    want = [] if way is None else [" ".join(["ip route replace", *vrf, host_route, *way, "dev vlan10", *OURS])]
    for wanted in (want, []):       # nothing to do the second time
        host.host.commands.clear()
        assert make(host, sent, **host.where)["success"]
        assert [c for c in changes(host) if c.startswith("ip route")] == wanted
    # the one of OSPF, and the one of an older version, which had no metric
    learned = (host_route, {"via": "10.1.0.9", "dev": "vlan10", "proto": "ospf", "metric": "20"})
    host.ways.routes += [learned, (host_route, {"via": "10.1.0.77", "dev": "vlan10"})]
    make(host, sent, **host.where)
    left = [r for r in host.ways.routes if r != learned]
    assert learned in host.ways.routes and [r[1].get("metric") for r in left] == [OURS[1]] * len(want)


@pytest.mark.parametrize("device, local_ip, peer, way", [
    # the mask was 16, or the device had 10.1.0.2/24
    ("10.1.0.2/24", "10.1.0.2", "10.1.5.9", ["via", "10.1.0.1"]), ("10.1.0.2/24", "192.0.2.1", "10.1.5.9", ["via", "10.1.0.1"]),
    ("10.2.0.2/24", "192.0.2.1", "10.1.0.9", ["via", "10.1.0.1"]), ("10.1.0.2/24", "192.0.2.1", "10.1.0.9", None),
    ("2001:db8:2::2/64", "2001:db8::1", "2001:db8:1::9", ["via", "2001:db8:1::1"]),
    # from an address of the server on that card, or a DHCP client
    ("10.2.0.2/24", "10.1.0.2", "10.1.0.9", None), ("", "192.0.2.1", "10.1.5.9", None)])
def test_a_former_address_on_the_card_is_not_the_network_of_the_device(host, device, local_ip, peer, way):
    """Apply leaves it there. A peer behind the gateway got no route, and the
    packets went out on the link."""
    host.ways.addresses = {"ens2f0": ["10.1.0.2/16", "10.1.0.2/24", "2001:db8:1::2/64"]}
    gateway = "2001:db8:1::1" if ":" in peer else "10.1.0.1"
    assert make(host, {**PLAIN, "local_ip": local_ip, "remote_peers": [peer], "device_gateway": gateway,
                       "device_address": device}, **host.where)["success"]
    assert [c.split()[4:-2] for c in changes(host) if c.startswith("ip route")] == (
        [[*way, "dev", "ens2f0"]] if way else [])


@pytest.mark.parametrize("card, gateway", [("vlan50", "10.1.0.10"), ("vlan10", "10.1.0.1"), ("vlan10", None)])
def test_the_way_follows_the_device(host, monkeypatch, card, gateway):
    """It stayed on the former VLAN or card, and at a gateway 10.1.0.10 when
    the new one is 10.1.0.1."""
    monkeypatch.setattr(vxlan, "_device_vrf_args", lambda _c: ["vrf", VRF])
    host.vlans.update(vlan10="ens2f0", vlan50="ens2f0")
    sent = {**PLAIN, "remote_peers": ["198.51.100.2", "198.51.100.3"], "vxlan_interface": "vx5000-d1"}
    make(host, {**sent, "underlay_interface": "vlan10", "device_gateway": "10.1.0.10"}, **host.where)
    make(host, {**sent, "underlay_interface": card, "device_gateway": gateway}, **host.where)
    now = {**({"via": gateway} if gateway else {}), "dev": card, "metric": OURS[1]}
    assert host.ways.routes == [("198.51.100.2/32", now), ("198.51.100.3/32", now)]


@pytest.mark.parametrize("theirs, own, asked", [
    ({"via": "10.0.0.1", "dev": "eno1"}, ["192.0.2.1/24"], {}),
    ({"via": "10.1.0.1", "dev": "ens2f0"}, ["10.1.0.2/24"], {"device_gateway": "10.1.0.1"})])
def test_a_route_of_the_server_to_that_address_stays(host, theirs, own, asked):
    """Without a VRF they share one table."""
    host.ways.routes, host.ways.addresses = [("192.0.2.2/32", theirs)], {"ens2f0": own}
    assert make(host, {**PLAIN, **asked}, **host.where)["success"]
    assert host.ways.routes == [("192.0.2.2/32", theirs)]


@pytest.mark.parametrize("peers", [["192.0.2.2"], ["192.0.2.2", "192.0.2.3"]])
@pytest.mark.parametrize("there", [False, True])
def test_every_peer_gets_the_broadcasts_and_frr_sees_no_group(host, peers, there):
    """FRR takes the address after `remote` for a multicast group. Then it
    announces no Type-3 route, and no peer sent its broadcasts here."""
    if there:
        host.vlans["vx5000-d1"] = "x"
        host.host.answer("ip", "-d", "link", "show", "vx5000-d1", out=(
            "9: vx5000-d1: <UP> mtu 1450\n    vxlan id 5000 local 192.0.2.1 "
            "dev ens2f0 srcport 0 0 dstport 4789\n"))
    make(host, {**PLAIN, "remote_peers": peers, "vxlan_interface": "vx5000-d1"}, **host.where)
    assert [c for c in changes(host) if "type vxlan" in c] == [
        "ip link add vx5000-d1 type vxlan id 5000 local 192.0.2.1 dev ens2f0 dstport 4789"]
    assert [c for c in ran(host) if "00:00:00:00:00:00" in c] == [
        f"bridge fdb append 00:00:00:00:00:00 dev vx5000-d1 dst {peer}" for peer in peers]
    # with peers that are gone
    assert ("ip link del vx5000-d1" in changes(host)) is there


def test_a_tunnel_with_a_group_is_made_again_too(host):
    """Another address, group, port or card had no effect on one that was
    there, nor had peers instead of the group."""
    host.vlans.update({"vlan30": "ens2f0", "vx5000-d1": "x"})
    made = make(host, {**PLAIN, "multicast_group": "239.1.1.1", "vxlan_interface": "vx5000-d1",
                       "underlay_route_interface": "vlan30@ens2f0"}, **host.where)
    assert made["success"] and "00:00:00:00:00:00" not in " ".join(ran(host))
    assert [c for c in changes(host) if "type vxlan" in c or c == "ip link del vx5000-d1"] == [
        "ip link del vx5000-d1",
        "ip link add vx5000-d1 type vxlan id 5000 local 192.0.2.1 group 239.1.1.1 dev vlan30 dstport 4789"]


# ---- the peers ----

@pytest.mark.parametrize("local_ip, peers, why", [
    ("192.0.2.1", ["2001:db8::2"], "the endpoints 192.0.2.1 and 2001:db8::2 are not of the same IP version"),
    ("192.0.2.1", ["192.0.2.300"], "192.0.2.300 is not an IP address"),
    ("192.0.2.1", ["192.0.2.2", "peer"], "peer is not an IP address"),
    ("192.0.2.1", ["239.1.1.1"], "239.1.1.1 is not the address of an endpoint"),
    ("192.0.2.1/24", ["192.0.2.2"], "192.0.2.1/24 is not an IP address")])
@pytest.mark.parametrize("container", [True, False])
def test_a_peer_that_linux_refuses_is_an_error(host, local_ip, peers, why, container):
    """The tunnel was "Configured", and sent nothing anywhere."""
    made = make(host, {**PLAIN, "local_ip": local_ip, "remote_peers": peers},
                **(host.where if container else {}))
    assert made == {"success": False, "error": why} and changes(host) == []


def test_so_is_one_that_only_the_kernel_refuses(host):
    host.host.answer("bridge", "fdb", "append", code=2, err="RTNETLINK answers: Address family not supported")
    host.container.exec_run = lambda cmd, run=host.container.exec_run, **kw: (
        SimpleNamespace(exit_code=2, output=b"Address family not supported") if cmd[:3] == ["bridge", "fdb", "append"]
        else run(cmd, **kw))
    made = make(host, PLAIN, **host.where)
    assert made == {"success": False, "error":
                    "Linux does not take the remote endpoint 192.0.2.2: Address family not supported"}


def test_the_route_to_an_ipv6_peer_is_for_that_peer_only(host):
    """/32 took the whole provider block of the peer over the card."""
    assert make(host, {**PLAIN, "local_ip": "2001:db8::1", "remote_peers": ["2001:db8:2::2"]},
                **host.where)["success"]
    assert [c for c in changes(host) if c.startswith("ip route")] == [
        f"ip route replace 2001:db8:2::2/128 dev ens2f0 metric {240 << 24}"]


def in_the_rows(host, **tunnels):
    """{device: its tunnel}, as the device database has them."""
    host.host.devices[:] = [
        {"device_id": device, "device_name": f"name-{device}", "vxlan_state": "Configured",
         **({"vxlan_config": json.dumps(config)} if "vni" in config else config)}
        for device, config in tunnels.items()]


def fdb(host, monkeypatch, known, peers, **more):
    """What configure_vxlan_arp_fdb_from_evpn writes, when zebra has `known`."""
    route = ("*>i[2]:[0]:[48]:[52:54:00:00:00:0b]:[32]:[10.0.19.137]\n"
             "                    192.0.2.3 (r3)  100  0 i\n")
    table = "MAC               Type   Flags Intf/Remote ES/VTEP            VLAN  Seq #'s\n" + known

    def exec_run(cmd, **_kw):
        text = " ".join(cmd)
        out = table if "show evpn mac vni" in text else route if "type macip" in text else \
            "    inet 10.0.19.136/24 scope global br5000\n" if cmd[:3] == ["ip", "addr", "show"] else ""
        wrote.append(text)
        return SimpleNamespace(exit_code=0, output=out.encode())
    wrote = []
    host.container.exec_run = exec_run
    monkeypatch.setattr("time.sleep", lambda _s: None)
    vxlan.configure_vxlan_arp_fdb_from_evpn("d1", {**PLAIN, "remote_peers": peers, **more}, **host.where)
    return [c for c in wrote if {"replace", "add", "del", "append"} & set(c.split()[:4])]


REMOTE = "52:54:00:00:00:0b remote       192.0.2.3                                  0/0\n"
LOCAL = "52:54:00:00:00:0a local        veth5000                                   0/0\n"


@pytest.mark.parametrize("known, peers", [
    (LOCAL + REMOTE, ["192.0.2.2", "192.0.2.3"]), (LOCAL, ["192.0.2.2", "192.0.2.3"]),
    (REMOTE, ["192.0.2.3"])])
def test_the_entries_of_zebra_stay(host, monkeypatch, known, peers):
    """The MAC of 192.0.2.3 was sent to 192.0.2.2, the first in the list, for
    good. With one peer, any MAC became that of the address after our own."""
    assert fdb(host, monkeypatch, known, peers) == []


def test_one_peer_whose_routes_zebra_did_not_take(host, monkeypatch):
    wrote = fdb(host, monkeypatch, LOCAL, ["192.0.2.3"], vxlan_interface="vx5000-d1")
    assert "bridge fdb replace 52:54:00:00:00:0b dev vx5000-d1 dst 192.0.2.3 self permanent" in wrote


@pytest.mark.parametrize("peers", [["192.0.2.3"], ["192.0.2.2", "192.0.2.3"]])
def test_the_tunnel_step_does_not_guess_the_peer_of_a_mac(host, peers):
    """Also with one peer: another endpoint that EVPN knew was taken for it."""
    run = host.container.exec_run

    def exec_run(cmd, **kw):
        if "l2vpn evpn" in " ".join(cmd):
            return SimpleNamespace(exit_code=0, output=(
                b"*>i[2]:[0]:[48]:[52:54:00:00:00:0b]:[32]:[10.0.19.137]\n 192.0.2.3 from 192.0.2.3\n"))
        return run(cmd, **kw)
    host.container.exec_run = exec_run
    make(host, {**PLAIN, "remote_peers": peers}, **host.where)
    assert not [c for c in ran(host) if "permanent" in c]
    assert len([c for c in ran(host) if c.startswith("ip route replace")]) == len(peers)
    # the MACs in the settings, each at its own peer
    make(host, {**TUNNEL, "remote_peers": peers, "vxlan_interface": "vx5000-d1",
                "remote_peer_macs": {"192.0.2.3": "52:54:00:00:00:0b"},
                "remote_peer_svi_ips": {"192.0.2.3": "10.0.19.7/24"}}, **host.where)
    assert [c for c in ran(host) if "permanent" in c] == [
        "bridge fdb replace 52:54:00:00:00:0b dev vx5000-d1 dst 192.0.2.3 self permanent",
        "ip neigh replace 10.0.19.7 lladdr 52:54:00:00:00:0b dev svi5000 nud permanent"]


TWO_PEERS = {**PLAIN, "vxlan_interface": "vx5000-d1", "remote_peers": ["192.0.2.2", "192.0.2.3"]}


@pytest.mark.parametrize("config, again", [
    (TWO_PEERS, True), ({**TWO_PEERS, "multicast_group": "239.1.1.1"}, False), ({}, False)])
@pytest.mark.parametrize("made", [False, True])
def test_the_peers_still_get_broadcasts_when_bgp_stops(host, monkeypatch, config, again, made):
    """zebra takes the entry of a peer away with its Type-3 route, and it is
    the one of the tunnel. FRR 8.5: gone 1 s after `neighbor ... shutdown`."""
    in_the_rows(host, d1=config)
    monkeypatch.setattr(vxlan, "time", SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0))
    if made and config:     # by an Apply with one other peer, which has not written the row yet
        assert make(host, {**config, "remote_peers": ["192.0.2.9"]}, **host.where)["success"]
        host.host.commands.clear()
    monkeypatch.setattr(vxlan, "threading", SimpleNamespace(
        Thread=lambda target, daemon: SimpleNamespace(start=target)))
    host.container.name = "ostg-frr-d1"
    host.container.exec_run = lambda cmd, **_kw: host.host.commands.append(cmd) or SimpleNamespace(
        exit_code=0, output=b"")
    bgp.apply_bgp_lines(host.container, ["router bgp 65000", "neighbor 192.0.2.2 shutdown", "exit"])
    entry = "bridge fdb append 00:00:00:00:00:00 dev vx5000-d1 dst 192.0.2."
    assert [c for c in ran(host) if c.startswith("bridge")] == (
        [] if not again else [entry + "9"] * 4 if made else [entry + "2", entry + "3"] * 4)


def test_apply_names_the_vlan_of_the_device_whatever_the_request_says(rig, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    for sent in ({**PLAIN, "underlay_route_interface": "vlan99"},
                 {"tunnels": [{**PLAIN, "underlay_route_interface": "vlan99"}]}):
        _apply(rig, vlan="30", vxlan_config=sent)
    assert [c["underlay_route_interface"] for c in asked] == ["vlan30@ngt0"] * 2


# ---- the name ----

@pytest.mark.parametrize("theirs, name", [
    ([], "vx5000-35f9e0"), (["vx5000-35f9e0"], "vx5000-35f9e0a")])
def test_an_apply_without_the_name_finds_its_own_tunnel(monkeypatch, theirs, name):
    """It took the next free name, and Linux makes no second one."""
    monkeypatch.setattr(vxlan, "_interface_exists", lambda n: n == "vx5000-35f9e0")
    monkeypatch.setattr(vxlan, "_list_vxlan_interfaces", lambda: [{
        "name": "vx5000-35f9e0", "vni": 5000,
        "local": "192.0.2.77" if theirs else "192.0.2.1"}])
    assert vxlan._pick_unique_vxlan_iface(
        5000, "35f9e0aa-1111", local_ip="192.0.2.1") == name


@pytest.mark.parametrize("container", [True, False])
def test_the_tunnel_step_asks_for_its_own_tunnel(host, monkeypatch, container):
    asked = []
    monkeypatch.setattr(vxlan, "_pick_unique_vxlan_iface", lambda *_a, **kw:
                        asked.append(kw.get("local_ip")) or "vx5000-d1")
    make(host, PLAIN, **(host.where if container else {}))
    assert asked == ["192.0.2.1"]


# ---- what is not the device's ----

def on_the_server(host, monkeypatch, tunnels=(), **macs):
    macs = {**{tunnel["name"]: "02:00:00:00:00:01" for tunnel in tunnels}, **macs}
    monkeypatch.setattr(vxlan, "_list_vxlan_interfaces", lambda: list(tunnels))
    monkeypatch.setattr(vxlan, "_mac_of", lambda name: macs.get(name, ""))
    host.vlans.update({name: "x" for name in ("br5000", "veth5000", *macs)})


OURS_MAC = "aa:bb:00:13:88:01"
THEIRS = {"name": "vx5000-d2", "vni": 5000, "local": "192.0.2.77"}
OWN = {"name": "vx5000-d1", "vni": 5000, "local": "192.0.2.1"}
NAMED = {**TUNNEL, "vxlan_interface": "vx5000-d1"}
OF_D2 = {**TUNNEL, "vxlan_interface": "vx5000-d2"}
FLANNEL = {"name": "flannel.1", "vni": 5000, "local": "10.0.0.5", "dstport": 4789}
ADMINS = {"name": "vxlan5000", "vni": 5000, "remote": "198.51.100.7", "dstport": 4789}


@pytest.mark.parametrize("tunnels, rows, mac, by", [
    ([THEIRS], {}, OURS_MAC, "the tunnel vx5000-d2 from 192.0.2.77"),
    # the same address on both devices
    ([{**THEIRS, "local": "192.0.2.1"}], {"d2": OF_D2}, OURS_MAC, "the tunnel vx5000-d2 of name-d2"),
    ([{**THEIRS, "local": "192.0.2.1"}], {"d2": TUNNEL, "d1": NAMED}, OURS_MAC, "the tunnel vx5000-d2 of name-d2"),
    # the interface says whose it is, and the rows not, or something else
    ([{**THEIRS, "name": "mytun", "device": "d2"}], {"d2": {**TUNNEL, "vxlan_interface": ""}, "d1": {
        **TUNNEL, "vxlan_interface": "mytun"}}, OURS_MAC, "the tunnel mytun of name-d2"),
    # none of netgen's, with and without an address
    ([FLANNEL], {}, OURS_MAC, "the tunnel flannel.1 from 10.0.0.5"),
    ([ADMINS], {}, OURS_MAC, "the tunnel vxlan5000 of the server"),
    ([{**ADMINS, "dstport": 8472}], {}, "52:54:00:12:34:56", "the bridge br5000 of the server"),
    ([], {}, "52:54:00:12:34:56", "the bridge br5000 of the server")])
@pytest.mark.parametrize("container", [True, False])
def test_the_names_of_another_one_are_left_alone(host, monkeypatch, tunnels, rows, mac, by, container):
    """A second device with the same VNI took the pair of interfaces of the
    first, and the bridge with it when it was removed. A bridge of the server
    with that number lost its members."""
    on_the_server(host, monkeypatch, tunnels, br5000=mac)
    in_the_rows(host, **rows)
    where = host.where if container else {}
    made = make(host, NAMED, **where)
    assert made == {"success": False, "error": f"VNI 5000 is in use by {by}. Use another VNI"}
    assert changes(host) == []
    vxlan.tear_down_vxlan_interface("d1", NAMED, **where)
    for name in ("br5000", "veth5000", "svi5000", *(tunnel["name"] for tunnel in tunnels)):
        assert touched(host, name) == []


@pytest.mark.parametrize("name, there, why", [
    ("vx5000-d2", [THEIRS], "vx5000-d2 is the tunnel of name-d2"),
    ("vx6000-d2", [{**THEIRS, "name": "vx6000-d2", "vni": 6000}], "vx6000-d2 is the tunnel of name-d2"),
    ("docker0", [], "docker0 is an interface of the server"),
    ("wg0", [], "wg0 is an interface of the server"),          # without a MAC
    ("flannel.1", [{**FLANNEL, "vni": 1}], "flannel.1 is an interface of the server")])
@pytest.mark.parametrize("container", [True, False])
def test_a_request_cannot_name_the_interface_of_another_one(host, monkeypatch, name, there, why, container):
    """It was deleted and made again as the tunnel of this device."""
    on_the_server(host, monkeypatch, there, docker0="02:42:00:00:00:01")
    host.vlans[name] = "x"
    wrong = {**TUNNEL, "vxlan_interface": name}
    in_the_rows(host, d2={"vxlan_state": "Configured", "vxlan_config": {"tunnels": [
        OF_D2, {**OF_D2, "vni": 6000, "vxlan_interface": "vx6000-d2"}]}},
        # refused, and still in the row of d1
        d1={"vxlan_state": "Error", "vxlan_config": wrong})
    where = host.where if container else {}
    assert make(host, wrong, **where) == {"success": False, "error": f"{why}. Use another interface name"}
    vxlan.tear_down_vxlan_interface("d1", wrong, **where)
    assert touched(host, name) == []
    # and it is still the one of d2
    assert vxlan._name_taken("d2", name) == ("" if name.startswith("vx") else why)


@pytest.mark.parametrize("tunnels", [[], [OWN], [{**OWN, "local": "192.0.2.9"}],
                                     [{**THEIRS, "vni": 5001}]])
@pytest.mark.parametrize("known", [True, False])
def test_its_own_tunnel_is_made_again_and_goes(host, monkeypatch, tunnels, known):
    on_the_server(host, monkeypatch, tunnels, br5000=OURS_MAC)
    in_the_rows(host, **({"d1": NAMED} if known else {}))
    assert make(host, NAMED, **host.where)["success"]
    vxlan.tear_down_vxlan_interface("d1", NAMED, **host.where)
    assert "ip link del br5000" in changes(host)


@pytest.mark.parametrize("port", [8472, 4789])
def test_a_tunnel_of_the_server_on_another_port_is_no_obstacle(host, monkeypatch, port):
    """Linux allows both. The device could not be applied after an upgrade,
    and its removal left the bridge."""
    on_the_server(host, monkeypatch, [OWN, {**FLANNEL, "dstport": port}], br5000=OURS_MAC)
    in_the_rows(host, d1=NAMED)
    assert make(host, NAMED, **host.where)["success"] is (port == 8472)
    vxlan.tear_down_vxlan_interface("d1", NAMED, **host.where)
    assert ("ip link del br5000" in changes(host)) is (port == 8472)
    assert "ip link del vx5000-d1" in changes(host) and touched(host, "flannel.1") == []


@pytest.mark.parametrize("vni, name, device", [
    (5000, "vx5000-49ee734", ""), (1000000, "vx1000000-49ee7", ""), (5000, "mytun", "49ee734a-11")])
def test_the_device_knows_its_tunnel_after_a_refused_apply(host, monkeypatch, vni, name, device):
    """The row had no name then, and neither an Apply nor a removal found it."""
    there = {"name": name, "vni": vni, "local": "192.0.2.1", "device": device}
    on_the_server(host, monkeypatch, [there], **{f"br{vni}": "aa:bb:0f:42:40:01"})
    asked = {**TUNNEL, "vni": vni, "local_ip": "198.51.100.1"}
    in_the_rows(host, **{"49ee734a-11": {**asked, "vxlan_interface": ""}})
    made = vxlan.ensure_vxlan_interface("49ee734a-11", "n", asked, **host.where)
    assert (made["success"], made["interface"]) == (True, name)
    host.host.commands.clear()
    host.vlans[f"br{vni}"] = "x"
    vxlan.tear_down_vxlan_interface("49ee734a-11", asked, **host.where)
    assert f"ip link del {name}" in changes(host) and f"ip link del br{vni}" in changes(host)


def test_a_tunnel_with_the_old_number_in_its_name_stays(host, monkeypatch):
    """vx5000-d2 has VNI 6000 now. d1 with VNI 5000 goes, without a container."""
    kept = {"name": "vx5000-abcdef", "vni": 6000, "local": "192.0.2.77"}
    on_the_server(host, monkeypatch, [OWN, kept], br5000=OURS_MAC)
    in_the_rows(host, d1=NAMED, d2={**OF_D2, "vni": 6000, "vxlan_interface": "vx5000-abcdef"})
    vxlan.tear_down_vxlan_interface("d1", NAMED)
    assert "ip link del vx5000-d1" in changes(host) and touched(host, "vx5000-abcdef") == []


def test_the_interface_says_whose_it_is(host, monkeypatch):
    assert make(host, NAMED, **host.where)["success"]
    first = [c for c in changes(host) if "vx5000-d1" in c]
    assert "type vxlan" in first[0] and first[1] == "ip link set vx5000-d1 alias netgen:d1"
    monkeypatch.setattr(vxlan.subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout=(
        "9: vx5000-d1: <UP> mtu 1450 qdisc noqueue master br5000 state UNKNOWN\n"
        "    link/ether 4a:1c:3f:00:00:01 brd ff:ff:ff:ff:ff:ff promiscuity 1\n"
        "    vxlan id 5000 local 192.0.2.1 dev ens2f0 srcport 0 0 dstport 4789 ttl auto ageing 300\n"
        "    alias netgen:35f9e0aa-1111\n10: vxlan7: <UP> mtu 1450\n    vxlan id 7 dstport 8472\n")))
    assert [(t["name"], t["vni"], t["dstport"], t.get("device")) for t in vxlan._list_vxlan_interfaces()] == [
        ("vx5000-d1", 5000, 4789, "35f9e0aa-1111"), ("vxlan7", 7, 8472, None)]


@pytest.mark.parametrize("rows, there", [
    ({}, True),                                         # first Apply: d1 has no row yet
    ({"d1": {"vxlan_state": "Running"}}, True),
    ({}, False)])
def test_two_devices_that_ask_at_the_same_time(host, monkeypatch, rows, there):
    """The second one took the tunnel, and both were "Configured"."""
    assert make(host, NAMED, **host.where)["success"]
    in_the_rows(host, **rows)
    on_the_server(host, monkeypatch, [{**OWN, "device": "d1"}], br5000=OURS_MAC)
    if not there:                                       # another process made it, for a device that is gone
        vxlan._made.clear()
    made = vxlan.ensure_vxlan_interface("d2", "n", TUNNEL, **host.where)
    assert made["success"] is not there
    assert ("in use by the tunnel vx5000-d1 of" in made.get("error", "")) is there


def test_the_row_of_a_device_may_go_without_its_tunnel(host, monkeypatch):
    """By a restore of the database: the VNI was in use until a restart."""
    assert make(host, NAMED, **host.where)["success"]
    in_the_rows(host)
    on_the_server(host, monkeypatch, [{**OWN, "device": "d1"}], br5000=OURS_MAC)
    now = vxlan.time.monotonic()
    monkeypatch.setattr(vxlan.time, "monotonic", lambda: now + 601)
    assert vxlan.ensure_vxlan_interface("d2", "n", TUNNEL, **host.where)["success"]


def test_a_request_that_hangs_does_not_block_the_next_for_ever(monkeypatch):
    lock = SimpleNamespace(acquire=lambda timeout: timeout > 120)
    monkeypatch.setattr(vxlan, "_busy", {5000: lock})
    with pytest.raises(TimeoutError, match="VNI 5000 is busy"):
        vxlan.tear_down_vxlan_interface("d1", TUNNEL)
    vxlan.tear_down_the_tunnels_of({"device_id": "d1", "vxlan_config": TUNNEL})


@pytest.mark.parametrize("ours", [True, False])
def test_a_pair_of_the_server_with_that_number_stays(host, monkeypatch, ours):
    on_the_server(host, monkeypatch)
    monkeypatch.setattr(vxlan, "_interface_exists", lambda n: n == "veth5000" or ours and n == "veth5000-peer")
    made = make(host, TUNNEL, **host.where)
    assert made["success"] is ours
    if not ours:
        assert "in use by the interface veth5000 of the server" in made["error"]
    vxlan.tear_down_vxlan_interface("d1", TUNNEL, **host.where)
    assert bool(touched(host, "veth5000")) is ours


@pytest.mark.parametrize("now", ["192.0.2.9", "192.0.2.1"])
def test_an_apply_without_the_name_may_change_the_address(host, monkeypatch, now):
    """The device was told that its own tunnel has the VNI."""
    on_the_server(host, monkeypatch, [{**OWN, "name": "vx5000-old"}], br5000=OURS_MAC)
    in_the_rows(host, d1={**NAMED, "vxlan_interface": "vx5000-old"})
    made = make(host, {**TUNNEL, "local_ip": now}, **host.where)
    assert made["success"] and made["interface"] == "vx5000-old"


def test_what_a_deleted_device_left_makes_room(host, monkeypatch):
    """The tunnel was "Configured", without a bridge."""
    on_the_server(host, monkeypatch, [{**THEIRS, "local": "192.0.2.1"}], br5000=OURS_MAC)
    assert make(host, NAMED, **host.where)["success"]
    done = changes(host)
    assert done.index("ip link del vx5000-d2") < next(i for i, c in enumerate(done) if "type vxlan" in c)
    assert "ip link set vx5000-d1 master br5000" in done


def test_it_works_without_the_device_database(host, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr("utils.device_database.DeviceDatabase", broken)
    on_the_server(host, monkeypatch, [OWN], br5000=OURS_MAC)
    assert make(host, TUNNEL, **host.where)["success"]


def test_a_database_that_cannot_be_read_is_not_an_empty_one(host, monkeypatch, tmp_path):
    """The tunnel of another device counted as one that a deleted device left."""
    import sqlite3
    monkeypatch.undo()
    monkeypatch.setenv("NETGEN_DB_PATH", str(tmp_path / "devices.db"))
    from utils.device_database import DeviceDatabase
    db = DeviceDatabase(str(tmp_path / "devices.db"))
    db.add_device({"device_id": "d2", "device_name": "name-d2", "interface": "ngt0", "vxlan_config": OF_D2})
    monkeypatch.setattr("utils.device_database.DeviceDatabase", lambda: db)
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("UPDATE devices SET ospf_config = '{broken'")
    assert db.get_all_devices() == []
    assert vxlan._owner_of("d1", {**THEIRS, "device": "d2"}) == {"device_id": "d2"}


def test_the_mac_tells_whose_the_bridge_is(host, monkeypatch):
    """It has it from the start: one that was left without it, when an Apply
    was interrupted, was the server's from then on."""
    make(host, PLAIN, **host.where)
    assert f"ip link add name br5000 address {vxlan._bridge_mac(5000, 'c')} type bridge" in ran(host)
    monkeypatch.setattr(vxlan.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        stdout="7: br5000: <UP> mtu 1450\n    link/ether aa:bb:00:13:88:01 brd ff:ff:ff:ff:ff:ff\n"))
    assert vxlan._mac_of("br5000") == OURS_MAC and vxlan._bridge_mac(5000, "c").startswith("aa:bb:")


@pytest.mark.parametrize("state", ["exited", None])
def test_a_tunnel_goes_without_its_container(host, state):
    """Its commands failed in the container, and all of the tunnel stayed."""
    host.vlans.update({n: "x" for n in ("vx5000-d1", "br5000", "veth5000")})

    def get(_name):
        if state is None:
            raise RuntimeError("No such container")
        return host.container
    host.container.status = state
    host.frr.client.containers.get = get

    def exec_run(*_a, **_kw):
        raise RuntimeError("container is not running")
    host.container.exec_run = exec_run
    assert vxlan.tear_down_vxlan_interface("d1", NAMED, **host.where)
    for name in ("vx5000-d1", "br5000", "veth5000"):
        assert f"ip link del {name}" in changes(host)


# ---- an upgrade ----

SVI_MAC = "aa:bb:cc:00:13:ec"


@pytest.mark.parametrize("mac, address, given_back", [
    (SVI_MAC, "10.0.19.136/24", True),
    ("52:54:00:12:34:56", "10.0.19.136/24", False),
    (SVI_MAC, "192.0.2.1/24", False)])
@pytest.mark.parametrize("removed", [False, True])
def test_a_vlan_that_an_older_version_took_gets_free(host, mac, address, given_back, removed):
    host.vlans["vlan100"] = "ens2f0"
    host.host.answer("ip", "addr", "show", "dev", "vlan100", out=(
        f"5: vlan100@ens2f0: <UP>\n    link/ether {mac} brd ff:ff:ff:ff:ff:ff\n"
        f"    inet {address} scope global vlan100\n"))
    if removed:
        vxlan.tear_down_vxlan_interface("d1", TUNNEL, **host.where)
    else:
        make(host, TUNNEL, **host.where)
        assert f"ip link set svi5000 addr {vxlan._bridge_mac(5000, 'c', 100)}" in ran(host)
    assert ("ip addr del 10.0.19.136/24 dev vlan100" in ran(host)) is given_back
    said = [line for lines in host.vtysh for line in lines]
    assert ("interface vlan100" in said) is given_back


@pytest.mark.parametrize("given, subnet, address", [
    ("", "", "10.0.19.136/24"), ("20.0.0.1", "", "20.0.0.1/24"), ("20.0.0.1/16", "24", "20.0.0.1/16"),
    ("20.0.0.1", "16", "20.0.0.1/16"), ("20.0.0.1", "20.0.0.0/25", "20.0.0.1/25"),
    ("", "20.0.0.0/25", "20.0.0.100/25"), ("", "x", "10.0.0.100/24")])
def test_the_address_of_the_tunnel(given, subnet, address):
    assert vxlan._svi_address({"vni": 5000, "bridge_svi_ip": given, "bridge_svi_subnet": subnet}) == address


# ---- Apply ----

@pytest.fixture
def applied(rig, monkeypatch):  # noqa: F811
    seen = SimpleNamespace(made=[], gone=[], freed=[], rig=rig)
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        seen.made.append(config["vni"]) or {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "tear_down_vxlan_interface", lambda _i, config, **_k:
                        seen.gone.append(config["vni"]) or True)
    monkeypatch.setattr(vxlan, "give_back_the_vlan", lambda config, *_a: seen.freed.append(config["vlan_id"]))
    _apply(rig, vxlan_config={"tunnels": [PLAIN, {**PLAIN, "vni": 6000}]})
    assert (seen.made, seen.gone) == ([5000, 6000], [])
    seen.made.clear()
    return seen


@pytest.mark.parametrize("sent, made, gone", [
    ({"vxlan_config": {"tunnels": [{**PLAIN, "vni": 7000}, PLAIN]}}, [7000, 5000], [6000]),
    ({"vxlan_config": PLAIN}, [5000], [6000]),
    ({"vxlan_config": {}, "protocols": ["BGP"]}, [], [5000, 6000]),
    ({"vxlan_config": {"tunnels": []}}, [], [5000, 6000]),
    ({}, [5000, 6000], []),                                   # not mentioned
    ({"vxlan_config": {}, "protocols": ["VXLAN"]}, [5000, 6000], [])])
def test_apply_removes_the_tunnels_that_are_gone(applied, sent, made, gone):
    """The row forgot them, and nothing could remove them after that."""
    _apply(applied.rig, **sent)
    assert (applied.made, applied.gone) == (made, gone)


def test_another_vlan_for_the_tunnel_frees_the_old_one(applied):
    """An older version may have put the address of the tunnel there."""
    _apply(applied.rig, vxlan_config={**PLAIN, "vlan_id": 100})
    applied.freed.clear()
    _apply(applied.rig, vxlan_config={**PLAIN, "vlan_id": 200})
    assert (applied.freed, applied.gone) == ([100], [6000])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("chosen", [None, "ngt7"])
def test_a_tunnel_that_is_not_mentioned_moves_with_its_device(rig, monkeypatch, wrapped, chosen):  # noqa: F811
    """It stayed on the card that the device had left, without the VLAN."""
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    tunnel = {k: v for k, v in PLAIN.items() if k != "underlay_interface"}
    if chosen:
        tunnel["underlay_interface"] = chosen
    both = [tunnel, {**tunnel, "vni": 6000}]
    _apply(rig, ipv4_gateway="10.77.0.254", ipv4_mask="24", vxlan_config={"tunnels": both} if wrapped else tunnel)
    asked.clear()
    _apply(rig, interface="ngt1", vlan="30", ipv4_gateway="10.77.0.253", ipv4_mask="25")
    assert [c["vni"] for c in asked] == ([5000, 6000] if wrapped else [5000])
    for config in asked:
        assert [config[k] for k in ("underlay_interface", "underlay_route_interface", "device_gateway")] == [
            chosen or "ngt1", "vlan30@ngt1", "10.77.0.253"]


@pytest.mark.parametrize("stored, asked_for", [
    ({}, (None, None)),
    ({"underlay_gateway": "10.77.0.9", "local_prefix_len": "28"}, ("10.77.0.9", "28")),
    # by an older version, which noted those of the device under these names
    ({"underlay_gateway": "10.77.0.254", "local_prefix_len": "24", "underlay_route_interface": "ngt0"}, (None, None))])
@pytest.mark.parametrize("sent", ["back", "not"])
def test_the_gateway_is_the_one_that_the_device_has_now(rig, monkeypatch, stored, asked_for, sent):  # noqa: F811
    """The client sends the settings back as it read them, and an Apply without
    them takes the stored. Both kept the former gateway, or failed without one."""
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    _apply(rig, ipv4_gateway=None, ipv6_gateway=None, ipv4_mask="24", vxlan_config={**PLAIN, **stored})
    row = rig.srv.device_db.get_device("d1") or rig.srv.device_db.get_all_devices()[0]
    _apply(rig, ipv4_gateway="10.77.0.253", ipv4_mask="25", **(
        {"vxlan_config": row["vxlan_config"]} if sent == "back" else {}))
    config = asked[-1]
    assert config["device_gateway"] == "10.77.0.253"
    assert (config.get("underlay_gateway"), config.get("local_prefix_len")) == asked_for


def test_a_forced_apply_takes_the_tunnel_of_the_former_device_along(rig, monkeypatch):  # noqa: F811
    """Its row went, and the VNI was in use for good."""
    gone = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "tear_down_vxlan_interface", lambda device, config, **_k: gone.append(
        (device, config["vni"])))
    _apply(rig, vxlan_config=PLAIN)
    former = rig.srv.device_db.get_all_devices()[0]["device_id"]
    _apply(rig, device_id="another-one", device_name="other", ipv4="10.77.0.99", loopback_ipv4="", force=True)
    assert gone == [(former, 5000)]


@pytest.mark.parametrize("local_ip, gateway, mask", [
    ("192.0.2.1", "10.77.0.254", "24"), ("2001:db8::1", "2001:db8:77::fe", "64")])
def test_the_way_to_the_peers_is_of_their_ip_version(rig, monkeypatch, local_ip, gateway, mask):  # noqa: F811
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    _apply(rig, ipv4_gateway="10.77.0.254", ipv4_mask="24", ipv6_gateway="2001:db8:77::fe", ipv6_mask="64",
           vxlan_config={**PLAIN, "local_ip": local_ip})
    assert asked[0]["device_gateway"] == gateway


@pytest.mark.parametrize("sent, learns", [
    ({}, False), ({"ospf_config": {"area_id": "0.0.0.0"}}, True), ({"isis_config": {"area_id": "49.0001"}}, True),
    ({"ospf_config": {"area_id": "0.0.0.0", "ipv4_enabled": False, "ipv6_enabled": True}}, False),
    ({"isis_config": {"area_id": "49.0001", "ipv4_enabled": False, "ipv6_enabled": True}}, False),
    ({"isis_config": {"area_id": "49.0001", "ipv4_enabled": True, "ipv6_enabled": False}}, True),
    ({"dhcp_mode": "client", "dhcp_config": {"mode": "client"}}, True)])
def test_apply_says_whether_the_device_learns_routes(rig, monkeypatch, sent, learns):  # noqa: F811
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    rig.srv.device_db.update_device(DEVICE_ID, {"ospf_config": {}, "isis_config": {}, "protocols": ["BGP"]})
    _apply(rig, vxlan_config=PLAIN, **{"protocols": ["BGP"], "ospf_config": {}, "isis_config": {}, **sent})
    assert asked[-1]["device_learns_routes"] is learns


def test_a_protocol_that_was_unticked_brings_no_routes(rig, monkeypatch):  # noqa: F811
    """The first Apply without OSPF still counted on it, and set no route."""
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(rig.srv, "_drop_unticked_protocol", lambda device, label: rig.srv.device_db.update_device(
        device, {"ospf_config": {}, "protocols": ["BGP"]}) and "")
    rig.srv.device_db.update_device(DEVICE_ID, {
        "ospf_config": {"area_id": "0.0.0.0"}, "isis_config": {}, "protocols": ["BGP", "OSPF"]})
    _apply(rig, vxlan_config=PLAIN, protocols=["BGP"], ospf_config={}, isis_config={})
    assert asked[-1]["device_learns_routes"] is False


@pytest.mark.parametrize("sent, local_ip, address", [
    ({}, "192.0.2.1", "10.77.0.10/25"), ({}, "2001:db8::1", "2001:db8:77::10/64"),
    ({"dhcp_mode": "client", "dhcp_config": {"mode": "client"}}, "192.0.2.1", "")])
def test_apply_says_which_address_is_the_one_of_the_device(rig, monkeypatch, sent, local_ip, address):  # noqa: F811
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    _apply(rig, ipv4="10.77.0.10", ipv4_mask="25", ipv6="2001:db8:77::10", ipv6_mask="64",
           vxlan_config={**PLAIN, "local_ip": local_ip}, **sent)
    assert asked[-1]["device_address"] == address


def test_start_makes_a_tunnel_that_a_reboot_took_away(rig, monkeypatch):  # noqa: F811
    """The answer was "started", the state "Configured", and there was none."""
    there, asked, reason = set(), [], []

    def ensure(_i, _n, config, **where):
        asked.append((config["vni"], where["container_name"]))
        if reason:
            return {"success": False, "error": reason[0]}
        there.add(f"vx{config['vni']}")
        return {"success": True, "interface": f"vx{config['vni']}",
                "config": {**config, "vxlan_interface": f"vx{config['vni']}"}}
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", ensure)
    monkeypatch.setattr(vxlan, "_interface_exists", lambda name: name in there)
    _apply(rig, vxlan_config={"tunnels": [PLAIN, {**PLAIN, "vni": 6000}]})
    asked.clear()
    assert "protocol_errors" not in _start(rig) and asked == []     # after a Stop they are still there
    there.discard("vx6000")
    assert "protocol_errors" not in _start(rig) and asked == [(6000, f"ostg-frr-{DEVICE_ID}")]
    row = rig.srv.device_db.get_device(DEVICE_ID)
    assert (row["vxlan_state"], row["vxlan_interface"], row["vxlan_last_error"]) == ("Configured", "vx5000, vx6000", "")
    there.discard("vx6000"), reason.append("Cannot find device vlan30")
    assert _start(rig)["protocol_errors"] == {"VXLAN": "Cannot find device vlan30"}
    row = rig.srv.device_db.get_device(DEVICE_ID)
    assert (row["vxlan_state"], row["vxlan_last_error"]) == ("Partial", "Cannot find device vlan30")
    assert [t["vni"] for t in vxlan.tunnels_of(row["vxlan_config"])] == [5000, 6000]


IN_THE_TUNNEL = {"underlay_gateway": "10.77.0.254", "local_prefix_len": "24"}
LOST = {"ipv4_mask": "23", "ipv4_gateway": "", "ipv6_mask": "63", "ipv6_gateway": ""}


@pytest.mark.parametrize("local_ip, row, gateway, address", [
    ("10.77.0.10", {}, "10.77.0.254", "10.77.0.10/24"),
    ("10.77.0.10", LOST, "10.77.0.254", "10.77.0.10/24"),
    # (changed since, and the tunnel was not)
    ("10.77.0.10", {"ipv4_mask": "16", "ipv4_gateway": "10.77.0.1"}, "10.77.0.1", "10.77.0.10/16"),
    ("2001:db8:77::10", {}, "2001:db8:77::fe", "2001:db8:77::10/64"),
    ("2001:db8:77::10", LOST, "", "2001:db8:77::10/63")])
@pytest.mark.parametrize("older", [True, False])
def test_start_knows_gateway_and_address_of_the_device(
        rig, monkeypatch, local_ip, row, gateway, address, older):  # noqa: F811
    """An older version stored the IPv4 ones of the device in each tunnel, as
    if they had been asked for: after an upgrade and a reboot the way to a peer
    on the link went over the gateway, and an IPv6 peer behind the gateway had
    none. And its BGP tab took them out of the row."""
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(dict(config)) or {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "_interface_exists", lambda _n: False)
    rig.srv.device_db.update_device(DEVICE_ID, {"ospf_config": {}, "isis_config": {}, "protocols": ["BGP"]})
    _apply(rig, ipv4="10.77.0.10", ipv4_mask="24", ipv4_gateway="10.77.0.254", ipv6="2001:db8:77::10", ipv6_mask="64",
           ipv6_gateway="2001:db8:77::fe", vxlan_config={**PLAIN, "local_ip": local_ip}, protocols=["BGP"],
           ospf_config={}, isis_config={})
    db = rig.srv.device_db
    stored = db.get_device(DEVICE_ID)["vxlan_config"]
    if older:
        stored = {k: v for k, v in stored.items() if not k.startswith("device_")}
    else:       # what Apply noted counts, whatever the row says
        gateway, address = stored["device_gateway"], stored["device_address"]
        assert (gateway, address.split("/")[0]) == (
            "2001:db8:77::fe" if ":" in local_ip else "10.77.0.254", local_ip)
    db.update_device(DEVICE_ID, {"vxlan_config": {**stored, **IN_THE_TUNNEL}, **row})
    asked.clear()
    assert "VXLAN" not in (_start(rig).get("protocol_errors") or {})
    keys = ("underlay_gateway", "local_prefix_len", "device_gateway", "device_address", "device_learns_routes")
    want = [None, None] if older else list(IN_THE_TUNNEL.values())
    assert [asked[0].get(k) for k in keys] == [*want, gateway, address, False]
    assert [db.get_device(DEVICE_ID)["vxlan_config"].get(k) for k in keys[2:4]] == [gateway, address]


@pytest.mark.parametrize("there", [True, False])
def test_start_says_that_a_tunnel_is_missing_without_a_container(rig, monkeypatch, there):  # noqa: F811
    """With VXLAN as the only protocol the answer was a plain "started"."""
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k: {
        "success": True, "interface": "vx5000", "config": {**config, "vxlan_interface": "vx5000"}})
    _apply(rig, vxlan_config=PLAIN, protocols=["VXLAN"], bgp_config={}, ospf_config={}, isis_config={})
    monkeypatch.setattr(vxlan, "_interface_exists", lambda _n: there)
    # (The rig's own stand-in: a module that is imported now keeps the class.)
    import utils.frr_docker as frr_docker
    monkeypatch.setattr(frr_docker.FRRDockerManager, "side_effect", RuntimeError(
        "the FRR image is missing on the server"))
    said = _start(rig).get("protocol_errors") or {}
    assert ("FRR image" in said.get("VXLAN", "")) is not there


def test_start_blames_the_tunnel_only(rig, monkeypatch):  # noqa: F811
    """A VNI that is busy counted as "the container does not exist": no
    protocol was configured, and each was blamed."""
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k: {
        "success": True, "interface": "vx5000", "config": {**config, "vxlan_interface": "vx5000"}})
    monkeypatch.setattr(vxlan, "_interface_exists", lambda _n: False)
    _apply(rig, vxlan_config=PLAIN)

    def busy(*_a, **_k):
        raise TimeoutError("VNI 5000 is busy with another request that does not end")
    for step in ("ensure_vxlan_interface", "_interface_exists"):
        monkeypatch.setattr(vxlan, step, busy)
        assert _start(rig)["protocol_errors"] == {
            "VXLAN": "VNI 5000 is busy with another request that does not end"}


@pytest.mark.parametrize("own, other, made", [
    ("Error", "Configured", False), ("Partial", "Configured", False),
    ("Configured", "Configured", True), ("Error", "Error", True)])
def test_start_leaves_a_vni_to_the_device_that_had_it(rig, monkeypatch, own, other, made):  # noqa: F811
    """After a reboot the one that was refused could be started first."""
    asked = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        asked.append(config["vni"]) or {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "_interface_exists", lambda _n: False)
    _apply(rig, vxlan_config=PLAIN)
    asked.clear()
    db = rig.srv.device_db
    db.update_device(DEVICE_ID, {"vxlan_state": own})
    db.add_device({"device_id": "d9", "device_name": "the-other", "interface": "ngt1", "vlan": "0"})
    db.update_device("d9", {"vxlan_config": {**PLAIN, "enabled": True}, "vxlan_enabled": True, "vxlan_state": other})
    said = _start(rig).get("protocol_errors") or {}
    assert (asked, said.get("VXLAN")) == (([5000], None) if made else ([], "VNI 5000 is in use by the tunnel of the-other"))
    assert db.get_device(DEVICE_ID)["vxlan_state"] == ("Configured" if made else "Error")


@pytest.mark.parametrize("when", ["before", "while"])
def test_a_tunnel_that_is_removed_while_the_device_starts_stays_away(rig, monkeypatch, when):  # noqa: F811
    """Start wrote back the settings that it had read at the beginning."""
    asked, gone = [], []

    def ensure(_i, _n, config, **_k):
        asked.append(config["vni"])
        if config["vni"] == (5000 if when == "before" else 6000) and reboot:
            rig.srv.device_db.update_device(DEVICE_ID, {"vxlan_config": {**PLAIN, "enabled": True}})
        return {"success": True, "interface": "vx", "config": {**config, "vxlan_interface": f"vx{config['vni']}"}}
    reboot = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", ensure)
    monkeypatch.setattr(vxlan, "tear_down_vxlan_interface", lambda _i, config, **_k: gone.append(config["vni"]))
    monkeypatch.setattr(vxlan, "_interface_exists", lambda _n: False)
    _apply(rig, vxlan_config={"tunnels": [PLAIN, {**PLAIN, "vni": 6000}]})
    asked.clear(), gone.clear(), reboot.append(1)
    assert "protocol_errors" not in _start(rig)
    assert (asked, gone) == (([5000], []) if when == "before" else ([5000, 6000], [6000]))
    row = rig.srv.device_db.get_device(DEVICE_ID)
    assert [t["vni"] for t in vxlan.tunnels_of(row["vxlan_config"])] == [5000] and row["vxlan_state"] == "Configured"


def test_the_vlan_is_given_back_before_it_gets_another_mac(rig, monkeypatch):  # noqa: F811
    """The MAC of the tunnel is what tells that an older version took it."""
    done = []
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "give_back_the_vlan", lambda tunnel, *_a: done.append(tunnel["vlan_id"]))
    _apply(rig, vxlan_config={**PLAIN, "vlan_id": 20})
    done.clear()
    run = rig.srv.subprocess.run
    monkeypatch.setattr(rig.srv.subprocess, "run", lambda cmd, *a, **k: (
        done.append("mac") if "address" in cmd else None, run(cmd, *a, **k))[1])
    _apply(rig, vlan="20", mac_address="02:00:00:00:00:20", vxlan_config={**PLAIN, "vlan_id": 20})
    assert done[:2] == [20, "mac"]


# ---- BGP ----

TEMPLATE = """frr version 8.5.2
router bgp 65000
 bgp router-id 192.255.0.1
 !
 address-family ipv4 unicast
  network 192.255.0.1/32
 exit-address-family
exit
!
"""
OF_THE_DEVICE = f"""router bgp 65000 vrf {VRF}
 neighbor 192.0.2.2 remote-as 65000
exit
"""


@pytest.fixture
def frr(monkeypatch):
    frr = SimpleNamespace(config=TEMPLATE, asked=[], said="", vrf=VRF, on_ask=lambda _t: None)

    def exec_run(cmd, **_kw):
        text = cmd if isinstance(cmd, str) else " ".join(cmd)
        frr.asked.append(text)
        early = frr.on_ask(text)
        if early is not None:
            return SimpleNamespace(exit_code=1 if early else 0, output=early.encode())
        answer = frr.config if "show running-config" in text else \
            frr.said if "<< 'EOF'" in text else ""
        return SimpleNamespace(exit_code=0, output=answer.encode())
    manager = SimpleNamespace(
        client=SimpleNamespace(containers=SimpleNamespace(
            get=lambda _n: SimpleNamespace(exec_run=exec_run, status="running"))),
        _get_container_name=lambda *_a, **_k: "c",
        vrf_name_for_device=lambda _i: frr.vrf)
    monkeypatch.setattr("utils.frr_docker.FRRDockerManager", lambda *_a, **_k: manager)
    monkeypatch.setattr("subprocess.run", lambda *_a, **_k: SimpleNamespace(
        returncode=0, stdout=f"7: {VRF}: <UP>", stderr=""))
    monkeypatch.setattr("time.sleep", lambda _s: None)
    row = {"device_id": "d1", "vxlan_config": {"tunnels": [PLAIN]}}
    monkeypatch.setattr("utils.device_database.DeviceDatabase", lambda *_a, **_k:
                        SimpleNamespace(get_device=lambda _i: row))
    frr.row = row
    return frr


def configure(asn="65000"):
    return bgp.configure_bgp_for_device("d1", {
        "bgp_asn": asn, "bgp_remote_asn": asn, "bgp_neighbor_ipv4": "192.0.2.2",
        "bgp_update_source_ipv4": "192.0.2.1", "ipv4_enabled": True}, ipv4="192.0.2.1/24")


def deleted(frr):
    return [c for c in frr.asked if "no router bgp" in c]


@pytest.mark.parametrize("asn", ["65000", "65001"])
def test_the_empty_bgp_of_the_image_makes_way_for_evpn_in_the_vrf(frr, asn):
    """FRR: "Please unconfigure EVPN in VRF default". The template has the AS
    of the device, or 65000. No such device ever announced a tunnel."""
    frr.config = TEMPLATE.replace("65000", asn)
    assert configure(asn)
    assert deleted(frr) == [f"vtysh -c configure terminal -c no router bgp {asn} -c end"]
    wanted = next(i for i, c in enumerate(frr.asked) if "advertise-all-vni" in c)
    assert frr.asked.index(deleted(frr)[0]) < wanted


def test_the_route_map_lets_type_3_routes_pass(frr):
    """FRR 8.5 dropped them in both directions: "filtered by route-map"."""
    assert configure()
    said = next(c for c in frr.asked if "advertise-all-vni" in c)
    assert said.index("route-map PERMIT_ALL_EVPN permit 10\n") \
        < said.index("no route-map PERMIT_ALL_EVPN optimization\n") < said.index("router bgp")
    # and for a session that is up already
    assert frr.asked[-1] == f"vtysh -c clear bgp vrf {VRF} l2vpn evpn * soft"


def test_no_refresh_without_a_tunnel(frr):
    frr.row["vxlan_config"] = {}
    assert configure()
    assert not any("clear bgp" in c for c in frr.asked)


def test_it_waits_for_bgpd_first(frr):
    """After Device Start there is no BGP to see yet. The instance came after
    the look, and FRR refused EVPN in the VRF."""
    template, frr.config = frr.config, "frr version 8.5.2\n"
    frr.not_yet = 3

    def on_ask(text):
        if "show bgp" in text or "show ip bgp" in text or "summary" in text:
            frr.not_yet -= 1
            if frr.not_yet <= 0:
                frr.config = template
                return ""
            return "bgpd is not running"
    frr.on_ask = on_ask
    assert configure()
    assert deleted(frr) == ["vtysh -c configure terminal -c no router bgp 65000 -c end"]


def test_another_as_replaces_the_one_of_the_device_only(frr):
    """`no router bgp <old>` lacked the VRF: "BGP is already running"."""
    frr.config = OF_THE_DEVICE + "router bgp 65000 vrf vrf-d2\n neighbor 192.0.2.8 remote-as 1\nexit\n"
    assert configure("65010")
    assert deleted(frr) == [
        f"vtysh -c 'configure terminal' -c 'no router bgp 65000 vrf {VRF}'"]


def test_a_neighbor_that_was_stopped_stays_so_with_another_as(frr):
    frr.config = OF_THE_DEVICE.replace("exit\n", " neighbor 192.0.2.2 shutdown\n neighbor 192.0.2.7 shutdown\nexit\n", 1)
    assert configure("65010")
    said = next(c for c in frr.asked if "advertise-all-vni" in c)
    assert "neighbor 192.0.2.2 remote-as 65010\nneighbor 192.0.2.2 shutdown\n" in said
    assert "192.0.2.7" not in said          # not in the settings any more


def test_the_evpn_map_goes_with_bgp():
    """`no route-map ... optimization` counted as a user of the map."""
    config = (OF_THE_DEVICE + "no route-map PERMIT_ALL_EVPN optimization\n"
              "route-map PERMIT_ALL_EVPN permit 10\nexit\n")
    assert "no route-map PERMIT_ALL_EVPN" in bgp._bgp_removal_lines(config, "d1", VRF)


@pytest.mark.parametrize("asn, vni, target", [
    ("65001", 100100, True), ("4200000001", 5000, True), ("4200000001", 100100, False)])
def test_a_route_target_that_frr_can_encode(frr, asn, vni, target):
    frr.row["vxlan_config"] = {"tunnels": [{**PLAIN, "vni": vni}]}
    assert configure(asn)
    assert any(f"route-target import {asn}:{vni}" in c for c in frr.asked) is target
    assert any("advertise-all-vni" in c for c in frr.asked)


@pytest.mark.parametrize("change", ["vrf", "tunnel", "neighbor", "gone"])
def test_any_other_bgp_instance_stays(frr, change):
    if change == "vrf":
        frr.vrf = None
    elif change == "tunnel":
        frr.row["vxlan_config"] = {}
    elif change == "neighbor":
        frr.config = TEMPLATE.replace(" !\n", " neighbor 192.0.2.9 remote-as 1\n !\n", 1)
    else:
        frr.config = OF_THE_DEVICE
    configure()
    assert deleted(frr) == []


@pytest.mark.parametrize("said, fine", [
    ("% RT specified already configured for this VRF: 65000:5000\n", True),
    ("% Please unconfigure EVPN in VRF default\n", False)])
def test_the_same_route_targets_again_are_no_error(frr, said, fine):
    """The second Apply of a device with a tunnel said that BGP failed."""
    frr.said = "c(config-router-af)# route-target import 65000:5000\n" + said
    assert configure() is fine


@pytest.mark.parametrize("config", [PLAIN, TUNNEL], ids=["plain", "vlan"])
def test_the_tunnel_step_says_nothing_about_bgp(host, config):
    """It set advertise-all-vni in `router bgp 65000`, outside of the VRF."""
    make(host, config, **host.where)
    assert host.vtysh
    assert not [line for lines in host.vtysh for line in lines
                if "bgp" in line or "advertise" in line]


# ---- the list of cards ----

def test_the_client_does_not_offer_the_svi_as_a_port(host, monkeypatch):
    import psutil
    up = SimpleNamespace(isup=True, mtu=1500, speed=1000)
    monkeypatch.setattr(psutil, "net_if_stats", lambda: dict.fromkeys(
        ["ens2f0", "svi5000", "br5000", "vx5000-35f9e0", "vlan30"], up))
    monkeypatch.setattr(psutil, "net_if_addrs", dict)
    r = host.client.get("/api/interfaces", headers={"Authorization": f"Bearer {OPERATOR}"})
    names = {card["name"] for card in json.loads(r.data)}
    assert names == {"ens2f0", "br5000", "vx5000-35f9e0"}       # the tunnel is one, as before
