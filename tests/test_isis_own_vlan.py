"""v0.5.432: an untagged device's IS-IS heard the hellos of the VLANs on its
card, and FRR kept the wrong neighbor for good."""
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils import isis, isis_own_vlan as own
from utils.isis_monitor import ISISMonitor, on_device_deleted

HELLO = bytes([0xFE, 0xFE, 0x03, 0x83, 27, 1, 0, 17])
STUCK = """Area CORE:
 far-router
    Interface: {0}, Level: 2, State: Down Expiring
    Adjacency flaps: 0, Last: 2m6s ago
"""


def let_through(data, vlan=None):
    """What the kernel does with FILTER. An older kernel leaves the number of
    a tag it has taken off, so "no tag" comes with one here."""
    a = at = 0
    while True:
        code, yes, no, k = own.FILTER[at]
        at += 1
        if code == 0x20:
            a = {48: int(vlan is not None), 44: 77 if vlan is None else vlan}[k - 0xFFFFF000]
        elif code == 0x28:
            a = int.from_bytes(data[k:k + 2], "big")
        elif code == 0x30:
            a = data[k]
        elif code == 0x54:
            a &= k
        elif code == 0x15:
            at += yes if a == k else no
        elif code == 0x06:
            return k > 0
        else:
            raise AssertionError(hex(code))


@pytest.mark.parametrize("data, vlan, expected", [
    (HELLO, None, True), (HELLO, 100, False), (HELLO, 0xE000 | 100, False), (HELLO, 0xE000, True),
    (b"\x42\x42\x03" + bytes(9), None, False), (b"\xfe\xfe\x01" + bytes(9), None, False)])
def test_only_untagged_isis_gets_through(data, vlan, expected):
    assert let_through(data, vlan) is expected


@pytest.fixture
def linux(tmp_path, monkeypatch):
    """A card with ifindex 7 and one socket of isisd; the calls made."""
    sockets = tmp_path / "packet"
    calls = SimpleNamespace(started=[], reopened=0, sockets=sockets)

    def rows(*inodes):
        sockets.write_text("sk RefCnt Type Proto Iface R Rmem User Inode\n" + "".join(
            f"ff00 3 2 0003 7 1 0 101 {i}\n" for i in inodes) + "ff01 3 3 0003 7 1 0 0 900\nff02 3 2 0003 8 1 0 101 901\n")
    calls.rows = rows
    rows(1)
    real_open = open
    monkeypatch.setattr(own, "_PACKET_SOCKETS", str(sockets))
    monkeypatch.setattr(own, "open", lambda name, *a: real_open(tmp_path / "ifindex", *a) if "ifindex" in str(name)
                        else real_open(name, *a), raising=False)
    (tmp_path / "ifindex").write_text("7\n")
    monkeypatch.setattr(own, "is_vlan_interface", lambda name: name.startswith("vlan"))
    monkeypatch.setattr(own, "_start", lambda container, seconds: calls.started.append(seconds))
    monkeypatch.setattr(own, "_handled", {})
    monkeypatch.setattr(own, "_said", set())
    return calls


def look(calls, interface="eth7", stuck=False):
    def reopen():
        calls.reopened += 1
        calls.rows(2)
    own.look_after(MagicMock(), "dev", interface, stuck, reopen)


def test_a_new_socket_gets_the_filter_once(linux):
    look(linux)
    look(linux)
    assert linux.started == [0.1]
    linux.rows(5)  # the link was down and is back
    look(linux)
    assert linux.started == [0.1, 0.1]
    on_device_deleted("dev")
    look(linux)
    assert len(linux.started) == 3


def test_no_new_helper_when_a_socket_closes(linux):
    linux.rows(1, 2)
    look(linux)
    linux.rows(2)
    look(linux)
    assert len(linux.started) == 1


def test_the_filter_is_there_before_a_stuck_link_reopens(linux):
    look(linux)
    look(linux, stuck=True)
    assert linux.started == [0.1, 6] and linux.reopened == 1


def test_a_vlan_interface_needs_no_filter_but_is_freed(linux):
    look(linux, "vlan100", stuck=True)
    assert linux.started == [] and linux.reopened == 1


def test_isis_goes_on_without_the_helper(linux, monkeypatch, caplog):
    def fail(*_):
        raise RuntimeError("no systemd here")
    monkeypatch.setattr(own, "_start", fail)
    for _ in range(3):
        with own.own_frames_only(MagicMock(), "eth7"):
            linux.reopened += 1
    assert linux.reopened == 3
    assert [r.getMessage() for r in caplog.records].count(
        "[ISIS] eth7: IS-IS may take hellos of the VLANs on this card for its own: no systemd here") == 1


