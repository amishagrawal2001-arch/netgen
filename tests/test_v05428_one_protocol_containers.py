"""v0.5.428: a container that a request for one protocol brought up.

It runs that protocol alone. The Device Start that ends each BGP Apply names
BGP only: it has to bring back the others, but not one the user has stopped
in the meantime.
"""
from __future__ import annotations

import pytest

from tests._frr_ospf_model import DEVICE_ID, DEVICE_NAME, V4, V6, join_threads, make_rig, ui_config

ISIS = {"area_id": "49.0001.1922.5500.0011.00", "interface": "ngt0", "ipv4_enabled": True}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for rig in make_rig(tmp_path, monkeypatch):
        rig.srv._NOT_IN_CONTAINER.pop(DEVICE_ID, None)
        rig.add_device(ospf_config=ui_config("ngt0"), isis_config=ISIS)
        rig.set_up = []
        monkeypatch.setattr("utils.bgp.configure_bgp_for_device", lambda *_a, **_k: rig.set_up.append("BGP") or True)
        for name in ("configure_isis_neighbor", "start_isis_neighbor"):
            monkeypatch.setattr(f"utils.isis.{name}", lambda *_a, **_k: rig.set_up.append("IS-IS") or True)
        monkeypatch.setattr("utils.isis.stop_isis_neighbor", lambda *_a, **_k: True)
        monkeypatch.setattr("utils.isis.wait_for_isisd", lambda *_a, **_k: True)
        rig.container.start.side_effect = lambda: setattr(rig.container, "status", "running")
        yield rig
        join_threads()
        rig.srv._NOT_IN_CONTAINER.pop(DEVICE_ID, None)


def _post(rig, path, **body):
    answer = rig.post(path, {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0",
                             "vlan": "0", "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", **body})
    join_threads()
    assert answer.status_code == 200, answer.get_json()


def _ospf(rig):
    """The families that run."""
    return {family for family, router in (("IPv4", V4), ("IPv6", V6)) if router in rig.frr.routers}


def _start_for_bgp(rig):
    del rig.set_up[:]
    _post(rig, "/api/device/start", protocols=["BGP"])


@pytest.mark.parametrize("action", ["configure", "start"])
def test_isis_on_a_stopped_device_leaves_ospf_to_the_next_start(rig, action):
    """Apply and Start of IS-IS start the stopped container, without OSPF."""
    rig.db.update_device_status(DEVICE_ID, "Stopped")
    rig.container.status = "exited"
    _post(rig, f"/api/device/isis/{action}", isis_config=ISIS)
    assert rig.container.status == "running" and not _ospf(rig)
    assert rig.row()["status"] == "Running"
    _start_for_bgp(rig)
    assert _ospf(rig) == {"IPv4", "IPv6"}
    assert "IS-IS" not in rig.set_up     # as the user left it
    # Once: they are all in the container now.
    assert rig.toggle("stop").status_code == 200
    _start_for_bgp(rig)
    assert not _ospf(rig) and rig.set_up == ["BGP"]


def test_isis_stop_does_not_start_a_stopped_device(rig):
    rig.db.update_device_status(DEVICE_ID, "Stopped")
    rig.container.status = "exited"
    _post(rig, "/api/device/isis/stop", isis_config=ISIS)
    assert not rig.container.start.called and rig.row()["status"] == "Stopped"


def test_ospf_that_the_user_stopped_stays_stopped(rig):
    """Also when an Apply of OSPF had created the container."""
    rig.srv._container_started_for(DEVICE_ID, "OSPF")
    assert rig.configure(ui_config("ngt0")).status_code == 200
    assert rig.toggle("stop").status_code == 200
    _start_for_bgp(rig)
    assert not _ospf(rig)
    assert sorted(rig.set_up) == ["BGP", "IS-IS"]


@pytest.mark.parametrize("af,left", [(None, ()), ("IPv6", ("IPv4",)), ("IPv4", ("IPv6",))])
def test_a_stop_while_ospf_is_being_applied_counts(rig, monkeypatch, af, left):
    """The Apply waits for a new container; the Stop came after it."""
    import utils.ospf as ospf
    real, stopped = ospf._ospf_device_lock, []

    def stop_first(device_id):
        if not stopped:
            stopped.append(1)
            assert ospf.stop_ospf_neighbor(device_id, DEVICE_NAME, af)
        return real(device_id)

    monkeypatch.setattr(ospf, "_ospf_device_lock", stop_first)
    rig.db.add_route_pool({"name": "po6", "subnet": "2001:db8:9::/64", "route_count": 2})
    answer = rig.configure(ui_config("ngt0", route_pools={"IPv4": [], "IPv6": ["po6"]}))
    join_threads()
    assert stopped and answer.status_code == (200 if left else 409)
    if not left:
        assert "stopped while this request was running" in answer.get_json()["error"]
    assert _ospf(rig) == set(left)
    assert rig.row()["ospf_config"]["ipv4_enabled"] is True      # Start can use it


def test_a_dhcp_clients_ipv4_ospf_survives_a_stop_of_ipv6(rig):
    """Its IPv4 flag is off while it waits for its lease; OSPF runs anyway."""
    import utils.ospf as ospf
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    request = ospf.ospf_request_number()
    assert ospf.stop_ospf_neighbor(DEVICE_ID, DEVICE_NAME, "IPv6")
    config = ui_config("ngt0", ipv4_enabled=False)
    left = rig.srv._ospf_config_unless_stopped(DEVICE_ID, config, request)
    assert left.get("_apply_address_families") == ["IPv4"]
    # Not when IPv4 was deleted.
    assert rig.srv._ospf_config_unless_stopped(DEVICE_ID, dict(config, ipv4_deleted=True), request) == {}
