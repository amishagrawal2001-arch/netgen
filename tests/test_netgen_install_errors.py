"""When the package can't be installed, the user reads why and what to do,
and a server that worked goes on working.

An installation that stopped said "server=failed" and nothing else. After a
failed upgrade the old version stayed in <folder>.bak and the server stayed
down.
"""
from __future__ import annotations

import errno
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_netgen_install_dpdk_option import OK, Installer, load

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux servers only")


def _done(cmd=(), rc=0, out="", err=""):
    return subprocess.CompletedProcess(list(cmd), rc, out, err)


@pytest.fixture
def mod(monkeypatch):
    return load("netgen_install_errors")


# ─────────────────────────────────────────────── the checks at the start


@pytest.fixture
def ready(mod, tmp_path, monkeypatch):
    """A server on which every check passes."""
    root = tmp_path / "netgen-server"
    for name in ("python-runtime/bin/python3", "netgen-venv/bin/ostg-server",
                 "share/netgen/resources/dpdk/x", "share/netgen/Dockerfile.frr"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("")
    it = SimpleNamespace(root=root, os=("ubuntu", "24.04"), free=50, systemd=True, ss="",
                         answers={}, proc={})
    monkeypatch.setattr(mod, "INSTALL_ROOT_DEFAULT", root)
    monkeypatch.setattr(mod, "_detect_distro", lambda: it.os)
    monkeypatch.setattr(mod.shutil, "disk_usage", lambda p: SimpleNamespace(
        free=int(it.free * 1024 ** 3), total=1 << 40, used=0))
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: it.systemd
                        if str(self) == "/run/systemd/system" else exists(self))
    read = mod._read
    monkeypatch.setattr(mod, "_read", lambda p: it.proc.get(str(p), "")
                        if str(p).startswith("/proc/") else read(p))

    def run(cmd, **kw):
        if cmd[0] == "ss":
            return _done(cmd, out=it.ss)
        for part, answer in it.answers.items():
            if part in " ".join(map(str, cmd)):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return _done(cmd, out="Python 3.10.14")
    monkeypatch.setattr(mod, "_run", run)

    def check(force=False):
        with pytest.raises(mod.InstallStopped) as stop:
            mod._preflight(root, force=force)
        assert isinstance(stop.value, SystemExit)
        return stop.value.code, stop.value.reason
    it.check = check
    return it


def test_a_good_server_passes(mod, ready):
    mod._preflight(ready.root, force=False)


def test_what_is_in_the_way_is_named(ready):
    ready.os = ("debian", "12")
    assert ready.check() == (2, "Unsupported OS: this server runs debian 12. "
                                "netgen needs Ubuntu 22.04, 24.04 or 26.04.")
    ready.os = ("ubuntu", "24.04")
    ready.free = 0.4
    code, reason = ready.check()
    assert code == 4 and "0.4 GB is free" in reason and "Free some space" in reason
    ready.free = 50
    ready.systemd = False
    code, reason = ready.check()
    assert code == 5 and "systemd" in reason and "container" in reason
    ready.systemd = True
    (ready.root / "netgen-venv/bin/ostg-server").unlink()
    code, reason = ready.check()
    assert code == 3 and "not complete" in reason and "ostg-server" in reason


def test_programs_that_do_not_start(ready):
    ready.answers = {"--version": OSError(errno.ENOEXEC, "Exec format error", "python3")}
    code, reason = ready.check()
    assert code == 6 and "Exec format error" in reason and "x86_64" in reason
    ready.answers = {"import": subprocess.CalledProcessError(
        1, ["python3"], stderr="Traceback\nImportError: libpcap.so.0.8: cannot open")}
    code, reason = ready.check()
    assert code == 7 and "ImportError: libpcap.so.0.8" in reason and "Traceback" not in reason


SS = 'LISTEN 0 128 0.0.0.0:5050 0.0.0.0:* users:(("%s",pid=77,fd=5))\n'


@pytest.mark.parametrize("name,group,cmdline,words", [
    ("nginx", "0::/system.slice/nginx.service", "nginx: master",
     ("another program (nginx, process 77)", "Stop that program")),
    ("python3", "0::/system.slice/shop.service", "python3 shop.py",
     ("another program (python3, process 77, service shop)",)),
    ("docker-proxy", "0::/system.slice/docker.service", "docker-proxy",
     ("docker-proxy, process 77, service docker",)),
    ("ostg-server", "0::/system.slice/ostg-server.service", "ostg-server",
     ("older netgen service", "sudo systemctl disable --now ostg-server.service")),
    ("python3", "0::/user.slice/user-0.slice/session-1.scope", "python3\0run_tgen_server.py",
     ("started by hand", "sudo kill 77")),
])
def test_a_port_that_is_used(ready, name, group, cmdline, words):
    ready.ss = SS % name
    ready.proc = {"/proc/77/cgroup": group, "/proc/77/cmdline": cmdline}
    code, reason = ready.check()
    assert code == 9 and "5050" in reason
    for text in words:
        assert text in reason


