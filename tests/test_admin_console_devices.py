"""A test device must not take the way to the server away.

A device without a VLAN takes the whole card, and a new VLAN first removes
an old one with the same number. Both could hit the card or the VLAN that
the server is reached over, with the login of an operator.
"""
import os
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401

ADMIN, OPERATOR = "adm1n-token-xyz", "op-token-xyz"
DEVICE = {"device_id": "d1", "device_name": "router-1", "vlan": "0",
          "ipv4": "10.0.0.50", "ipv4_mask": "24", "ipv4_gateway": "10.0.0.1",
          "mac": "02:00:00:00:00:01", "protocols": []}


@pytest.fixture
def lab(server, monkeypatch):
    """The pretend host with VLANs in `lab.vlans` ({name: card below}).
    There is no Docker, so an Apply that is allowed ends with an error, but
    after its `ip` commands."""
    srv, host = server.srv, server.host
    server.vlans = {}
    monkeypatch.setattr(srv, "_AUTH_TOKEN_MAP",
                        {ADMIN: "admin", OPERATOR: "operator"})
    from utils import device_database, frr_docker
    server.manager = frr_docker.FRRDockerManager

    class NoDocker:
        _vrf_name = frr_docker.FRRDockerManager._vrf_name

        def __init__(self, *_a, **_k):
            raise RuntimeError("no Docker here")
    monkeypatch.setattr(frr_docker, "FRRDockerManager", NoDocker)
    monkeypatch.setattr(frr_docker, "stop_frr_container",
                        lambda *_a, **_k: False)
    server.saved = []
    db = SimpleNamespace(
        get_all_devices=lambda *_a, **_k: list(host.devices),
        get_devices_by_interface=lambda *_a, **_k: [],
        get_device=lambda device_id: next(
            (d for d in host.devices if d["device_id"] == device_id), None))

    class Db:
        def __getattr__(self, name):
            def change(*args, **_kw):
                server.saved.append(name)
                return True
            return getattr(db, name, change)
    monkeypatch.setattr(srv, "device_db", Db())
    monkeypatch.setattr(device_database, "DeviceDatabase", lambda *a, **k: Db())

    def links(cmd):
        """What `ip link` does to the VLANs."""
        if cmd[:3] == ["ip", "link", "del"]:
            server.vlans.pop(cmd[-1], None)
        elif cmd[:3] == ["ip", "link", "add"] and "vlan" in cmd:
            name = cmd[cmd.index("name") + 1] if "name" in cmd else cmd[3]
            server.vlans[name] = cmd[cmd.index("link", 3) + 1]

    run = host.run

    def with_vlans(cmd, **kw):
        cmd = [str(c) for c in cmd]
        words = [w for w in cmd if w not in ("-o", "-d")]
        if words[:3] == ["ip", "link", "show"] and \
                words[3:4] != ["dev"] and words[3:4]:
            host.commands.append(cmd)
            card = server.vlans.get(words[3])
            if card:
                return SimpleNamespace(
                    returncode=0, stderr="",
                    stdout=f"5: {words[3]}@{card}: <BROADCAST,UP> mtu 1500\n")
            known = (host.net / words[3]).is_dir()
            return SimpleNamespace(
                returncode=0 if known else 1, stderr="",
                stdout=f"2: {words[3]}: <BROADCAST,UP> mtu 1500\n"
                       if known else "")
        links(cmd)
        return run(cmd, **kw)
    monkeypatch.setattr("subprocess.run", with_vlans)
    host.answer("ip", "-4", "-o", "addr", "show", "dev", "eno1",
                out="2: eno1    inet 10.0.0.5/24 brd x scope global eno1\n")
    # everything else that an Apply runs works and says nothing
    host.answers.append((
        lambda cmd: cmd[:2] in (["ip", "link"], ["ip", "addr"],
                                ["ip", "route"], ["ip", "-6"],
                                ["ip", "-4"]) and "default" not in cmd
        or cmd[0] in ("sysctl", "arping", "ping", "ndisc6"), 0, ""))
    return server


def management_vlan(lab):
    """Netplan made vlan100 on eno1, and the server is reached over it."""
    host = lab.host
    host.on_top("vlan100", "eno1")
    lab.vlans["vlan100"] = "eno1"
    host.default4 = "default via 10.0.0.1 dev vlan100 proto static\n"
    host.routes["10.9.9.9"] = "vlan100"


def send(lab, path, token=ADMIN, **more):
    return lab.client.post(path, json={**DEVICE, **more},
                           environ_base={"REMOTE_ADDR": "10.9.9.9"},
                           headers={"Authorization": f"Bearer {token}"})


def changes(lab):
    return [" ".join(c) for c in lab.host.commands if c[0] == "ip" and
            {"set", "add", "del", "replace", "flush"} & set(c)]


