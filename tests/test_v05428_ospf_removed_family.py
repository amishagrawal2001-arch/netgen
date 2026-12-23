"""v0.5.428 (F7): deleting only the IPv4 or only the IPv6 OSPF row.

Apply scopes itself to the surviving family (``_apply_address_families``),
so the server skipped every removal check and the deleted family stayed in
FRR and in the database. The client now names it in
``_removed_address_families``.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests._frr_ospf_model import (
    BGP_ISIS_BLOCKS, DEVICE_ID, DEVICE_NAME, join_threads, make_rig, ui_config,
)
from utils.bgp import BgpFrrError

OTHER = {"IPv4": "IPv6", "IPv6": "IPv4"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for rig in make_rig(tmp_path, monkeypatch):
        rig.add_device()
        rig.frr.static_blocks = BGP_ISIS_BLOCKS
        for name, subnet in {"p4": "198.51.100.0/24", "p6": "2001:db8:9::/64"}.items():
            rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 2})
        assert rig.configure(both()).status_code == 200
        join_threads()
        assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")
        yield rig


def both(**over):
    return ui_config("ngt0", route_pools={"IPv4": ["p4"], "IPv6": ["p6"]}, **over)


def flags(rig):
    cfg = rig.row()["ospf_config"]
    assert not [k for k in cfg if k.startswith("_")], cfg
    return cfg["ipv4_enabled"], cfg["ipv6_enabled"]


def assert_only(rig, family, kept_lines):
    gone = OTHER[family]
    assert rig.frr.ospf_lines(gone) == []
    assert rig.frr.ospf_lines(family) == kept_lines
    assert flags(rig) == (family == "IPv4", family == "IPv6")
    assert not rig.row()[f"ospf_{gone.lower()}_running"]
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {f"0.0.0.0:{family}"}


@pytest.mark.parametrize("spelling", [str, str.lower, str.upper])
@pytest.mark.parametrize("gone", ["IPv4", "IPv6"])
def test_apply_removes_the_deleted_family(rig, gone, spelling):
    kept = OTHER[gone]
    kept_lines = rig.frr.ospf_lines(kept)
    other = [b for b in rig.frr.static_blocks]
    # The real client restores both flags from the database.
    config = both(_apply_address_families=[kept], _removed_address_families=[spelling(gone)])
    for _ in range(2):  # the client sends it until it sees a 200
        resp = rig.configure(config)
        assert resp.status_code == 200, resp.get_json()
        join_threads()
        assert_only(rig, kept, kept_lines)
    assert rig.frr.static_blocks == other


def test_removed_wins_over_apply_and_over_an_unscoped_request(rig):
    kept_lines = rig.frr.ospf_lines("IPv4")
    for scope in ({}, {"_apply_address_families": ["IPv4", "IPv6"]}):
        resp = rig.configure(both(_removed_address_families=["ipv6"], **scope))
        assert resp.status_code == 200, resp.get_json()
        join_threads()
        assert_only(rig, "IPv4", kept_lines)


def test_both_families_removed(rig):
    resp = rig.configure(both(_apply_address_families=["IPv4"],
                              _removed_address_families=["ipv4", "ipv6"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.ospf_lines() == []
    assert flags(rig) == (False, False)
    # ... and a Device Start from the database stays that way.
    rig.srv._configure_routing_protocols(
        DEVICE_ID, DEVICE_NAME, ospf_config=rig.row()["ospf_config"])
    assert rig.frr.ospf_lines() == []


def test_failed_removal_is_500_and_the_db_still_has_it(rig):
    before = rig.row()["ospf_config"]
    rig.frr.reject["no ipv6 ospf6 area 0.0.0.0"] = "% Configuration failed."
    resp = rig.configure(both(_apply_address_families=["IPv4"], _removed_address_families=["ipv6"]))
    assert resp.status_code == 500
    assert "IPv6" in resp.get_json()["error"] and "Configuration failed" in resp.get_json()["error"]
    assert rig.row()["ospf_config"] == before
    assert "0.0.0.0:IPv6" in rig.db.get_device_route_pools(DEVICE_ID)


@pytest.mark.parametrize("scope", ["IPv4", "ipv4", "IPv6", "ipv6"])
def test_a_family_that_is_not_named_stays_as_it_is(rig, scope):
    """The old client's partial apply. A new area for one family must not
    reach the other one."""
    family = "IPv" + scope[-1]
    kept = rig.frr.ospf_lines(OTHER[family])
    config = both(area_id="0.0.0.7", area_id_ipv4="0.0.0.7", area_id_ipv6="0.0.0.7",
                  _apply_address_families=[scope])
    resp = rig.configure(config)
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.attached(family) == {"ngt0": "0.0.0.7"}
    assert rig.frr.ospf_lines(OTHER[family]) == kept
    assert flags(rig) == (True, True)


def test_unscoped_apply_with_a_disabled_family_still_removes_it(rig):
    kept_lines = rig.frr.ospf_lines("IPv4")
    assert rig.configure(both(ipv6_enabled=False)).status_code == 200
    join_threads()
    assert rig.frr.ospf_lines("IPv6") == []
    assert rig.frr.ospf_lines("IPv4") == kept_lines
    assert flags(rig) == (True, False)


def apply_device(rig, ospf_config):
    return rig.post("/api/device/apply", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "TG 0 - ngt0",
        "vlan": "0", "mac": "00:11:22:33:44:55", "ipv4": "10.77.0.1", "ipv4_mask": "30",
        "ipv6": "2001:db8:77::1", "ipv6_mask": "64", "loopback_ipv4": "192.255.0.11",
        "protocols": ["OSPF"], "ospf_config": ospf_config})


@pytest.mark.parametrize("gone", ["ipv4", "IPv6"])
def test_device_apply_removes_the_deleted_family(rig, gone):
    kept = OTHER["IPv" + gone[-1]]
    kept_lines = rig.frr.ospf_lines(kept)
    resp = apply_device(rig, both(_removed_address_families=[gone]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.ospf_lines(OTHER[kept]) == []
    assert rig.frr.ospf_lines(kept) == kept_lines
    assert flags(rig) == (kept == "IPv4", kept == "IPv6")


def test_device_apply_reports_a_failed_removal(rig):
    before = rig.row()["ospf_config"]
    rig.frr.reject["no ipv6 ospf6 area 0.0.0.0"] = "% Configuration failed."
    resp = apply_device(rig, both(_removed_address_families=["ipv6"]))
    assert resp.status_code == 500
    assert "Configuration failed" in resp.get_json()["error"]
    assert rig.row()["ospf_config"] == before


def test_device_apply_keeps_the_family_it_was_not_asked_about(rig):
    kept = rig.frr.ospf_lines("IPv6")
    resp = apply_device(rig, both(ipv6_enabled=False, area_id_ipv4="0.0.0.3", area_id_ipv6="0.0.0.3",
                                  _apply_address_families=["ipv4"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.attached("IPv4") == {"ngt0": "0.0.0.3"}
    assert rig.frr.ospf_lines("IPv6") == kept
    assert flags(rig) == (True, True)
    assert rig.row()["ospf_config"]["area_id_ipv6"] == "0.0.0.0"


@pytest.mark.parametrize("scope", ["IPv4", "ipv4"])
def test_configure_stores_the_other_family_as_it_was(rig, scope):
    """The next Start reads the database: the new area of one family must
    not wait there for the other one."""
    config = both(area_id="0.0.0.7", area_id_ipv4="0.0.0.7", area_id_ipv6="0.0.0.7",
                  p2p_ipv6=True, graceful_restart_ipv6=True, _apply_address_families=[scope])
    assert rig.configure(config).status_code == 200
    join_threads()
    stored = rig.row()["ospf_config"]
    assert (stored["area_id_ipv4"], stored["area_id_ipv6"]) == ("0.0.0.7", "0.0.0.0")
    assert not stored.get("p2p_ipv6") and not stored.get("graceful_restart_ipv6")
    kept = rig.frr.ospf_lines("IPv6")
    assert rig.toggle("stop", config).status_code == 200
    assert rig.toggle("start", config).status_code == 200
    assert rig.frr.ospf_lines("IPv6") == kept


def test_only_the_removal_is_sent(rig):
    kept_lines = rig.frr.ospf_lines("IPv4")
    resp = rig.configure({"_removed_address_families": ["ipv6"]})
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert_only(rig, "IPv4", kept_lines)


def test_dhcp_client_deleted_ipv4_is_not_forced_on_again(rig):
    """configure turns IPv4 on for a DHCP client, whatever its flag."""
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    kept_lines = rig.frr.ospf_lines("IPv6")
    resp = rig.configure(both(_removed_address_families=["ipv4"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert_only(rig, "IPv6", kept_lines)


def test_dhcp_client_without_a_lease_keeps_ipv4(rig):
    """Its client sends ``ipv4_enabled: False`` until it has an address."""
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    before = rig.frr.ospf_lines("IPv4")
    sent = len(rig.frr.sent())
    assert rig.configure(both(ipv4_enabled=False)).status_code == 200
    join_threads()
    assert rig.frr.ospf_lines("IPv4") == before
    assert not [line for line in rig.frr.sent()[sent:] if line.startswith("no router ospf ")]


@pytest.fixture
def dhcp_rig(rig):
    """A DHCP client whose IPv4 OSPF was just deleted, by the client's own
    Apply: the next requests no longer name the family."""
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    resp = rig.configure(both(
        _apply_address_families=["IPv6"], _removed_address_families=["ipv4"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.ospf_lines("IPv4") == [] and flags(rig) == (False, True)
    return rig


def _stop_start(rig):
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200


def _device_start(rig, **sent):
    resp = rig.post("/api/device/start", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "protocols": ["OSPF"], "dhcp_mode": "client", "dhcp_config": {"mode": "client"}, **sent})
    assert resp.status_code == 200, resp.get_json()


def _device_apply(rig, **sent):
    resp = rig.post("/api/device/apply", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "protocols": ["OSPF", "DHCP"], "dhcp_config": {"mode": "client"},
        "ospf_config": both(ipv4_enabled=False, **sent)})
    assert resp.status_code == 200, resp.get_json()


LATER = {
    "stop+start": _stop_start,
    "device start": _device_start,
    "device start, client's copy": lambda rig: _device_start(rig, ospf_config=both(ipv4_enabled=False)),
    "device apply": _device_apply,
    "ospf apply": lambda rig: rig.configure(both(ipv4_enabled=False)),
    "ipv6 apply": lambda rig: rig.configure(both(_apply_address_families=["IPv6"])),
}


def test_device_start_brings_the_route_pools_back(rig):
    """The container starts from its template, without them."""
    def announced():
        maps = [m for m in rig.frr.route_maps if m.startswith("RM-OSPF")]
        return rig.frr.routes, maps, [p.split()[-1] for p in rig.frr.prefix_lists]

    before = announced()
    assert all(before)
    rig.frr.routers.clear()
    rig.frr.route_maps = {}
    rig.frr.prefix_lists, rig.frr.routes = [], []
    _device_start(rig, dhcp_mode="", dhcp_config={}, ipv4="10.77.0.1", ipv6="2001:db8:77::1")
    join_threads()
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")
    assert [sorted(part) for part in announced()] == [sorted(part) for part in before]


@pytest.mark.parametrize("later", LATER)
def test_dhcp_client_deleted_ipv4_stays_deleted(dhcp_rig, later):
    """Its IPv4 flag is also off while it has no lease, and is then forced
    on: the database has to tell the two apart."""
    for _ in range(2):
        LATER[later](dhcp_rig)
        join_threads()
        assert dhcp_rig.frr.ospf_lines("IPv4") == []
        assert dhcp_rig.frr.attached("IPv6") and flags(dhcp_rig) == (False, True)


def test_dhcp_client_gets_ipv4_back_when_it_is_added_again(dhcp_rig):
    rig = dhcp_rig
    # With what the client read back from the database after the delete.
    assert rig.configure(dict(rig.row()["ospf_config"], ipv4_enabled=True)).status_code == 200
    join_threads()
    assert rig.frr.attached("IPv4")
    # And from then on "off" means "no lease yet" again.
    assert rig.configure(both(ipv4_enabled=False)).status_code == 200
    join_threads()
    _stop_start(rig)
    assert rig.frr.attached("IPv4") and rig.frr.attached("IPv6")


def test_ipv4_turned_off_on_a_static_device_is_not_a_delete(rig):
    """No address, no IPv4 OSPF. When the device becomes a DHCP client, it
    gets both, as before."""
    assert rig.configure(both(ipv4_enabled=False)).status_code == 200
    join_threads()
    assert rig.frr.ospf_lines("IPv4") == []
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    assert rig.configure(both(ipv4_enabled=False)).status_code == 200
    join_threads()
    assert rig.frr.attached("IPv4")


def _timers(rig):
    return sorted(line for line in rig.frr.ifaces["ngt0"] if "interval" in line)


@pytest.mark.parametrize("path", ["configure", "device apply"])
@pytest.mark.parametrize("scope", ["IPv4", "IPv6"])
def test_timers_of_a_scoped_apply_do_not_reach_the_other_family(rig, scope, path):
    """The timers have one key for both families. The other one kept its own
    in FRR, but got the new ones at the next Start."""
    config = both(hello_interval="5", dead_interval="20", _apply_address_families=[scope])
    resp = rig.configure(config) if path == "configure" else apply_device(rig, config)
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    before = _timers(rig)
    word = {"IPv4": "ip ospf", "IPv6": "ipv6 ospf6"}
    assert f"{word[scope]} hello-interval 5" in before
    assert f"{word[OTHER[scope]]} hello-interval 5" not in before
    _stop_start(rig)
    assert _timers(rig) == before
    # The client reads the config back and sends it with the next changes.
    config = dict(rig.row()["ospf_config"], hello_interval="7", dead_interval="28")
    assert rig.configure(dict(config, _apply_address_families=[scope])).status_code == 200
    before = _timers(rig)
    assert f"{word[scope]} hello-interval 7" in before
    assert not [line for line in before if line.startswith(word[OTHER[scope]] + " hello")]
    _stop_start(rig)
    assert _timers(rig) == before
    # A full apply gives both what the client shows for both.
    assert rig.configure(config).status_code == 200
    _stop_start(rig)
    assert [line for line in _timers(rig) if "hello" in line] == [
        "ip ospf hello-interval 7", "ipv6 ospf6 hello-interval 7"]
    assert not [key for key in rig.row()["ospf_config"] if key.startswith("hello_interval_")]


BGP = {
    "bgp_asn": 65001, "ipv4_enabled": True, "ipv6_enabled": True,
    "bgp_neighbor_ipv4": "10.77.0.2", "bgp_neighbor_ipv6": "2001:db8:77::2",
    "route_pools": {"10.77.0.2": ["p4"], "2001:db8:77::2": ["p6"]}}


@pytest.fixture
def bgp_rig(rig):
    """``rig.bgp``: the configs configure_bgp_for_device gets; ``rig.removed``
    and ``rig.deleted``: a family / all of BGP taken out of FRR."""
    rig.db.update_device(DEVICE_ID, {"bgp_config": BGP})
    for key, pool in {"10.77.0.2": "p4", "2001:db8:77::2": "p6"}.items():
        rig.db.attach_route_pools_to_device(DEVICE_ID, key, [pool])
    with patch("utils.bgp.configure_bgp_for_device", return_value=True) as rig.bgp, \
         patch("utils.bgp.remove_bgp_families_from_frr", return_value=[]) as rig.removed, \
         patch("utils.bgp.remove_bgp_from_frr", return_value=[]) as rig.deleted:
        yield rig
        join_threads()


def apply_bgp(rig, bgp_config, **over):
    return rig.post("/api/device/apply", dict({
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64",
        "loopback_ipv4": "192.255.0.11", "protocols": ["BGP"], "bgp_config": bgp_config}, **over))


def test_device_apply_stores_bgp_without_the_deleted_family(bgp_rig):
    rig = bgp_rig
    resp = apply_bgp(rig, dict(BGP, _removed_address_families=["IPv6"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    # Before the answer: the removal. After it: what is left.
    (_frr, _vrf, families, names), = (call[0] for call in rig.removed.call_args_list)
    assert families == ["ipv6"] and set(names) == {"2001:db8:77::2"}
    (_, rest), = (call[0][:2] for call in rig.bgp.call_args_list)
    assert not rig.deleted.called
    stored = rig.row()["bgp_config"]
    assert rest == stored
    assert stored["ipv4_enabled"] is True and stored["ipv6_enabled"] is False
    assert stored["bgp_neighbor_ipv4"] == "10.77.0.2" and not stored["bgp_neighbor_ipv6"]
    assert stored["route_pools"] == {"10.77.0.2": ["p4"]}
    assert "_removed_address_families" not in stored
    assert "2001:db8:77::2" not in rig.db.get_device_route_pools(DEVICE_ID)
    assert rig.db.get_device_route_pools(DEVICE_ID)["10.77.0.2"] == ["p4"]


def test_device_apply_reports_a_failed_bgp_removal(bgp_rig):
    """It ran after the 200 and was only logged. With a 200 the client no
    longer names the family, so nobody tried again."""
    rig = bgp_rig
    before, pools = rig.row(), rig.db.get_device_route_pools(DEVICE_ID)
    rig.removed.side_effect = BgpFrrError("% BGP: something in FRR")
    resp = apply_bgp(rig, dict(BGP, _removed_address_families=["ipv6"]))
    assert resp.status_code == 500
    assert resp.get_json()["error"] == "Failed to remove IPv6 BGP: % BGP: something in FRR"
    assert rig.row()["bgp_config"] == before["bgp_config"]
    assert rig.db.get_device_route_pools(DEVICE_ID) == pools
    assert not rig.bgp.called and not rig.deleted.called


@pytest.mark.parametrize("dhcp", [{}, {"dhcp_config": {"mode": "client"}}])
def test_device_apply_with_only_a_bgp_removal(bgp_rig, dhcp):
    rig = bgp_rig
    resp = apply_bgp(rig, {"_removed_address_families": ["ipv6"]}, **dhcp)
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert [call[0][2] for call in rig.removed.call_args_list] == [["ipv6"]] and not rig.bgp.called
    stored = rig.row()["bgp_config"]
    if dhcp:  # which has no BGP at all
        assert stored == {}
    else:
        assert stored["bgp_neighbor_ipv4"] == "10.77.0.2" and stored["ipv6_enabled"] is False


def test_device_apply_with_every_bgp_family_removed(bgp_rig):
    """That is a delete of BGP: no ``router bgp`` without a neighbor."""
    rig = bgp_rig
    resp = apply_bgp(rig, dict(BGP, _removed_address_families=["ipv4", "ipv6"]))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert [call[0][2] for call in rig.removed.call_args_list] == [["ipv4", "ipv6"]]
    assert rig.deleted.call_count == 1 and not rig.bgp.called
    assert rig.row()["bgp_config"] == {} and "BGP" not in rig.row()["protocols"]


@pytest.mark.parametrize("gone", ["stopped", "missing"])
def test_bgp_removal_without_a_running_container(bgp_rig, gone):
    """No container, no BGP: it is built anew from the database."""
    import docker.errors
    rig = bgp_rig
    if gone == "stopped":
        rig.container.status = "exited"
    else:
        rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("no such container")
    assert rig.srv._bgp_delete_families(DEVICE_ID, ["ipv6"], BGP) is None
    assert not rig.removed.called
    assert rig.row()["bgp_config"]["ipv6_enabled"] is False


def test_docker_outage_is_a_failed_bgp_removal(bgp_rig):
    rig = bgp_rig
    rig.mgr.client.containers.get.side_effect = RuntimeError("daemon not reachable")
    body, status = rig.srv._bgp_delete_families(DEVICE_ID, ["ipv6"], BGP)
    assert status == 500 and "daemon not reachable" in body["error"]
    assert rig.row()["bgp_config"] == BGP
