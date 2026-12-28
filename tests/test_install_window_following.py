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


def test_an_installer_that_was_stopped(lab):  # noqa: F811
    """Its exit code says so. The log then holds only errors of no weight."""
    (lab.root / LOG).write_text("E: Unable to locate package something-optional\n")
    (lab.root / EXIT).write_text("143\n")
    got = _follow(lab, lambda n, cmd: None)
    assert got.ok == [False]
    assert got.worker.failure_reason == (
        "The install on lab-1 was stopped on the server before it was done (signal 15). "
        "To try again, click Install.")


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
# It ends by itself: a test that failed left it running for days.
n=0; until [ -e "$ROOT/go" ] || [ $((n+=1)) -gt 1200 ]; do sleep 0.1; done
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


# ─────────────────────────────── the same address, but another computer


class _RealServer(paramiko.ServerInterface):
    """An SSH server in this process, for paramiko's own client."""

    def __init__(self, number, passwords):
        self.number, self.passwords = number, passwords

    def check_auth_password(self, user, password):
        self.passwords.append((self.number, password))
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, user):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        command = command.decode()
        if "netgen-install.exit" in command:  # done when it is asked again
            answer = b"RUNNING\n" if self.number == 1 else b"0\n"
        elif command.startswith("grep"):
            answer = b"[INFO] NETGEN-RESULT server=ok\n"
        else:
            answer = b"77\n" if "netgen-install.pid" in command else b""

        def work():
            time.sleep(0.05)  # not before the answer to the request itself
            channel.sendall(answer)
            channel.send_exit_status(0)
            channel.close()
        threading.Thread(target=work, daemon=True).start()
        return True


@pytest.mark.parametrize("when", ["the same", "while following", "before the start"])
def test_the_password_goes_to_the_same_computer_only(monkeypatch, when):
    """The laptop went to another network, where the same address is another
    computer. It was logged in to there, with the password, without a word."""
    keys = [paramiko.RSAKey.generate(2048) for _ in range(2)]
    passwords, connections = [], []
    real = paramiko.SSHClient.connect

    def connect(self, hostname, **kw):
        ours, theirs = socket.socketpair()
        transport = paramiko.Transport(theirs)
        transport.add_server_key(keys[bool(connections) and when == "while following"])
        transport.start_server(
            event=threading.Event(), server=_RealServer(len(connections) + 1, passwords))
        connections.append(transport)
        return real(self, hostname, sock=ours, look_for_keys=False, allow_agent=False, **kw)
    monkeypatch.setattr(paramiko.SSHClient, "connect", connect)
    worker = isd.SshInstallWorker(
        host="lab-1", user="root", password="secret", key_path=None, wheel_path="",
        installer_path="", extra_flags=[], resume_mode=True)
    if when == "before the start":  # another one than looked at by the check
        worker.host_key = [("lab-1", keys[1])]
    ok = []
    worker.finished_ok.connect(ok.append, Qt.DirectConnection)
    drop = threading.Timer(1.0, lambda: connections[0].close())
    guard = threading.Timer(20, worker.stop)
    drop.start()
    guard.start()
    worker.run()
    guard.cancel()
    drop.cancel()
    if when == "the same":
        assert ok == [True] and passwords == [(1, "secret"), (2, "secret")]
        return
    assert passwords == [(1, "secret")] * (when == "while following")
    assert ok == [False]
    assert "another host key than before" in worker.failure_reason


def test_the_check_remembers_who_answered(monkeypatch):
    from utils import server_probe
    key = paramiko.RSAKey.generate(2048)
    real = paramiko.SSHClient.connect

    def connect(self, hostname, **kw):
        ours, theirs = socket.socketpair()
        transport = paramiko.Transport(theirs)
        transport.add_server_key(key)
        transport.start_server(event=threading.Event(), server=_RealServer(1, []))
        return real(self, hostname, sock=ours, look_for_keys=False, allow_agent=False, **kw)
    monkeypatch.setattr(paramiko.SSHClient, "connect", connect)
    (name, seen), = server_probe.check("lab-1", "root", password="x").host_key
    assert name == "lab-1" and seen == key


@pytest.mark.parametrize("only,dpdk,ok", [
    (False, "failed", True), (True, "ok", True), (True, "failed", False)])
def test_a_server_that_restarted_after_the_install(lab, only, dpdk, ok):  # noqa: F811
    """The exit code is gone, but the log says how the install ended."""
    from utils import install_log
    (lab.root / LOG).write_text(
        (f"[INFO] {install_log.ONLY_DPDK_MARK}\n" if only else "")
        + f"[INFO] NETGEN-RESULT server=ok\n[INFO] NETGEN-RESULT dpdk={dpdk}  reason=x\n")
    got = _follow(lab, lambda n, cmd: None)
    assert got.ok == [ok] and "ended without a result" not in got.log, got.log


def test_the_password_is_forgotten_at_the_end(lab):  # noqa: F811
    (lab.root / LOG).write_text("[INFO] step one\n")
    (lab.root / EXIT).write_text("0\n")
    got = _follow(lab, lambda n, cmd: None)
    assert got.ok == [True] and got.worker.password is None


def test_refused_logins_count_only_in_a_row(lab, monkeypatch):  # noqa: F811
    """A server that goes down and comes up refuses now and then. In between
    it could not be reached at all: that is not one who has the wrong password."""
    monkeypatch.setattr(isd, "RETRY_PAUSE", 1)
    (lab.root / LOG).write_text("[INFO] step one\n")
    real_connect, tries = lab.server.connect, []
    refused = paramiko.AuthenticationException("Authentication failed.")
    trouble = [None, refused, refused, OSError("No route to host"), refused, None]

    def connect(**kw):
        what = trouble[len(tries)]
        tries.append(kw)
        if what is not None:
            raise what
        real_connect(**kw)
        if len(tries) > 1:
            (lab.root / EXIT).write_text("0\n")
    lab.server.connect = connect
    got = _follow(lab, lambda n, cmd: setattr(lab.server, "lost", len(tries) == 1 and n > 3))
    assert got.ok == [True] and len(tries) == len(trouble), got.log


@pytest.mark.parametrize("how", ["done", "refused", "no file"])
def test_the_upgrade_forgets_the_password_too(monkeypatch, tmp_path, how):
    """It logs in once. The window kept the worker, and with it the password
    from a field that says "not stored", until the next upgrade."""
    wheel, used, ended = tmp_path / "a.whl", [], []
    if how != "no file":
        wheel.write_bytes(b"x")

    class Channel:
        def set_combine_stderr(self, _on): pass
        def recv_exit_status(self): return 0

    class Client:
        def set_missing_host_key_policy(self, _policy): pass

        def connect(self, **kw):
            used.append(kw["password"])
            if how == "refused":
                raise paramiko.AuthenticationException("Authentication failed.")

        def open_sftp(self):
            return SimpleNamespace(put=lambda *_a: None, close=lambda: None)

        def exec_command(self, _cmd, **_kw):
            return None, SimpleNamespace(readline=lambda: "", channel=Channel()), None

        def close(self): pass
    monkeypatch.setattr(paramiko, "SSHClient", Client)
    worker = isd.SshUpgradeWorker("lab-1", "root", "secret", None, str(wheel))
    worker.finished_ok.connect(ended.append, Qt.DirectConnection)
    worker.run()
    assert used == ["secret"] and ended == [how == "done"]
    assert worker.password is None