def actions(lab):
    return lab.client.get(
        "/api/admin/actions?limit=20",
        headers={"Authorization": f"Bearer {ADMIN}"}).get_json()["actions"]


BOTH = pytest.mark.parametrize("path, action", [
    ("/api/device/apply", "add_device"),
    ("/api/device/start", "start_device")])


@BOTH
@pytest.mark.parametrize("card", ["eno1", "TG 0 - Port: eno1", "enp1s0f0"])
def test_no_device_goes_onto_the_management_card(lab, path, action, card):
    for token, more in ((OPERATOR, {}), (OPERATOR, {"force": True}),
                        (OPERATOR, {"force": True, "confirm": "eno1"}),
                        (ADMIN, {}), (ADMIN, {"force": True})):
        r = send(lab, path, token, interface=card, **more)
        answer = r.get_json()
        assert (r.status_code, answer["code"]) == (409, "MANAGEMENT_CARD")
        assert answer["can_force"] is (token == ADMIN)
        assert answer["type_to_confirm"] == "eno1"
        assert "eno1 is the management card" in answer["error"]
        assert "Use another card, or a VLAN on this one." in answer["error"]
        # The client offers to force past a conflict with another device.
        assert "force_supported" not in answer
    assert changes(lab) == [] and lab.saved == []
    row = actions(lab)[0]
    assert (row["action"], row["target"], row["rc"]) == (
        action, "eno1", "refused")


@BOTH
def test_an_admin_who_types_the_name_can_do_it(lab, path, action):
    r = send(lab, path, interface="eno1", force=True, confirm="eno1")
    assert r.status_code != 409
    assert "ip link set eno1 up" in changes(lab)
    row = actions(lab)[0]
    assert (row["action"], row["target"], row["forced"]) == (
        action, "eno1", True)


@BOTH
def test_no_device_when_the_card_can_not_be_checked(lab, path, action):
    lab.host.ip_broken = True
    lab.host.answers = []
    r = send(lab, path, OPERATOR, interface="ens2f0")
    assert (r.status_code, r.get_json()["code"]) == (409, "MANAGEMENT_CARD")
    assert "could not check" in r.get_json()["error"]
    assert changes(lab) == []


@BOTH
def test_a_test_card_takes_a_device_as_before(lab, path, action):
    r = send(lab, path, OPERATOR, interface="ens2f0", ipv4="192.0.2.1")
    assert r.status_code != 409
    assert "ip link set ens2f0 up" in changes(lab)


@BOTH
@pytest.mark.parametrize("card, vlan", [("ens2f0", "0"), ("vlan30", "30")])
def test_a_default_route_of_its_own_dhcp_client_stops_no_device(
        lab, path, action, card, vlan):
    """dhclient puts it into the table of the server, not of the device."""
    more = {"interface": "ens2f0", "vlan": vlan, "ipv4": "192.0.2.1"}
    if vlan != "0":
        lab.host.on_top("vlan30", "ens2f0")
        lab.vlans["vlan30"] = "ens2f0"
    lab.host.default4 += f"default via 192.0.2.254 dev {card}\n"
    assert send(lab, path, OPERATOR, **more).status_code == 409
    os.symlink("../vrf-d1", lab.host.net / card / "master")
    assert send(lab, path, OPERATOR, **more).status_code != 409
    # The table of another device says nothing about this one.
    assert send(lab, path, OPERATOR, **more, device_id="d2").status_code == 409


@BOTH
def test_a_router_that_announces_itself_stops_no_device(lab, path, action):
    """Every IPv6 router on a test network does that, and Linux then has a
    default route over the test card."""
    lab.host.default6 = "default via fe80::1 dev ens2f0 proto ra metric 1024\n"
    more = {"interface": "ens2f0", "ipv4": "192.0.2.1"}
    assert send(lab, path, OPERATOR, **more).status_code != 409
    # Without an IPv4 one it can be the way to the server ...
    v4, lab.host.default4 = lab.host.default4, ""
    assert send(lab, path, OPERATOR, **more).status_code == 409
    # ... and so can one that somebody set by hand.
    lab.host.default4 = v4
    lab.host.default6 = "default via fe80::1 dev ens2f0 proto static\n"
    assert send(lab, path, OPERATOR, **more).status_code == 409


def test_a_vlan_on_the_management_card_is_fine(lab):
    r = send(lab, "/api/device/apply", OPERATOR, interface="eno1", vlan="200")
    assert r.status_code != 409
    assert lab.vlans == {"vlan200": "eno1"}
    assert not [c for c in changes(lab) if "eno1" in c.split()
                and "add link eno1" not in c]


