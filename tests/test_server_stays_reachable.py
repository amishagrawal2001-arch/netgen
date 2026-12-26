"""Nothing that a device does may take the server's own way in away.

The check of Apply and Start looks at the card and the VLAN of the device.
Restart DHCP, the tunnels, Stop, Remove, Import and the EVPN routes had
other ways to the management card.
"""
import json
import os
import re
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401
from tests.test_admin_console_devices import (  # noqa: F401
    ADMIN, DEVICE, OPERATOR, changes, lab, management_vlan, send)

CLIENT = {"mode": "client", "interface": "vlan200", "timeout": 0,
          "ipv6_enabled": False}


@pytest.fixture
def running(lab, monkeypatch):  # noqa: F811
    """`lab` with containers: what they run changes the pretend host. The
    rows of `lab.host.devices` are the device database."""
    from utils import dhcp
    host = lab.host

    def exec_run(cmd, **_kw):
        import subprocess
        done = subprocess.run(cmd)
        return SimpleNamespace(exit_code=done.returncode,
                               output=done.stdout.encode())
    lab.container = SimpleNamespace(name="c", status="running",
                                    exec_run=exec_run,
                                    remove=lambda **_k: None)
    host.answers.append((lambda cmd: cmd[0] != "ip", 0, ""))
    host.answers.append((lambda cmd: cmd[:4] == ["ip", "-o", "link", "show"]
                         and cmd[4] != "dev", 1, ""))
    monkeypatch.setattr(dhcp, "_ensure_dhcp_container",
                        lambda *_a, **_k: lab.container)
    monkeypatch.setattr(dhcp, "_get_dhcp_container",
                        lambda *_a, **_k: lab.container)
    monkeypatch.setattr(dhcp, "_stop_dhcp_container", lambda *_a, **_k: True)
    monkeypatch.setattr(dhcp.time, "sleep", lambda _s: None)
    lab.frr = SimpleNamespace(
        client=SimpleNamespace(containers=SimpleNamespace(
            get=lambda _name: lab.container)),
        _get_container_name=lambda *_a, **_k: "ostg-frr-d1",
        stop_frr_container=lambda *_a, **_k: True,
        remove_frr_container=lambda *_a, **_k: True,
        vrf_name_for_device=lambda device_id: f"vrf-{device_id}")
    monkeypatch.setattr("utils.frr_docker.FRRDockerManager", type(
        "Manager", (), {"_vrf_name": lab.manager._vrf_name,
                        "__new__": lambda _cls: lab.frr}))
    # The shared manager is made on its first use. Not this one for the tests
    # that come later.
    monkeypatch.setattr("utils.frr_docker._LazyFRRManager._real", None)
    return lab


def row(lab, **more):  # noqa: F811
    device = {**DEVICE, "interface": "eno1", **more}
    for key in ("dhcp_config", "vxlan_config"):
        if key in device:
            device[key] = json.dumps(device[key])
    lab.host.devices[:] = [device]
    return device


def touched(lab, name):  # noqa: F811
    """The commands that change this very card or VLAN."""
    return [" ".join(c) for c in lab.host.commands
            if name in c and (c[0] == "dhclient" or c[0] == "ip" and
                              {"flush", "del", "set", "add", "replace"} & set(c))]


def post(lab, path, token=OPERATOR, **body):  # noqa: F811
    return lab.client.post(path, json=body,
                           environ_base={"REMOTE_ADDR": "10.9.9.9"},
                           headers={"Authorization": f"Bearer {token}"})


# ---- DHCP ----

def test_restart_dhcp_works_on_the_vlan_of_the_device(running):
    """The row has the card and the VLAN apart, and Restart took the card."""
    running.vlans["vlan200"] = "eno1"
    row(running, vlan="200", dhcp_mode="client", dhcp_config=CLIENT)
    r = post(running, "/api/device/dhcp/restart", device_id="d1")
    assert r.status_code == 200, r.get_json()
    assert "dhclient -4 -nw" in " | ".join(touched(running, "vlan200"))
    assert touched(running, "eno1") == []