def test_the_version_before_may_have_the_port(mod, ready):
    # Its helper programs have the port, too, and they can be listed first.
    ready.ss = 'LISTEN 0 1 *:5050 *:* users:(("sh",pid=78,fd=5),("ostg-server",pid=77,fd=5))\n'
    for group in ("0::/system.slice/netgen-server.service",
                  "12:cpu:/\n1:name=systemd:/system.slice/netgen-server.service"):
        ready.proc = {"/proc/77/cgroup": group}
        mod._preflight(ready.root, force=False)


def test_a_server_that_can_not_tell_who_has_the_port(mod, monkeypatch):
    monkeypatch.setattr(mod, "_run", lambda cmd, **k: (_ for _ in ()).throw(
        FileNotFoundError("ss")))
    assert mod._port_problem() == ""
    nameless = "LISTEN 0 128 0.0.0.0:5050 0.0.0.0:*\n"
    monkeypatch.setattr(mod, "_run", lambda cmd, **k: _done(cmd, out=nameless))
    assert "used by another program, and" in mod._port_problem()


# ─────────────────────────────────────────────── errors nobody thought of


@pytest.mark.parametrize("error,words", [
    (OSError(errno.ENOSPC, "No space left on device"), "The disk of this server is full."),
    (OSError(errno.EROFS, "Read-only file system", "/etc/x"), "/etc/x can't be written"),
    (subprocess.CalledProcessError(1, ["systemctl", "restart"], stderr="Unit is\n masked."),
     "code 1: systemctl restart (Unit is masked.)"),
    (subprocess.TimeoutExpired(["docker", "load"], 60.0), "within 60 seconds: docker load"),
    (ValueError("odd"), "ValueError: odd"),
])
def test_every_error_is_a_sentence(mod, error, words):
    assert words in mod._in_words(error)


# ─────────────────────────────────────────────── a server that was just made


@pytest.fixture
def apt(mod, monkeypatch):
    it = SimpleNamespace(calls=[], answers=[], slept=[], said=[])

    def run(cmd, **kw):
        if cmd[0] == "dpkg-query":
            return _done(cmd, rc=1)
        assert kw["env"]["LC_ALL"] == "C"
        it.calls.append(" ".join(c for c in cmd if "::" not in c and c not in ("-y", "-q", "-o")))
        return it.answers.pop(0) if it.answers else _done(cmd)
    monkeypatch.setattr(mod, "_run", run)
    monkeypatch.setattr(mod.time, "sleep", it.slept.append)
    monkeypatch.setattr(mod.logger, "info", it.said.append)
    return it


LOCKED = ("E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 812 "
          "(unattended-upgr)\n")


def test_it_waits_for_the_automatic_updates(mod, apt):
    apt.answers = [_done(rc=100, err=LOCKED)] * 3
    assert mod._apt_install("lldpd") == (True, "")
    assert apt.slept == [10, 10, 10]
    assert len([s for s in apt.said if "automatic updates" in s]) == 1


def test_it_does_not_wait_for_ever(mod, apt):
    apt.answers = [_done(rc=100, err=LOCKED)] * 500
    ok, why = mod._apt_install("lldpd")
    assert not ok and why == "another program is still installing packages"
    assert sum(apt.slept) == mod.APT_LOCK_WAIT_S
    mod._apt_install("iputils-arping")
    assert sum(apt.slept) == mod.APT_LOCK_WAIT_S, "the next package waits all over again"


def test_a_server_without_package_lists_gets_them_once(mod, apt):
    apt.answers = [_done(rc=100, err="E: Unable to locate package lldpd\n")]
    assert mod._apt_install("lldpd") == (True, "")
    fetch = "apt-get install --download-only lldpd"
    assert apt.calls == [fetch, "apt-get update", fetch, "apt-get install lldpd"]
    apt.calls.clear()
    apt.answers = [_done(rc=100, err="E: Unable to locate package other\n")]
    ok, why = mod._apt_install("other")
    assert not ok and "Unable to locate package" in why
    assert apt.calls == ["apt-get install --download-only other"]


# ─────────────────────────────────────────────── a server that does not start


SYSTEMD = ["netgen-server.service: Main process exited, code=exited, status=2/INVALIDARGUMENT",
           "netgen-server.service: Failed with result 'exit-code'.",
           "netgen-server.service: Scheduled restart job, restart counter is at 1."]