@BOTH
@pytest.mark.parametrize("card", ["eno1", "ens2f0"])
def test_no_device_goes_into_the_management_vlan(lab, path, action, card):
    """Not from a test card either. Apply first removed the VLAN there: no
    device used it."""
    management_vlan(lab)
    r = send(lab, path, OPERATOR, interface=card, vlan="100",
             ipv4="192.0.2.1")
    answer = r.get_json()
    assert (r.status_code, answer["type_to_confirm"]) == (409, "vlan100")
    assert answer["error"].endswith("Use another VLAN.")
    assert changes(lab) == [] and lab.vlans == {"vlan100": "eno1"}


def test_a_forced_apply_does_not_remove_the_management_vlan(lab):
    management_vlan(lab)
    r = send(lab, "/api/device/apply", interface="ens2f0", vlan="100",
             ipv4="192.0.2.1", force=True, confirm="vlan100")
    assert r.status_code != 409
    assert lab.vlans == {"vlan100": "eno1", "vlan100-ens2f0": "ens2f0"}
    assert not [c for c in changes(lab) if "vlan100" in c.split()]


@pytest.mark.parametrize("card, goes", [
    ("eno1", False), ("enp1s0f0", False), ("vlan100", False),
    ("ens2f0", True)])
def test_no_container_takes_the_way_to_the_server(lab, card, goes):
    """BGP, OSPF, IS-IS and the container itself can be started without an
    Apply, with any card in the request."""
    if card == "vlan100":
        management_vlan(lab)
    manager = SimpleNamespace(_vrf_name=lambda _id: "vrf-d1",
                              _vrf_table=lambda _id: 1001)
    made = lab.manager._create_vrf(manager, "d1", card)
    taken = [c for c in changes(lab) if "master vrf-d1" in c]
    assert (made, taken) == (
        ("vrf-d1", [f"ip link set {card} master vrf-d1"]) if goes
        else (None, []))


def in_table(lab, card, remote="10.9.9.9", local="10.0.0.5"):
    """Does the container's start take the card, for a caller at `remote`
    who asked the server's address `local`?"""
    lab.host.commands.clear()
    manager = SimpleNamespace(_vrf_name=lambda _id: "vrf-d1",
                              _vrf_table=lambda _id: 1001)
    socket = SimpleNamespace(getsockname=lambda: (local, 5050))
    with lab.srv.app.test_request_context(environ_base={
            "REMOTE_ADDR": remote, "werkzeug.socket": socket}):
        made = lab.manager._create_vrf(manager, "d1", card)
    if not made:        # nor an empty table, that BGP would then go into
        assert not [c for c in changes(lab) if "vrf-d1" in c]
    return made == "vrf-d1"


def test_the_address_that_was_called_tells_the_card(lab):
    """The device's address is on the test card by then. A caller in the same
    network seems to come in over that card, and the device got no table."""
    lab.host.routes["10.0.0.77"] = "ens2f0"
    assert in_table(lab, "ens2f0", remote="10.0.0.77")
    assert not in_table(lab, "eno1", remote="10.0.0.77")
    # When nobody knows the address that was called, the caller's counts.
    assert not in_table(lab, "ens2f0", remote="10.0.0.77", local="10.0.0.99")


def test_a_management_card_with_a_table_of_its_own_stays_out(lab):
    """`ip rule` sends the answers of 172.16.0.5 back over eno2. No route in
    the main table says so."""
    lab.host.card("eno2", "0000:01:00.1", "tg3")
    lab.host.addresses["172.16.0.5/24"] = "eno2"
    assert not in_table(lab, "eno2", local="172.16.0.5")
    assert in_table(lab, "ens2f0", local="172.16.0.5")


def test_an_ssh_session_keeps_its_card(lab, monkeypatch):
    lab.host.card("eno2", "0000:01:00.1", "tg3")
    lab.host.addresses["172.16.0.5/24"] = "eno2"
    monkeypatch.setenv("SSH_CONNECTION", "10.9.9.9 55555 172.16.0.5 22")
    assert not in_table(lab, "eno2")


def test_an_announced_route_does_not_keep_a_card_out(lab):
    lab.host.default6 = "default via fe80::1 dev ens2f0 proto ra metric 1024\n"
    assert in_table(lab, "ens2f0")


def test_apply_says_why_the_device_has_no_routing_table(lab):
    """The device was called fine, and OSPF said "start the device again"."""
    from utils.frr_docker import missing_vrf_reason, _VRF_ERRORS
    manager = SimpleNamespace(_vrf_name=lambda _id: "vrf-d9",
                              _vrf_table=lambda _id: 1001)
    lab.manager._create_vrf(manager, "d9", "eno1")
    try:
        assert "reached over eno1" in missing_vrf_reason("d9")
        warning = lab.srv._container_warning("d9", ["BGP", "OSPF"], None)
        assert warning["code"] == "no_vrf"
        assert "OSPF cannot run: the server itself" in warning["message"]
    finally:
        _VRF_ERRORS.pop("d9", None)


