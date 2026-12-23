"""v0.5.428 (F2): POST /api/ospf/cleanup removes OSPF, not the device.

It used to stop the device's whole FRR container ("remove_ospf_config
method doesn't exist yet"): BGP and IS-IS went down with it, the real
teardown then ran against a stopped container, and the answer was 200
anyway. The database kept OSPF, so the next Device Start brought it back.
"""
from __future__ import annotations

import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

from tests._frr_ospf_model import (
    BGP_ISIS_BLOCKS, DEVICE_ID, DEVICE_NAME, FakeFrr, join_threads, make_rig, ospf_lock_is_held,
    ui_config,
)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    yield from make_rig(tmp_path, monkeypatch)


def running(rig, **over):
    rig.add_device()
    rig.frr.static_blocks = BGP_ISIS_BLOCKS
    assert rig.configure(ui_config("ngt0", **over)).status_code == 200
    join_threads()
    rig.db.update_device(DEVICE_ID, {
        "ospf_ipv4_running": True, "ospf_ipv6_running": True, "ospf_established": True,
        "ospf_ipv4_established": True, "ospf_ipv6_established": True, "ospf_state": "Established",
        "ospf_neighbors": '[{"neighbor_id": "192.255.0.12", "type": "IPv4"}]'})


def assert_db_without_ospf(rig):
    row = rig.row()
    assert row["ospf_config"] == {}
    assert row["protocols"] == ["BGP", "IS-IS"]
    assert not any(row[f"ospf_{k}"] for k in (
        "ipv4_running", "ipv6_running", "established", "ipv4_established", "ipv6_established",
        "neighbors"))
    assert row["ospf_state"] == "Down"


def test_cleanup_removes_only_ospf(rig):
    running(rig)
    other = rig.frr.other_protocols()
    before = rig.row()
    resp = rig.cleanup()
    assert resp.status_code == 200, resp.get_json()
    assert rig.container.status == "running"
    assert not rig.mgr.stop_frr_container.called
    assert not rig.container.stop.called and not rig.container.restart.called
    assert rig.frr.ospf_lines() == []
    assert rig.frr.other_protocols() == other
    assert rig.frr.saved == rig.frr.running_config()
    assert_db_without_ospf(rig)
    after = rig.row()
    for key in ("bgp_config", "isis_config", "status", "ipv4_address", "loopback_ipv4"):
        assert after[key] == before[key]


def test_cleanup_keeps_the_answer_keys_and_is_repeatable(rig):
    running(rig)
    for _ in range(2):
        resp = rig.cleanup()
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["device_id"] == DEVICE_ID and body["docker_cleanup"] is True
        assert DEVICE_ID in body["message"]
    assert_db_without_ospf(rig)


@pytest.mark.parametrize("vlan,iface", [("20", "vlan20"), ("0", "ngt0")])
def test_cleanup_finds_the_interface_ospf_really_runs_on(tmp_path, monkeypatch, vlan, iface):
    for rig in make_rig(tmp_path, monkeypatch, FakeFrr(iface)):
        rig.add_device(vlan=vlan, ospf_config=ui_config("TG 0 - ngt0"))
        rig.frr.routers["router ospf vrf vrf-49ee7342fd0"] = ["network 10.77.0.0/30 area 0.0.0.0"]
        rig.frr.routers["router ospf"] = ["redistribute static route-map RM-OSPF-EXPORT"]  # old phantom
        assert rig.cleanup().status_code == 200
        assert rig.frr.ospf_lines() == []


def test_device_start_does_not_bring_it_back(rig):
    """The follow-on the finding proved: Start sends no protocol config."""
    running(rig)
    rig.db.update_device(DEVICE_ID, {"bgp_config": {}, "isis_config": {}, "protocols": ["OSPF"]})
    assert rig.cleanup().status_code == 200
    resp = rig.post("/api/device/start", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", "protocols": []})
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.ospf_lines() == []


def test_cleanup_forgets_ospf_pools_but_not_the_others(rig):
    isis_key = "49.0001.1922.5500.0011.00:IPv4"
    running(rig, route_pools={"IPv4": ["po"], "IPv6": ["po6"]})
    for name, subnet in {"pb": "203.0.113.0/24", "po": "198.51.100.0/24",
                         "po6": "2001:db8:9::/64"}.items():
        rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 2})
    for key, pool in {"0.0.0.0:IPv4": "po", "0.0.0.0:IPv6": "po6", "0.0.0.0": "po",
                      "10.77.0.2": "pb", isis_key: "pb"}.items():
        assert rig.db.attach_route_pools_to_device(DEVICE_ID, key, [pool])
    assert rig.cleanup().status_code == 200
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"10.77.0.2", isis_key}


