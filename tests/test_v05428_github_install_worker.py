"""v0.5.428 — SshInstallWorker with the package from GitHub.

The worker runs for real against a pretend server: every command it
sends is executed by a local shell whose PATH holds only the programs
the test gives that server, with /opt, /var/log, /var/run and
/tmp/netgen_install moved into the test's own directory. So these tests
cover the generated shell as well: download, checksum, unpack, swap,
netgen-install, log, clean-up. GitHub is a fake requests.get.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

pytest.importorskip("PyQt5")
paramiko = pytest.importorskip("paramiko")

from PyQt5.QtCore import Qt  # noqa: E402

from utils import install_log  # noqa: E402
from utils import server_release as sr  # noqa: E402
import widgets.install_server_dialog as isd  # noqa: E402

VERSION = "0.5.428"
NAME = f"netgen-server-{VERSION}-linux-x86_64.tar.gz"
URL = f"https://github.com/amishagrawal2001-arch/netgen/releases/download/v{VERSION}/{NAME}"
STORE = "https://release-assets.githubusercontent.com/x?sig=1"
TOOLS = ["cat", "rm", "sleep", "mktemp", "wc", "tr", "sed", "tail", "df", "awk", "head",
         "mkdir", "mv", "nohup", "gzip", "dirname", "find", "id", "du", "grep", "date",
         "stat"]


def _package(rc=0, takes=0) -> bytes:
    """A tiny server package whose netgen-install records that it ran."""
    script = (f"#!/bin/sh\nsleep {takes}\necho '[INFO] installing {VERSION}, rc {rc}'\n"
              f"echo \"args:$*\" >\"$(dirname \"$0\")/../installed\"\nexit {rc}\n").encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(f"netgen-server-{VERSION}/bin/netgen-install")
        info.size, info.mode = len(script), 0o755
        t.addfile(info, io.BytesIO(script))
        filler = tarfile.TarInfo(f"netgen-server-{VERSION}/filler")
        filler.size = 300_000
        t.addfile(filler, io.BytesIO(os.urandom(filler.size)))
    return buf.getvalue()


def _release(data: bytes) -> sr.ServerRelease:
    return sr.ServerRelease(version=VERSION, name=NAME, size=len(data),
                            sha256=hashlib.sha256(data).hexdigest(), url=URL)


CURL = r"""#!/bin/sh
echo "curl $*" >>"$ROOT/calls.log"
while [ $# -gt 0 ]; do case $1 in -o) out=$2; shift ;; esac; shift; done
case $(cat "$ROOT/curl_mode") in
  good) cat "$ROOT/payload" >"$out" ;;
  bad) echo "<html>login</html>" >"$out" ;;
  hang) echo $$ >"$ROOT/curl.pid"; head -c 100 "$ROOT/payload" >"$out"; exec sleep 600 ;;
  *) exit "$(cat "$ROOT/curl_mode")" ;;