@pytest.mark.parametrize("log,state,words", [
    (["Traceback", "ModuleNotFoundError: No module named 'x'", "netgen-server.service: Failed"],
     "activating", "stops while it starts: ModuleNotFoundError: No module named 'x'"),
    (["sqlite3.OperationalError: database disk image is malformed"], "failed",
     "sqlite3.OperationalError: database disk image is malformed"),
    (["listening"], "active", "was started, but it does not answer on port 5050"),
    (["Bye"], "failed", "Its last words: Bye. (All"),
    # What Ubuntu 24.04 and 22.04 have there when a program can't be loaded.
    (["Started netgen-server.service - Netgen Traffic Generator Server.",
      "[ostg-server] Failed to import run_tgen_server: No module named 'x'", *SYSTEMD] * 3,
     "activating", "it starts: Failed to import run_tgen_server: No module named 'x'. (All"),
    (["Started Netgen Traffic Generator Server.", "Illegal instruction.", *SYSTEMD,
      "Stopped Netgen Traffic Generator Server.", "Started Netgen Traffic Generator Server."],
     "activating", "Its last words: Illegal instruction. (All"),
    (["netgen-server.service: Failed at step EXEC spawning /opt/x: No such file or directory",
      *SYSTEMD], "failed", "Failed at step EXEC spawning /opt/x: No such file or directory. (All"),
    (SYSTEMD, "failed", "Its last words: netgen-server.service: Failed with result 'exit-code'. (All"),
    ([], "failed", "stops while it starts. (All of its log"),
])
def test_why_it_does_not_run(mod, monkeypatch, log, state, words):
    monkeypatch.setattr(mod, "_run", lambda cmd, **k: _done(cmd, out={
        "journalctl": "\n".join(log), "systemctl": state + "\n"}.get(cmd[0], "")))
    reason = mod._why_not_running(1.0)
    assert words in reason and "journalctl -u netgen-server" in reason


# ─────────────────────────────────────────────── the version before comes back


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    """An upgrade of a server that runs. The new version does not start."""
    it = Installer(tmp_path, monkeypatch)
    mod = it.mod
    it.dpdk(OK)
    it.old, it.failed = (tmp_path / f"netgen-server.{end}" for end in ("bak", "failed"))
    (it.old / "netgen-venv").mkdir(parents=True)
    (it.old / "which").write_text("old")
    (it.root / "which").write_text("new")
    it.unit = tmp_path / "netgen-server.service"
    it.unit.write_text("the old unit\n")
    it.program = it.old / "python-runtime/bin/python3.10"
    it.health, it.up = {"running_version": "0.5.427"}, ["old"]
    monkeypatch.setattr(mod, "SYSTEMD_UNIT_PATH", it.unit)
    monkeypatch.setattr(mod, "_program_of", lambda pid: it.program)
    monkeypatch.setattr(mod, "_ask_server", lambda path, timeout_s=10: it.health)
    monkeypatch.setattr(mod, "_verify_running",
                        lambda *a, **k: (it.root / "which").read_text() in it.up)
    monkeypatch.setattr(mod, "_write_systemd_unit",
                        lambda root: it.unit.write_text("the new unit\n"))

    def run(cmd, **kw):
        it.runs.append(" ".join(map(str, cmd)))
        return _done(cmd, out="4711\n" if "MainPID" in cmd else "")
    monkeypatch.setattr(mod, "_run", run)
    return it


def _which(it):
    return {p.name.partition(".")[2]: (p / "which").read_text()
            for p in it.root.parent.glob("netgen-server*") if p.is_dir()}


def test_the_version_before_comes_back(upgrade):
    assert upgrade() == 1
    assert _which(upgrade) == {"": "old", "failed": "new"}
    assert upgrade.unit.read_text() == "the old unit\n"
    assert upgrade.results[0].endswith(
        "The version before (v0.5.427) is back and runs, with its devices and settings.")
    assert "stops while it starts" in upgrade.results[0]
    assert "netgen-server) The version before" in upgrade.results[0]
    order = [r for r in upgrade.runs if r.startswith("systemctl") and "show" not in r
             and "is-active" not in r]
    assert order == ["systemctl stop netgen-server.service", "systemctl daemon-reload",
                     "systemctl restart netgen-server.service"]


def test_it_was_not_touched_when_a_check_stops_the_installation(upgrade):
    mod = upgrade.mod
    upgrade.mp.setattr(mod, "_preflight", lambda *a, **k: mod._stop(2, "Unsupported OS"))
    assert upgrade() == 2
    assert _which(upgrade) == {"": "old", "failed": "new"}
    assert upgrade.results[0].startswith("server=failed  reason=Unsupported OS. The version before")
    assert not [r for r in upgrade.runs if "restart" in r or "stop" in r], "it ran all the time"