def test_cleanup_removes_the_pools_routes_and_keeps_bgps(rig):
    running(rig)
    rig.frr.session(
        "configure terminal\n"
        "ip route 198.51.100.1/32 null0 vrf vrf-49ee7342fd0\n"
        "ip route 203.0.113.1/32 null0 vrf vrf-49ee7342fd0\n"   # shared with BGP
        "ip route 203.0.113.2/32 null0 vrf vrf-49ee7342fd0\n"   # BGP only
        "ip prefix-list PL-OSPF-EXPORT seq 5 permit 198.51.100.1/32\n"
        "ip prefix-list PL-OSPF-EXPORT seq 6 permit 203.0.113.1/32\n"
        "ip prefix-list PL-EXPORT-10-77-0-2 seq 5 permit 203.0.113.1/32\n"
        "ip prefix-list PL-EXPORT-10-77-0-2 seq 6 permit 203.0.113.2/32\n"
        "route-map RM-OSPF-EXPORT permit 10\nmatch ip address prefix-list PL-OSPF-EXPORT\nexit\nend")
    assert rig.cleanup().status_code == 200
    assert rig.frr.routes == ["ip route 203.0.113.1/32 Null0", "ip route 203.0.113.2/32 Null0"]
    assert rig.frr.route_maps == {}
    assert [p.split()[2] for p in rig.frr.prefix_lists] == ["PL-EXPORT-10-77-0-2"] * 2


@pytest.mark.parametrize("answer", ["% Configuration failed.", ""])
def test_failed_cleanup_is_500_and_the_db_still_has_it(rig, answer):
    running(rig)
    before = rig.row()
    rig.frr.reject["no ipv6 ospf6 area 0.0.0.0"] = answer
    resp = rig.cleanup()
    assert resp.status_code == 500
    assert resp.get_json()["error"].startswith("Failed to clean up OSPF: ")
    after = rig.row()
    assert {k: after[k] for k in after if "ospf" in k or k == "protocols"} == \
           {k: before[k] for k in before if "ospf" in k or k == "protocols"}
    assert rig.container.status == "running"


@pytest.mark.parametrize("sent, warned", [
    ({"ospf_config": {"_marked_for_removal": True}}, []),
    ({"ospf_config": {}, "pending_removals": ["OSPF"]}, []),
    ({"ospf_config": {}}, ["ospf_not_removed"])], ids=["marker", "pending", "unticked"])
def test_device_apply_after_a_failed_cleanup_does_not_forget_ospf(rig, sent, warned):
    """Nor does it block the next cleanup, which goes by what FRR runs.
    Unticked, Apply tries the removal itself and says that it failed."""
    running(rig)
    before = rig.row()["ospf_config"]
    rig.frr.reject["no ipv6 ospf6 area 0.0.0.0"] = "% Configuration failed."
    assert rig.cleanup().status_code == 500
    resp = rig.post("/api/device/apply", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64",
        "loopback_ipv4": "192.255.0.11", "protocols": ["BGP", "IS-IS"], **sent})
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.ospf_lines("IPv6"), "still there"
    assert rig.row()["ospf_config"] == before and "OSPF" in rig.row()["protocols"]
    assert [w["code"] for w in resp.get_json().get("warnings", [])] == warned
    assert rig.cleanup().status_code == 500
    rig.frr.reject.clear()
    assert rig.cleanup().status_code == 200
    assert rig.frr.ospf_lines() == []
    assert_db_without_ospf(rig)


