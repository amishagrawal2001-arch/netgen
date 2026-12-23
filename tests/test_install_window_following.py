"""Following an install that runs on the server, when things go wrong.

The installer runs there by itself. The client looks at its log, for up to
half an hour, over a connection that may well be gone by then: the laptop
slept, or has another network. It has to find its way back, and to notice
an installer that will never say how it ended.

The worker runs for real, its commands are run by a local shell (see
test_v05428_github_install_worker.py).
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt5")
paramiko = pytest.importorskip("paramiko")

from PyQt5.QtCore import Qt  # noqa: E402

import widgets.install_server_dialog as isd  # noqa: E402
from tests.install_window_helpers import CLIENT, run  # noqa: E402
from tests.test_install_window_reported import _SERVER  # noqa: E402
from tests.test_v05428_github_install_worker import lab  # noqa: E402,F401

LOG, PID, EXIT = "log/netgen-install.log", "run/netgen-install.pid", "run/netgen-install.exit"


def _run(got, seconds=20):
    """Run the worker. One that never ends is what these tests are about."""
    guard = threading.Timer(seconds, got.worker.stop)
    guard.start()
    got.worker.run()
    guard.cancel()


def _follow(lab, on_look, **kw):  # noqa: F811
    """Follow an install; on_look(n, cmd) is called before each command."""
    got = lab.make(release=False, resume_mode=True, **kw)
    got.logins, looks = 0, [0]
    connect, real = lab.server.connect, lab.server.exec_command

    def exec_command(cmd, timeout=None):
        looks[0] += 1
        on_look(looks[0], cmd)
        return real(cmd, timeout)

    def counting(**login):
        got.logins += 1
        connect(**login)
    lab.server.exec_command, lab.server.connect = exec_command, counting
    _run(got)
    assert "monitoring stopped" not in got.log, f"it followed for ever:\n{got.log[-2000:]}"
    return got


def _alive(lab):  # noqa: F811
    """A process that stands for the installer."""
    proc = subprocess.Popen([shutil.which("sleep"), "60"])
    (lab.root / PID).write_text(f"{proc.pid}\n")
    return proc


@pytest.mark.parametrize("how", ["closed", "silent"])
def test_a_lost_connection_is_made_again(lab, how):  # noqa: F811
    log = lab.root / LOG
    log.write_text("[INFO] ✓ step one\n")
    lost = []

    def on_look(n, cmd):
        if n == 6 and not lost:
            # The computer slept. The install went on and is done.
            lost.append(cmd)
            log.write_text("[INFO] ✓ step one\n[INFO] ✓ step two\n"
                           "[INFO] NETGEN-RESULT server=ok\n[INFO] NETGEN-RESULT dpdk=ok  reason=\n")
            (lab.root / EXIT).write_text("0\n")
            lab.server.lost = how == "closed"
        if lost and how == "silent" and got_logins() < 2:
            raise socket.timeout("timed out")
    logins = []
    real_connect = lab.server.connect
    lab.server.connect = lambda **kw: (logins.append(kw), real_connect(**kw))

    def got_logins():
        return len(logins)
    installer = _alive(lab)
    try:
        got = _follow(lab, on_look)
    finally:
        installer.kill()
        installer.wait()
    assert got.ok == [True] and got.logins == 2, got.log
    assert logins[0] == logins[1], "the same login"
    # Every line once, nothing lost, and one word about it instead of one
    # per second.
    assert got.log.count("step one") == got.log.count("step two") == 1
    assert got.log.count("Lost the connection to lab-1") == 1 == got.log.count("lab-1 answers again")
    assert got.worker.results.dpdk.state == "ok"
    assert "Lost the connection to lab-1. Trying again..." in got.status
    assert got.status[-1] == "Server installed"


def test_the_pauses_grow_while_the_server_cannot_be_reached(lab, monkeypatch):  # noqa: F811
    (lab.root / LOG).write_text("[INFO] step one\n")
    (lab.root / EXIT).write_text("0\n")
    naps, tries = [0.0], []
    monkeypatch.setattr(isd, "time", SimpleNamespace(
        time=time.time, monotonic=time.monotonic,
        sleep=lambda s: naps.__setitem__(0, naps[0] + s)))
    real_connect = lab.server.connect

    def connect(**kw):
        tries.append(round(naps[0]))
        naps[0] = 0.0
        if 1 < len(tries) < 9:
            raise OSError("Network is unreachable")
        real_connect(**kw)
    lab.server.connect = connect
    seen = []

    def on_look(n, cmd):
        if not seen:
            seen.append(cmd)
            lab.server.lost = True
    got = _follow(lab, on_look)
    assert got.ok == [True] and tries == [0, 1, 2, 4, 8, 16, 30, 30, 30]
    assert got.log.count("[warn]") == 1, got.log


def test_a_refused_login_ends_it(lab, monkeypatch):  # noqa: F811
    """The password was changed. Trying for ever could get this computer
    blocked, and the user would never know."""
    monkeypatch.setattr(isd, "RETRY_PAUSE", 1)
    (lab.root / LOG).write_text("[INFO] step one\n")
    real_connect, tries = lab.server.connect, []

    def connect(**kw):
        tries.append(kw)
        if len(tries) > 1:
            raise paramiko.AuthenticationException("Authentication failed.")
        real_connect(**kw)
    lab.server.connect = connect
    got = _follow(lab, lambda n, cmd: setattr(lab.server, "lost", n > 3))
    assert got.ok == [False] and len(tries) == 1 + isd.REFUSED_LOGINS
    assert got.worker.failure_title == "Install not followed any more"
    assert got.worker.failure_reason == (
        "lab-1 does not accept the login any more: Authentication failed. An install "
        "that is running there goes on. To follow it, click Install.")


@pytest.mark.parametrize("where", ["grep", "tail"])
def test_the_connection_is_lost_at_the_very_end(lab, where):  # noqa: F811
    """The exit code was read, the results were not: "not installed, because
    the install log does not mention it" would be wrong."""
    (lab.root / LOG).write_text("[INFO] step one\n[INFO] NETGEN-RESULT dpdk=ok  reason=\n")
    (lab.root / EXIT).write_text("0\n")
    lost = []

    def on_look(n, cmd):
        if cmd.startswith(where) and not lost:
            lost.append(cmd)
            lab.server.lost = True
    got = _follow(lab, on_look)
    assert got.ok == [True] and got.worker.results.dpdk.state == "ok", got.log
    assert got.log.count("installer exit rc=0") == 1 == got.log.count("step one")


