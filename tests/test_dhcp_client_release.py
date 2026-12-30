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


@pytest.mark.parametrize("name, sent", [
    ("r1 (left)", 'send host-name "r1-left";'), ("ü", None), ("x" * 90, f'send host-name "{"x" * 63}";'),
    ('a"; script "/tmp/x\nEOF', 'send host-name "a-script-tmp-x-EOF";'), (None, None)])
def test_the_client_keeps_on_asking_and_tells_its_name(ran, monkeypatch, name, sent):
    """dhclient asked for a minute, and then slept for five. A server that was
    started after its client was not noticed for so long."""
    monkeypatch.setattr(dhcp, "_verify_interface_exists", lambda *a, **kw: True)
    dhcp.start_dhcp_client(None, "d1", "vlan7", dhcp_config={"hostname": name, "ipv6_enabled": False, "timeout": 0},
                           container=SimpleNamespace(name="dhcp-client-d1"))
    start = next(cmd for cmd in ran.commands if cmd[0] == "dhclient" and "-r" not in cmd)
    path = "/var/lib/dhcp/dhclient-vlan7.conf"
    assert start[start.index("-cf") + 1] == path and start[-1] == "vlan7" and "-timeout" not in start
    script = next(cmd[-1] for cmd in ran.commands if path in cmd[-1])
    head, *lines, end = script.split("\n")
    assert (head, end) == (f"cat <<'EOF' > {path}", "EOF")
    assert lines[1] == "retry 5;" and lines[4:] == ([sent] if sent else [])


def test_a_client_starts_without_the_file_when_it_can_not_be_written(ran, monkeypatch):
    command = dhcp._run_command
    monkeypatch.setattr(dhcp, "_run_command", lambda cmd, **how: SimpleNamespace(
        returncode=1, stdout="", stderr="disk full") if "EOF" in cmd[-1] else command(cmd, **how))
    monkeypatch.setattr(dhcp, "_verify_interface_exists", lambda *a, **kw: True)
    dhcp.start_dhcp_client(None, "d1", "vlan7", dhcp_config={"ipv6_enabled": False, "timeout": 0},
                           container=SimpleNamespace(name="dhcp-client-d1"))
    assert "-cf" not in next(cmd for cmd in ran.commands if cmd[0] == "dhclient" and "-r" not in cmd)


@pytest.mark.parametrize("when", ["at_the_look", "after_the_look", "never"])
def test_the_monitor_leaves_alone_what_apply_starts(monkeypatch, when):
    """It started the client a second time, just after it had its address."""
    from utils import dhcp_monitor
    lock, restarted = dhcp._get_ensure_lock("d9"), []
    monitor = dhcp_monitor.DHCPClientMonitor(SimpleNamespace(
        update_device=lambda *a: None, add_state_transition=lambda *a, **kw: None))
    monkeypatch.setattr(monitor, "_get_dhcp_devices", lambda: [
        {"device_id": "d9", "interface": "ens1", "dhcp_mode": "client", "dhcp_config": {"mode": "client"}}])
    monkeypatch.setattr(dhcp_monitor, "ensure_dhcp_services",
                        lambda _db, device_id, *a, **kw: restarted.append(device_id) or {})

    def looks(*_a):
        if when == "after_the_look":
            lock.acquire()
        return {"dhcp_state": "Stopped", "dhcp_running": False}
    monkeypatch.setattr(dhcp, "get_dhcp_client_snapshot", looks)
    if when == "at_the_look":
        lock.acquire()
    try:
        monitor._check_clients()
    finally:
        if lock.locked():
            lock.release()
    assert restarted == (["d9"] if when == "never" else [])