def test_no_container_takes_a_card_that_can_not_be_checked(lab):
    lab.host.answer("ip", "-o", "route", "show", "default", code=1)
    manager = SimpleNamespace(_vrf_name=lambda _id: "vrf-d1",
                              _vrf_table=lambda _id: 1001)
    assert lab.manager._create_vrf(manager, "d1", "ens2f0") is None
    assert not [c for c in changes(lab) if "master" in c]


def test_an_old_vlan_that_nobody_needs_still_goes(lab):
    lab.vlans["vlan30"] = "ens9"
    send(lab, "/api/device/apply", OPERATOR, interface="ens2f0", vlan="30",
         ipv4="192.0.2.1")
    assert lab.vlans == {"vlan30": "ens2f0"}


def test_an_old_vlan_stays_when_nobody_can_say_who_needs_it(lab, monkeypatch):
    lab.vlans["vlan30"] = "ens9"

    def unknown():
        raise OSError("no answer")
    refused = lab.srv._device_refused
    monkeypatch.setattr(lab.srv, "_device_refused", lambda *a: (
        refused(*a), monkeypatch.setattr(
            lab.srv, "_management_ifaces", unknown))[0])
    send(lab, "/api/device/apply", OPERATOR, interface="ens2f0", vlan="30",
         ipv4="192.0.2.1")
    assert lab.vlans == {"vlan30": "ens9", "vlan30-ens2f0": "ens2f0"}


def test_removing_a_device_leaves_the_management_vlan(lab):
    """A device could get into it before this was checked."""
    management_vlan(lab)
    lab.vlans["vlan30"] = "ens2f0"
    with lab.srv.app.test_request_context(
            environ_base={"REMOTE_ADDR": "10.9.9.9"}):
        report = lab.srv._teardown_stale_vlan_subif("100", "eno1")
        assert report == {"deleted": [],
                          "kept_reason": "the server is reached over vlan100"}
        assert lab.srv._teardown_stale_vlan_subif("30", "ens2f0") == {
            "deleted": ["vlan30"], "kept_reason": None}
    assert lab.vlans == {"vlan100": "eno1"}


# ---- eth1 is not eth10 ----

LINKS = """2: eth1: <BROADCAST,UP> mtu 1500
3: eth10: <BROADCAST,UP> mtu 1500
5: vlan5@eth10: <BROADCAST,UP> mtu 1500
6: vlan6@eth1: <BROADCAST,UP> mtu 1500
"""


@pytest.fixture
def eth1_and_eth10(server, monkeypatch, tmp_path):
    from utils.device_database import DeviceDatabase
    host = server.host
    host.card("eth1", "0000:3b:00.0", "ice")
    host.card("eth10", "0000:3b:00.1", "ice")
    for words in (("ip", "link", "show"), ("ip", "-d", "link", "show")):
        host.answer(*words, out=LINKS)
    for name, card in (("vlan5", "eth10"), ("vlan6", "eth1")):
        for show in (("ip", "link", "show"), ("ip", "-d", "link", "show")):
            host.answer(*show, name,
                        out=f"5: {name}@{card}: <BROADCAST,UP> mtu 1500\n")
        host.answer("ip", "link", "show", f"{name}@{card}", code=1)
    for words in (("ip", "addr"), ("ip", "-6", "addr"), ("ip", "link", "set"),
                  ("ip", "link", "del")):
        host.answer(*words)
    db = DeviceDatabase(str(tmp_path / "eth.db"))
    for n, card in enumerate(("eth1", "eth10", "TG 0 - Port: eth1",
                              "TG 0 - Port: eth10", "vlan5@eth10",
                              "vlan6@eth1")):
        db.add_device({"device_id": f"d{n}", "device_name": f"d{n}",
                       "interface": card, "server_interface": card,
                       "vlan": "0"})
    monkeypatch.setattr(server.srv, "device_db", db)
    return server


def test_a_reset_of_eth1_leaves_the_vlans_of_eth10(eth1_and_eth10):
    r = eth1_and_eth10.client.post("/api/interface/reset",
                                   json={"interface": "eth1"})
    assert r.get_json()["success"] is True, r.get_json()
    ran = [" ".join(c) for c in eth1_and_eth10.host.commands]
    assert "ip link del vlan6" in ran
    assert not [c for c in ran if "vlan5" in c and
                {"del", "set"} & set(c.split())]


@pytest.mark.parametrize("card, found", [
    ("eth1", {"d0", "d2", "d5"}), ("eth10", {"d1", "d3", "d4"}),
    ("eth", set())])
def test_the_devices_of_a_card_are_found_by_its_whole_name(
        eth1_and_eth10, card, found):
    rows = eth1_and_eth10.srv.device_db.get_devices_by_interface(card)
    assert {row["device_id"] for row in rows} == found