@pytest.mark.parametrize("case", ["not running", "does not answer", "no folder", "another program"])
def test_nothing_is_put_back_when_it_was_not_the_server(upgrade, case):
    if case == "not running":
        upgrade.mp.setattr(upgrade.mod, "_run", lambda cmd, **k: _done(cmd, out="0\n"))
    elif case == "does not answer":
        upgrade.health = None
    elif case == "no folder":
        upgrade.old.rename(upgrade.old.with_name("elsewhere"))
    else:
        upgrade.program = Path("/usr/bin/python3.12")
    assert upgrade() == 1
    assert (upgrade.root / "which").read_text() == "new" and not upgrade.failed.exists()
    assert "version before" not in upgrade.results[0]


def test_a_version_before_that_does_not_start_either(upgrade):
    upgrade.up = []
    assert upgrade() == 1
    assert "was put back, but it does not start either." in upgrade.results[0]
    assert _which(upgrade)[""] == "old"


def test_its_data_is_taken_over_again_the_next_time(upgrade):
    """The marks say that the new version has the data. It is gone."""
    from tests.test_netgen_install_keeps_data import database, devices
    database(upgrade.old / "database.db").close()
    aside = upgrade.root.with_name("netgen-server.data-20261201-120000")
    database(aside / "database.db", ("r9",)).close()
    (aside / "which").write_text("aside")
    assert upgrade() == 1
    marks = [p.relative_to(upgrade.root.parent) for p in upgrade.root.parent.glob(
        "netgen-server*/.data-*") if ".failed" not in str(p)]
    assert marks == [], marks
    # The next one works: what the client does, then the installer.
    upgrade.root.rename(upgrade.old)
    (upgrade.root / "netgen-venv").mkdir(parents=True)
    (upgrade.root / "which").write_text("newer")
    upgrade.script.parent.mkdir(parents=True)
    upgrade.dpdk(OK)
    upgrade.up = ["newer"]
    assert upgrade() == 0
    assert {"r1", "r2"} <= set(devices(upgrade.root / "database.db"))
    assert not upgrade.failed.exists(), "700 MB of a version that did not start"


def test_it_comes_back_when_its_data_could_not_be_read(upgrade):
    """Its folder has got another name then."""
    mod = upgrade.mod

    def broken(*_a):
        raise OSError(errno.ENOSPC, "No space left on device")
    upgrade.mp.setattr(mod, "_bring_data_over", broken)
    assert upgrade() == 1
    assert _which(upgrade) == {"": "old", "failed": "new"}
    assert "is back and runs" in upgrade.results[0]


def test_a_folder_that_can_not_be_moved(upgrade):
    rename = Path.rename

    def refuse(self, target):
        if self == upgrade.old:
            raise OSError(errno.EBUSY, "Device or resource busy")
        return rename(self, target)
    upgrade.mp.setattr(Path, "rename", refuse)
    assert upgrade() == 1
    assert _which(upgrade) == {"": "new", "bak": "old"}, "no server at all"
    assert "could not be put back completely" in upgrade.results[0]
    assert "busy" in upgrade.results[0]


def test_stopped_by_the_user(upgrade):
    """The abort of the client: SIGTERM, wherever the installer is."""
    import os
    upgrade.mp.setattr(upgrade.mod, "_setup_frr_image",
                       lambda *a: os.kill(os.getpid(), signal.SIGTERM))
    before = signal.getsignal(signal.SIGTERM)
    assert upgrade() == 143
    assert _which(upgrade)[""] == "old"
    assert upgrade.results[0].startswith("server=failed  reason=The installation was stopped. "
                                         "The version before (v0.5.427) is back")
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_second_abort_does_not_end_the_way_back(upgrade):
    import os
    run = upgrade.mod._run

    def and_again(cmd, **kw):
        if "stop" in cmd:
            os.kill(os.getpid(), signal.SIGTERM)
        return run(cmd, **kw)
    upgrade.mp.setattr(upgrade.mod, "_run", and_again)
    assert upgrade() == 1
    assert _which(upgrade) == {"": "old", "failed": "new"}
    assert "is back and runs" in upgrade.results[0]


def test_an_error_that_nobody_thought_of(upgrade):
    def full(root):
        raise OSError(errno.ENOSPC, "No space left on device")
    upgrade.mp.setattr(upgrade.mod, "_write_systemd_unit", full)
    assert upgrade() == 1
    assert "The disk of this server is full." in upgrade.results[0]
    assert "is back and runs" in upgrade.results[0]


def test_a_new_server_says_only_why(tmp_path, monkeypatch):
    it = Installer(tmp_path, monkeypatch)
    it.dpdk(OK)
    monkeypatch.setattr(it.mod, "_preflight", lambda *a, **k: it.mod._stop(9, "Port 5050 is used."))
    assert it() == 9
    assert it.results[0] == "server=failed  reason=Port 5050 is used."
    assert it.root.is_dir()
