"""A device can have several BGP, OSPF or IS-IS neighbors, for example two
routers in one network. The tables showed the state of one of them for all."""
import json
from types import SimpleNamespace

import pytest

from tests.test_v05428_bgp_ospf_client_removal import (  # noqa: F401
    BGP, ISIS, OSPF, env, isis_env, quiet)
from utils.device_database import DeviceDatabase
from utils.device_db_snapshot import FOUND


def server_has(env, monkeypatch, **row):
    monkeypatch.setattr(env.tab.device_db_snapshot, "lookup", lambda _id: (FOUND, {"status": "Running", **row}))


def rows(table, *columns):
    return [[table.item(row, column).text() for column in columns] for row in range(table.rowCount())]


OSPF_NEIGHBORS = [
    {"type": "IPv4", "neighbor_id": "192.0.2.15", "state": "Init", "interface": "vlan9", "up_time": "1s"},
    {"type": "IPv4", "neighbor_id": "192.0.2.1", "state": "Full", "interface": "vlan9", "up_time": "1h"}]


@pytest.mark.parametrize("neighbors, ids, states, status", [
    (OSPF_NEIGHBORS, "192.0.2.1, 192.0.2.15", "Full, Init",
     "OSPF Partly up\n1 of 2 neighbors are up\n192.0.2.1: Full on vlan9\n192.0.2.15: Init on vlan9"),
    (OSPF_NEIGHBORS[1:], "192.0.2.1", "Full", "OSPF Up"),
    (OSPF_NEIGHBORS[:1], "192.0.2.15", "Init", "OSPF Down")])
def test_a_stuck_ospf_neighbor_does_not_hide_one_that_works(      # noqa: F811
        env, monkeypatch, neighbors, ids, states, status):
    OSPF.add(env)
    server_has(env, monkeypatch, ospf_neighbors=json.dumps(neighbors), ospf_ipv4_running=True)
    env.tab.ospf_handler.update_ospf_table()
    table = env.tab.ospf_table
    assert rows(table, 5, 6)[0] == [ids, states]
    assert table.item(0, 1).toolTip() == status
    assert table.item(0, 9).text() == ("01:00:00" if len(neighbors) > 1 or states == "Full" else "00:00:01")


def test_a_stuck_isis_neighbor_does_not_hide_one_that_works(isis_env, monkeypatch):     # noqa: F811
    env = isis_env      # noqa: F811
    ISIS.add(env)
    server_has(env, monkeypatch, isis_neighbors=json.dumps([
        {"state": "Down", "system_id": "stuck", "interface": "vlan9"},
        {"state": "Up", "system_id": "works", "interface": "vlan9"}]))
    env.tab.isis_handler.update_isis_table()
    table = env.tab.isis_table
    assert rows(table, 3)[0] == ["works, stuck"]
    assert table.item(0, 1).toolTip().startswith("ISIS Partly up\n1 of 2 neighbors are up\nworks: Up on vlan9")


def state(env, neighbor, **device):
    return env.tab.bgp_handler._get_bgp_neighbor_state_from_database("d-1", neighbor, device or None)


def test_each_bgp_neighbor_has_its_own_state(env, monkeypatch):      # noqa: F811
    known = dict(bgp_ipv4_established=1, bgp_ipv4_state="Active", bgp_ipv6_state="Idle")
    server_has(env, monkeypatch, **known, bgp_neighbors=json.dumps([
        {"neighbor_ip": "192.0.2.1", "state": "Established"}, {"neighbor_ip": "192.0.2.2", "state": "Active"},
        {"neighbor_ip": "2001:db8::1", "state": "Connect"}]))
    assert [state(env, ip) for ip in ("192.0.2.1", "192.0.2.2", "2001:DB8:0::1", "192.0.2.3")] == [
        "Established", "Active", "Connect", "Idle"]
    server_has(env, monkeypatch, **known)           # an older server
    assert [state(env, ip) for ip in ("192.0.2.1", "192.0.2.2", "2001:db8::1")] == ["Established", "Established", "Idle"]


@pytest.mark.parametrize("neighbor, bgp, device, shown", [
    # IPv6 only was "Device Not Configured"
    ("2001:db8::1", "Established", {"IPv6": "2001:db8::9"}, "Established"),
    ("2001:db8::1", "Active", {"IPv6": "2001:db8::9"}, "Active"),
    # a neighbor in the same network needs no gateway
    ("192.0.2.1", "Connect", {"IPv4": "192.0.2.9", "ipv4_mask": "24"}, "Connect"),
    ("198.51.100.1", "Connect", {"IPv4": "192.0.2.9", "ipv4_mask": "24"}, "Gateway Not Configured"),
    ("198.51.100.1", "Connect", {"IPv4": "192.0.2.9", "IPv4 Gateway": "192.0.2.1"}, "Connect"),
    ("198.51.100.1", "Established", {"IPv4": "192.0.2.9"}, "Established"),
    ("192.0.2.1", "Idle", {"IPv6": "2001:db8::9"}, "Device Not Configured")])
def test_a_missing_address_or_gateway_is_only_said_when_it_matters(      # noqa: F811
        env, monkeypatch, neighbor, bgp, device, shown):
    server_has(env, monkeypatch, bgp_neighbors=json.dumps([{"neighbor_ip": neighbor, "state": bgp}]))
    assert state(env, neighbor, **device) == shown


def test_the_server_keeps_the_state_of_each_bgp_neighbor(tmp_path):
    from utils.bgp_monitor import BGPStatusMonitor
    db = DeviceDatabase(str(tmp_path / "devices.db"))
    db.add_device({"device_id": "d1", "device_name": "one", "interface": "ens1", "status": "Running"})
    neighbors = [{"neighbor_ip": "192.0.2.1", "state": "Established"}, {"neighbor_ip": "192.0.2.2", "state": "Active"}]
    monitor = SimpleNamespace(device_db=db)
    BGPStatusMonitor._update_device_bgp_status(monitor, "d1", {
        "bgp_established": True, "bgp_ipv4_established": True, "bgp_ipv6_established": False,
        "bgp_ipv4_state": "Active", "bgp_ipv6_state": "Unknown", "bgp_state": "Established",
        "bgp_neighbors": neighbors, "last_check": "2026-01-01T00:00:00+00:00", "total_neighbors": 2})
    assert json.loads(db.get_all_devices()[0]["bgp_neighbors"]) == neighbors
    db.update_device("d1", {"device_name": "other"})
    assert db.get_all_devices()[0]["bgp_neighbors"]
    db.update_device("d1", {"bgp_ipv4_established": False, "bgp_ipv4_state": "Idle"})       # Stop
    assert db.get_all_devices()[0]["bgp_neighbors"] is None
