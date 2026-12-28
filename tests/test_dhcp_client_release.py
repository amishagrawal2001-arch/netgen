"""A DHCP client gave back no lease: dhclient looked for it in another file.
And with no client running, "dhclient -6 -r" took 5 seconds at each start."""
from types import SimpleNamespace

import pytest

from utils import dhcp


@pytest.fixture
def ran(monkeypatch):
    """The commands. A pid file is there when its name is in `there`."""
    ran = SimpleNamespace(commands=[], there=())

    def command(cmd, **_how):
        ran.commands.append(cmd)
        missing = cmd[:1] == ["test"] and not any(name in cmd[-1] for name in ran.there)
        return SimpleNamespace(returncode=int(missing), stdout="", stderr="")
    monkeypatch.setattr(dhcp, "_run_command", command)
    for name in ("_kill_stale_dhcp6c", "_kill_stale_dhclients", "_flush_ipv4", "_flush_ipv6",
                 "_update_device_db", "_drop_unmarked_client_route"):
        monkeypatch.setattr(dhcp, name, lambda *a, **kw: None, raising=False)
    monkeypatch.setattr("utils.frr_docker.is_the_servers", lambda *a: False)
    ran.releases = lambda: [cmd for cmd in ran.commands if "-r" in cmd]
    return ran


def test_stop_ends_only_what_runs(ran):
    dhcp.stop_dhcp_client(None, "d1", "vlan7")
    assert ran.releases() == []


def test_stop_gives_the_lease_back(ran):
    ran.there = ("vlan7-ipv4.pid", "vlan7-ipv6.pid")
    dhcp.stop_dhcp_client(None, "d1", "vlan7")
    assert ran.releases() == [
        ["dhclient", "-4", "-r", "-pf", "/run/dhclient-vlan7-ipv4.pid",
         "-lf", "/var/lib/dhcp/dhclient-vlan7-ipv4.leases", "vlan7"],
        ["dhclient", "-6", "-r", "-pf", "/run/dhclient-vlan7-ipv6.pid",
         "-lf", "/var/lib/dhcp/dhcp6c-vlan7.leases", "vlan7"]]
