"""v0.5.428: route-pool work must not undo a Stop or touch other protocols.

Verified on FRR 8.5.2: ``router ospf6 vrf X`` creates the instance, and the
``ipv6 ospf6 area`` line every device has from the template then brings
OSPFv3 up (Full with the peer) on a device that only has IPv4 OSPF. The
pool cleanup after each Apply without pools sent exactly that, and removed
the null0 routes of every pool, BGP's included.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests._frr_ospf_model import (
    DEVICE_ID, DEVICE_NAME, V4, V6, join_threads, make_rig, ui_config,
)

POOL = {"name": "po", "subnet": "198.51.100.0/24", "count": 2, "increment_type": "host"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for rig in make_rig(tmp_path, monkeypatch):
        rig.add_device()
        for name, subnet in {"po": "198.51.100.0/24", "pb": "203.0.113.0/24",
                             "po6": "2001:db8:9::/64"}.items():
            rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 2})
        yield rig


def test_apply_of_ipv4_ospf_does_not_start_ospfv3(rig):
    assert rig.configure(ui_config("ngt0", ipv6_enabled=False)).status_code == 200
    join_threads()
    assert V6 not in rig.frr.routers
    assert not rig.frr.attached("IPv6")


def test_full_apply_leaves_nothing_of_a_family_that_is_off(rig):
    """The template's line; it waits for any ``router ospf6``."""
    assert rig.configure(ui_config("ngt0", ipv6_enabled=False)).status_code == 200
    join_threads()
    assert rig.frr.ospf_lines("IPv6") == []


def test_apply_without_pools_keeps_the_routes_bgp_advertises(rig):
    rig.frr.session("configure terminal\nip route 203.0.113.1/32 null0 vrf vrf-49ee7342fd0\n"
                    "ip route 198.51.100.1/32 null0 vrf vrf-49ee7342fd0\n"
                    "ip prefix-list PL-EXPORT-10-77-0-2 seq 5 permit 203.0.113.1/32\nend")
    assert rig.configure(ui_config("ngt0")).status_code == 200
    join_threads()
    assert rig.frr.routes == ["ip route 203.0.113.1/32 Null0"]


@pytest.mark.parametrize("af,router", [("IPv4", V4), ("IPv6", V6)])
def test_late_pool_thread_does_not_undo_a_stop(rig, af, router):
    """The thread waits 2 s; Stop or Delete may come first."""
    assert rig.configure(ui_config("ngt0")).status_code == 200
    join_threads()
    assert rig.toggle("stop").status_code == 200
    pool = dict(POOL) if af == "IPv4" else dict(POOL, name="po6", subnet="2001:db8:9::/64")
    rig.db.attach_route_pools_to_device(DEVICE_ID, f"0.0.0.0:{af}", [pool["name"]])
    rig.srv.configure_ospf_route_advertisement(
        DEVICE_ID, DEVICE_NAME, "0.0.0.0", [pool["name"]], [pool], af_type=af)
    assert rig.frr.ospf_lines() == []
    assert rig.toggle("start").status_code == 200
    join_threads()
    assert any(l.startswith("redistribute static") for l in rig.frr.routers[router])


def test_start_redistributes_at_once(rig):
    """Not only when the pool thread is done: the routes would flap."""
    config = ui_config("ngt0", route_pools={"IPv4": ["po"], "IPv6": ["po6"]})
    assert rig.configure(config).status_code == 200
    join_threads()
    assert rig.toggle("stop").status_code == 200
    with patch.object(rig.srv, "configure_ospf_route_advertisement"):
        assert rig.toggle("start").status_code == 200
        join_threads()
    assert "redistribute static route-map RM-OSPF-EXPORT" in rig.frr.routers[V4]
    assert "redistribute static route-map RM-OSPF6-EXPORT" in rig.frr.routers[V6]


def test_start_restores_only_ospfs_own_pools(rig, monkeypatch):
    assert rig.configure(ui_config("ngt0")).status_code == 200
    join_threads()
    isis_key = "49.0001.1922.5500.0011.00:IPv4"
    for key, pool in {"0.0.0.0": "po", "0.0.0.0:IPv6": "po6", "10.77.0.2": "pb",
                      isis_key: "pb"}.items():
        rig.db.attach_route_pools_to_device(DEVICE_ID, key, [pool])
    calls = []
    monkeypatch.setattr(rig.srv, "configure_ospf_route_advertisement",
                        lambda _id, _name, area, pools, _all, af_type="IPv4":
                        calls.append((area, af_type, pools)))
    for af, expected in (
        (None, [("0.0.0.0", "IPv4", ["po"]), ("0.0.0.0", "IPv6", ["po6"])]),
        ("ipv4", [("0.0.0.0", "IPv4", ["po"])]), ("ipv6", [("0.0.0.0", "IPv6", ["po6"])]),
    ):
        del calls[:]
        assert rig.toggle("start", af=af).status_code == 200
        join_threads()
        assert sorted(calls) == expected