def test_restart_dhcp_finds_the_vlan_under_its_second_name(running):
    """vlan30 is on another card, so Apply made vlan30-ens2f0."""
    running.vlans.update({"vlan30": "ens9", "vlan30-ens2f0": "ens2f0"})
    row(running, interface="ens2f0", vlan="30", dhcp_mode="client",
        dhcp_config={**CLIENT, "interface": "vlan30"})
    post(running, "/api/device/dhcp/restart", device_id="d1")
    assert touched(running, "vlan30-ens2f0")
    assert touched(running, "vlan30") == []


@pytest.mark.parametrize("mode", ["client", "server"])
def test_restart_dhcp_leaves_the_management_card(running, mode):
    row(running, dhcp_mode=mode, dhcp_config={**CLIENT, "mode": mode})
    r = post(running, "/api/device/dhcp/restart", device_id="d1")
    assert r.status_code == 500
    assert "the server itself is reached over eno1" in r.get_json()["error"]
    assert touched(running, "eno1") == []


def test_restart_dhcp_does_not_take_the_card_from_the_dhcp_settings(running):
    row(running, interface="ens2f0", dhcp_mode="client",
        dhcp_config={**CLIENT, "interface": "eno1"})
    post(running, "/api/device/dhcp/restart", device_id="d1")
    assert touched(running, "eno1") == []
    assert touched(running, "ens2f0")


def test_a_default_route_that_dhclient_left_does_not_stop_a_restart(running):
    running.vlans["vlan30"] = "ens2f0"
    running.host.on_top("vlan30", "ens2f0")
    running.host.default4 += "default via 10.30.0.1 dev vlan30\n"
    os.symlink("../vrf-d1", running.host.net / "vlan30" / "master")
    row(running, interface="ens2f0", vlan="30", dhcp_mode="client",
        dhcp_config={**CLIENT, "interface": "vlan30"})
    assert post(running, "/api/device/dhcp/restart",
                device_id="d1").status_code == 200
    assert touched(running, "vlan30")


@pytest.mark.parametrize("how", ["stop", "stop-by-hand", "remove", "clear_all"])
@pytest.mark.parametrize("mode", ["client", "server"])
def test_the_management_card_keeps_its_address(running, how, mode):
    """A device could get onto it before Apply asked. It can still be
    stopped and removed, without a question."""
    host = running.host
    host.answer("ip", "-4", "-o", "addr", "show", "dev", "eno1",
                out="2: eno1    inet 10.0.0.1/24 brd x scope global eno1\n")
    config = {**CLIENT, "mode": mode, "interface": "eno1",
              "pool_start": "10.0.0.100", "pool_end": "10.0.0.200",
              "pool_networks": ["10.0.0.0/24"], "gateway": "10.0.0.1"}
    if how == "stop-by-hand":
        row(running, interface="ens2f0")
        r = post(running, "/api/device/stop", device_id="d1", vlan="0",
                 interface="eno1", dhcp_config=config)
    else:
        row(running, dhcp_mode=mode, dhcp_config=config)
        r = post(running, {"stop": "/api/device/stop",
                           "remove": "/api/device/remove",
                           "clear_all": "/api/devices/clear_all"}[how],
                 ADMIN, device_id="d1", interface="eno1", vlan="0")
    assert r.status_code == 200, r.get_json()
    assert touched(running, "eno1") == []
    assert not host.ran("ip", "route", "del", "10.0.0.0/24")


def test_a_test_card_still_loses_the_address_of_its_client(running):
    row(running, interface="ens2f0", dhcp_mode="client",
        dhcp_config={**CLIENT, "interface": "ens2f0"})
    assert post(running, "/api/device/stop", device_id="d1", vlan="0",
                interface="ens2f0").status_code == 200
    assert "ip -4 addr flush dev ens2f0" in touched(running, "ens2f0")