def test_an_answer_that_was_cut_is_asked_for_again(lab):  # noqa: F811
    """paramiko gives what had arrived, without an error."""
    (lab.root / LOG).write_text("".join(f"[INFO] step {i}.\n" for i in range(50)))
    (lab.root / EXIT).write_text("0\n")
    got = lab.make(release=False, resume_mode=True)
    real, cut = lab.server.exec_command, []

    def exec_command(cmd, timeout=None):
        a, out, b = real(cmd, timeout)
        if cmd.startswith("tail") and not cut:
            cut.append(cmd)
            data = out.read()
            lab.server.lost = True
            out = SimpleNamespace(read=lambda: data[:77], channel=SimpleNamespace(
                exit_status_ready=lambda: True, recv_exit_status=lambda: -1))
        return a, out, b
    lab.server.exec_command = exec_command
    _run(got)
    steps = [x for x in got.log.splitlines() if "step" in x]
    assert got.ok == [True] and steps == [f"[INFO] step {i}." for i in range(50)]


@pytest.mark.parametrize("left", ["pid of a dead process", "nothing"])
def test_an_installer_that_is_gone(lab, left):  # noqa: F811
    """Killed, or the server restarted: no exit code will ever come."""
    (lab.root / LOG).write_text("[INFO] Building the DPDK sender\n")
    if left != "nothing":
        dead = _alive(lab)
        dead.kill()
        dead.wait()
    got = _follow(lab, lambda n, cmd: None)
    assert got.ok == [False] and got.status[-1] == "Install failed"
    assert got.worker.failure_reason == (
        "The install on lab-1 ended without a result. It was stopped, or the server "
        "restarted. Its last step was: Building the DPDK sender. To try again, click Install.")