def test_an_error_of_the_commands_is_not_swallowed(linux):
    with pytest.raises(ValueError):
        with own.own_frames_only(MagicMock(), "eth7"):
            raise ValueError("vtysh")


def test_the_process_of_isisd_is_found():
    container = MagicMock()
    container.top.return_value = {"Processes": [["11", "zebra"], ["12", "isisd"]]}
    assert own._isisd_pid(container) == 12
    container.top.return_value = {"Processes": [["11", "zebra"]]}
    assert own._isisd_pid(container) is None
    assert own._start(container, 1) is None


def test_the_helper_says_ready_before_the_commands_run(monkeypatch):
    container = MagicMock()
    container.top.return_value = {"Processes": [["12", "isisd"]]}
    monkeypatch.setattr(own, "_command", lambda pid, seconds: [sys.executable, "-c", "print('ready', flush=True); input()"])
    monkeypatch.setattr(own.subprocess, "Popen", lambda *a, _real=subprocess.Popen, **k: _real(*a, stdin=subprocess.PIPE, **k))
    helper = own._start(container, 1)
    assert helper.poll() is None  # it goes on looking
    helper.kill()
    monkeypatch.setattr(own, "_command", lambda pid, seconds: [sys.executable, "-c", "import sys; sys.exit('Operation not permitted')"])
    with pytest.raises(RuntimeError, match="Operation not permitted"):
        own._start(container, 1)


@pytest.mark.parametrize("rights, tool, expected", [
    ("0000000000080000", None, "direct"), ("0000000000200000", "/usr/bin/systemd-run", "systemd-run"),
    ("0000000000200000", None, None)])
def test_the_helper_gets_the_right_it_needs(tmp_path, monkeypatch, rights, tool, expected):
    status = tmp_path / "status"
    status.write_text(f"Name:\tx\nCapEff:\t{rights}\n")
    real_open = open
    monkeypatch.setattr(own, "open", lambda name, *a: real_open(status), raising=False)
    monkeypatch.setattr(own.shutil, "which", lambda name: tool)
    command = own._command(12, 6)
    if expected is None:
        assert command is None
    else:
        assert command[0] == (sys.executable if expected == "direct" else "systemd-run")
        assert command[-5:] == [sys.executable, "-I", os.path.abspath(own.__file__), "12", "6"]


def test_the_file_runs_on_its_own():
    """The helper runs it with -I, without netgen's packages."""
    done = subprocess.run([sys.executable, "-I", own.__file__, "x"], capture_output=True, text=True)
    assert "ValueError" in done.stderr and "ModuleNotFoundError" not in done.stderr


def test_a_stuck_neighbor_is_told_from_one_that_is_up():
    assert isis._STUCK_NEIGHBOR.findall(STUCK.format("eth7")) == ["eth7"]
    assert not isis._STUCK_NEIGHBOR.findall(STUCK.format("eth7").replace("Down Expiring", "Up, Expires in 25s"))
    assert not isis._STUCK_NEIGHBOR.findall(STUCK.format("eth7").replace("Down Expiring", "Down, Expires in 25s"))


@pytest.mark.parametrize("line, commands", [(" isis network point-to-point\n", 1), ("", 0)])
def test_only_a_point_to_point_link_is_reopened(monkeypatch, line, commands):
    ran = []

    def run(container, command, timeout_sec=0):
        ran.append(command)
        return SimpleNamespace(exit_code=0, output=(
            "interface eth70\n isis network point-to-point\nexit\n!\n"
            f"interface eth7\n ip router isis CORE\n{line}exit\n").encode())
    monkeypatch.setattr("utils.frr_docker._exec_run_with_timeout", run)
    isis.reopen_isis_link(MagicMock(), "dev", "eth7")
    assert len(ran) == 1 + commands
    if commands:
        assert ran[1][-4:] == ["-c", "no isis network point-to-point", "-c", "isis network point-to-point"]


@pytest.mark.parametrize("vlan, interface", [("0", "eth7"), ("100", "vlan100")])
def test_the_monitor_looks_after_the_link(monkeypatch, vlan, interface):
    seen = []
    monkeypatch.setattr(own, "look_after", lambda container, device, name, stuck, reopen: seen.append((device, name, stuck)))
    row = {"interface": "eth7", "vlan": vlan}
    monitor = ISISMonitor(MagicMock())
    monitor._look_after_link(MagicMock(), "dev", row, {"stuck_on": [interface]})
    monitor._look_after_link(MagicMock(), "dev", row, {"neighbors": []})
    monitor._look_after_link(None, "dev", row, {"stuck_on": [interface]})
    assert seen == [("dev", interface, True), ("dev", interface, False)]