# ---- a lease that came late ----

def late_lease(lab, monkeypatch, route="default via 10.30.0.1 dev vlan30\n"):  # noqa: F811
    from utils import dhcp, dhcp_monitor
    lab.host.on_top("vlan30", "ens2f0")
    os.symlink("../vrf-d1", lab.host.net / "vlan30" / "master")
    lab.host.answer("ip", "-4", "-o", "route", "show", "default", "dev",
                    "vlan30", out=route)
    lab.host.answer("ip", "-6", "-o", "route", "show", "default", "dev",
                    "vlan30")
    (lab.host.net / "vrf-d1").mkdir()
    lab.host.answers.append((lambda cmd: "replace" in cmd or "del" in cmd, 0, ""))
    monkeypatch.setattr(dhcp, "get_dhcp_client_snapshot", lambda *_a: {
        "dhcp_state": "Leased", "dhcp_running": True})
    row(lab, interface="ens2f0", vlan="30", dhcp_mode="client",
        dhcp_config={**CLIENT, "interface": "vlan30"})
    monitor = dhcp_monitor.DHCPClientMonitor(lab.srv.device_db)
    monitor._check_clients()
    return changes(lab)


def test_the_default_route_of_a_late_lease_goes_into_the_devices_table(
        running, monkeypatch):
    """dhclient put it into the server's own. Its answers could then leave
    over the test card."""
    assert late_lease(running, monkeypatch) == [
        "ip -4 route replace default via 10.30.0.1 dev vlan30 vrf vrf-d1",
        "ip -4 route del default via 10.30.0.1 dev vlan30"]


def test_nothing_is_moved_when_no_route_was_left(running, monkeypatch):
    assert late_lease(running, monkeypatch, route="") == []


# ---- a kernel without VRF: the client's route stays in the server's table ----

