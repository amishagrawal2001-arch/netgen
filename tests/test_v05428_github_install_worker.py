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

from utils import server_release as sr  # noqa: E402
import widgets.install_server_dialog as isd  # noqa: E402

VERSION = "0.5.428"
NAME = f"netgen-server-{VERSION}-linux-x86_64.tar.gz"
URL = f"https://github.com/amishagrawal2001-arch/netgen/releases/download/v{VERSION}/{NAME}"
STORE = "https://release-assets.githubusercontent.com/x?sig=1"
TOOLS = ["cat", "rm", "sleep", "mktemp", "wc", "tr", "sed", "tail", "df", "awk", "head",
         "mkdir", "mv", "nohup", "gzip", "dirname"]


def _package(rc=0) -> bytes:
    """A tiny server package whose netgen-install records that it ran."""
    script = (f"#!/bin/sh\necho '[INFO] installing {VERSION}'\n"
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

    def put(self, local, remote, callback=None):
        self.server.copied.append(remote)
        data = Path(local).read_bytes()
        with open(self.server.here(remote), "wb") as f:
            for i in range(0, len(data), 32768):
                f.write(data[i:i + 32768])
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

    def open_sftp(self):
        return Sftp(self)

    def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        proc = subprocess.Popen(
            [str(self.bin / "sh"), "-c", self.here(cmd)], cwd=self.root,
            env={"PATH": str(self.bin), "ROOT": str(self.root)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        channel = Channel(proc)
        if "mktemp" in cmd:
            proc.wait(timeout=20)
            time.sleep(0.05)
            m = re.search(rb"ng-dir (\S+)", channel._buf)
            if m and os.path.isdir(m.group(1)) and m.group(1) != b"/home/lab":
                self.dirs.append((m.group(1).decode(), os.stat(m.group(1)).st_mode & 0o777))
        return None, Out(channel), SimpleNamespace(read=lambda: b"")

    def close(self):
        self.closed += 1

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
    # One-second ticks of the server's download loop, made short.
    server.put("sleep", f"#!/bin/sh\n[ $1 = 1 ] && set -- 0.02\nexec {shutil.which('sleep')} $1\n")

    def make(release=None, user="root", **kw):
        args = dict(host="lab-1", user=user, password="x", key_path=None,
                    wheel_path="", installer_path="", extra_flags=[],
                    release=release or _release(payload))
        args.update(kw)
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
    assert ("sudo sh -c nohup" in sudo) == (user != "root")
    assert "[INFO] installing 0.5.428" in got.log
    assert any(s.startswith("The server is downloading v0.5.428: ") for s in got.status), got.status
    assert got.worker.failure_reason == "" and got.worker.spawned and not got.worker.fetching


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
    assert re.search(rf"rc=\$\?; rm -rf {re.escape(path)}; echo \$rc > ", spawn)


@pytest.mark.parametrize("break_it,why", [
    (lambda s: s.remove("curl"), "it has no curl or wget"),
    (lambda s: s.curl("7"), "it can't reach GitHub (curl code 7)"),
    (lambda s: s.curl("22"), "the download stopped (curl code 22)"),
    (lambda s: s.curl("bad"), "did not match the checksum"),
    (lambda s: s.curl("hang"), "it got no answer from GitHub"),
])
@pytest.mark.parametrize("user", ["root", "lab"])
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
    assert not isd._ERROR_RX.search(said[0])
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
    assert not any("rm -rf" in c for c in lab.server.commands)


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


# ───────────────────────────────────────────────────────────── stopping


def _run_until(lab, got, reached, then=None):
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
    assert time.time() - asked < 5  # the dialog waits 6 s
    assert lab.server.untouched(), got.log
    assert got.ok == []             # the dialog is closed: no message box
    assert got.status[-1] == "Stopped. Nothing was installed."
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


def test_stop_while_copying(lab):
    real_put = Sftp.put

    def slow_put(self, local, remote, callback=None):
        def cb(done, total):
            time.sleep(0.05)
            callback(done, total)
        real_put(self, local, remote, cb)
    lab.server.open_sftp = lambda: SimpleNamespace(
        put=lambda *a, **k: slow_put(Sftp(lab.server), *a, **k), close=lambda: None)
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
    got = lab.make(tarball_path=str(pkg))
    got.worker.release = None
    got.worker.fetching = False
    got.worker.run()
    assert got.ok == [True], got.log
    assert lab.server.installed
    assert lab.server.copied == [f"/tmp/netgen_install/{pkg.name}"]
    assert lab.server.dirs == [] and lab.web.calls == [] and lab.server.curl_calls() == []
    (spawn,) = lab.server.spawns
    assert "rm -rf /tmp" not in spawn
