"""v0.5.428 (F3): a removal marker is not a protocol configuration.

After a full OSPF Delete the client holds ``ospf_config =
{"_marked_for_removal": True}``. The dict is truthy, so a device-level
Apply configured OSPF again with every default (and OSPFv3 on an IPv4-only
device), and the marker ended up in the database. The same for BGP and
IS-IS, and for Device Start.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests._frr_ospf_model import (
    DEVICE_ID, DEVICE_NAME, join_threads, make_rig, ui_config,
)

MARKERS = [{"_marked_for_removal": True}, {"_apply_address_families": ["ipv4"]},
           {"_marked_for_removal": True, "interface": "", "route_pools": {}, "router_id": None}, {}]
PROTOCOLS = ("bgp", "ospf", "isis")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for rig in make_rig(tmp_path, monkeypatch):
        with patch("utils.bgp.configure_bgp_for_device", return_value=True) as bgp, \
             patch("utils.ospf.configure_ospf_neighbor", return_value=True) as ospf, \
             patch("utils.isis.configure_isis_neighbor", return_value=True) as isis:
            rig.called = {"bgp": bgp, "ospf": ospf, "isis": isis}
            yield rig


def apply_body(**configs):
    return {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "TG 0 - ngt0",
        "vlan": "0", "mac": "00:11:22:33:44:55", "ipv4": "10.77.0.1", "ipv4_mask": "30",
        "ipv6": "2001:db8:77::1", "ipv6_mask": "64", "ipv4_gateway": "10.77.0.2",
        "loopback_ipv4": "192.255.0.11", "protocols": ["BGP"], **configs,
    }


@pytest.mark.parametrize("marker", MARKERS)
def test_device_apply_ignores_the_marker(rig, marker):
    rig.add_device(ospf_config={}, bgp_config={}, isis_config={}, protocols=[])
    resp = rig.post("/api/device/apply", apply_body(
        **{f"{p}_config": dict(marker) for p in PROTOCOLS}))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    for p in PROTOCOLS:
        assert not rig.called[p].called, p
        assert rig.row()[f"{p}_config"] == {}


STORED = {
    "bgp": {"bgp_asn": 65001, "bgp_neighbor_ipv4": "10.77.0.2"},
    "ospf": ui_config("ngt0"),
    "isis": {"area_id": "49.0001.1922.5500.0011.00"}}
LABEL = {"bgp": "BGP", "ospf": "OSPF", "isis": "IS-IS"}


@pytest.mark.parametrize("marker", [m for m in MARKERS if m])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_device_apply_keeps_what_the_marker_did_not_remove(rig, protocol, marker):
    """The cleanup failed, so FRR still runs it. The marker is no config,
    and no order to forget the stored one either."""
    rig.add_device(protocols=["OSPF", "BGP", "IS-IS"], **{f"{p}_config": STORED[p] for p in PROTOCOLS})
    others = [p for p in PROTOCOLS if p != protocol]
    resp = rig.post("/api/device/apply", dict(apply_body(
        **{f"{p}_config": STORED[p] for p in others}, **{f"{protocol}_config": marker}),
        protocols=[LABEL[p] for p in others]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    row = rig.row()
    assert not rig.called[protocol].called
    assert {p: row[f"{p}_config"] for p in PROTOCOLS} == STORED
    assert sorted(row["protocols"]) == ["BGP", "IS-IS", "OSPF"]
    # Once it is gone, the marker does not bring the label back.
    gone = {f"{protocol}_config": {}}
    if protocol == "isis":   # the label alone counts there, see row_has_isis; remove_isis drops both
        gone["protocols"] = ["BGP", "OSPF"]
    rig.db.update_device(DEVICE_ID, gone)
    assert rig.post("/api/device/apply", dict(apply_body(**{f"{protocol}_config": marker}),
                                              protocols=[])).status_code == 200
    join_threads()
    assert rig.row()[f"{protocol}_config"] == {} and LABEL[protocol] not in rig.row()["protocols"]


@pytest.mark.parametrize("protocol", ["bgp", "ospf"])
@pytest.mark.parametrize("pending", [True, False], ids=["pending", "unticked"])
def test_device_apply_tells_a_pending_removal_from_an_untick(rig, protocol, pending):
    """The client sends {} for both: servers before v0.5.428 took the marker
    for a config."""
    rig.add_device(protocols=["OSPF", "BGP", "IS-IS"], **{f"{p}_config": STORED[p] for p in PROTOCOLS})
    others = [p for p in PROTOCOLS if p != protocol]
    body = dict(apply_body(**{f"{p}_config": STORED[p] for p in others}, **{f"{protocol}_config": {}}),
                protocols=[LABEL[p] for p in others])
    if pending:
        body["pending_removals"] = [LABEL[protocol]]
    resp = rig.post("/api/device/apply", body)
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert not rig.called[protocol].called
    assert rig.row()[f"{protocol}_config"] == (STORED[protocol] if pending else {})
    assert (LABEL[protocol] in rig.row()["protocols"]) is pending


def test_device_apply_of_a_dhcp_client_still_drops_bgp(rig):
    rig.add_device(bgp_config=STORED["bgp"])
    resp = rig.post("/api/device/apply", apply_body(
        bgp_config={"_marked_for_removal": True}, dhcp_config={"mode": "client"}))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.row()["bgp_config"] == {} and "BGP" not in rig.row()["protocols"]


def test_device_apply_of_a_new_device_does_not_store_the_marker(rig):
    resp = rig.post("/api/device/apply", apply_body(
        bgp_config={"bgp_asn": 65001, "bgp_neighbor_ipv4": "10.77.0.2"},
        ospf_config={"_marked_for_removal": True}))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.called["bgp"].called and not rig.called["ospf"].called
    row = rig.row()
    assert row["ospf_config"] == {} and row["bgp_config"]["bgp_asn"] == 65001


def test_device_apply_never_stores_underscore_keys(rig):
    rig.add_device()
    resp = rig.post("/api/device/apply", apply_body(
        ospf_config=dict(ui_config(), _apply_address_families=["IPv4"], _x=1),
        bgp_config={"bgp_asn": 65001, "bgp_neighbor_ipv4": "10.77.0.2", "_y": 1},
        isis_config={"area_id": "49.0001.1922.5500.0011.00", "_z": 1}))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    for p in PROTOCOLS:
        assert rig.called[p].called
        stored = rig.row()[f"{p}_config"]
        assert stored and not [k for k in stored if k.startswith("_")]


START = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
         "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", "protocols": ["BGP"]}


@pytest.mark.parametrize("new_container", [False, True])
def test_device_start_treats_the_marker_as_not_sent(rig, new_container):
    """Not sent means: what the database says."""
    rig.add_device(ospf_config={}, isis_config={"area_id": "49.0001.1922.5500.0011.00"})
    if new_container:
        gone = [Exception("no such container")]
        rig.mgr.client.containers.get.side_effect = (
            lambda *_a: (_ for _ in ()).throw(gone.pop()) if gone else rig.container)
        rig.mgr.start_frr_container.return_value = f"ostg-frr-{DEVICE_ID}"
    resp = rig.post("/api/device/start", dict(START, protocols=[], **{
        f"{p}_config": {"_marked_for_removal": True} for p in PROTOCOLS}))
    assert resp.status_code == 200, resp.get_json()
    assert not rig.called["ospf"].called
    assert rig.called["bgp"].call_args[0][1]["bgp_asn"] == 65001
    assert rig.called["isis"].call_args[0][1] == {"area_id": "49.0001.1922.5500.0011.00"}


@pytest.mark.parametrize("named,running,configured", [
    (["BGP"], True, ["bgp"]), (["ISIS", "DHCP"], True, ["isis"]), (["BGP", "OSPF", "IS-IS"], True, PROTOCOLS),
    (["DHCP"], True, PROTOCOLS), ([], True, PROTOCOLS), (["BGP"], False, PROTOCOLS)])
def test_device_start_leaves_protocols_alone_that_it_does_not_name(rig, named, running, configured):
    """Every Apply of BGP starts the device, for BGP alone. OSPF and IS-IS
    ran again after a Stop, and OSPF withdrew its pool routes for seconds.
    A container that was down has none of them."""
    rig.add_device(ospf_config=STORED["ospf"])
    rig.container.status = "running" if running else "exited"
    rig.container.start.side_effect = lambda: setattr(rig.container, "status", "running")
    for p in PROTOCOLS:
        rig.called[p].return_value = False
    resp = rig.post("/api/device/start", dict(START, protocols=named))
    assert resp.status_code == 200, resp.get_json()
    assert [p for p in PROTOCOLS if rig.called[p].called] == list(configured)
    assert sorted(resp.get_json()["details"]["protocol_errors"]) == sorted(LABEL[p] for p in configured)


def test_device_start_uses_a_config_it_is_sent(rig):
    rig.add_device()
    assert rig.post("/api/device/start", dict(START, ospf_config=STORED["ospf"])).status_code == 200
    assert rig.called["ospf"].called and not rig.called["isis"].called


@pytest.mark.parametrize("marker", MARKERS)
def test_configure_helper_skips_the_marker(rig, marker):
    results = rig.srv._configure_routing_protocols(
        DEVICE_ID, DEVICE_NAME, bgp_config=marker, ospf_config=marker, isis_config=marker)
    for p in PROTOCOLS:
        assert not rig.called[p].called
        assert results[p] == {"success": False, "error": None}


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_configure_helper_reports_a_refused_config(rig, protocol):
    """It logged "configured successfully" without looking at the result."""
    rig.called[protocol].return_value = False
    config = {"bgp": {"bgp_asn": 65001}, "ospf": ui_config("ngt0"), "isis": {"area_id": "49.0001"}}
    results = rig.srv._configure_routing_protocols(
        DEVICE_ID, DEVICE_NAME, **{f"{protocol}_config": config[protocol]})
    assert results[protocol]["success"] is False and results[protocol]["error"]


@pytest.mark.parametrize("marker", MARKERS)
def test_ospf_configure_refuses_the_marker(rig, marker):
    rig.add_device(ospf_config={})
    resp = rig.configure(marker)
    assert resp.status_code == 400
    assert not rig.called["ospf"].called and rig.row()["ospf_config"] == {}