@pytest.fixture
def no_vrf(running, monkeypatch):
    """The route table of the server, with a DHCP client on vlan30."""
    import subprocess
    lab, before = running, subprocess.run
    lab.vlans["vlan30"] = "ens2f0"
    lab.host.on_top("vlan30", "ens2f0")
    lab.leased = False

    def client_routes(keep):
        lab.host.default4 = "".join(
            line for line in lab.host.default4.splitlines(True)
            if "vlan30" not in line or keep(line))

    def run(cmd, **kw):
        cmd = [str(c) for c in cmd]
        text = " ".join(cmd)
        if text.startswith("dhclient -4 -nw") and cmd[-1] == "vlan30":
            metric = re.search(r"IF_METRIC=(\d+)", text)
            lab.leased = True
            lab.host.default4 += "default via 10.30.0.1 dev vlan30" + (
                f" metric {metric[1]}\n" if metric else "\n")
        elif text == "ip -4 addr flush dev vlan30":
            lab.leased = False      # Linux takes the routes away with it
            client_routes(lambda line: False)
        elif text == "ip -4 route del default via 10.30.0.1 dev vlan30":
            client_routes(lambda line: "metric" in line)
            return SimpleNamespace(returncode=0, stderr="", stdout="")
        elif text.startswith("ip -o -4 addr show dev vlan30"):
            return SimpleNamespace(returncode=0, stderr="", stdout=(
                "7: vlan30    inet 10.30.0.7/24 scope global vlan30\n"
                if lab.leased else ""))
        elif text in ("ip -4 -o route show default dev vlan30",
                      "ip route show dev vlan30"):
            return SimpleNamespace(returncode=0, stderr="", stdout="".join(
                line for line in lab.host.default4.splitlines(True)
                if "vlan30" in line))
        return before(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    device = row(lab, interface="ens2f0", vlan="30", dhcp_mode="client",
                 dhcp_config={**CLIENT, "interface": "vlan30", "timeout": 5})
    lab.srv.device_db.update_device = lambda _id, new: device.update(new)
    lab.device = device
    return lab


OWN = pytest.mark.parametrize("own", [
    "default via 10.0.0.1 dev eno1 proto dhcp metric 100\n",
    "default via 10.0.0.1 dev eno1 proto static\n", ""])


@OWN
def test_a_client_without_vrf_can_be_restarted_and_stopped(no_vrf, own):
    """Its default route made its VLAN count as the way to the server."""
    no_vrf.host.default4 = own
    for _ in range(2):
        r = post(no_vrf, "/api/device/dhcp/restart", device_id="d1")
        assert r.status_code == 200, r.get_json()
        assert no_vrf.device["dhcp_state"] == "Leased"
        assert no_vrf.device["dhcp_lease_gateway"] == "10.30.0.1"
        # Any route of the server wins over it.
        assert no_vrf.host.default4 == (
            own + "default via 10.30.0.1 dev vlan30 metric 4242000\n")
    r = post(no_vrf, "/api/device/stop", device_id="d1", vlan="30",
             interface="ens2f0")
    assert r.status_code == 200
    assert (no_vrf.leased, no_vrf.host.default4) == (False, own)
    assert no_vrf.device["dhcp_state"] == "Stopped"


@pytest.mark.parametrize("path", ["/api/device/stop", "/api/device/dhcp/restart"])
def test_a_client_of_an_older_version_can_still_be_stopped(no_vrf, path):
    """Its default route has no mark. The lease tells whose it is."""
    old = "default via 10.30.0.1 dev vlan30\n"
    own = "default via 10.0.0.1 dev eno1 metric 100\n"
    no_vrf.host.default4 = old + own
    no_vrf.leased = True
    no_vrf.device.update(dhcp_state="Leased", dhcp_lease_gateway="10.30.0.1")
    r = post(no_vrf, path, device_id="d1", vlan="30", interface="ens2f0")
    assert r.status_code == 200, r.get_json()
    assert old not in no_vrf.host.default4 and own in no_vrf.host.default4
    assert no_vrf.leased is path.endswith("restart")


@pytest.mark.parametrize("routes, gateway", [
    ("default via 10.30.0.1 dev vlan30\n", "10.30.0.1"),
    ("default via 10.30.0.1 dev vlan30\ndefault via 10.0.0.1 dev eno1\n", ""),
    ("default via 10.30.0.1 dev vlan30\ndefault via 10.0.0.1 dev eno1\n", "10.30.0.9"),
])
def test_a_route_that_can_be_the_servers_own_stays(no_vrf, routes, gateway):
    no_vrf.host.default4, no_vrf.leased = routes, True
    no_vrf.device.update(dhcp_state="Leased", dhcp_lease_gateway=gateway)
    post(no_vrf, "/api/device/stop", device_id="d1", vlan="30", interface="ens2f0")
    assert no_vrf.host.default4 == routes and no_vrf.leased
    assert post(no_vrf, "/api/device/dhcp/restart",
                device_id="d1").status_code == 500


# ---- tunnels ----

TUNNEL = {"enabled": True, "vni": 5000, "vlan_id": 100,
          "local_ip": "192.0.2.1", "remote_peers": ["192.0.2.2"],
          "underlay_interface": "ens2f0", "udp_port": 4789}


@pytest.fixture
def tunnel(running, monkeypatch):
    """The server is reached over vlan100."""
    management_vlan(running)
    from utils import vxlan
    monkeypatch.setattr(vxlan, "_run_vtysh", lambda *_a, **_k: "")
    return running


def make(lab, config, **where):  # noqa: F811
    from utils import vxlan
    with lab.srv.app.test_request_context(
            environ_base={"REMOTE_ADDR": "10.9.9.9"}):
        return vxlan.ensure_vxlan_interface(
            "d1", "router-1", config, **where)


@pytest.mark.parametrize("config, name", [
    ({"vlan_id": 300, "vxlan_interface": "vlan100"}, "vlan100"),
    ({"vlan_id": 300, "vni": 77}, "br77"),
    ({"vlan_id": 300, "vni": 77}, "veth77")])
def test_no_tunnel_takes_over_the_way_to_the_server(tunnel, config, name):
    if name != "vlan100":
        tunnel.host.on_top(name, "eno1")
        tunnel.host.default4 = f"default via 10.0.0.1 dev {name}\n"
        tunnel.host.routes["10.9.9.9"] = name
    for where in ({}, {"container_name": "c", "frr_manager": tunnel.frr}):
        made = make(tunnel, {**TUNNEL, **config}, **where)
        assert made["success"] is False
        assert f"the server itself is reached over {name}" in made["error"]
    assert changes(tunnel) == []


def test_a_tunnel_with_the_number_of_the_management_vlan(tunnel):
    """Its SVI was vlan100 too: the server lost its address to the tunnel, and
    the VLAN when the tunnel was removed. Then such a tunnel was refused."""
    where = {"container_name": "c", "frr_manager": tunnel.frr}
    assert make(tunnel, TUNNEL, **where)["success"]
    assert "ip link add svi5000 link br5000 type vlan id 100" in changes(tunnel)
    from utils import vxlan
    vxlan.tear_down_vxlan_interface("d1", TUNNEL, **where)
    assert touched(tunnel, "vlan100") == []


@pytest.mark.parametrize("inside", [True, False], ids=["container", "host"])
@pytest.mark.parametrize("config, name", [
    ({}, "vlan100"), ({"vxlan_interface": "vlan100"}, "vlan100"),
    ({"vlan_id": 300, "vni": 77}, "br77")])
def test_taking_a_tunnel_down_leaves_the_way_to_the_server(
        tunnel, config, name, inside):
    """It could be made before that was checked."""
    from utils import vxlan
    if name == "br77":
        tunnel.host.on_top("br77", "eno1")
        tunnel.host.default4 = "default via 10.0.0.1 dev br77\n"
        tunnel.host.routes["10.9.9.9"] = "br77"
    config = {**TUNNEL, **config}
    vni = config["vni"]
    for made in (f"vx{vni}-d1", f"br{vni}"):
        if made != name:
            tunnel.vlans[made] = "x"
    with tunnel.srv.app.test_request_context(
            environ_base={"REMOTE_ADDR": "10.9.9.9"}):
        vxlan.tear_down_vxlan_interface("d1", config, **(
            {"container_name": "c", "frr_manager": tunnel.frr}
            if inside else {}))
    assert touched(tunnel, name) == []
    assert f"ip link del vx{vni}-d1" in changes(tunnel)


def test_removing_a_tunnel_takes_the_names_of_the_stored_one(tunnel):
    row(tunnel, interface="ens2f0", protocols=["VXLAN"], vxlan_config={
        "tunnels": [{**TUNNEL, "vlan_id": 300, "vxlan_interface": "vx5000-d1"}]})
    r = post(tunnel, "/api/device/vxlan/remove", device_id="d1", vni=5000,
             vxlan_config={"vni": 77, "vxlan_interface": "ens2f0",
                           "vlan_id": 30})
    assert r.status_code == 200, r.get_json()
    assert touched(tunnel, "ens2f0") == [] and touched(tunnel, "vlan30") == []
    assert "ip link del vx5000-d1" in changes(tunnel)
    assert "update_device" in tunnel.saved      # it is gone from the row too


@pytest.mark.parametrize("stored", [None, {"tunnels": []}, "{not json",
                                    {"tunnels": [{**TUNNEL, "vni": 6000}]}])
def test_a_tunnel_that_the_device_does_not_have_removes_nothing(
        tunnel, stored):
    row(tunnel, interface="ens2f0", vxlan_config=stored)
    r = post(tunnel, "/api/device/vxlan/remove", device_id="d1", vni=5000,
             vxlan_config={**TUNNEL, "vxlan_interface": "ens2f0"})
    assert r.status_code == 200
    assert changes(tunnel) == []


# ---- Import ----

@pytest.mark.parametrize("token", [OPERATOR, ADMIN])
@pytest.mark.parametrize("card", ["eno1", "eno1,", "TG 0 - Port: eno1"])
def test_an_import_asks_what_apply_asks(lab, token, card):  # noqa: F811
    """The server called itself for it, from 127.0.0.1: nobody knew that
    the person comes in over eno1. The default route is on eno2."""
    lab.host.card("eno2", "0000:01:00.1", "tg3")
    lab.host.default4 = "default via 172.16.0.1 dev eno2 proto static\n"
    r = post(lab, "/api/devices/import", token, devices=[
        {**DEVICE, "interface": card, "force": True, "confirm": "eno1"}])
    answer = r.get_json()
    assert (answer["imported"], answer["failed"]) == (0, 1)
    assert "you are connected to the server through it" in answer["errors"][0]
    assert changes(lab) == []


def test_an_import_onto_a_test_card_is_an_apply(lab):  # noqa: F811
    r = post(lab, "/api/devices/import", devices=[
        {**DEVICE, "interface": "ens2f0", "ipv4": "192.0.2.1"}])
    assert "MANAGEMENT" not in r.get_data(as_text=True)
    assert "ip link set ens2f0 up" in changes(lab)


# ---- EVPN type 5 ----

def inject(lab, remote="10.9.9.9", **body):  # noqa: F811
    lab.host.answer("ip", "-4", "-o", "route", "show", "default",
                    out=lab.host.default4)
    lab.host.commands.clear()
    r = lab.client.post(
        "/api/evpn/type5/inject", environ_base={"REMOTE_ADDR": remote},
        headers={"Authorization": f"Bearer {OPERATOR}"},
        json={"dev": "ens2f0", "base_prefix": "10.100.0.0", "prefix_len": 24,
              "count": 100, **body})
    return r, changes(lab)


@pytest.mark.parametrize("table", [None, 0, 253, 254, 255, True, "main"])
@pytest.mark.parametrize("prefix, remote, what", [
    ("10.9.0.0", "10.9.9.9", "10.9.9.9, the address you are connected from"),
    ("10.9.0.0", "::ffff:10.9.9.9", "10.9.9.9, the address"),
    ("10.0.0.0", "10.9.9.9", "10.0.0.1, the router that this server")])
def test_routes_that_would_cut_us_off_are_refused(
        lab, table, prefix, remote, what):  # noqa: F811
    r, ran = inject(lab, remote, base_prefix=prefix, vrf_table=table)
    assert r.status_code == 409 and ran == []
    assert what in r.get_json()["error"]
    assert r.get_json()["code"] == "CUTS_SERVER_OFF"


@pytest.mark.parametrize("body", [
    {}, {"base_prefix": "10.9.0.0", "count": 9},        # up to 10.9.8.255
    {"base_prefix": "10.9.0.0", "vrf_table": 1001}])
def test_all_other_routes_go_in_as_before(lab, body):  # noqa: F811
    r, ran = inject(lab, **body)
    assert r.status_code == 200, r.get_json()
    assert len(ran) == body.get("count", 100)
    assert all(re.match(r"ip route add 10\.\d+\.\d+\.0/24 dev ens2f0", c)
               for c in ran)


def test_the_router_of_a_host_that_can_not_be_asked(lab):  # noqa: F811
    lab.host.answer("ip", "-4", "-o", "route", "show", "default", code=1)
    from utils.dpdk_bind_safety import SafetyCheckError, collect_default_gateways
    with pytest.raises(SafetyCheckError):
        collect_default_gateways()
    lab.host.answer("ip", "-4", "-o", "route", "show", "default", out=(
        "default proto static metric 100 \\\tnexthop via 10.0.0.1 dev eno1 "
        "weight 1 \\\tnexthop via 10.0.0.2 dev eno1 weight 1 \n"
        "default via 10.0.0.3 dev eno1 metric 200 \n"))
    assert collect_default_gateways() == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]