def test_the_monitor_soon_sees_that_a_waiting_client_has_its_address(monkeypatch):
    """The address was there after seconds, and shown up to a minute later."""
    from utils import dhcp_monitor
    rows = {name: {"device_id": name, "interface": "ens1", "dhcp_mode": "client", "dhcp_state": state,
                   "dhcp_config": {"mode": "client"}}
            for name, state in (("waits", "Requesting"), ("gave-up", "Failed"), ("has-one", "Leased"))}
    real, looked, restarted = {"waits": "Requesting", "gave-up": "No Lease", "has-one": "Leased"}, [], []
    monitor = dhcp_monitor.DHCPClientMonitor(SimpleNamespace(
        update_device=lambda name, new: rows[name].update(new), add_state_transition=lambda *a, **kw: None))
    monkeypatch.setattr(monitor, "_get_dhcp_devices", lambda: list(rows.values()))
    monkeypatch.setattr(dhcp_monitor, "ensure_dhcp_services", lambda *a, **kw: restarted.append(a) or {})
    monkeypatch.setattr(dhcp, "move_late_default_route", lambda *a: None)
    monkeypatch.setattr(dhcp, "get_dhcp_client_snapshot", lambda _db, name, *a: looked.append(name) or {
        "dhcp_state": real[name], "dhcp_running": real[name] == "Leased"})
    now = [100.0]
    monkeypatch.setattr(dhcp_monitor, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))

    monitor._check_waiting_clients()
    assert looked == ["waits", "gave-up"] and rows["waits"]["dhcp_state"] == "Requesting"
    real["waits"] = "Leased"
    monitor._check_waiting_clients()
    assert rows["waits"]["dhcp_state"] == "Leased" and rows["gave-up"]["dhcp_state"] == "Failed"
    looked.clear(); monitor._check_waiting_clients()
    assert looked == ["gave-up"] and not restarted       # it only looks
    now[0] += dhcp_monitor._WAITING_FOR_S + 1
    looked.clear(); monitor._check_waiting_clients()
    assert looked == []                                  # the regular check goes on with it


@pytest.fixture
def two_containers(ran, monkeypatch):
    """The FRR container of d1 and one of its own; who was asked to end what"""
    frr, own, ran.ended = SimpleNamespace(name="dhcp-frr-d1"), SimpleNamespace(name="dhcp-client-d1"), []
    asked = []

    def listed(filters):
        asked.append(filters)
        return [frr]
    monkeypatch.setattr(dhcp.docker, "from_env", lambda **_k: SimpleNamespace(
        containers=SimpleNamespace(list=listed)))
    for name in ("_kill_stale_dhclients", "_kill_stale_dhcp6c"):
        monkeypatch.setattr(dhcp, name, lambda iface, container=None: ran.ended.append((iface, container)) or 0)
    monkeypatch.setattr(dhcp, "_ensure_dhcp_container", lambda *_a, **_k: own)
    monkeypatch.setattr(dhcp, "_get_dhcp_container", lambda *_a, **_k: own)
    monkeypatch.setattr(dhcp, "_stop_dhcp_container", lambda *_a, **_k: True)
    return SimpleNamespace(frr=frr, own=own, asked=asked)


def test_the_client_runs_in_its_own_container(ran, two_containers, monkeypatch):
    """Apply ran it in the FRR container. The monitor did not find it there
    and started a second one beside it."""
    started = []
    monkeypatch.setattr(dhcp, "start_dhcp_client", lambda *a, container=None, **_k:
                        started.append(container) or {"success": True})
    dhcp.ensure_dhcp_services(None, "d1", "vlan7@eth0", {"mode": "client"},
                              container=two_containers.frr, force_client_restart=True)
    assert started == [two_containers.own]
    assert ran.ended == [("vlan7", two_containers.frr)] * 2
    assert two_containers.asked == [{"name": "-frr-d1"}]


def test_stop_ends_a_client_in_the_frr_container_too(ran, two_containers):
    """It lived on after Stop and brought the address back later."""
    dhcp.stop_dhcp_services(None, "d1", "vlan7@eth0", "client")
    assert ("vlan7", two_containers.frr) in ran.ended and ("vlan7", two_containers.own) in ran.ended


def test_no_docker_does_not_keep_a_client_from_stopping(ran, two_containers, monkeypatch):
    def gone(**_k):
        raise OSError("no docker")
    monkeypatch.setattr(dhcp.docker, "from_env", gone)
    assert dhcp.stop_dhcp_services(None, "d1", "vlan7", "client")["success"]