@pytest.fixture
def late_apply(rig):
    """A Device Apply that has answered 200; ``go()`` lets its background
    thread configure the protocols, which it does 1 to 10 s later."""
    gate = threading.Event()
    real = rig.srv._configure_routing_protocols

    def late(**kwargs):
        assert gate.wait(10)
        return real(**kwargs)

    def go():
        gate.set()
        join_threads()

    running(rig)
    with patch.object(rig.srv, "_configure_routing_protocols", late), \
         patch("utils.bgp.configure_bgp_for_device", return_value=True):
        resp = rig.post("/api/device/apply", {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64",
            "loopback_ipv4": "192.255.0.11", "protocols": ["OSPF"], "ospf_config": ui_config("ngt0")})
        assert resp.status_code == 200, resp.get_json()
        rig.go = go
        yield rig
        go()


def test_cleanup_right_after_a_device_apply(late_apply):
    rig = late_apply
    assert rig.cleanup().status_code == 200
    rig.go()
    assert rig.frr.ospf_lines() == []
    assert rig.row()["ospf_config"] == {}


@pytest.mark.parametrize("gone,kept", [("ipv4", "IPv6"), ("ipv6", "IPv4")])
def test_family_removal_right_after_a_device_apply(late_apply, gone, kept):
    rig = late_apply
    assert rig.configure({"_removed_address_families": [gone]}).status_code == 200
    rig.go()
    assert rig.frr.attached(kept) and rig.frr.ospf_lines("IPv" + gone[-1]) == []


@pytest.mark.parametrize("request_, before", [
    ("apply", "utils.isis.drop_unticked_isis"),                 # the row is not written yet
    ("apply", "run_tgen_server.device_db.update_device_status"),    # written once
    ("start", "run_tgen_server._configure_routing_protocols")])
def test_cleanup_in_the_middle_of_a_device_apply_or_start(rig, request_, before):
    """Both held a copy of the config, and set the deleted OSPF up again."""
    running(rig)
    body = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64"}
    if request_ == "apply":
        body.update(loopback_ipv4="192.255.0.11", protocols=["OSPF", "IS-IS"], ospf_config=ui_config("ngt0"))
    owner, name = before.rsplit(".", 1)
    owner = rig.db if owner.endswith("device_db") else sys.modules[owner]
    real, answers = getattr(owner, name), []

    def deleted_first(*args, **kwargs):
        if not answers and (name != "update_device_status" or args[1] == "Running"):
            answers.append(rig.cleanup().status_code)
        return real(*args, **kwargs)

    with patch.object(owner, name, deleted_first), \
         patch("utils.bgp.configure_bgp_for_device", return_value=True):
        resp = rig.post(f"/api/device/{request_}", body)
        join_threads()
    assert resp.status_code == 200 and answers == [200]
    assert "OSPF" not in resp.get_json().get("details", {}).get("protocol_errors", {})
    assert rig.frr.ospf_lines() == []
    assert rig.row()["ospf_config"] == {} and "OSPF" not in rig.row()["protocols"]


def toggle(rig, action, af=None):
    body = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "ospf_config": ui_config("ngt0")}
    resp = rig.post(f"/api/device/ospf/{action}", dict(body, af=af) if af else body)
    assert resp.status_code == 200, resp.get_json()


@pytest.mark.parametrize("af,stays", [(None, []), ("IPv4", ["IPv6"]), ("IPv6", ["IPv4"])])
def test_stop_right_after_a_device_apply(late_apply, af, stays):
    """It answered 200, and OSPF ran again a second later."""
    rig = late_apply
    toggle(rig, "stop", af)
    rig.go()
    assert [f for f in ("IPv4", "IPv6") if rig.frr.ospf_lines(f)] == stays
    row = rig.row()
    assert [f for f in ("IPv4", "IPv6") if row[f"ospf_{f.lower()}_running"]] == stays
    assert row["ospf_config"]["ipv4_enabled"] and row["ospf_config"]["ipv6_enabled"]


def test_start_after_that_stop_counts(late_apply):
    rig = late_apply
    toggle(rig, "stop")
    toggle(rig, "start")
    rig.frr.routers.clear()
    rig.go()
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")


def test_a_failed_stop_does_not_hold_up_the_device_apply(late_apply):
    rig = late_apply
    rig.frr.reject["no ipv6 ospf6 area 0.0.0.0"] = "% Configuration failed."
    assert rig.post("/api/device/ospf/stop", {"device_id": DEVICE_ID}).status_code == 500
    rig.frr.reject.clear()
    rig.frr.routers.clear()
    rig.go()
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")