esac
"""


class Channel:
    """The part of paramiko.Channel the worker uses, on a subprocess."""

    def __init__(self, proc):
        self.proc = proc
        self._buf, self._eof = b"", False
        self._lock = threading.Lock()
        self._timeout = None
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for chunk in iter(lambda: os.read(self.proc.stdout.fileno(), 4096), b""):
                with self._lock:
                    self._buf += chunk
        except (OSError, ValueError):
            pass
        self._eof = True

    def settimeout(self, t):
        self._timeout = t

    def recv_ready(self):
        return bool(self._buf)

    def recv(self, n):
        end = time.time() + (self._timeout or 60)
        while not self._buf and not self._eof:
            if time.time() > end:
                raise socket.timeout()
            time.sleep(0.005)
        with self._lock:
            out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def exit_status_ready(self):
        return self.proc.poll() is not None

    def recv_exit_status(self):
        return self.proc.wait(timeout=60)

    def close(self):
        try:
            self.proc.stdout.close()
        except (OSError, ValueError):
            pass


class Out:
    def __init__(self, channel):
        self.channel = channel

    def read(self):
        data = b""
        while True:
            part = self.channel.recv(65536)
            if not part:
                return data
            data += part


class Sftp:
    def __init__(self, server):
        self.server = server

    def mkdir(self, path):
        os.mkdir(self.server.here(path))

    def get_channel(self):
        return self.server.sftp_channel

    def put(self, local, remote, callback=None):
        self.server.copied.append(remote)
        data = Path(local).read_bytes()
        with open(self.server.here(remote), "wb") as f:
            for i in range(0, len(data), 32768):
                f.write(data[i:i + 32768])
                f.flush()
                if self.server.on_copy:
                    self.server.on_copy()
                if callback:
                    callback(min(i + 32768, len(data)), len(data))
        if self.server.damage_copies:
            with open(self.server.here(remote), "ab") as f:
                f.write(b"damage")

    def close(self):
        pass


class Server:
    def __init__(self, root: Path, payload: bytes):
        self.root = root
        self.bin = root / "bin"
        for d in ("bin", "opt", "log", "run"):
            (root / d).mkdir()
        for t in TOOLS:
            (self.bin / t).symlink_to(shutil.which(t))
        sh = "/bin/dash" if os.path.exists("/bin/dash") else "/bin/sh"
        (self.bin / "sh").symlink_to(sh)
        # GNU format, GNU-only tar option: the same on macOS and Linux.
        self.put("sha256sum", f"#!/bin/sh\nexec {sys.executable} -c 'import hashlib,sys; "
                 "print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest() + \"  -\")'\n")
        self.put("tar", '#!/bin/sh\n[ "$1" = --warning=no-timestamp ] && shift\n'
                 f'exec {shutil.which("tar")} "$@"\n')
        self.put("uname", "#!/bin/sh\necho x86_64\n")
        self.put("sudo", '#!/bin/sh\necho "sudo $*" >>"$ROOT/sudo.log"\n'
                 '[ "$1" = -n ] && shift\nexec "$@"\n')
        self.put("curl", CURL)
        self.curl("good")
        (root / "payload").write_bytes(payload)
        self.commands, self.copied, self.dirs = [], [], []
        self.damage_copies = False
        self.on_copy = None         # called after each piece of a copy
        self.sftp_channel = SimpleNamespace(out_window_size=0, in_buffer=b"")
        self.lost = False           # the SSH connection is gone
        self.hung_up = threading.Event()
        self.closed = 0

    def put(self, name, text):
        (self.bin / name).unlink(missing_ok=True)
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def curl(self, mode):
        (self.root / "curl_mode").write_text(mode)

    def remove(self, *names):
        for n in names:
            (self.bin / n).unlink()

    def here(self, text):
        """The server's system paths, inside the test directory."""
        for a, b in (("/opt/", "opt"), ("/var/log/", "log"), ("/var/run/", "run")):
            text = text.replace(a, f"{self.root / b}/")
        return text.replace("/tmp/netgen_install", str(self.root / "netgen_install"))

    # paramiko.SSHClient
    def set_missing_host_key_policy(self, _p):
        pass

    def connect(self, **kw):
        self.login = kw
        self.lost = False
        self.hung_up.clear()

    def get_transport(self):
        return SimpleNamespace(is_active=lambda: not self.lost)

    def open_sftp(self):
        return Sftp(self)

    def exec_command(self, cmd, timeout=None):
        if self.lost:
            raise paramiko.SSHException("SSH session not active")
        self.commands.append(cmd)
        proc = subprocess.Popen(
            [str(self.bin / "sh"), "-c", self.here(cmd)], cwd=self.root,
            env={"PATH": str(self.bin), "ROOT": str(self.root)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        channel = Channel(proc)
        if "mktemp" in cmd:
            proc.wait(timeout=20)
            while not channel._eof:
                time.sleep(0.005)
            m = re.search(rb"ng-dir (\S+)", channel._buf)
            if m and os.path.isdir(m.group(1)) and m.group(1) != b"/home/lab":
                self.dirs.append((m.group(1).decode(), os.stat(m.group(1)).st_mode & 0o777))
        return None, Out(channel), SimpleNamespace(read=lambda: b"")

    def close(self):
        self.closed += 1
        self.lost = True
        self.hung_up.set()

    # what the tests look at
    @property
    def spawns(self):
        return [c for c in self.commands if "nohup" in c]

    def curl_calls(self):
        f = self.root / "calls.log"
        return f.read_text().splitlines() if f.exists() else []

    @property
    def installed(self):
        return (self.root / "opt/netgen-server/installed").exists()

    def untouched(self):
        return not self.spawns and os.listdir(self.root / "opt") == []

    def curl_pid(self):
        f = self.root / "curl.pid"
        end = time.time() + 10
        while time.time() < end and not (f.exists() and f.read_text().strip()):
            time.sleep(0.01)
        return int(f.read_text())


class Web:
    """GitHub as this computer sees it."""

    def __init__(self, payload):
        self.payload, self.calls = payload, []
        self.offline = False
        self.on_chunk = None

    def get(self, url, **_kw):
        self.calls.append(url)
        if self.offline:
            raise requests.exceptions.ConnectionError("no route to host")
        assert url in (URL, STORE), f"unexpected request: {url}"
        redirect = url == URL

        def chunks(_n):
            for i in range(0, len(self.payload), 50_000):
                if self.on_chunk:
                    self.on_chunk()
                yield self.payload[i:i + 50_000]
        return SimpleNamespace(
            status_code=302 if redirect else 200,
            headers={"Location": STORE} if redirect else {},
            iter_content=chunks, close=lambda: None)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """server, web, and run(**worker args) -> what the worker reported."""
    payload = _package()
    server = Server(tmp_path, payload)
    web = Web(payload)
    monkeypatch.setattr(requests, "get", web.get)
    monkeypatch.setattr(paramiko, "SSHClient", lambda: server)
    client_tmp = tmp_path / "client_tmp"
    client_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(client_tmp))
    real_sleep = time.sleep
    monkeypatch.setattr(isd, "time", SimpleNamespace(
        time=time.time, monotonic=time.monotonic,
        sleep=lambda s: real_sleep(min(s, 0.02))))
    # One-second ticks of the server's download loop, made short. Not
    # shorter: 15 ticks without data mean "silent", and on a busy machine
    # it can take a while until the fake curl even runs.
    server.put("sleep", f"#!/bin/sh\n[ $1 = 1 ] && set -- 0.1\nexec {shutil.which('sleep')} $1\n")
    monkeypatch.setattr(isd, "_LEFT_BEHIND", {})

    def make(release=None, user="root", **kw):
        args = dict(host="lab-1", user=user, password="x", key_path=None,
                    wheel_path="", installer_path="", extra_flags=[],
                    release=release or _release(payload))
        args.update(kw)
        if release is False:  # a file on this computer
            del args["release"]
        w = isd.SshInstallWorker(**args)
        got = SimpleNamespace(log="", status=[], ok=[], worker=w)
        # Direct: there is no event loop here to deliver queued signals.
        now = Qt.DirectConnection
        w.log_chunk.connect(lambda t: setattr(got, "log", got.log + t), now)
        w.status.connect(got.status.append, now)
        w.finished_ok.connect(got.ok.append, now)
        return got

    def run(*a, **kw):
        got = make(*a, **kw)
        got.worker.run()
        return got

    yield SimpleNamespace(server=server, web=web, run=run, make=make,
                          root=tmp_path, client_tmp=client_tmp)
    for path, _mode in server.dirs:
        shutil.rmtree(path, ignore_errors=True)
    if (tmp_path / "curl.pid").exists():
        try:
            os.kill(int((tmp_path / "curl.pid").read_text()), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


def _no_package_left(lab):
    assert lab.server.dirs, "no package directory was made"
    assert [p for p, _ in lab.server.dirs if os.path.exists(p)] == []
    assert os.listdir(lab.client_tmp) == []


# ────────────────────────────────────────────── the server downloads it


@pytest.mark.parametrize("user", ["root", "lab"])
def test_server_downloads_checks_and_installs(lab, user):
    got = lab.run(user=user)
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert (lab.root / "opt/netgen-server/filler").stat().st_size == 300_000
    # Straight from GitHub: nothing went through this computer.
    assert lab.web.calls == [] and lab.server.copied == []
    (call,) = lab.server.curl_calls()
    assert URL in call
    # A private, unpredictable directory, gone afterwards.
    ((path, mode),) = lab.server.dirs
    assert path.startswith("/tmp/netgen-install.") and mode == 0o700
    assert f"-o {path}/{NAME}" in call
    _no_package_left(lab)
    assert "/tmp/netgen_install" not in " ".join(lab.server.commands)
    sudo = (lab.root / "sudo.log").read_text()
    # The whole detached start, clearing the last install's files included.
    assert bool(re.search(r"^sudo sh -c rm -f .*\bnohup\b", sudo, re.M)) == (user != "root"), sudo
    assert "[INFO] installing 0.5.428" in got.log
    assert any(s.startswith("The server is downloading v0.5.428: ") for s in got.status), got.status
    assert got.worker.failure_reason == "" and got.worker.spawned and not got.worker.fetching


@pytest.mark.parametrize("user", ["root", "lab"])
def test_a_second_install_does_not_report_the_first_ones_result(lab, user):
    data = _package(rc=3)
    (lab.root / "payload").write_bytes(data)
    first = lab.run(user=user, release=_release(data))
    assert first.ok == [False] and "installer exit rc=3" in first.log
    # Still working while the client looks for the first time.
    data = _package(rc=0, takes=1)
    (lab.root / "payload").write_bytes(data)
    second = lab.run(user=user, release=_release(data))
    assert second.ok == [True], second.log
    assert "rc=3" not in second.log and "rc 3" not in second.log
    assert f"[INFO] installing {VERSION}, rc 0" in second.log


def test_failed_install_still_removes_the_package(lab):
    data = _package(rc=3)
    (lab.root / "payload").write_bytes(data)
    got = lab.run(release=_release(data))
    assert got.ok == [False] and lab.server.installed
    assert "installer exit rc=3" in got.log
    _no_package_left(lab)
    # The server does it itself, so it also happens with the client gone.
    path = lab.server.dirs[0][0]
    (spawn,) = lab.server.spawns
    assert re.search(rf"rc=\$\?; rm -rf {re.escape(path)}; rm -f \S+; echo \$rc > ", spawn)


@pytest.mark.parametrize("break_it,why,user", [
    (lambda s: s.remove("curl"), "it has no curl or wget", "root"),
    (lambda s: s.curl("7"), "it can't reach GitHub (curl code 7)", "lab"),
    (lambda s: s.curl("22"), "the download stopped (curl code 22)", "root"),
    (lambda s: s.curl("bad"), "did not match the checksum", "lab"),
    (lambda s: s.curl("hang"), "it got no answer from GitHub", "root"),
])
def test_this_computer_steps_in_when_the_server_cannot(lab, break_it, why, user):
    break_it(lab.server)
    got = lab.run(user=user)
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert lab.web.calls == [URL, STORE]
    path = lab.server.dirs[0][0]
    assert lab.server.copied == [f"{path}/{NAME}"]
    said = [x for x in got.log.splitlines() if "could not download" in x]
    assert len(said) == 1 and why in said[0], got.log
    assert "This computer will download it and copy it over" in said[0]
    # Not an error: the install goes on.
    assert install_log.level_of(said[0]) == install_log.WARNING
    for text in ("This computer is downloading v0.5.428", "Copying v0.5.428 to the server"):
        assert any(s.startswith(text) for s in got.status), got.status
    _no_package_left(lab)


# ─────────────────────────────────────────── this computer downloads it


@pytest.mark.parametrize("user", ["root", "lab"])
def test_second_option_never_sends_the_server_to_github(lab, user):
    got = lab.run(server_downloads=False, user=user)
    assert got.ok == [True], got.log
    assert lab.server.installed and lab.web.calls == [URL, STORE]
    assert lab.server.curl_calls() == []
    sent = "\n".join(lab.server.commands)
    for word in ("github", "curl", "wget", "https:"):
        assert word not in sent, word
    assert "could not download" not in got.log
    _no_package_left(lab)


# ───────────────────────────────────────── nothing works: nothing changes


@pytest.mark.parametrize("server_downloads", [True, False])
def test_wrong_checksum_is_never_installed(lab, server_downloads):
    bad = (lab.root / "payload").read_bytes()[:-1] + b"X"
    (lab.root / "payload").write_bytes(bad)
    lab.web.payload = bad
    got = lab.run(server_downloads=server_downloads)
    assert got.ok == [False] and lab.server.untouched()
    assert lab.server.copied == []
    assert "damaged or incomplete" in got.worker.failure_reason
    _no_package_left(lab)


@pytest.mark.parametrize("server_downloads", [True, False])
def test_package_damaged_on_the_way_is_never_installed(lab, server_downloads):
    lab.server.remove("curl")
    lab.server.damage_copies = True
    got = lab.run(server_downloads=server_downloads)
    assert got.ok == [False] and lab.server.untouched()
    assert lab.server.copied
    assert "damaged on the way to lab-1" in got.worker.failure_reason
    _no_package_left(lab)


def test_both_ways_fail_gives_one_plain_reason(lab):
    lab.server.curl("28")
    lab.web.offline = True
    got = lab.run()
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason == (
        "The server could not download the package: it can't reach GitHub (curl code 28). "
        "This computer could not put it there either. Can't reach GitHub from this computer. "
        "Check its internet connection, or choose a file instead.")
    assert f"[ERROR] {got.worker.failure_reason}" in got.log
    _no_package_left(lab)


def test_only_this_computer_tried_and_failed(lab):
    lab.web.offline = True
    got = lab.run(server_downloads=False)
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason.startswith("Can't reach GitHub from this computer.")


@pytest.mark.parametrize("prepare,user,words", [
    (lambda s: s.put("uname", "#!/bin/sh\necho aarch64\n"), "root", "aarch64 processor"),
    (lambda s: s.put("sudo", "#!/bin/sh\nexit 1\n"), "lab", "User lab needs sudo without a password"),
    (lambda s: s.remove("sha256sum"), "root", "can't be checked"),
    (lambda s: s.put("mktemp", "#!/bin/sh\nexit 1\n"), "root", "Could not create a folder in /tmp"),
    (lambda s: s.put("mktemp", "#!/bin/sh\necho /home/lab\n"), "root", "Could not create a folder"),
    (lambda s: s.put("uname", "#!/bin/sh\nkill -9 $PPID\n"), "root", "lab-1"),
])
def test_unsuitable_server_is_refused_before_any_download(lab, prepare, user, words):
    prepare(lab.server)
    got = lab.run(user=user)
    assert got.ok == [False] and lab.server.untouched()
    assert words in got.worker.failure_reason
    assert lab.server.curl_calls() == [] and lab.web.calls == []
    # No directory was made (or it is not one of ours): nothing to remove.
    assert not any('rm -rf "$d"' in c for c in lab.server.commands)


def test_full_disk_is_refused_before_any_download(lab):
    lab.server.put("df", "#!/bin/sh\necho Filesystem 1024-blocks Used Available\necho x 9 9 200\n")
    got = lab.run()
    assert got.ok == [False] and lab.server.untouched()
    assert "Not enough disk space in /tmp on lab-1" in got.worker.failure_reason
    assert lab.server.curl_calls() == [] and lab.web.calls == []
    _no_package_left(lab)


def test_login_messages_do_not_confuse_it(lab):
    real = lab.server.exec_command
    lab.server.exec_command = lambda cmd, timeout=None: real(
        "echo 'Welcome to lab-1!'; " + cmd
        if "ng-" in cmd or "p=$(cat /var/run" in cmd else cmd, timeout)
    got = lab.run()
    assert got.ok == [True] and lab.server.installed, got.log


def test_running_install_is_not_disturbed(lab):
    (lab.root / "run/netgen-install.pid").write_text(str(os.getpid()))
    got = lab.run()
    assert got.ok == [False] and lab.server.untouched()
    assert "already running on lab-1" in got.worker.failure_reason
    assert lab.server.dirs == [] and lab.server.curl_calls() == []


@pytest.mark.parametrize("user", ["root", "lab"])
def test_install_started_by_someone_else_during_the_download(lab, user):
    """Seen by the second check, right before the install would start."""
    got = lab.make(user=user)
    got.worker.log_chunk.connect(
        lambda t: (lab.root / "run/netgen-install.pid").write_text(str(os.getpid()))
        if "checksum matches" in t else None, Qt.DirectConnection)
    got.worker.run()
    assert "checksum matches" in got.log
    assert got.ok == [False] and lab.server.untouched()
    assert "already running on lab-1" in got.worker.failure_reason
    assert not got.worker.spawned
    _no_package_left(lab)


def test_next_install_right_after_one_ended(lab):
    """The process number is gone by the time the end is reported."""
    real, drop = lab.server.exec_command, "rm -f /var/run/netgen-install.pid"

    def exec_command(cmd, timeout=None):
        if "nohup" in cmd:
            assert drop in cmd
            cmd = cmd.replace(drop, f"sleep 1.5; {drop}")
        return real(cmd, timeout)
    lab.server.exec_command = exec_command
    assert lab.run().ok == [True]
    got = lab.run()
    assert got.ok == [True], got.worker.failure_reason


def test_running_install_is_seen_without_root():
    """kill -0 on root's process is refused for other users."""
    script = isd._RUNNING_PID_CMD.replace("/var/run/netgen-install.pid", "pid")
    with tempfile.TemporaryDirectory() as d:
        def ask(prefix=""):
            return subprocess.run(["/bin/sh", "-c", prefix + script], cwd=d,
                                  capture_output=True, text=True).stdout.strip()
        assert ask() == "NONE"
        Path(d, "pid").write_text("")
        assert ask() == "NONE"
        Path(d, "pid").write_text(str(os.getpid()))
        assert ask() == str(os.getpid())
        Path(d, "pid").write_text("99999999")
        assert ask() == "NONE"
        # Refused by kill, but the process is there.
        Path(d, "proc").mkdir()
        Path(d, "proc", "4242").mkdir()
        Path(d, "pid").write_text("4242")
        script = script.replace("/proc/", "proc/")
        assert ask("kill() { return 1; }; ") == "4242"


# ──────────────────────────────────────── disk space, servers without sudo


def _df(tmp_kb, opt_kb, tmp_mount="/tmp", opt_mount="/opt"):
    return ("#!/bin/sh\necho Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            "[ \"$1\" = -Pk ] || exit 9\n"
            f"case $2 in /opt|/) echo x 9 9 {opt_kb} 9% {opt_mount} ;; "
            f"*) echo x 9 9 {tmp_kb} 9% {tmp_mount} ;; esac\n")


def test_too_little_space_in_opt_is_refused_before_any_download(lab):
    """The package is ~300 KB here, so ~750 KB are needed for its files."""
    lab.server.put("df", _df(9000, 600))
    got = lab.run()
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason.startswith(
        "Not enough disk space in /opt on lab-1: the install needs about 1 MB, 0 MB is free.")
    assert lab.server.curl_calls() == [] and lab.web.calls == []
    _no_package_left(lab)
    # One disk holds both: the package itself counts as well.
    lab.server.put("df", _df(900, 900))
    assert lab.run().ok == [True]
    lab.server.put("df", _df(900, 900, "/", "/"))
    got = lab.run()
    assert got.ok == [False] and "Not enough disk space in /opt" in got.worker.failure_reason


def test_space_messages_for_a_real_package(lab):
    """0.5.427: 199 MB to download, 657 MB unpacked. The number shown is
    enough for that; only clearly too little space is refused."""
    size = 199019699
    rel = sr.ServerRelease(version=VERSION, name=NAME, size=size, sha256="a" * 64, url=URL)
    w = lab.make(release=rel).worker

    def refused(tmp_mb, opt_mb, tmp_mount="/tmp", opt_mount="/"):
        try:
            w._check_space({"free": f"{tmp_mb * 1024} {tmp_mount}",
                            "opt": f"{opt_mb * 1024} {opt_mount}"})
        except isd._PackageError as e:
            return str(e)
    assert refused(190, 660) is None and refused(190, 500) is None
    assert refused(189, 5000) == ("Not enough disk space in /tmp on lab-1: "
                                  "the package needs 190 MB, 189 MB is free.")
    assert refused(5000, 400) == ("Not enough disk space in /opt on lab-1: "
                                  "the install needs about 664 MB, 400 MB is free.")
    assert refused(600, 600, "/", "/") == (
        "Not enough disk space in /opt on lab-1: "
        "the install needs about 854 MB, 600 MB is free.")


@pytest.mark.parametrize("end", ["new", "failed"])
def test_files_of_an_earlier_failed_try_count_as_free(lab, end):
    """They are removed before the next unpack; refusing would mean
    nobody ever does."""
    old = lab.root / f"opt/netgen-server.{end}"
    old.mkdir()
    (old / "big").write_bytes(b"x" * 900_000)
    lab.server.put("df", _df(9000, 0))
    got = lab.run()
    assert got.ok == [True], got.log
    assert lab.server.installed and not old.exists()


@pytest.mark.parametrize("answer", ["", "echo what; echo is this", "exit 1"])
def test_strange_df_is_no_reason_to_refuse(lab, answer):
    lab.server.put("df", f"#!/bin/sh\n{answer}\n")
    assert lab.run().ok == [True]


@pytest.mark.parametrize("from_file", [False, True])
def test_failed_unpack_leaves_nothing_in_opt(lab, from_file):
    """Disk full while unpacking: the old install stays, the half
    unpacked new one goes."""
    server = lab.root / "opt/netgen-server"
    server.mkdir()
    (server / "old").write_text("still here")
    lab.server.put("tar", '#!/bin/sh\nfor d; do :; done\nhead -c 5000 /dev/zero >"$d/part"\n'
                          'echo "tar: No space left on device" >&2\nexit 2\n')
    got = lab.run(**_file_mode(lab)) if from_file else lab.run()
    assert got.ok == [False] and "installer exit rc=2" in got.log
    assert "No space left on device" in got.log
    assert got.worker.failure_reason == (
        "netgen was not installed on lab-1.\n\nThe package could not be unpacked in /opt on the "
        "server. What was installed before is unchanged.")
    assert os.listdir(lab.root / "opt") == ["netgen-server"]
    assert (server / "old").read_text() == "still here"


def test_a_full_disk_is_named(lab):
    lab.server.put("tar", '#!/bin/sh\nexit 2\n')
    lab.server.put("df", "#!/bin/sh\necho x\necho /dev/x 9 1 700 1% /\n")
    got = lab.run(**_file_mode(lab))
    assert "there is no room in /opt. What was installed" in got.worker.failure_reason


@pytest.mark.parametrize("line,reason", [
    ("[INFO] NETGEN-RESULT server=failed  reason=Port 5050 is used by nginx. Stop it.",
     "netgen was not installed on lab-1.\n\nPort 5050 is used by nginx. Stop it."),
    ("[INFO] NETGEN-RESULT server=failed  reason=It stops. The version before (v1) is back.",
     "netgen was not installed on lab-1.\n\nIt stops.\n\nThe version before (v1) is back."),
    ("[INFO] NETGEN-RESULT server=failed", ""),      # packages up to v0.5.428
])
def test_the_installers_reason_reaches_the_user(lab, line, reason):
    script = f"#!/bin/sh\necho '2026-12-26 12:00:00,000 {line}'\nexit 9\n"
    pkg = lab.root / NAME
    with tarfile.open(pkg, "w:gz") as t:
        info = tarfile.TarInfo(f"netgen-server-{VERSION}/bin/netgen-install")
        info.size, info.mode = len(script), 0o755
        t.addfile(info, io.BytesIO(script.encode()))
    got = lab.run(release=False, tarball_path=str(pkg))
    assert got.ok == [False] and "installer exit rc=9" in got.log
    assert got.worker.failure_reason == reason


def test_a_login_that_fails_says_why(lab):
    def refused(**_kw):
        raise paramiko.AuthenticationException("Authentication failed.")
    lab.server.connect = refused
    got = lab.run(**_file_mode(lab))
    assert got.ok == [False] and got.worker.failure_reason == (
        "Can't log in to root@lab-1:22: The server refused the user, or the password or key.")


@pytest.mark.parametrize("free,why", [(500, "there is no room in /tmp"), (90_000_000, "Failure")])
def test_a_copy_that_fails_says_why(lab, free, why):
    """SFTP has one word for every problem: Failure."""
    def fail():
        raise OSError("Failure")
    lab.server.on_copy = fail
    lab.server.put("df", f"#!/bin/sh\necho x\necho /dev/x 9 1 {free} 1% /\n")
    got = lab.run(release=False, tarball_path=_file_mode(lab)["tarball_path"])
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason == (
        f"Could not copy the package to lab-1: {why}. Nothing was installed.")


def test_a_server_without_sftp(lab):
    def none():
        raise paramiko.SSHException("Channel closed.")
    lab.server.open_sftp = none
    got = lab.run(**_file_mode(lab))
    assert got.ok == [False] and "does not offer SFTP" in got.worker.failure_reason


def _file_mode(lab):
    pkg = lab.root / NAME
    pkg.write_bytes((lab.root / "payload").read_bytes())
    return dict(release=False, tarball_path=str(pkg))


@pytest.mark.parametrize("from_file", [False, True])
def test_root_login_on_a_server_without_sudo(lab, from_file):
    lab.server.remove("sudo")
    got = lab.run(**_file_mode(lab)) if from_file else lab.run()
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert "args:" in (lab.root / "opt/netgen-server/installed").read_text()


# ──────────────────────────────────────── the connection breaks or hangs


def _lose_connection(lab):
    """The SSH connection breaks in the middle of the copy, once."""
    def lose():
        lab.server.on_copy = None
        lab.server.lost = True
        raise EOFError()  # paramiko's, without a text
    lab.server.on_copy = lose


@pytest.mark.parametrize("again", ["server", "this computer", "file"])
def test_package_left_by_a_lost_connection_goes_with_the_next_try(lab, again):
    _lose_connection(lab)
    got = lab.run(server_downloads=False)
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason == (
        "Could not copy the package to lab-1: the connection was lost.")
    ((left, _mode),) = lab.server.dirs
    assert os.path.exists(f"{left}/{NAME}")
    assert f"could not remove {left} on lab-1" in got.log
    # It fills /tmp: with it, the next try would be refused.
    lab.server.put("df", _df(9000, 9000).replace(
        "\ncase", f"\n[ -d {left} ] && {{ echo x 9 9 1 9% /tmp; exit; }}\ncase"))
    if again == "file":
        got = lab.run(**_file_mode(lab))
    else:
        got = lab.run(server_downloads=again == "server")
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert not os.path.exists(left)
    assert isd._LEFT_BEHIND == {("lab-1", 22, "root"): set()}


def test_left_package_is_not_touched_for_another_server_or_a_running_install(lab):
    _lose_connection(lab)
    lab.run(server_downloads=False)
    ((left, _mode),) = lab.server.dirs
    assert lab.run(host="lab-2").ok == [True]
    assert lab.run(user="lab").ok == [True]
    assert os.path.exists(left)
    # The running install may be the one that uses it.
    (lab.root / "run/netgen-install.pid").write_text(str(os.getpid()))
    for args in ({}, _file_mode(lab)):
        got = lab.run(**args)
        assert got.ok == [False] and "already running" in got.worker.failure_reason
        assert os.path.exists(left)


def test_no_answer_to_the_start_command(lab):
    """It may have started and need the package: leave that alone, but
    remember it."""
    real, started = lab.server.exec_command, []

    def exec_command(cmd, timeout=None):
        if "nohup" in cmd:
            started.append(cmd)
        # Not even "is it running?" is answered then.
        if started and "rm -rf" not in cmd.replace(started[0], ""):
            raise socket.timeout()
        return real(cmd, timeout)
    lab.server.exec_command = exec_command
    got = lab.run()
    assert got.ok == [False] and "spawn exception: TimeoutError()" in got.log
    ((left, _mode),) = lab.server.dirs
    assert os.path.exists(left)
    assert isd._LEFT_BEHIND == {("lab-1", 22, "root"): {left}}


def _hang(lab):
    """The link goes silent in the middle of the copy: put() blocks until
    somebody closes the connection."""
    def block():
        assert lab.server.hung_up.wait(30), "nobody closed the connection"
        raise EOFError()
    lab.server.on_copy = block


def test_silent_connection_ends_the_copy(lab, monkeypatch):
    monkeypatch.setattr(isd, "COPY_SILENT_LIMIT", 0.5)
    _hang(lab)
    got = lab.run(server_downloads=False)
    assert got.ok == [False] and lab.server.untouched()
    assert got.worker.failure_reason == (
        "Could not copy the package to lab-1: the connection went silent.")
    assert isd._LEFT_BEHIND == {("lab-1", 22, "root"): {lab.server.dirs[0][0]}}
    assert os.listdir(lab.client_tmp) == []


def test_slow_connection_does_not_end_the_copy(lab, monkeypatch):
    """No progress report for longer than the limit, because some MB are
    still on their way, but the server keeps receiving."""
    monkeypatch.setattr(isd, "COPY_SILENT_LIMIT", 1.5)

    def slow():
        lab.server.on_copy = None
        for i in range(10):
            time.sleep(0.2)
            if i % 2:
                lab.server.sftp_channel.out_window_size += 1
            else:
                lab.server.sftp_channel.in_buffer += b"x"
    lab.server.on_copy = slow
    got = lab.run(server_downloads=False)
    assert got.ok == [True], got.log


# ───────────────────────────────────────────────────────────── stopping


def _run_until(lab, got, reached, removed=True):
    """Run the worker on a thread, stop it once reached() is true."""
    t = threading.Thread(target=got.worker.run)
    t.start()
    end = time.time() + 20
    while not reached() and t.is_alive() and time.time() < end:
        time.sleep(0.002)
    assert reached(), got.log
    assert got.worker.fetching
    got.worker.stop()
    asked = time.time()
    t.join(timeout=10)
    assert not t.is_alive()
    assert time.time() - asked < 5
    assert lab.server.untouched(), got.log
    assert got.ok == []             # the dialog is closed: no message box
    assert got.status[-1] == "Stopped. Nothing was installed."
    if removed:
        assert lab.server.closed == 1
        _no_package_left(lab)


def test_stop_while_the_server_downloads(lab):
    lab.server.curl("hang")
    # Real seconds between ticks: the fast clock would give up first.
    lab.server.put("sleep", f"#!/bin/sh\nexec {shutil.which('sleep')} $1\n")
    got = lab.make()
    _run_until(lab, got, lambda: (lab.root / "curl.pid").exists()
               and (lab.root / "curl.pid").read_text().strip())
    pid = lab.server.curl_pid()
    end = time.time() + 5
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the server's download was left running")
    assert lab.web.calls == []


def test_stop_while_this_computer_downloads(lab):
    lab.web.on_chunk = lambda: time.sleep(0.05)
    got = lab.make(server_downloads=False)
    _run_until(lab, got, lambda: any("is downloading v0.5.428:" in s for s in got.status))
    assert lab.server.copied == []


@pytest.mark.parametrize("where", ["connecting", "downloading"])
def test_stop_while_this_computers_download_hangs(lab, monkeypatch, where):
    """No data and no error: requests notices after 15 s. Closing the
    client right after the dialog must not leave the package anywhere."""
    release = threading.Event()
    hanging = threading.Event()

    def hang():
        hanging.set()
        release.wait(20)
    if where == "downloading":
        lab.web.on_chunk = hang
    else:
        real = lab.web.get
        monkeypatch.setattr(requests, "get", lambda url, **k: (hang(), real(url, **k))[1])
    got = lab.make(server_downloads=False)
    _run_until(lab, got, hanging.is_set)
    # The download's own thread ends later. It must not bring the file back.
    release.set()
    for t in threading.enumerate():
        if t.name == "package-download":
            t.join(10)
    assert os.listdir(lab.client_tmp) == []


def test_stop_while_the_copy_hangs(lab, monkeypatch):
    monkeypatch.setattr(isd, "COPY_SILENT_LIMIT_CLOSED", 0.5)
    _hang(lab)
    got = lab.make(server_downloads=False)
    _run_until(lab, got, lambda: lab.server.copied, removed=False)
    # Nothing can be removed now; the next install does it.
    assert isd._LEFT_BEHIND == {("lab-1", 22, "root"): {lab.server.dirs[0][0]}}
    assert os.listdir(lab.client_tmp) == []


def test_stop_before_the_server_was_touched(lab):
    got = lab.make()
    got.worker.stop()
    got.worker.run()
    assert lab.server.untouched() and lab.server.dirs == []
    assert got.ok == [] and got.status[-1] == "Stopped. Nothing was installed."


def test_stop_while_watching_the_log_is_quick(lab, monkeypatch):
    """Between two looks at the log it waits up to 5 s, in short steps."""
    (lab.root / "log/netgen-install.log").write_text("[INFO] halfway there\n")
    naps = []
    monkeypatch.setattr(isd.time, "sleep", lambda s: (naps.append(s), time.sleep(0.001)))
    got = lab.make(resume_mode=True)
    got.worker.log_chunk.connect(
        lambda t: got.worker.stop() if "halfway" in t else None, Qt.DirectConnection)
    got.worker.run()
    assert "monitoring stopped" in got.log and got.ok == []
    assert sum(naps) <= 0.2, naps


def test_stop_while_copying(lab):
    real_put = Sftp.put

    def slow_put(self, local, remote, callback=None):
        def cb(done, total):
            time.sleep(0.05)
            callback(done, total)
        real_put(self, local, remote, cb)
    lab.server.open_sftp = lambda: SimpleNamespace(
        put=lambda *a, **k: slow_put(Sftp(lab.server), *a, **k), close=lambda: None,
        get_channel=lambda: lab.server.sftp_channel)
    got = lab.make(server_downloads=False)
    _run_until(lab, got, lambda: any(s.startswith("Copying") for s in got.status))


def test_stop_while_checking_the_server(lab):
    lab.server.put("uname", f"#!/bin/sh\n{shutil.which('sleep')} 0.5\necho x86_64\n")
    got = lab.make()
    _run_until(lab, got, lambda: "Checking the server..." in got.status)
    assert lab.server.curl_calls() == []


def test_stop_at_the_last_moment_before_the_install_starts(lab):
    got = lab.make()
    got.worker.log_chunk.connect(
        lambda t: got.worker.stop() if "checksum matches" in t else None)
    got.worker.run()
    assert lab.server.untouched() and got.ok == []
    assert got.status[-1] == "Stopped. Nothing was installed."
    assert not got.worker.spawned
    _no_package_left(lab)


def test_stop_after_the_install_started_only_stops_watching(lab):
    got = lab.make()
    got.worker.status.connect(
        lambda s: got.worker.stop() if s.startswith("Install running") else None)
    got.worker.run()
    assert got.worker.spawned and got.ok == []
    assert "install continues on target" in got.log
    end = time.time() + 10
    while time.time() < end and not (lab.root / "run/netgen-install.exit").exists():
        time.sleep(0.02)
    assert lab.server.installed
    _no_package_left(lab)


def test_package_is_removed_when_the_install_cannot_be_started(lab):
    lab.server.put("sudo", '#!/bin/sh\n[ "$1" = -n ] && shift && exec "$@"\nexit 1\n')
    got = lab.run(user="lab")
    assert got.ok == [False] and "spawn failed" in got.log
    assert not lab.server.installed
    _no_package_left(lab)


# ──────────────────────────────────────────────────── resume, file mode


@pytest.mark.parametrize("args", [
    dict(release=None, server_downloads=True),
    dict(release=None, server_downloads=False),
    dict(release=None, tarball_path="/x/netgen-server-0.5.400-linux-x86_64.tar.gz"),
    dict(release=None, wheel_path="/x/a.whl", installer_path="/x/i.py"),
    dict(),  # with a release at hand
])
def test_resume_follows_the_running_install(lab, args):
    (lab.root / "log/netgen-install.log").write_text("[INFO] halfway there\n")
    (lab.root / "run/netgen-install.exit").write_text("0\n")
    got = lab.make(resume_mode=True)
    if "release" in args:
        got = lab.make(resume_mode=True, **{k: v for k, v in args.items() if k != "release"})
        got.worker.release = None
    assert not got.worker.fetching
    got.worker.run()
    assert got.ok == [True] and "halfway there" in got.log
    assert lab.server.untouched() and lab.server.dirs == []
    assert lab.web.calls == [] and lab.server.copied == []


def test_file_on_this_computer_works_as_before(lab):
    """Same directory and same commands as before; a name with a space
    (a second browser download) no longer breaks the command."""
    pkg = lab.root / "netgen-server-0.5.428-linux-x86_64 (1).tar.gz"
    pkg.write_bytes((lab.root / "payload").read_bytes())
    got = lab.run(release=False, tarball_path=str(pkg))
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert lab.server.copied == [f"/tmp/netgen_install/{pkg.name}"]
    assert lab.server.dirs == [] and lab.web.calls == [] and lab.server.curl_calls() == []
    (spawn,) = lab.server.spawns
    assert "rm -rf /tmp" not in spawn