@pytest.mark.parametrize("hidden", [False, True])
def test_a_quiet_installer_is_not_taken_for_a_dead_one(lab, hidden):  # noqa: F811
    """Compiling DPDK writes nothing for minutes. And some servers show a
    user without root rights no processes of others."""
    log = lab.root / LOG
    log.write_text("[INFO] step one\n")
    installer, quiet = _alive(lab), [0]
    real = lab.server.exec_command

    def exec_command(cmd, timeout=None):
        if "netgen-install.pid" in cmd:
            quiet[0] += "sudo" not in cmd
            if hidden and "sudo" not in cmd:
                cmd = "echo NONE"
        if quiet[0] == isd.GONE_LOOKS + 3:
            (lab.root / EXIT).write_text("0\n")
        return real(cmd, timeout)
    lab.server.exec_command = exec_command
    try:
        got = _follow(lab, lambda n, cmd: None, user="lab" if hidden else "root")
    finally:
        installer.kill()
        installer.wait()
    assert got.ok == [True], got.log


def test_the_package_of_a_dead_installer_is_removed(lab):  # noqa: F811
    """The installer removes it at its end. This one had none."""
    lab.server.put("nohup", "#!/bin/sh\nexit 0\n")
    got = lab.make()
    _run(got)
    assert got.ok == [False] and "ended without a result" in got.log
    assert lab.server.dirs and not any(os.path.exists(p) for p, _ in lab.server.dirs)


def test_stop_while_the_server_cannot_be_reached(lab):  # noqa: F811
    (lab.root / LOG).write_text("[INFO] step one\n")
    got = lab.make(release=False, resume_mode=True)
    real = lab.server.connect

    def connect(**kw):
        if got.status[-1:] != ["Connecting to root@lab-1..."]:
            raise OSError("Network is unreachable")
        real(**kw)
    lab.server.connect = connect
    got.worker.log_chunk.connect(
        lambda t: setattr(lab.server, "lost", True) if "step one" in t else None,
        Qt.DirectConnection)
    got.worker.status.connect(
        lambda s: threading.Timer(0.3, got.worker.stop).start() if "Trying again" in s else None,
        Qt.DirectConnection)
    start = time.monotonic()
    _run(got)
    assert time.monotonic() - start < 10 and got.ok == []
    assert "To follow it again, click Install" in got.log


_REAL = r"""
srv = server(r'''
echo '[INFO] first step'
until [ -e "$ROOT/go" ]; do sleep 0.1; done
echo '[INFO] last step'
echo '[INFO] NETGEN-RESULT server=ok'
echo '[INFO] NETGEN-RESULT dpdk=ok reason='
# --with-dpdk
''')
dlg = open_window(); fill(dlg)
dlg.ssh_btn.click()
until(lambda: 'first step' in log(dlg), 40)
worker = dlg._worker
"""


def test_from_the_click_to_the_end_over_a_new_connection():
    run(_REAL + r"""
srv.lost = True                      # and the server can be reached again at once
(srv.root / 'go').touch()
until(lambda: any('http://lab-1:5050' in s for s in said), 40)
assert 'DPDK: installed.' in said[-1] and log(dlg).count('first step') == 1
assert log(dlg).count('Lost the connection') == 1
until(lambda: not worker.isRunning())
pump()
assert dlg.ssh_btn.isEnabled() and not dlg.unfollow_btn.isVisible()
""", _SERVER)


def test_the_way_out_when_the_server_cannot_be_reached_any_more():
    """Closing the window and opening it again used to be the way out. The
    window is kept now, so it needs another one."""
    run(_REAL + r"""
real_connect = srv.connect
def unreachable(**kw):
    raise OSError('No route to host')
srv.connect = unreachable
srv.lost = True
until(lambda: 'Trying again' in dlg.status_lbl.text(), 20)
dlg.close()
pump()
dlg.show()
pump()
assert worker.isRunning() and not dlg.ssh_btn.isEnabled()
assert dlg.unfollow_btn.isVisible()
dlg.unfollow_btn.click()
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
until(lambda: not worker.isRunning(), 20)
# It is there again, and the install as well: Install offers to follow it.
srv.connect = real_connect
fill(dlg)
dlg.ssh_btn.click()
until(lambda: 'first step' in log(dlg), 40)
assert any('still running on lab-1' in s for s in said), said
(srv.root / 'go').touch()
until(lambda: any('http://lab-1:5050' in s for s in said), 40)
""", _SERVER)
