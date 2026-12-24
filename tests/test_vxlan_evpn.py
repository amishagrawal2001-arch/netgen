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
    that leads nowhere, took the server's own route to that network."""
    assert make(host, config, **host.where)["success"]
    svi = "svi5000" if config["vlan_id"] else "br5000"
    assert [c for c in changes(host) if c.startswith("ip addr add")] == [
        f"ip addr add 10.0.19.136/24 dev {svi}"]


# ---- the VLAN of the tunnel ----

def test_the_bridge_sends_to_its_vlan_interface_with_the_tag(host):
    """`pvid untagged` took the tag off, and svi5000 never got a frame."""
    make(host, TUNNEL, **host.where)
    assert [c for c in ran(host) if "bridge vlan add" in c and "self" in c] == [
        "bridge vlan add vid 100 dev br5000 self"]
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
    make(host, {**PLAIN, "multicast_group": "239.1.1.1", "vxlan_interface": "vx5000-d1",
                "underlay_route_interface": "vlan30@ens2f0"}, **host.where)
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
    frr = SimpleNamespace(config=TEMPLATE, asked=[], said="", vrf=VRF)

    def exec_run(cmd, **_kw):
        text = cmd if isinstance(cmd, str) else " ".join(cmd)
        frr.asked.append(text)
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


def test_the_empty_bgp_of_the_image_makes_way_for_evpn_in_the_vrf(frr):
    """FRR: "Please unconfigure EVPN in VRF default". With AS 65000, the
    default, no device ever announced a tunnel."""
    assert configure()
    assert deleted(frr) == ["vtysh -c configure terminal -c no router bgp 65000 -c end"]
    wanted = next(i for i, c in enumerate(frr.asked) if "advertise-all-vni" in c)
    assert frr.asked.index(deleted(frr)[0]) < wanted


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