def test_stop_in_the_middle_of_a_device_start(rig):
    running(rig)
    body = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64"}
    real = rig.srv._configure_routing_protocols

    def stopped_first(*args, **kwargs):
        toggle(rig, "stop")
        return real(*args, **kwargs)

    with patch.object(rig.srv, "_configure_routing_protocols", stopped_first), \
         patch("utils.bgp.configure_bgp_for_device", return_value=True):
        resp = rig.post("/api/device/start", body)
        join_threads()
    assert resp.status_code == 200
    assert "OSPF" not in resp.get_json().get("details", {}).get("protocol_errors", {})
    assert rig.frr.ospf_lines() == []
    # The next one is after the Stop, and starts it again.
    with patch("utils.bgp.configure_bgp_for_device", return_value=True):
        assert rig.post("/api/device/start", body).status_code == 200
        join_threads()
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")


def test_device_apply_alone_still_configures_ospf(late_apply):
    rig = late_apply
    rig.frr.routers.clear()
    rig.go()
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")


def test_device_apply_whose_database_write_failed_still_configures(rig):
    """Then the row says nothing about a delete."""
    with patch.object(rig.db, "add_device", return_value=False):
        resp = rig.post("/api/device/apply", {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "loopback_ipv4": "192.255.0.11",
            "protocols": ["OSPF"], "ospf_config": ui_config("ngt0")})
        assert resp.status_code == 200, resp.get_json()
        join_threads()
    assert rig.frr.attached("IPv4")


@pytest.mark.parametrize("removal", [
    lambda rig: rig.cleanup(),
    lambda rig: rig.configure({"_removed_address_families": ["ipv4", "ipv6"]})])
def test_removal_holds_the_lock_until_the_database_knows(rig, removal):
    """Else a waiting Apply gets in between, and reads that OSPF is still
    wanted."""
    running(rig)
    held = []
    real = rig.db.update_device

    def update(*args):
        held.append(ospf_lock_is_held())
        return real(*args)

    with patch.object(rig.db, "update_device", update):
        assert removal(rig).status_code == 200
    assert held and held[0], "the first write is the removal's"


def test_unknown_device_is_404(rig):
    resp = rig.cleanup()
    assert resp.status_code == 404 and resp.get_json()["error"]


def test_missing_container_is_404_and_ospf_does_not_come_back(rig):
    # At call time, as the route does: other test modules replace the module.
    import docker.errors
    running(rig)
    rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("no such container")
    resp = rig.cleanup()
    assert resp.status_code == 404
    assert "container" in resp.get_json()["error"].lower()
    assert_db_without_ospf(rig)


def test_docker_outage_is_not_already_gone(rig):
    running(rig)
    rig.mgr.client.containers.get.side_effect = RuntimeError("daemon not reachable")
    resp = rig.cleanup()
    assert resp.status_code == 500
    assert rig.row()["ospf_config"]


def test_stopped_container_stays_stopped(rig):
    """It gets its frr.conf from the template at the next start, without a
    ``router ospf``: only the database can bring OSPF back."""
    running(rig)
    rig.container.status = "exited"
    assert rig.cleanup().status_code == 200
    assert rig.container.status == "exited" and not rig.container.start.called
    assert_db_without_ospf(rig)


@pytest.mark.parametrize("protocol", ["ospf", "bgp"])
def test_cleanup_of_all_devices_includes_dhcp_clients(rig, protocol):
    """Only ostg-frr-* was listed: a DHCP client went on running."""
    names = [f"ostg-frr-{DEVICE_ID}", "dhcp-frr-client-1", "netgen-db", "my-ostg-frr-notes"]
    running = []
    for name in names:
        running.append(MagicMock())
        running[-1].name = name       # MagicMock(name=...) is something else
    rig.mgr.client.containers.list.side_effect = lambda all=False, filters=None: [
        c for c in running if not filters or filters["name"] in c.name]
    with patch("utils.bgp.cleanup_all_bgp_routes"), patch("utils.ospf.cleanup_all_ospf_routes"):
        assert rig.post(f"/api/{protocol}/cleanup", {}).status_code == 200
    assert [c.args for c in rig.mgr.stop_frr_container.call_args_list] == [(DEVICE_ID,), ("client-1",)]
