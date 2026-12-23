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
