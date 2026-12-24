"""VXLAN with BGP EVPN, as a lab with FRR 8.5 and a second router showed it:
which addresses, VLANs and BGP instances a tunnel may touch."""
import json
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401
from tests.test_admin_console_devices import OPERATOR, changes, lab  # noqa: F401
from tests.test_server_stays_reachable import (  # noqa: F401
    TUNNEL, make, running, touched)
from tests.test_v05428_apply_tells_the_truth import _apply, rig  # noqa: F401
from utils import bgp, vxlan

PLAIN = {**TUNNEL, "vlan_id": None}
VRF = "vrf-d1"


@pytest.fixture
def host(running, monkeypatch):  # noqa: F811
    running.vtysh = []
    monkeypatch.setattr(vxlan, "_run_vtysh",
                        lambda _m, _c, lines: running.vtysh.append(list(lines)))
    running.where = {"container_name": "c", "frr_manager": running.frr}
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
        f"ip route replace 192.0.2.2/32 dev {card}"]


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


@pytest.mark.parametrize("uses, again", [("ens2f0", True), ("vlan30", False)])
def test_a_tunnel_of_an_older_version_gets_the_right_way_out(host, uses, again):
    host.vlans.update({"vlan30": "ens2f0", "vx5000-d1": "x"})
    run = host.container.exec_run

    def exec_run(cmd, **kw):
        if cmd == ["ip", "-d", "link", "show", "vx5000-d1"]:
            return SimpleNamespace(exit_code=0, output=(
                f"9: vx5000-d1: <UP> mtu 1450\n    vxlan id 5000 group 239.1.1.1 "
                f"local 192.0.2.1 dev {uses} srcport 0 0 dstport 4789\n").encode())
        return run(cmd, **kw)
    host.container.exec_run = exec_run
    made = make(host, {**PLAIN, "multicast_group": "239.1.1.1", "vxlan_interface": "vx5000-d1",
                       "underlay_route_interface": "vlan30@ens2f0"}, **host.where)
    assert made["success"] and "00:00:00:00:00:00" not in " ".join(ran(host))
    assert ("ip link del vx5000-d1" in changes(host)) is again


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
    monkeypatch.setattr(vxlan, "_list_vxlan_interfaces", lambda: list(tunnels))
    monkeypatch.setattr(vxlan, "_mac_of", lambda name: macs.get(name, ""))
    host.vlans.update({name: "x" for name in ("br5000", "veth5000")})


THEIRS = {"name": "vx5000-d2", "vni": 5000, "local": "192.0.2.77"}
OWN = {"name": "vx5000-d1", "vni": 5000, "local": "192.0.2.1"}
NAMED = {**TUNNEL, "vxlan_interface": "vx5000-d1"}


@pytest.mark.parametrize("tunnels, mac, by", [
    ([THEIRS], "aa:bb:00:13:88:01", "the tunnel vx5000-d2 from 192.0.2.77"),
    ([], "52:54:00:12:34:56", "the bridge br5000 of the server")])
@pytest.mark.parametrize("container", [True, False])
def test_the_names_of_another_one_are_left_alone(host, monkeypatch, tunnels, mac, by, container):
    """A second device with the same VNI took the pair of interfaces of the
    first, and the bridge with it when it was removed. A bridge of the server
    with that number lost its members."""
    on_the_server(host, monkeypatch, tunnels, br5000=mac)
    where = host.where if container else {}
    made = make(host, NAMED, **where)
    assert made == {"success": False, "error": f"VNI 5000 is in use by {by}. Use another VNI"}
    assert changes(host) == []
    vxlan.tear_down_vxlan_interface("d1", NAMED, **where)
    for name in ("br5000", "veth5000", "svi5000", "vx5000-d2"):
        assert touched(host, name) == []


@pytest.mark.parametrize("tunnels", [[], [OWN], [{**OWN, "local": "192.0.2.9"}],
                                     [{**THEIRS, "vni": 5001}]])
def test_its_own_tunnel_is_made_again_and_goes(host, monkeypatch, tunnels):
    on_the_server(host, monkeypatch, tunnels, br5000="aa:bb:00:13:88:01")
    assert make(host, NAMED, **host.where)["success"]
    vxlan.tear_down_vxlan_interface("d1", NAMED, **host.where)
    assert "ip link del br5000" in changes(host)


def test_the_mac_tells_whose_the_bridge_is(host, monkeypatch):
    make(host, PLAIN, **host.where)
    assert f"ip link set br5000 addr {vxlan._bridge_mac(5000)}" in ran(host)
    monkeypatch.setattr(vxlan.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        stdout="7: br5000: <UP> mtu 1450\n    link/ether aa:bb:00:13:88:01 brd ff:ff:ff:ff:ff:ff\n"))
    assert vxlan._mac_of("br5000") == vxlan._bridge_mac(5000) == "aa:bb:00:13:88:01"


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
def test_a_vlan_that_an_older_version_took_gets_free(host, mac, address, given_back):
    host.vlans["vlan100"] = "ens2f0"
    host.host.answer("ip", "addr", "show", "dev", "vlan100", out=(
        f"5: vlan100@ens2f0: <UP>\n    link/ether {mac} brd ff:ff:ff:ff:ff:ff\n"
        f"    inet {address} scope global vlan100\n"))
    make(host, TUNNEL, **host.where)
    assert ("ip addr del 10.0.19.136/24 dev vlan100" in ran(host)) is given_back
    said = [line for lines in host.vtysh for line in lines]
    assert ("interface vlan100" in said) is given_back
    assert f"ip link set svi5000 addr {SVI_MAC}" in ran(host)


# ---- Apply ----

@pytest.fixture
def applied(rig, monkeypatch):  # noqa: F811
    seen = SimpleNamespace(made=[], gone=[], rig=rig)
    monkeypatch.setattr(vxlan, "ensure_vxlan_interface", lambda _i, _n, config, **_k:
                        seen.made.append(config["vni"]) or {"success": True, "interface": "vx", "config": config})
    monkeypatch.setattr(vxlan, "tear_down_vxlan_interface", lambda _i, config, **_k:
                        seen.gone.append(config["vni"]) or True)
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
    assert "ens2f0" in names and not names & {"svi5000", "br5000", "vlan30"}