def test_pools_that_come_with_the_apply(rig):
    """The server only knew those of an earlier Apply of BGP: OSPF did not
    advertise them, and Apply said it worked."""
    pools = [dict(POOL, name="new4", subnet="192.0.2.0/24"), dict(POOL, name="new6", subnet="2001:db8:a::/64")]
    config = ui_config("ngt0", route_pools={"IPv4": ["new4", "gone"], "IPv6": ["new6"]})
    resp = rig.configure(config, all_route_pools=pools)
    assert resp.status_code == 200
    join_threads()
    assert sorted(rig.frr.routes) == [
        "ip route 192.0.2.1/32 Null0", "ip route 192.0.2.2/32 Null0",
        "ipv6 route 2001:db8:a::1/128 Null0", "ipv6 route 2001:db8:a::2/128 Null0"]
    assert rig.db.get_device_route_pools(DEVICE_ID) == {"0.0.0.0:IPv4": ["new4"], "0.0.0.0:IPv6": ["new6"]}
    warning, = resp.get_json()["warnings"]
    assert warning["unknown_pools"] == ["gone"] and "IPv4 OSPF" in warning["message"]
    before = rig.frr.running_config()
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200
    join_threads()
    assert rig.frr.running_config() == before


def test_start_does_not_bring_back_detached_pools(rig):
    pools = {"IPv4": ["po"], "IPv6": ["po6"]}
    assert rig.configure(ui_config("ngt0", route_pools=pools)).status_code == 200
    join_threads()
    assert len(rig.frr.routes) == 4
    # an old-format row of the area, and one of BGP's
    rig.db.attach_route_pools_to_device(DEVICE_ID, "0.0.0.0", ["po"])
    rig.db.attach_route_pools_to_device(DEVICE_ID, "10.77.0.2", ["pb"])
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": [], "IPv6": []})).status_code == 200
    join_threads()
    assert rig.frr.routes == []
    assert rig.db.get_device_route_pools(DEVICE_ID) == {"10.77.0.2": ["pb"]}
    before = rig.frr.running_config()
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200
    join_threads()
    assert rig.frr.running_config() == before


@pytest.mark.parametrize("empty", [{}, []])
def test_detach_with_an_empty_value(rig, empty):
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["po"], "IPv6": ["po6"]})).status_code == 200
    join_threads()
    assert rig.configure(ui_config("ngt0", route_pools=empty)).status_code == 200
    join_threads()
    assert rig.frr.routes == [] and rig.db.get_device_route_pools(DEVICE_ID) == {}


def test_detach_is_only_for_the_family_in_scope(rig):
    pools = {"IPv4": ["po"], "IPv6": ["po6"]}
    assert rig.configure(ui_config("ngt0", route_pools=pools)).status_code == 200
    join_threads()
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": [], "IPv6": []},
                                   _apply_address_families=["IPv4"])).status_code == 200
    join_threads()
    assert rig.db.get_device_route_pools(DEVICE_ID) == {"0.0.0.0:IPv6": ["po6"]}
    assert [r.split()[0] for r in rig.frr.routes] == ["ipv6", "ipv6"]


def test_area_change_leaves_no_pools_on_the_old_area(rig):
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["po"], "IPv6": ["po6"]})).status_code == 200
    rig.db.attach_route_pools_to_device(DEVICE_ID, "0.0.0.0", ["po"])
    join_threads()
    area = dict.fromkeys(("area_id", "area_id_ipv4", "area_id_ipv6"), "0.0.0.7")
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["pb"], "IPv6": []}, **area)).status_code == 200
    join_threads()
    assert rig.db.get_device_route_pools(DEVICE_ID) == {"0.0.0.7:IPv4": ["pb"]}
    before = rig.frr.running_config()
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200
    join_threads()
    assert rig.frr.running_config() == before


def test_an_unknown_pool_does_not_detach_the_others(rig):
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["po"]})).status_code == 200
    join_threads()
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["nope"]}, area_id="0.0.0.7",
                                   area_id_ipv4="0.0.0.7")).status_code == 200
    join_threads()
    assert rig.db.get_device_route_pools(DEVICE_ID) == {"0.0.0.0:IPv4": ["po"]}


def test_cleanup_of_many_routes_goes_in_parts(rig):
    """The kernel takes no single argument above 128 KB."""
    for name, subnet in {"m4": "198.18.0.0/16", "m6": "2001:db8:aaaa::/64"}.items():
        rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 1500})
    assert rig.configure(ui_config("ngt0", route_pools={"IPv4": ["m4"], "IPv6": ["m6"]})).status_code == 200
    join_threads()
    assert len(rig.frr.routes) == 3000
    del rig.frr.sessions[:]
    assert rig.cleanup().status_code == 200
    assert rig.frr.routes == [] and rig.frr.ospf_lines() == []
    assert max(len("\n".join(lines)) for lines in rig.frr.sessions) < 128 * 1024


def test_an_apply_does_not_change_pools_it_does_not_attach(rig):
    """The client sends all pools of its session, some of them outdated."""
    rig.db.add_route_pool({"name": "pb", "subnet": "203.0.113.0/24", "route_count": 100,
                           "increment_type": "network"})
    outdated = {"name": "pb", "subnet": "203.0.113.0/24", "count": 10}
    config = ui_config("ngt0", route_pools={"IPv4": ["po"], "IPv6": []})
    assert rig.configure(config, all_route_pools=[outdated, dict(POOL, count=5)]).status_code == 200
    join_threads()
    stored = {p["pool_name"]: (p["route_count"], p["increment_type"]) for p in rig.db.get_all_route_pools()}
    assert stored["pb"] == (100, "network") and stored["po"] == (5, "host")
