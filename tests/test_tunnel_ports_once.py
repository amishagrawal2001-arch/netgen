"""The tunnel of a device is one port, however many devices there are."""
import types

import pytest

server = pytest.importorskip("run_tgen_server")


@pytest.fixture
def ports(monkeypatch):
    names = ["lo", "ens1f0", "vlan30", "vrf-1", "vx5010-ab12cd", "br5010", "vx77-ef", "br77", "br0", "svi5010", "docker0"]
    stats = types.SimpleNamespace(isup=True, mtu=1450, speed=0)
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: dict.fromkeys(names, stats))
    count = types.SimpleNamespace(packets_sent=5, packets_recv=6, bytes_sent=500, bytes_recv=600, errin=0, errout=0)
    monkeypatch.setattr(server.psutil, "net_io_counters", lambda pernic: {"vx5010-ab12cd": count})
    monkeypatch.setattr(server.psutil, "net_if_addrs", dict)
    monkeypatch.setattr(server, "_mellanox_phy_counters", lambda name: {})
    monkeypatch.setattr(server, "_cards_with_dpdk", list)

    def asked(*_a, **_k):
        raise AssertionError("no container needs to be asked for its ports")
    docker = types.SimpleNamespace(from_env=asked)
    monkeypatch.setitem(__import__("sys").modules, "docker", docker)
    return server.app.test_client().get("/api/interfaces").get_json()


def test_each_tunnel_is_there_once_and_other_bridges_are_not(ports):
    """With four containers each tunnel was listed four times."""
    assert [port["name"] for port in ports] == ["lo", "ens1f0", "vx5010-ab12cd", "br5010", "vx77-ef", "br77"]


def test_a_tunnel_has_its_counters(ports):
    tunnel = next(port for port in ports if port["name"] == "vx5010-ab12cd")
    assert (tunnel["tx"], tunnel["rx"], tunnel["mtu"], tunnel["status"]) == (5, 6, 1450, "up")
