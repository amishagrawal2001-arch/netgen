"""Route pools of BGP, OSPF and IS-IS of one device, in one FRR.

isisd (FRR 8.5.2) crashed when routes were announced, withdrawn and announced
again: it keeps a pointer to the route-map, and netgen deleted that. In an own
container it crashed 4 times of 4 at the second announcement, and not once in
24 rounds with the route-map left alone. And the cleanup of BGP deleted routes
that OSPF was about to announce.
"""
import threading

import pytest

from tests.test_v05428_bgp_frr_lifecycle import A4, A6, DEVICE_ID, VRF, config, rig     # noqa: F401
from utils.ospf import _ospf_device_lock

POOL = {"name": "p-more", "subnet": "172.21.0.0/24", "route_count": 2}
POOL6 = {"name": "p-more6", "subnet": "2001:db8:21::/64", "route_count": 2}


def sent(rig, monkeypatch):     # noqa: F811
    lines, session = [], rig.frr.session
    monkeypatch.setattr(rig.frr, "session", lambda more: lines.extend(more) or session(more))
    return lines


@pytest.mark.parametrize("family,pool,name", [("IPv4", POOL, "PL-ISIS-EXPORT"), ("IPv6", POOL6, "PL-ISIS6-EXPORT")])
def test_isis_keeps_its_route_map(rig, monkeypatch, family, pool, name):   # noqa: F811
    rig.db.add_route_pool(pool)
    pools = [{"name": pool["name"], "subnet": pool["subnet"], "count": 2}]
    lines, seen = sent(rig, monkeypatch), []
    for _ in range(2):
        assert rig.srv.configure_isis_route_advertisement(
            DEVICE_ID, "bgpA", "49.0001", [pool["name"]], pools, af_type=family)
        seen.append(({h: ls for h, ls in rig.blocks().items() if "ISIS" in h}, rig.statics()))
        assert rig.srv.cleanup_isis_route_advertisement(DEVICE_ID, "bgpA", "49.0001", af_type=family)
        assert not [route for route in rig.statics() if "21:" in route or "172.21" in route]
    assert seen[0] == seen[1] and len([r for r in seen[0][1] if "21:" in r or "172.21" in r]) == 2
    text = [" ".join(line.split()) for line in lines]
    assert not [line for line in text if line.startswith("no route-map RM-ISIS")]
    # isisd lets the routes go before what they are matched with goes
    withdrawn = next(i for i, line in enumerate(text) if line.startswith("no redistribute"))
    assert any(line.startswith("no ") and name in line and "prefix-list" in line for line in text[withdrawn:])


def test_the_bgp_cleanup_waits_for_routes_that_are_being_added(rig):   # noqa: F811
    assert rig.configure(config(pools={A4: ["p4"]})) == 200
    rig.db.add_route_pool(POOL)
    done = threading.Event()
    job = threading.Thread(target=lambda: rig.srv.cleanup_bgp_route_advertisement(
        DEVICE_ID, "bgpA", 65001, A4) and done.set(), daemon=True)
    with _ospf_device_lock(DEVICE_ID):      # OSPF is at it: first the routes ...
        rig.frr.session(["configure terminal", f"ip route 172.21.0.1/32 null0 vrf {VRF}"])
        job.start()
        assert not done.wait(0.5)
        rig.frr.session(["configure terminal", "ip prefix-list PL-OSPF-EXPORT seq 5 permit 172.21.0.1/32"])
    assert done.wait(10)
    assert "172.21.0.1/32" in rig.statics()
    # ... and nobody waits for ever after a failure
    rig.containers.clear()
    assert rig.srv.cleanup_bgp_route_advertisement(DEVICE_ID, "bgpA", 65001, A4) is False
    assert _ospf_device_lock(DEVICE_ID).acquire(timeout=1)
    _ospf_device_lock(DEVICE_ID).release()


def test_bgp_tries_a_neighbor_again_soon(rig):      # noqa: F811
    """FRR waits two minutes after an attempt that came too early."""
    assert rig.configure(config()) == 200
    assert {line for line in rig.bgp() if "timers connect" in line} == {
        f"neighbor {address} timers connect 10" for address in (A4, A6)}


@pytest.mark.parametrize("family,pool,name", [("IPv4", POOL, "PL-ISIS-EXPORT"), ("IPv6", POOL6, "PL-ISIS6-EXPORT")])
def test_isis_looks_at_its_routes_again_after_the_filter_changed(rig, monkeypatch, family, pool, name):   # noqa: F811
    """Of a pool that had one route and has 16 now, a switch saw the one."""
    rig.db.add_route_pool(pool)
    pools = [{"name": pool["name"], "subnet": pool["subnet"], "count": 2}]
    lines = sent(rig, monkeypatch)
    assert rig.srv.configure_isis_route_advertisement(DEVICE_ID, "bgpA", "49.0001", [pool["name"]], pools, af_type=family)
    text = [" ".join(line.split()) for line in lines]
    last = max(i for i, line in enumerate(text) if f"prefix-list {name}" in line)
    after = [line for line in text[last:] if "redistribute" in line]
    assert len(after) == 2 and after[0] == "no " + after[1]


def test_a_pool_in_use_names_its_devices(rig):   # noqa: F811
    assert rig.configure(config(pools={A4: ["p4"]})) == 200
    answer = rig.srv.app.test_client().delete("/api/bgp/pools/p4")
    assert answer.status_code == 409
    assert answer.get_json()["error"] == (
        "Route pool 'p4' is attached to bgpA. Detach it there and apply that first.")
