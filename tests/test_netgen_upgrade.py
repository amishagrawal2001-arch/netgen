"""netgen-upgrade: a wheel over an installed server.

The upgrade restarted the server and said "complete" also when nothing had
been installed (a wheel with the version number that was there already), took
any answer for the new version, ended with an error after pip on a server
without DPDK, and left a broken server behind when the new version did not
start. These tests run the real script with the real pip on a small server.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts" / "tarball"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the server runs on Linux")

SERVER = '''
import http.server, importlib.metadata, json, os, sys
BUILD = {build!r}
VERSION = importlib.metadata.version("ostg-trafficgen")
{at_import}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({{"netgen_version": importlib.metadata.version("ostg-trafficgen"),
                           "running_version": VERSION, "build": BUILD}}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
def main():
    {at_start}
    http.server.HTTPServer.allow_reuse_address = True
    http.server.HTTPServer(("127.0.0.1", int(os.environ["TEST_PORT"])), H).serve_forever()
'''

# systemd, as far as netgen-upgrade needs it.
SYSTEMCTL = '''#!{python}
import os, signal, subprocess, sys, time
T = {folder!r}; args = sys.argv[1:]
def pid():
    try: p = int(open(T + "/pid").read()); os.kill(p, 0); return p
    except (OSError, ValueError): return 0
open(T + "/calls", "a").write(" ".join(args) + "\\n")
if args[0] == "show":
    print({{"MainPID": pid(), "NRestarts": 0 if pid() else 9}}[args[3]])
elif args[0] == "is-active":
    print("active" if pid() else "failed")
elif args[0] == "restart":
    if pid():
        os.kill(pid(), signal.SIGKILL)
        while pid(): time.sleep(0.02)
    log = open(T + "/journal", "w")
    p = subprocess.Popen([{root!r} + "/netgen-venv/bin/python", "-c", "import run_tgen_server as r; r.main()"],
                         cwd="/", env={{**os.environ, "TEST_PORT": "{port}"}}, stdout=log, stderr=log, start_new_session=True)
    open(T + "/pid", "w").write(str(p.pid))
    for _ in range(100):
        if p.poll() is not None: break
        time.sleep(0.02)
'''

DRIVER = '''
import importlib.machinery, importlib.util, json, os, sys
from pathlib import Path
loader = importlib.machinery.SourceFileLoader("netgen_upgrade", {script!r})
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("netgen_upgrade", loader))
loader.exec_module(m)
T = Path({folder!r})
os.geteuid = lambda: 0
m.LOG_PATH, m.LOCK_PATH, m.INSTALL_PID_PATH = T / "log", T / "lock", T / "install.pid"
m.SYSTEMD_UNIT_PATH, m.RLIMITS_DROPIN_PATH = T / "unit", T / "unit.d/rlimits.conf"
m.STAMP_DIR, m.START_LIMIT_S = T / "stamps", {limit}
{extra}
sys.argv = ["netgen-upgrade"] + sys.argv[1:]
sys.exit(m.main())
'''


def make_wheel(folder: Path, version: str, files: dict, requires=(), name="ostg_trafficgen",
               python="") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path, info = folder / f"{name}-{version}-py3-none-any.whl", f"{name}-{version}.dist-info/"
    meta = f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n"
    meta += f"Requires-Python: {python}\n" if python else ""
    files = {**files, info + "METADATA": meta + "".join(f"Requires-Dist: {r}\n" for r in requires),
             info + "WHEEL": "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = ""
    with zipfile.ZipFile(path, "w") as zf:
        for member, text in files.items():
            data = text.encode() if isinstance(text, str) else text
            zf.writestr(member, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record += f"{member},sha256={digest},{len(data)}\n"
        zf.writestr(info + "RECORD", record + f"{info}RECORD,,\n")
    return path


def server_files(build: str, at_start="pass", at_import="") -> dict:
    return {"run_tgen_server.py": SERVER.format(build=build, at_start=at_start, at_import=at_import),
            **dict.fromkeys(("flask.py", "scapy/__init__.py", "scapy/all.py", "requests.py", "psutil.py"), "")}


@pytest.fixture(scope="module")
def venv(tmp_path_factory):
    """A bundled Python with pip and netgen 1.0. Copied for each test: that is faster."""
    tmp = tmp_path_factory.mktemp("venv")
    subprocess.run([sys.executable, "-m", "venv", str(tmp / "netgen-venv")], check=True, timeout=120)
    first = make_wheel(tmp, "1.0", server_files("first"))
    other = make_wheel(tmp, "2.0", {"other.py": ""}, name="other")
    subprocess.run([str(tmp / "netgen-venv/bin/python"), "-m", "pip", "install", "-q", "--no-index",
                    "--disable-pip-version-check", str(first), str(other)], check=True, timeout=120)
    return tmp / "netgen-venv"


class Server:
    """A small netgen server in a folder, with version 1.0 running."""

    def __init__(self, tmp: Path, venv: Path):
        self.tmp, self.root = tmp, tmp / "netgen-server"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        (self.root / "bin").mkdir(parents=True)
        shutil.copytree(venv, self.root / "netgen-venv", symlinks=True)
        self.python = self.root / "netgen-venv/bin/python"
        self.site = next((self.root / "netgen-venv").glob("lib/python3*/site-packages"))
        for name in ("netgen-install", "netgen-upgrade"):
            (self.root / "bin" / name).write_text(self.script(name))
            (self.root / "bin" / name).chmod(0o755)
        self.stubs = tmp / "stubs"
        self.stubs.mkdir()
        for name, text in {
                "systemctl": SYSTEMCTL.format(
                    python=sys.executable, folder=str(tmp), root=str(self.root), port=self.port),
                "journalctl": f"#!/bin/sh\ncat {tmp}/journal\n"}.items():
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        self.env = {"PATH": f"{self.stubs}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp)}
        subprocess.run([str(self.stubs / "systemctl"), "restart", "x"], check=True, timeout=60)
        self.wait()

    def script(self, name: str) -> str:
        text = (SCRIPTS / name).read_text()
        if name == "netgen-install":
            for was, now in (("SERVER_PORT = 5050", f"SERVER_PORT = {self.port}"),
                             ('Path("/usr/local/bin/tx_worker")', f'Path("{self.tmp}/tx_worker")'),
                             ('Path("/var/log/netgen-install-dpdk.log")', f'Path("{self.tmp}/dpdk.log")')):
                assert was in text
                text = text.replace(was, now)
        return text

    def wheel(self, version: str, build: str, *, at_start="pass", at_import="", folder="new",
              requires=(), python="", dpdk="echo 'DPDK-RESULT ok reason='", **more) -> Path:
        files = {**server_files(build, at_start, at_import), "resources/dpdk/install_dpdk.sh": f"#!/bin/bash\n{dpdk}\n",
                 "resources/tarball/netgen-install": self.script("netgen-install"),
                 "resources/tarball/netgen-upgrade": self.script("netgen-upgrade"),
                 **more.get("files", {})}
        return make_wheel(self.tmp / folder, version,
                          {k: v for k, v in files.items() if v is not None}, requires, python=python)

    def health(self) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=5) as r:
            return json.loads(r.read())

    def wait(self) -> dict:
        for _ in range(200):
            try:
                return self.health()
            except OSError:
                time.sleep(0.05)
        raise AssertionError((self.tmp / "journal").read_text())

    @property
    def pid(self) -> int:
        return int((self.tmp / "pid").read_text())

    def start(self, wheel: Path, *args, extra="", limit=30, env=None, updates_itself=False):
        driver = self.tmp / "driver.py"
        driver.write_text(DRIVER.format(script=str(self.root / "bin/netgen-upgrade"),
                                        folder=str(self.tmp), extra=extra, limit=limit))
        args = [str(wheel), *args] + ([] if updates_itself else ["--no-self-update"])
        return subprocess.Popen([sys.executable, str(driver), *args], cwd=self.tmp,
                                env={**self.env, **(env or {})}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def upgrade(self, wheel: Path, *args, **kw):
        proc = self.start(wheel, *args, **kw)
        out, _ = proc.communicate(timeout=100)
        last = out.strip().splitlines()[-1]
        m = re.fullmatch(r"\[INFO\] NETGEN-RESULT upgrade=(ok|failed)  reason=(.*)", last)
        assert m, out
        assert (m[1] == "ok") == (proc.returncode == 0) == ("upgrade complete." in out), out
        assert (m[1] == "failed") == ("\n[ERROR] " in "\n" + out), out
        assert not list(self.root.glob("netgen-venv.*")), "a copy was left behind"
        return m[1], m[2], out

    def still_the_first(self, pid: int | None) -> None:
        """pid: the server was not even restarted."""
        assert self.wait()["build"] == "first"
        assert "BUILD = 'first'" in (self.site / "run_tgen_server.py").read_text()
        assert [p.name for p in self.site.glob("ostg_trafficgen*")] == ["ostg_trafficgen-1.0.dist-info"]
        assert pid is None or self.pid == pid

    def stop(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.fixture
def server(tmp_path, venv):
    s = Server(tmp_path, venv)
    yield s
    s.stop()


# ─── it works


def test_a_newer_version_runs_afterwards(server):
    others = {p: p.stat().st_ino for p in server.site.glob("other*/*")} | {
        server.site / "other.py": (server.site / "other.py").stat().st_ino}
    state, note, out = server.upgrade(server.wheel("1.1", "second"))
    assert (state, note) == ("ok", ""), out
    assert server.health() == {"netgen_version": "1.1", "running_version": "1.1", "build": "second"}
    assert (server.root / "VERSION").read_text() == "1.1\n"
    # Packages that netgen does not need anew are not touched (v0.5.45).
    assert {p: p.stat().st_ino for p in others} == others
    assert "This server has no DPDK" in out      # it ended there with an error


def test_the_same_version_number_again_is_really_installed(server):
    state, _, out = server.upgrade(server.wheel("1.0", "second"))
    assert state == "ok", out
    assert server.health()["build"] == "second"
    assert "same version number: it is installed again" in out


def test_all_packages_again(server):
    """--force-reinstall, by hand: also for packages that somebody damaged."""
    (server.site / "other.py").write_text("damaged")
    make_wheel(server.tmp / "index", "2.0", {"other.py": "whole"}, name="other")
    env = {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(server.tmp / "index")}
    wheel = server.wheel("1.1", "second", requires=["other"])
    assert server.upgrade(wheel, "--force-reinstall", env=env)[0] == "ok"
    assert (server.site / "other.py").read_text() == "whole"


def test_an_older_version_does_not_do_its_own_upgrade(server):
    old = server.wheel("0.9", "older", files={"resources/tarball/netgen-upgrade": "#!/bin/sh\nexit 7\n",
                                               "resources/tarball/netgen-install": None})
    state, _, out = server.upgrade(old, updates_itself=True)
    assert state == "ok", out
    assert server.health()["running_version"] == "0.9" and "newer than the wheel" in out


def test_the_script_of_the_wheel_takes_over(server):
    new = server.wheel("1.1", "second", files={
        "resources/tarball/netgen-upgrade": f'#!/bin/sh\necho "I am the new one: $*" > {server.tmp}/took-over\n'})
    proc = server.start(new, updates_itself=True)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0, out
    assert (server.tmp / "took-over").read_text() == f"I am the new one: {new} --no-self-update\n"


@pytest.mark.parametrize("a,b,older", [
    ("0.5.429", "0.5.430", True), ("0.5.430", "0.5.429", False), ("0.5.430", "0.5.430", False),
    ("0.5.430rc1", "0.5.430", True), ("0.5.430", "0.5.430rc1", False), ("0.5.429", "0.5.430rc1", True),
    ("0.5.9", "0.5.10", True), ("0.6", "0.5.430", False), ("", "0.5.1", False), ("x", "0.5.1", True)])
def test_which_version_is_older(a, b, older):
    ns = {"re": re}
    text = (SCRIPTS / "netgen-upgrade").read_text()
    exec(re.search(r"def _older.*?(?=\n\n\ndef )", text, re.S).group(), ns)
    assert ns["_older"](a, b) is older


# ─── the version before comes back


def test_a_version_that_does_not_start_is_taken_back(server):
    state, reason, out = server.upgrade(server.wheel("1.1", "bad", at_start="raise RuntimeError('no such port')"))
    assert state == "failed"
    assert "RuntimeError: no such port" in reason
    assert reason.endswith("The version before (v1.0) is back and runs, with its devices and settings.")
    server.still_the_first(None)


def test_a_version_that_never_answers_is_taken_back(server):
    state, reason, _ = server.upgrade(
        server.wheel("1.1", "bad", at_start="import time; time.sleep(600)"), limit=3)
    assert state == "failed" and "does not answer on port" in reason
    server.still_the_first(None)


def test_a_version_that_does_not_load_never_replaces_the_running_one(server):
    pid = server.pid
    state, reason, _ = server.upgrade(server.wheel("1.1", "bad", at_import="import not_there"))
    assert state == "failed" and "No module named 'not_there'" in reason
    assert reason.endswith("Nothing was changed: the server goes on with v1.0.")
    server.still_the_first(pid)


def test_the_folder_that_it_is_started_in_does_not_count(server):
    """The check loaded a flask.py from there and called the server broken."""
    (server.tmp / "flask.py").write_text("raise RuntimeError('the wrong one')")
    assert server.upgrade(server.wheel("1.1", "second"))[0] == "ok"


def test_a_stop_halfway_puts_the_version_before_back(server):
    proc = server.start(server.wheel("1.1", "bad", at_start="import time; time.sleep(600)"), limit=60)
    lines = []
    for line in proc.stdout:
        lines.append(line)
        if "Waiting until netgen 1.1 answers" in line:
            proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=60) == 1
    assert "The upgrade was stopped. The version before (v1.0) is back" in lines[-1]
    server.still_the_first(None)


def test_a_lost_connection_does_not_stop_it(server):
    proc = server.start(server.wheel("1.1", "second"))
    assert "Install root" in proc.stdout.readline()
    proc.send_signal(signal.SIGHUP)
    proc.stdout.close()
    assert proc.wait(timeout=100) == 0
    assert server.health()["build"] == "second"
    assert "NETGEN-RESULT upgrade=ok" in (server.tmp / "log").read_text()


def test_an_upgrade_that_was_cut_off_is_repaired_first(server):
    whole = server.root / "netgen-venv"
    shutil.copytree(whole, server.root / "netgen-venv.before", symlinks=True)
    (server.root / "netgen-venv.before.new").mkdir()
    (server.site / "scapy/all.py").unlink()     # only the wheel before had been taken out
    (server.site / "other.py").unlink()
    (server.site / "run_tgen_server.py").unlink()
    state, _, out = server.upgrade(server.wheel("1.1", "second"))
    assert state == "ok" and "was cut off" in out
    assert (server.site / "other.py").exists()


# ─── nothing is touched when it can't work


def refused(server, wheel, words, **kw):
    pid, calls = server.pid, (server.tmp / "calls").read_text()
    state, reason, out = server.upgrade(wheel, **kw)
    assert state == "failed" and re.search(words, reason), out
    assert "restart" not in (server.tmp / "calls").read_text()[len(calls):]
    server.still_the_first(pid)
    return reason, out


def test_a_damaged_wheel(server):
    wheel = server.wheel("1.1", "second", files={"resources/tarball/netgen-upgrade": "#!/bin/sh\nexit 7\n"})
    data = bytearray(wheel.read_bytes())
    data[data.index(b"BUILD = ") + 9] ^= 1
    wheel.write_bytes(data)
    refused(server, wheel, r"is damaged \(run_tgen_server\.py\)\. Download it again", updates_itself=True)
    wheel.write_bytes(data[:len(data) // 2])
    refused(server, wheel, "is damaged or not complete", updates_itself=True)


def test_another_package(server):
    refused(server, make_wheel(server.tmp / "w", "1.1", {"x.py": ""}, name="other"), "is not a netgen package")


def test_a_wheel_for_another_python(server):
    refused(server, server.wheel("1.1", "second", python=">=99"), "needs Python >=99.*full server package")


def test_a_full_disk(server):
    refused(server, server.wheel("1.1", "second"), "The disk of this server is almost full: 3 MB are free",
            extra="import types; m.shutil.disk_usage = lambda p: types.SimpleNamespace(free=3 << 20)")


def test_an_upgrade_that_is_running(server):
    first = server.start(server.wheel("1.1", "second", at_start="import time; time.sleep(3)"))
    for line in first.stdout:
        if "[INSTALL]" in line or "pip install" in line:
            break
    proc = server.start(server.wheel("1.2", "third", folder="third"))
    out, _ = proc.communicate(timeout=60)
    assert "Another upgrade of netgen is running" in out and proc.returncode == 1
    assert first.wait(timeout=100) == 0
    assert server.health()["build"] == "second"


def test_a_server_that_runs_from_another_folder(server):
    refused(server, server.wheel("1.1", "second"), "would not reach it",
            extra="load = m._load_installer\ndef patched(*a):\n    i = load(*a)\n"
                  "    i._program_of = lambda pid: Path('/usr/bin/python3')\n    return i\nm._load_installer = patched")


# ─── packages that the new version needs


def test_a_missing_package_without_internet(server):
    env = {"PIP_INDEX_URL": "http://127.0.0.1:9/simple", "PIP_RETRIES": "0"}
    reason, _ = refused(server, server.wheel("1.1", "second", requires=["other>=2", "extra-part>=3"]),
                        "also needs extra-part>=3, and that could not be installed", env=env)
    assert "This server can't reach the internet." in reason and "full server package" in reason
    assert "Nothing was changed" in reason


def test_a_missing_package_is_fetched(server):
    make_wheel(server.tmp / "index", "3.1", {"extra_part.py": ""}, name="extra_part")
    make_wheel(server.tmp / "index", "2.5", {"other.py": "NEW = 1"}, name="other")
    env = {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(server.tmp / "index")}
    state, _, out = server.upgrade(server.wheel(
        "1.1", "second", at_import="import extra_part",
        requires=["other>=2.1", "extra-part>=3", 'only-elsewhere; sys_platform == "win32"']), env=env)
    assert state == "ok", out
    assert (server.site / "other.py").read_text() == "NEW = 1"


def test_no_internet_is_needed_when_everything_is_here(server):
    env = {"PIP_INDEX_URL": "http://127.0.0.1:9/simple"}
    state, _, out = server.upgrade(server.wheel("1.1", "second", requires=["other>=2"]), env=env)
    assert state == "ok" and "127.0.0.1:9" not in out


def test_a_server_keeps_the_pyqt5_that_it_has(server):
    """0.5.430 to 0.5.432 brought 5.15.13, with which the client crashes on Linux."""
    pyqt5 = make_wheel(server.tmp / "had", "5.15.13", {"PyQt5/__init__.py": ""}, name="pyqt5")
    subprocess.run([str(server.python), "-m", "pip", "install", "-q", "--no-index",
                    "--disable-pip-version-check", str(pyqt5)], check=True, timeout=120)
    needs = [line for line in (SCRIPTS.parents[1] / "requirements.txt").read_text().splitlines()
             if line.startswith("PyQt5")]
    env = {"PIP_INDEX_URL": "http://127.0.0.1:9/simple"}
    state, _, out = server.upgrade(server.wheel("1.1", "second", requires=needs), env=env)
    assert state == "ok" and "also needs" not in out
    assert (server.site / "pyqt5-5.15.13.dist-info").is_dir()


def test_a_server_without_pyqt5_gets_it(server):
    refused(server, server.wheel("1.1", "second", requires=["PyQt5<5.15.12"]), "also needs PyQt5<5.15.12",
            env={"PIP_INDEX_URL": "http://127.0.0.1:9/simple", "PIP_RETRIES": "0"})


# ─── what is outside the bundled Python


def with_dpdk(server):
    (server.tmp / "tx_worker").write_text("old program")
    (server.tmp / "tx_worker").chmod(0o755)
    return f"echo new program > {server.tmp}/tx_worker; "


def test_the_dpdk_programs_of_the_new_version(server):
    build = with_dpdk(server) + "echo \"DPDK-RESULT ok reason=$1\""
    state, note, out = server.upgrade(server.wheel("1.1", "second", dpdk=build))
    assert (state, note) == ("ok", ""), out
    assert (server.tmp / "tx_worker").read_text() == "new program\n"


def test_dpdk_programs_that_can_not_be_built_do_not_stop_it(server):
    with_dpdk(server)
    state, note, _ = server.upgrade(server.wheel(
        "1.1", "second", dpdk="echo 'DPDK-RESULT failed reason=The compiler is missing.'; exit 1"))
    assert (state, note) == ("ok", "DPDK is not up to date: The compiler is missing.")
    assert server.health()["build"] == "second"


def test_the_dpdk_programs_go_back_with_the_version(server):
    build = with_dpdk(server) + "echo 'DPDK-RESULT ok reason='"
    state, _, _ = server.upgrade(server.wheel("1.1", "bad", dpdk=build, at_start="raise RuntimeError('x')"))
    assert state == "failed"
    assert (server.tmp / "tx_worker").read_text() == "old program"
    assert os.access(server.tmp / "tx_worker", os.X_OK)


def test_the_service_file(server):
    unit, wheel = server.tmp / "unit", server.wheel("1.1", "second", files={
        "resources/tarball/netgen-install":
            server.script("netgen-install").replace("RestartSec=10", "RestartSec=7")})
    ns: dict = {"__name__": "x"}
    exec(compile(server.script("netgen-install"), "netgen-install", "exec"), ns)
    was = ns["_unit_text"](server.root)
    unit.write_text(was.replace("RestartSec=10", "RestartSec=99"))      # changed by somebody
    assert "It stays as it is" in server.upgrade(wheel)[2]
    assert "RestartSec=99" in unit.read_text()
    unit.write_text(was)
    assert server.upgrade(wheel)[0] == "ok"
    assert "RestartSec=7\n" in unit.read_text()


# ─── the wheel brings the scripts


def test_the_wheel_has_all_three_scripts():
    for name in ("netgen-install", "netgen-upgrade", "netgen-uninstall"):
        assert (SCRIPTS / name).read_bytes() == (REPO / "resources/tarball" / name).read_bytes(), \
            f"copy scripts/tarball/{name} to resources/tarball/"
        assert f'"{name}"' in re.search(r'"resources\.tarball" = \[.*?\]',
                                        (REPO / "pyproject.toml").read_text()).group()
